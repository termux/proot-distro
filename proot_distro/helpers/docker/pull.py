#
# Proot-Distro - manage proot containers.
#
# Created by Sylirre <sylirre@termux.dev> for Termux project.
# Development assisted by Claude Code (https://claude.ai/code).
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

# Architecture: The pull pipeline.
#
#   1. Check the local manifest cache. If present, decide whether all
#      layer blobs are already on disk (fully-offline branch) or only
#      the registry's credential + the missing layers need to be
#      fetched.
#   2. On manifest miss, resolve the registry manifest. Manifest-list
#      indexes are unwrapped to the arch-specific child manifest. An
#      image published without an index is taken as it is, with a
#      warning when its config names another CPU (_warn_other_arch).
#   3. For each layer: skip when a cached blob re-hashes to its digest,
#      otherwise download_blob. Apply the layer onto the supplied rootfs
#      directory.
#   4. Return a small metadata dict the caller can use to write
#      containers/<name>/manifest.json and surface image labels.
#
# Everything addressed by digest is checked against it before use: the
# arch-specific manifest fetched out of an index, the config blob, and
# every layer blob — whether it arrived over the network or was already
# sitting in the cache. Neither a cache file's name nor a registry's
# word is treated as evidence of content. A reference pinned by digest
# extends that to the top of the chain, and to a manifest-cache hit.

import os
import urllib.error

from proot_distro.arch import normalize_arch
from proot_distro.compress import ZSTD_AVAILABLE, unsupported_msg
from proot_distro.json_input import parse_json
from proot_distro.operation_errors import NetworkFailure
from proot_distro.message import log_info, log_error, quote_path, warn
from proot_distro.progress import fmt_size
from proot_distro.helpers.download import (
    NETWORK_ERRORS, declared_length, require_complete_body,
    retry_http,
)
from proot_distro.helpers.docker.cache import (
    annotate_manifest_cache,
    load_manifest_cache,
    load_manifest_documents,
    manifest_layers,
    require_data_digest,
    save_manifest_cache,
    split_digest,
    open_verified_layer,
)
from proot_distro.helpers.docker.layers import apply_layer, download_blob
from proot_distro.helpers.docker.media import (
    DOCKER_MANIFEST_LIST_MEDIA,
    DOCKER_MANIFEST_MEDIA,
    OCI_INDEX_MEDIA,
    OCI_MANIFEST_MEDIA,
)
from proot_distro.helpers.docker.refs import ARCH_TO_DOCKER, parse_reference
from proot_distro.helpers.docker.transport import (
    RegistryAuthenticationError,
    auth_denied_msg,
    auth_note,
    MAX_METADATA_BYTES,
    decode_json_object,
    get_auth_token,
    insecure_for,
    opener,
    rate_limited_msg,
    registry_request,
)


# Manifest media types treated as an index (multi-arch list).
_MANIFEST_LIST_TYPES = frozenset({
    DOCKER_MANIFEST_LIST_MEDIA, OCI_INDEX_MEDIA,
})

# Accepted manifest media types, ordered by preference (index first).
_ACCEPT_HEADER = ", ".join([
    OCI_INDEX_MEDIA,
    DOCKER_MANIFEST_LIST_MEDIA,
    OCI_MANIFEST_MEDIA,
    DOCKER_MANIFEST_MEDIA,
])


def _manifest_body(
    repo: str, ref: str, auth: str, base: str,
    insecure: bool = False,
) -> tuple:
    """Fetch the manifest *ref* names. Returns (body, Content-Type).

    *ref* is a tag or a digest; the body answering a digest is checked
    against it before it is returned. *auth* is the Authorization value
    get_auth_token() resolved, or '' for none.
    """
    url = f"{base}/v2/{repo}/manifests/{ref}"
    req = registry_request(
        url, auth, base, headers={"Accept": _ACCEPT_HEADER},
    )

    def _attempt():
        with opener(insecure).open(req) as resp:
            # Metadata, held whole in memory and subscripted below; how
            # much of it there is is the registry's choice, so one byte
            # past the ceiling is the refusal.
            body = resp.read(MAX_METADATA_BYTES + 1)
            declared = declared_length(resp)
            ct = resp.headers.get("Content-Type", "")
        if len(body) > MAX_METADATA_BYTES:
            raise RuntimeError(
                f"Manifest for '{repo}' is larger than "
                f"{MAX_METADATA_BYTES} bytes; refusing to read it."
            )
        # A Content-Length body cut short raises nothing on its own (see
        # download.require_complete_body); a manifest fetched by tag has
        # no digest to catch it either, and one that still parses as
        # JSON is then the image installed. After the cap, never before
        # it: a body past the cap is short of its own length by
        # construction, and that is the refusal above.
        require_complete_body(len(body), declared, f"Manifest for '{repo}'")
        return body, ct

    body, ct = retry_http(
        _attempt, what=f"Fetching manifest {ref}", resource=ref,
    )
    # A reference containing ':' is a digest, not a tag: the registry's
    # answer is content-addressed, so it has to hash to what we asked
    # for. This is the only check standing between a hostile mirror (or
    # an --allow-insecure MITM) and an arbitrary layer list.
    if ":" in ref:
        require_data_digest(body, ref, what=f"Manifest for '{repo}'")
    return body, ct


def _parse_manifest(body: bytes, ct: str, ref: str) -> dict:
    """The manifest document *body*, with its media type under `_ct`."""
    data = decode_json_object(body, f"Fetching manifest {ref}")
    # Prefer the Content-Type header; fall back to the mediaType field.
    # The key stays in the document, so every image that came from a
    # registry has it in the manifest cache and in manifest.json: see
    # is_registry_manifest() before changing that.
    media = data.get("mediaType", "")
    data["_ct"] = ct.split(";")[0].strip() or (
        media if isinstance(media, str) else ""
    )
    return data


def is_registry_manifest(manifest: dict) -> bool:
    """Whether a stored image manifest was fetched from a registry.

    _parse_manifest() is the only place that adds `_ct`, and it has done
    so in every release that installs images. A manifest without it was
    read out of an image archive, or made by `build`, and is stored the
    way it was found. `reset` tells by this what a container installed
    before manifest.json recorded it came from.
    """
    return "_ct" in manifest


def _get_manifest(
    repo: str, ref: str, auth: str, base: str,
    insecure: bool = False,
) -> dict:
    body, ct = _manifest_body(repo, ref, auth, base, insecure)
    return _parse_manifest(body, ct, ref)


def _is_index(manifest: dict) -> bool:
    """True when *manifest* is a multi-arch index rather than an image."""
    return manifest["_ct"] in _MANIFEST_LIST_TYPES or "manifests" in manifest


def _entry_platform(entry):
    """Return an index entry's platform object, or None when it has none.

    Both the entry and its platform are whatever the registry sent, and
    an index whose entries are strings (or whose platform is a list) used
    to end the pull in an AttributeError partway down _pick_platform. An
    entry that cannot be read simply does not match, which is the same
    outcome as one describing another architecture. An entry that is a
    proper object with no platform at all still answers {}, as it always
    did: it matches nothing either, but it is listed among the platforms
    the image does offer.
    """
    if not isinstance(entry, dict):
        return None
    plat = entry.get("platform", {})
    return plat if isinstance(plat, dict) else None


def _pick_platform(
    entries: list, arch: str, variant: str, image_ref: str
) -> dict:
    """Find the manifest list entry matching arch (and optionally variant)."""
    # Exact match first (arch + non-empty variant must match).
    for entry in entries:
        plat = _entry_platform(entry)
        if plat is None:
            continue
        if plat.get("os", "linux") != "linux":
            continue
        if plat.get("architecture") != arch:
            continue
        if variant and plat.get("variant", "") not in (variant, ""):
            continue
        return entry

    # Variant-agnostic fallback.
    for entry in entries:
        plat = _entry_platform(entry)
        if plat is None:
            continue
        if (plat.get("os", "linux") == "linux"
                and plat.get("architecture") == arch):
            return entry

    available = []
    for e in entries:
        plat = _entry_platform(e)
        if plat is None or plat.get("os", "linux") != "linux":
            continue
        a = plat.get("architecture", "?")
        v = plat.get("variant", "")
        available.append(f"{a}/{v}" if v else a)
    raise RuntimeError(
        f"No image found for architecture '{arch}' in '{image_ref}'. "
        f"Available Linux platforms: {', '.join(available) or 'none'}. "
        f"Visit https://hub.docker.com to look for alternatives."
    )


def _child_digest(index: dict, arch: str, image_ref: str) -> str:
    """The digest of *arch*'s image manifest in the multi-arch *index*."""
    docker_arch, docker_variant = ARCH_TO_DOCKER.get(arch, (arch, ""))
    entries = index.get("manifests", [])
    if not isinstance(entries, list):
        raise RuntimeError(
            f"Manifest index for '{image_ref}' is malformed: "
            f"'manifests' is not a list."
        )
    target = _pick_platform(
        entries, docker_arch, docker_variant, image_ref,
    )
    digest = target.get("digest")
    if not isinstance(digest, str) or not digest:
        raise RuntimeError(
            f"Manifest index for '{image_ref}' names the {arch} image "
            f"with no usable digest."
        )
    # Checked before it becomes part of a URL: the index is the
    # registry's word (or, for a tag, nobody's), and the manifest behind
    # the digest is verified against it only once it has been fetched.
    split_digest(digest)
    return digest


def _resolve_pinned(image_ref: str, pin: str, arch: str, fetch) -> tuple:
    """Follow the digest *pin* down to *arch*'s image manifest.

    Returns (manifest, documents): the image manifest, and the raw bytes
    of every document on the way to it keyed by digest -- the pinned one
    itself and, when the pin names a multi-arch index, the child picked
    out of it. *fetch(digest)* hands back the bytes behind a digest, and
    every one of them is checked against the digest that asked for it
    here, whichever *fetch* it is: the registry's, or the manifest
    cache's record of what the registry said the last time.

    The media type is read off the document and never off a response
    header, since only the document is covered by the pin -- and so a
    pull and a later cache hit decide the same way what each one is.
    """
    documents = {}
    body = require_data_digest(
        fetch(pin), pin, what=f"Manifest for '{image_ref}'")
    documents[pin] = body
    manifest = _parse_manifest(body, "", pin)
    if _is_index(manifest):
        child = _child_digest(manifest, arch, image_ref)
        body = require_data_digest(
            fetch(child), child, what=f"Manifest for '{image_ref}'")
        documents[child] = body
        manifest = _parse_manifest(body, "", child)
    return manifest, documents


def _resolve_single_manifest(
    image_ref: str, ref, arch: str, insecure: bool = False
) -> tuple:
    """Return (single_image_manifest, auth, base, documents) for the arch.

    *documents* is what _resolve_pinned gathered for a pinned reference,
    and empty for a tag: a tag names no content, so there is nothing a
    later cache hit could check the manifest against.
    """
    log_info(f"Authenticating with registry{auth_note()}...")
    auth, base = get_auth_token(ref.repo, ref.registry, insecure=insecure)

    log_info(f"Fetching manifest for '{image_ref}'...")
    if ref.digest:
        manifest, documents = _resolve_pinned(
            image_ref, ref.digest, arch,
            lambda digest: _manifest_body(
                ref.repo, digest, auth, base, insecure)[0],
        )
        return manifest, auth, base, documents

    manifest = _get_manifest(ref.repo, ref.tag, auth, base, insecure)
    if _is_index(manifest):
        digest = _child_digest(manifest, arch, image_ref)
        log_info(f"Fetching {arch} manifest...")
        manifest = _get_manifest(ref.repo, digest, auth, base, insecure)

    return manifest, auth, base, {}


def _download_config(
    repo: str, cfg_digest: str, auth: str, base: str,
    insecure: bool = False,
) -> bytes:
    """The image config blob *cfg_digest* names, checked against it.

    Raises: a network failure as itself, and a RuntimeError for a blob
    too large to be a config, for one that does not hash to its digest,
    and for a digest that is not one -- which is refused before it can
    become part of a URL.
    """
    split_digest(cfg_digest)
    url = f"{base}/v2/{repo}/blobs/{cfg_digest}"
    req = registry_request(url, auth, base)

    def _attempt():
        # A config blob is metadata: parsed whole, never streamed,
        # so its size is the registry's choice of allocation.
        with opener(insecure).open(req) as resp:
            data = resp.read(MAX_METADATA_BYTES + 1)
            declared = declared_length(resp)
        if len(data) > MAX_METADATA_BYTES:
            raise RuntimeError(
                f"Image config blob is larger than "
                f"{MAX_METADATA_BYTES} bytes; refusing to read it."
            )
        # Before the digest check below, as in the layer download:
        # a connection that ended early is retried as what it is
        # rather than surfacing as the registry serving the wrong
        # bytes, which is fatal and not retried.
        require_complete_body(len(data), declared, "Image config blob")
        return data

    body = retry_http(
        _attempt, what="Fetching image config", resource=cfg_digest,
    )
    return require_data_digest(body, cfg_digest, what="Image config blob")


def _parse_config(body: bytes) -> dict:
    """The image config in *body*, or {} for one that is not an object.

    `run` and `login` read Entrypoint/Cmd/Env out of this, and it is
    persisted into the manifest cache; a document that is not an object
    answers no such question, so it is the same as not having one.
    """
    try:
        config = parse_json(body)
    except (ValueError, UnicodeDecodeError):
        return {}
    return config if isinstance(config, dict) else {}


def _fetch_config_blob(
    repo: str, cfg_digest: str, auth: str, base: str,
    insecure: bool = False,
) -> dict:
    """Fetch the image config blob; return parsed dict (empty on error).

    A blob that does not hash to *cfg_digest* is fatal rather than
    empty: this config supplies Entrypoint/Cmd/Env, which `run` and
    `login` go on to execute, and it is persisted into the manifest
    cache. An unreachable or unparsable config is merely degraded and
    still answers {} the way it always has -- for a tag. A pinned
    reference fetches its config through _download_config directly and
    takes none of that leniency (see _pull_layers).
    """
    if not cfg_digest:
        return {}
    try:
        body = _download_config(repo, cfg_digest, auth, base, insecure)
    except RuntimeError:
        # Too large, or not the blob the digest names: a refusal, not a
        # degraded config, since each says something about the blob
        # rather than about reaching it.
        raise
    except Exception:
        return {}
    return _parse_config(body)


def _config_digest(manifest: dict) -> str:
    """The config digest *manifest* names, '' when it names none."""
    config = manifest.get("config", {})
    digest = config.get("digest", "") if isinstance(config, dict) else ""
    return digest if isinstance(digest, str) else ""


# How much of an architecture this program has no name for is printed. The
# real ones are far shorter, and the config may be megabytes of one.
_ARCH_SHOWN_MAX = 32


def _warn_other_arch(image_ref: str, arch: str, image_config) -> None:
    """Warn when the image's config names another CPU than *arch*.

    Out of a multi-arch index *arch* is picked, and an index without it is
    an error (_pick_platform). A reference that leads straight to an image
    manifest offers no such choice, and that manifest does not say which
    CPU it is for. Only the config does, and nobody read it: an ARM-only
    image was installed on x86_64 without a word, and the first login was
    where it showed.

    A warning and not a refusal, as with `docker pull`: such an image can
    be just what was asked for, since it runs under an emulator, and its
    files are of use to a COPY --from whatever the CPU is.

    Nothing is said about a config that names no architecture (one that
    could not be fetched is {}), nor on a CPU this program has no Docker
    name for, where two spellings of the same one would look like two.
    Variants are not compared: `arm` is `arm`, whether v6 or v7.
    """
    if arch not in ARCH_TO_DOCKER or not isinstance(image_config, dict):
        return
    named = image_config.get("architecture")
    if not isinstance(named, str) or not named.strip():
        return
    # Docker's names and uname's alike: some tools write the latter.
    actual = normalize_arch(named)
    if actual == arch:
        return
    if actual is None:
        actual = quote_path(named[:_ARCH_SHOWN_MAX])
    warn(f"image '{image_ref}' is for {actual}, not for {arch}. Its "
         f"programs may not run, or may need an emulator.")


def _usable_cached_layers(layers: list) -> dict:
    """Return ``{digest: fd}`` for every layer blob already usable.

    Usable means present *and* hashing to its own digest. A blob that
    fails is left out by open_verified_layer(), so it gets downloaded
    again like any missing layer, and the download replaces it.

    Deciding this once per pull, before the first apply, is what keeps
    the cost at one hash per blob: the "is it all cached?" question and
    the per-layer "download or reuse?" question read the same answer.

    The descriptors are held open for the rest of the pull, which is
    what makes that one hash count for the apply as well — the bytes
    extracted are the ones hashed here, not whatever the name refers to
    by then. pull_image closes them.
    """
    usable = {}
    for layer in layers:
        digest = layer.get("digest")
        if not digest or digest in usable:
            continue
        fd = open_verified_layer(digest)
        if fd is not None:
            usable[digest] = fd
    return usable


def _close_all(fds) -> None:
    """Close every descriptor in *fds*, ignoring failures."""
    for fd in fds:
        try:
            os.close(fd)
        except OSError:
            pass


def pull_image(
    image_ref: str, rootfs_fd: int, arch: str, insecure: bool = False,
    resolved=None,
) -> dict:
    """Pull an OCI/Docker image into the tree *rootfs_fd* names.

    The rootfs is a **descriptor**, not a path: `install` validates
    containers/<name>/rootfs with an O_NOFOLLOW walk and hands the
    result straight down, so nothing between that check and the last
    member written resolves the name a second time.

    The manifest is checked in the local cache first. If cached and
    every layer blob is present *and* re-hashes to its digest, the
    install runs entirely without network access. If the manifest is
    cached but some layers are missing or fail that check, only the
    registry's credential is resolved before downloading them again.

    A reference pinned by digest (`debian:12@sha256:…`) is pulled by that
    digest, and everything under it is checked against it: the document
    the pin names, the arch's manifest when that is an index, the config
    and the layers. A cache hit is held to the same chain (_cached_pin),
    so the pin decides what is installed even offline, and even when the
    manifest cache has been written by someone else.

    Registry traffic uses verified HTTPS unless *insecure* is set. With
    *insecure* a custom registry is reached over HTTPS with certificate
    verification disabled, falling back to plain HTTP when the registry only
    speaks HTTP (Docker Hub stays verified-HTTPS regardless). When enforcing
    HTTPS, an untrusted certificate or an HTTP-only registry surfaces a
    RuntimeError pointing the user at ``--allow-insecure``.

    An image whose config names another CPU than *arch* is pulled all the
    same, with a warning (_warn_other_arch).

    *resolved* is the (manifest, image_config) require_manifest() returned
    for the same image. It is used as it is, and the cache is not asked
    again: another command may have removed or replaced the entry.

    Returns ``{"manifest": ..., "image_config": ...}``. The caller is
    expected to persist these into ``containers/<name>/manifest.json``
    so `run`, `reset`, and `login` can later read image_config.
    """
    # Every way into a pull goes through the grammar here, whatever the
    # caller checked: the reference is about to become URLs, a token
    # scope and a cache key. InvalidReference is a RuntimeError, which is
    # what this function promises its callers.
    ref = parse_reference(image_ref)
    # Descriptors on verified cached blobs, held for the whole pull so the
    # hash taken below is the one the apply reads through; closed in the
    # finally, on every path out including a failed download.
    usable: dict = {}

    manifest, image_config = (
        resolved if resolved is not None
        else _cached_manifest(image_ref, ref, arch)
    )
    # Docker Hub is verified HTTPS whatever --allow-insecure says; decided
    # here, once, so no request below can be made on the insecure opener.
    insecure = insecure_for(ref.registry, insecure)
    try:
        return _pull_layers(
            image_ref, rootfs_fd, arch, insecure,
            manifest, image_config, ref, usable,
        )
    finally:
        _close_all(usable.values())


def require_manifest(
    image_ref: str, arch: str, insecure: bool = False, accept=None,
) -> tuple:
    """Return the image's (manifest, image_config), or raise as a pull does.

    For `reset`, which removes a container before it pulls the image
    again: an image that no registry has, or a registry that cannot be
    reached, has to be found out while the container is still there. The
    pull that follows is given the answer (pull_image(resolved=...)), so
    the registry is asked for it once.

    The layers are not looked at. One that then cannot be downloaded
    still fails the pull.

    *accept*, when given, is called with the manifest the registry has
    answered with, and raises for one that will not do. It is not cached
    then: the name would stand for it in every later command.
    """
    ref = parse_reference(image_ref)
    manifest, image_config = _cached_manifest(image_ref, ref, arch)
    if manifest is None:
        manifest, image_config, _auth, _base = _fetch_manifest(
            image_ref, ref, arch, insecure_for(ref.registry, insecure),
            accept,
        )
    if not manifest_layers(manifest, image_ref):
        raise RuntimeError(_no_layers_msg(image_ref))
    return manifest, image_config


def _no_layers_msg(image_ref: str) -> str:
    return f"Manifest for '{image_ref}' contains no filesystem layers."


def _cached_manifest(image_ref: str, ref, arch: str) -> tuple:
    """(manifest, image_config) out of the cache, or (None, {})."""
    if ref.digest:
        return _cached_pin(image_ref, ref, arch)
    manifest, _repo, image_config = load_manifest_cache(image_ref, arch)
    return manifest, image_config


def _cached_pin(image_ref: str, ref, arch: str) -> tuple:
    """(manifest, image_config) for a pinned reference, or (None, {}).

    A manifest-cache entry is a file a guest can write on Termux, where
    BASE_CACHE_DIR sits under the bound $TERMUX_PREFIX, so for a tag the
    program has only ever had its word for which layers and which config
    the image has -- a tag names no content to check that against. A pin
    does. The entry keeps the raw documents the pull verified, and a hit
    re-verifies every one of them against the digest that names it:
    the pin itself, the child an index points at, and the config. The
    entry's own `manifest` and `image_config` fields are not consulted.

    Anything short of that chain is a miss, and the pull goes to the
    registry exactly as if nothing were cached; a chain that is there
    and fails is said out loud first.
    """
    documents = load_manifest_documents(image_ref, arch)
    if not documents:
        return None, {}

    def fetch(digest):
        body = documents.get(digest)
        if body is None:
            raise RuntimeError(f"{digest} is not recorded")
        return body

    try:
        manifest, _chain = _resolve_pinned(image_ref, ref.digest, arch, fetch)
        cfg_digest = _config_digest(manifest)
        image_config = {}
        if cfg_digest:
            image_config = _parse_config(require_data_digest(
                fetch(cfg_digest), cfg_digest, what="Image config blob"))
    except RuntimeError:
        warn(f"The cached manifest for '{image_ref}' ({arch}) does not "
             f"verify against its digest; fetching it again.")
        return None, {}
    return manifest, image_config


def _fetch_manifest(image_ref, ref, arch, insecure, accept=None) -> tuple:
    """Get an image's manifest and config from its registry and cache them.

    Returns (manifest, image_config, auth, base), the last two being what
    the layers can then be downloaded with. See require_manifest() for
    *accept*.
    """
    try:
        manifest, auth, base, documents = _resolve_single_manifest(
            image_ref, ref, arch, insecure
        )
        cfg_digest = _config_digest(manifest)
        if ref.digest:
            # All of it or none of it: an image delivered without the
            # config its pin names is not the image the pin names, so
            # the leniency _fetch_config_blob allows a tag is not
            # extended here -- and the bytes are kept, so that a later
            # hit can check them again.
            image_config = {}
            if cfg_digest:
                body = _download_config(
                    ref.repo, cfg_digest, auth, base, insecure
                )
                documents[cfg_digest] = body
                image_config = _parse_config(body)
    except NETWORK_ERRORS as net_err:
        if isinstance(net_err, urllib.error.HTTPError):
            if net_err.code in (401, 403):
                raise RegistryAuthenticationError(
                    auth_denied_msg(image_ref, net_err.code)
                ) from net_err
            if net_err.code == 429:
                raise RuntimeError(
                    rate_limited_msg(image_ref, ref, net_err)
                ) from net_err
            if net_err.code == 404:
                raise RuntimeError(
                    f"Image not found: '{image_ref}' does not exist "
                    f"on the registry."
                ) from net_err
        log_error(f"No cached manifest found for '{image_ref}' ({arch}).")
        raise NetworkFailure(f"Network error: {net_err}") from net_err
    if accept is not None:
        accept(manifest)
    if not ref.digest:
        image_config = _fetch_config_blob(
            ref.repo, cfg_digest, auth, base, insecure
        )
    save_manifest_cache(image_ref, arch, manifest, ref.repo, image_config,
                        documents=documents)
    return manifest, image_config, auth, base


def _pull_layers(image_ref, rootfs_fd, arch, insecure,
                 manifest, image_config, ref, usable):
    """pull_image's body, with the caller owning the descriptor cleanup.

    The repository and registry come from the reference, never from the
    cache entry: they are where the missing layers are fetched from, and
    the entry is a file this program does not own.
    """
    auth = ""
    base = None
    repo, registry = ref.repo, ref.registry

    if manifest is not None:
        # The hit proves which image this entry holds; record it when the
        # entry is an old one that never stored its own reference.
        annotate_manifest_cache(image_ref, arch)
        layers = manifest_layers(manifest, image_ref)
        usable.update(_usable_cached_layers(layers))
        missing = sum(1 for layer in layers if layer["digest"] not in usable)
        if not missing:
            log_info(f"Image '{image_ref}' ({arch}) is cached.")
        else:
            log_info(f"Downloading {missing} missing "
                     f"layer(s) for '{image_ref}' ({arch})...")
            try:
                log_info(f"Authenticating with registry{auth_note()}...")
                auth, base = get_auth_token(
                    repo, registry, insecure=insecure
                )
            except NETWORK_ERRORS as net_err:
                if isinstance(net_err, urllib.error.HTTPError):
                    if net_err.code in (401, 403):
                        raise RegistryAuthenticationError(
                            auth_denied_msg(image_ref, net_err.code)
                        ) from net_err
                    if net_err.code == 429:
                        raise RuntimeError(
                            rate_limited_msg(image_ref, ref, net_err)
                        ) from net_err
                    if net_err.code == 404:
                        raise RuntimeError(
                            f"Image not found: '{image_ref}' does not "
                            f"exist on the registry."
                        ) from net_err
                log_error(f"{missing} of {len(layers)} layer(s) for "
                          f"'{image_ref}' ({arch}) are not in the local "
                          f"cache.")
                raise NetworkFailure(f"Network error: {net_err}") from net_err
    else:
        manifest, image_config, auth, base = _fetch_manifest(
            image_ref, ref, arch, insecure
        )
        usable.update(
            _usable_cached_layers(manifest_layers(manifest, image_ref))
        )

    layers = manifest_layers(manifest, image_ref)
    if not layers:
        raise RuntimeError(_no_layers_msg(image_ref))

    # Before the layers, so that a download not worth making can still be
    # interrupted; and for a cached image as well as a fetched one.
    _warn_other_arch(image_ref, arch, image_config)

    n_layers = len(layers)
    for i, layer in enumerate(layers):
        # manifest_layers has vouched for the digest; the rest of a
        # descriptor is still the registry's to shape, and both of these
        # are only ever read for a message or a substring test.
        digest = layer["digest"]
        media_type = layer.get("mediaType", "")
        if not isinstance(media_type, str):
            media_type = ""
        if "zstd" in media_type and not ZSTD_AVAILABLE:
            raise RuntimeError(
                unsupported_msg(f"Layer {i + 1}/{n_layers}")
                + " Try a different image tag that ships gzip-compressed "
                  "layers."
            )

        short_id = digest.split(":")[-1][:12]
        # A cached descriptor belongs to `usable` and is closed with it —
        # the same layer may be listed twice, and extraction rewinds — while
        # a freshly downloaded one is this iteration's to close.
        layer_fd = usable.get(digest)
        owned = layer_fd is None
        if not owned:
            log_info(f"{short_id}: Layer {i + 1}/{n_layers} already cached, "
                     f"skipping download.")
        else:
            size = layer.get("size", 0)
            size_str = (f" ({fmt_size(size)})"
                        if isinstance(size, int) and size > 0 else "")
            log_info(f"{short_id}: Downloading layer "
                     f"{i + 1}/{n_layers}{size_str}...")
            try:
                layer_fd = download_blob(
                    repo, digest, auth, base, insecure
                )
            except NETWORK_ERRORS as dl_err:
                # Read the same way as the two nets above: an HTTPError
                # carrying 401/403 is the registry refusing this account,
                # 429 its rate limit, and everything else is the wire.
                # All of them leave as a RuntimeError, because that is
                # what this function promises and what both callers rely
                # on -- `install` reports one, `build`'s FROM turns one
                # into a BuildError.
                # A reset connection used to come out of the layer loop as
                # itself, which `install` reported (URLError being an
                # OSError) and `build` did not catch at all; a body that
                # ended early is not even an OSError, so neither did. The
                # blob's own integrity failure is a RuntimeError already
                # and passes through untouched.
                if isinstance(dl_err, urllib.error.HTTPError):
                    if dl_err.code in (401, 403):
                        raise RegistryAuthenticationError(
                            auth_denied_msg(image_ref, dl_err.code)
                        ) from dl_err
                    if dl_err.code == 429:
                        raise RuntimeError(
                            rate_limited_msg(image_ref, ref, dl_err)
                        ) from dl_err
                raise NetworkFailure(f"Network error: {dl_err}") from dl_err

        log_info(f"{short_id}: Applying layer {i + 1}/{n_layers}...")
        try:
            apply_layer(layer_fd, rootfs_fd, digest=digest)
        finally:
            if owned:
                _close_all((layer_fd,))

    return {
        "manifest": manifest,
        "image_config": image_config,
    }
