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

# Architecture: Shared cached-image registry publication service.
#
#   1. Load the cached manifest + image_config produced by `build`.
#      Re-canonicalize the config and verify its digest matches
#      manifest.config.digest, and check the manifest's media type
#      (_manifest_media) — guards against cache corruption.
#   2. Resolve the registry's credential for `pull,push`: PD_DOCKER_AUTH,
#      once the registry or its token service has accepted it, exchanged
#      for a Bearer token, or sent as it is to a registry whose challenge
#      is Basic (transport.get_auth_token). Wrong credentials stop the
#      push here, before anything is uploaded.
#   3. For each layer: HEAD-probe (skip if present), else
#      POST /v2/<repo>/blobs/uploads/ + PUT <location>?digest=<digest>
#      streaming from the cached blob through a progress reader.
#   4. Upload the image config blob.
#   5. PUT the manifest under the tag. The digest reported is the one
#      worked out from the manifest bytes sent; the registry's
#      Docker-Content-Digest answer must agree with it (_check_answer).

import hashlib
import os
import re
import urllib.error
import urllib.parse

from proot_distro.arch import get_device_cpu_arch, normalize_arch
from proot_distro.locking import CACHE_WRITER_WAIT, BuildLock, CacheLock
from proot_distro.operation_errors import IntegrityFailure
from proot_distro.message import (
    log_info, quote_error, quote_path,
)
from proot_distro.constants import PROGRAM_NAME
from proot_distro.progress import (
    clear_bar, draw_bytes_bar, fmt_size, progress_active,
)
from proot_distro.helpers.docker.cache import (
    blob_present, image_cache_entry, load_manifest_cache, manifest_layers,
    open_required_layer,
)
from proot_distro.helpers.docker.media import (
    DOCKER_MANIFEST_MEDIA, OCI_MANIFEST_MEDIA, canonical_json,
)
from proot_distro.helpers.download import (
    NETWORK_TIMEOUT, new_request, retry_http,
)
from proot_distro.helpers.docker.refs import (
    InvalidReference, parse_tag_reference, with_explicit_tag,
)
from proot_distro.helpers.docker.transport import (
    RegistryAuthenticationError,
    auth_note,
    get_auth_token,
    insecure_for,
    opener,
    push_denied_msg,
    rate_limited_msg,
    same_auth_origin,
    _ua,
)
from proot_distro.operations import layer_gc
from proot_distro.operations.context import OperationContext
from proot_distro.operations.errors import (
    ImageNotFoundFailure, PushValidationFailure,
)
from proot_distro.operations.inventory import cached_image_from_record
from proot_distro.operations.locks import operation_lock
from proot_distro.operations.models import ImagePush


# The slowest rate at which a registry is assumed to commit a blob it has
# received, in bytes per second. The PUT that completes an upload is
# answered only once the blob is verified and moved into place -- a
# re-hash of the whole thing where the registry keeps no running digest,
# and on an object store a server-side copy -- so its silence grows with
# the blob's size, and a large layer behind a slow backend can take
# minutes. 1 MiB/s is far below any real storage, so this only ever
# errs long.
_COMMIT_RATE = 1024 * 1024

# What a registry's Docker-Content-Digest answer must look like to be
# repeated in a message: the OCI digest grammar, with an encoded part no
# longer than a sha512's 128 characters. Anything else is called a
# malformed digest instead. The header is text the registry chose, and
# http.client hands it on as Latin-1, so it can hold any control at all.
_SHOWN_DIGEST = re.compile(
    r"[a-z0-9]+(?:[+._-][a-z0-9]+)*:[a-zA-Z0-9=_-]{1,128}", re.ASCII,
)


def push_image(
    image_ref,
    *,
    architecture=None,
    allow_insecure=False,
    context=None,
) -> ImagePush:
    """Publish one exactly-tagged cached image to its OCI registry."""
    context = context if context is not None else OperationContext()
    if not isinstance(image_ref, str) or not image_ref:
        raise PushValidationFailure(
            "image reference is not specified (e.g. 'myrepo/myapp:1.0')."
        )
    try:
        parsed = parse_tag_reference(image_ref)
    except InvalidReference as exc:
        raise PushValidationFailure(
            f"cannot push '{quote_path(image_ref)}': {quote_error(exc)}."
        ) from exc
    image_ref = with_explicit_tag(image_ref)

    if architecture not in (None, ""):
        if not isinstance(architecture, str):
            raise PushValidationFailure(
                "architecture must be a string or None."
            )
        target_arch = normalize_arch(architecture)
        if target_arch is None:
            raise PushValidationFailure(
                f"unknown architecture '{quote_path(architecture)}'."
            )
    else:
        target_arch = get_device_cpu_arch()
    if not isinstance(allow_insecure, bool):
        raise PushValidationFailure("allow_insecure must be a boolean.")

    lock = BuildLock(image_ref, target_arch, command="push")
    # The cache lock shared: the blobs being uploaded must stay put.
    with operation_lock(lock), operation_lock(CacheLock(
            exclusive=False, command="push", wait=CACHE_WRITER_WAIT)):
        record = image_cache_entry(image_ref, target_arch)
        if record is None:
            raise ImageNotFoundFailure(image_ref, target_arch)
        image = cached_image_from_record(record)
        registry = parsed.registry or "docker.io"
        context.info(
            f"Pushing '{quote_path(image_ref)}' ({target_arch}) to "
            f"'{quote_path(registry)}'...",
            phase="push", resource=image_ref,
        )
        raw = _push_registry_image(
            image_ref, target_arch, insecure=allow_insecure
        )

    try:
        result_registry = raw["registry"]
        repository = raw["repo"]
        tag = raw["tag"]
        digest = raw.get("manifest_digest") or None
        uploaded = raw["bytes_uploaded"]
        if (not all(isinstance(value, str) and value for value in (
                result_registry, repository, tag))
                or (digest is not None and not isinstance(digest, str))
                or isinstance(uploaded, bool)
                or not isinstance(uploaded, int)
                or uploaded < 0):
            raise ValueError
    except (KeyError, TypeError, ValueError):
        raise RuntimeError("registry push returned an invalid result") from None

    context.info(
        "Push complete.", phase="push", resource=image_ref,
    )
    # Layers of images removed while this push kept the cache busy.
    layer_gc.collect_pending(context, command="push")
    return ImagePush(
        image=image,
        registry=result_registry,
        repository=repository,
        tag=tag,
        manifest_digest=digest,
        bytes_uploaded=uploaded,
    )


def _upload_timeout(size: int) -> float:
    """The timeout for the PUT completing an upload of *size* bytes.

    download.NETWORK_TIMEOUT, or as long as committing that much would
    take at _COMMIT_RATE, whichever is longer. A socket timeout is one
    number for the whole request, so the sends of the body get it too;
    that only makes a stalled upload slower to give up on, while a flat
    one would give up on a large layer every registry legitimately
    takes a while to accept -- and retry it, and give up again.
    """
    return max(NETWORK_TIMEOUT, size / _COMMIT_RATE)


def _resolve_upload_url(base: str, location: str) -> str:
    """Resolve the Location header from POST /v2/<repo>/blobs/uploads/."""
    if not location:
        raise RuntimeError(
            "Registry did not return an upload Location header."
        )
    if location.startswith(("http://", "https://")):
        return location
    if location.startswith("/"):
        return base + location
    return base.rstrip("/") + "/" + location


def _headers_for(headers: dict, base: str, url: str) -> dict:
    """*headers* for a request to *url*: the credential only on the registry.

    The Authorization header -- a Bearer token issued for the registry at
    *base*, or a Basic registry's password itself -- is for that origin
    alone, and the upload Location is a header the registry's answer
    named -- an absolute one can point anywhere. Reusing the same headers
    for the PUT sent the credential to whatever host it named; verified
    with a `Location: https://evil.example/upload/1`. Docker's client keys its
    authorizer on the registry it pinged and sends nothing to another
    origin, and so does this: the request still goes (a registry may
    legitimately hand out a pre-signed upload URL on a store of its
    own), it simply goes without the credential.
    """
    if same_auth_origin(base, url):
        return headers
    return {k: v for k, v in headers.items() if k != "Authorization"}


def _blob_exists(
    repo: str, digest: str, auth: str, base: str, insecure: bool = False,
) -> bool:
    """Return True iff blob *digest* already exists on the registry."""
    url = f"{base}/v2/{repo}/blobs/{digest}"
    headers = {**_ua()}
    if auth:
        headers["Authorization"] = auth
    req = new_request(url, method="HEAD", headers=headers)

    def _attempt():
        with opener(insecure).open(req) as resp:
            return 200 <= resp.status < 300

    try:
        return retry_http(
            _attempt, what=f"Checking {digest[:19]}", resource=digest,
        )
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


class _ProgressReader:
    """File wrapper that draws an upload progress bar as read() runs."""

    def __init__(self, fh, total: int, label: str, resource: str):
        self._fh = fh
        self.total = total
        self.sent = 0
        self._label = label
        self._resource = resource
        self._progress = progress_active()
        self._last_shown = 0

    def read(self, size=-1):
        data = self._fh.read(size)
        self.sent += len(data)
        if self._progress and (self.sent - self._last_shown >= 262144
                               or len(data) == 0):
            self._last_shown = self.sent
            draw_bytes_bar(
                self.sent, self.total, label=self._label, noun="uploaded",
                phase="upload", resource=self._resource,
            )
        return data


def _upload_blob_bytes(
    repo: str, digest: str, data: bytes, auth: str,
    base: str, insecure: bool = False,
) -> None:
    """Upload a small in-memory blob (POST + monolithic PUT).

    Per the OCI Distribution spec the PUT body uses
    'application/octet-stream'; the manifest's mediaType field describes
    the *content* of the blob and is set separately when the manifest
    itself is uploaded.
    """
    headers = {**_ua()}
    if auth:
        headers["Authorization"] = auth

    def _attempt():
        # A retry re-opens the upload session: the POST yields a fresh upload
        # Location, then the monolithic (content-addressed) PUT re-sends the
        # same bytes — safe to repeat.
        post_req = new_request(
            f"{base}/v2/{repo}/blobs/uploads/",
            data=b"",
            method="POST",
            headers={**headers, "Content-Length": "0"},
        )
        with opener(insecure).open(post_req) as resp:
            location = resp.headers.get("Location", "")
        put_url = _resolve_upload_url(base, location)
        sep = "&" if "?" in put_url else "?"
        put_url = f"{put_url}{sep}digest={urllib.parse.quote(digest, safe='')}"
        put_req = new_request(
            put_url,
            data=data,
            method="PUT",
            headers={
                **_headers_for(headers, base, put_url),
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(data)),
            },
        )
        with opener(insecure).open(put_req) as resp:
            if not 200 <= resp.status < 300:
                raise RuntimeError(
                    f"Blob upload failed for {digest}: HTTP {resp.status}"
                )

    retry_http(
        _attempt, what=f"Uploading {digest[:19]}", resource=digest,
    )


def _upload_blob_fd(
    repo: str, digest: str, src_fd: int, auth: str,
    base: str, insecure: bool = False, label: str = "",
) -> None:
    """Upload the blob behind *src_fd* (streamed, POST + monolithic PUT).

    A descriptor rather than a path, so the bytes published are the ones
    the digest check was made on — see cache.open_required_layer. Each
    attempt rewinds it, since a retry re-streams from the start.
    """
    headers = {**_ua()}
    if auth:
        headers["Authorization"] = auth
    size = os.fstat(src_fd).st_size

    def _attempt():
        # A retry re-opens the upload session and re-streams the file from the
        # start, so each attempt is a complete, self-contained upload.
        post_req = new_request(
            f"{base}/v2/{repo}/blobs/uploads/",
            data=b"",
            method="POST",
            headers={**headers, "Content-Length": "0"},
        )
        with opener(insecure).open(post_req) as resp:
            location = resp.headers.get("Location", "")
        put_url = _resolve_upload_url(base, location)
        sep = "&" if "?" in put_url else "?"
        put_url = f"{put_url}{sep}digest={urllib.parse.quote(digest, safe='')}"
        try:
            os.lseek(src_fd, 0, os.SEEK_SET)
            with open(src_fd, "rb", closefd=False) as fh:
                reader = _ProgressReader(
                    fh, size, label or digest[:19], digest,
                )
                put_req = new_request(
                    put_url,
                    data=reader,
                    method="PUT",
                    headers={
                        **_headers_for(headers, base, put_url),
                        "Content-Type": "application/octet-stream",
                        "Content-Length": str(size),
                    },
                )
                with opener(insecure).open(
                    put_req, timeout=_upload_timeout(size),
                ) as resp:
                    if not 200 <= resp.status < 300:
                        raise RuntimeError(
                            f"Blob upload failed for {digest}: HTTP {resp.status}"
                        )
        finally:
            clear_bar()

    retry_http(
        _attempt, what=f"Uploading {label or digest[:19]}", resource=digest,
    )


def _put_manifest(
    repo: str, reference: str, body: bytes, media_type: str,
    auth: str, base: str, insecure: bool = False,
) -> str:
    """PUT a manifest at <reference> (tag or digest).

    Returns the registry's Docker-Content-Digest header as it came, or
    '' without one. That is the registry's text and nothing checked:
    _check_answer() is what decides whether it agrees with *body*.
    """
    url = f"{base}/v2/{repo}/manifests/{reference}"
    headers = {
        **_ua(),
        "Content-Type": media_type,
        "Content-Length": str(len(body)),
    }
    if auth:
        headers["Authorization"] = auth
    req = new_request(url, data=body, method="PUT", headers=headers)

    def _attempt():
        with opener(insecure).open(req) as resp:
            if not 200 <= resp.status < 300:
                raise RuntimeError(
                    f"Manifest upload failed: HTTP {resp.status}"
                )
            return resp.headers.get("Docker-Content-Digest", "")

    return retry_http(
        _attempt, what=f"Uploading manifest {reference}", resource=reference,
    )


def _check_answer(answer: str, sent: str, image_ref: str) -> None:
    """Refuse a registry answering a manifest upload with another digest.

    *answer* is the Docker-Content-Digest header the PUT came back with,
    *sent* the digest of the manifest bytes that were PUT. The header
    used to be reported as the pushed digest without a look at it: the
    CLI printed it and the API returned it, so a registry could put an
    escape sequence on the user's terminal, or have any digest at all
    reported as the one pushed.

    No header is fine. The distribution spec leaves it to the registry,
    and *sent* names the manifest either way: a registry stores a
    manifest byte for byte as it was sent. A header naming any other
    digest means the registry, or something between it and here, holds
    a manifest that is not the one pushed -- so neither digest can be
    reported as the pushed one, and the push ends in IntegrityFailure.
    The tag may have moved by then; the message says so. The answer is
    repeated only when it is a well-formed digest (_SHOWN_DIGEST).

    The spaces and tabs HTTP allows around a field value are not part of
    it (RFC 9110, 5.5), and http.client keeps the trailing ones.
    """
    answer = answer.strip(" \t")
    if not answer or answer == sent:
        return
    if _SHOWN_DIGEST.fullmatch(answer):
        shown = f"the digest {answer}"
    else:
        shown = "a malformed digest"
    raise IntegrityFailure(
        f"The registry answered the manifest upload for "
        f"'{quote_path(image_ref)}' with {shown}, but the manifest sent "
        f"has the digest {sent}. The tag may now name a manifest other "
        f"than the one pushed."
    )


def _refusal_msg(image_ref: str, ref, exc: urllib.error.HTTPError) -> str:
    """The message for a registry refusing the push with *exc*, or ''.

    401/403 is the registry refusing this account and 429 its rate
    limit; both become a RuntimeError carrying this message. Any other
    HTTP error is not a refusal this can explain, and propagates as
    itself for command_push to report as a network error.
    """
    if exc.code in (401, 403):
        return push_denied_msg(image_ref, exc.code)
    if exc.code == 429:
        return rate_limited_msg(image_ref, ref, exc, action="push")
    return ""


def _manifest_media(manifest: dict, image_ref: str) -> str:
    """The Content-Type to upload the cached *manifest* under.

    Its own mediaType, which must name one image manifest: OCI's, or
    Docker's schema 2 that a pulled image may carry. An OCI manifest may
    leave the field out, and is then sent as OCI's. The value is a
    header of the upload, and it comes out of the manifest cache, which
    a container can write to on Termux. It used to be sent as it was:
    a list ended the push in a TypeError traceback, and a number went
    out as the header. An index is no single manifest to push either.
    Anything else is a damaged cache, refused before the registry is
    asked anything.
    """
    media = manifest.get("mediaType", OCI_MANIFEST_MEDIA)
    if media in (OCI_MANIFEST_MEDIA, DOCKER_MANIFEST_MEDIA):
        return media
    shown = f" '{quote_path(media)}'" if isinstance(media, str) else ""
    raise IntegrityFailure(
        f"Cached manifest for '{quote_path(image_ref)}' has an unsupported "
        f"media type{shown}. The local cache appears corrupted; rebuild "
        f"the image."
    )


def _strip_private_keys(d: dict) -> dict:
    """Return a shallow copy of *d* without keys starting with '_'.

    pull's `_parse_manifest` stuffs the media type into `_ct` for
    internal use, and the manifest cache keeps it; that key must not be
    serialised back to the registry.
    """
    return {k: v for k, v in d.items() if not k.startswith("_")}


def _push_registry_image(
    image_ref: str, arch: str, insecure: bool = False,
) -> dict:
    """Push a built image (resolved from the manifest cache) to its registry.

    The image must have been produced by `proot-distro build` under
    exactly this *image_ref* and *arch* — `build` stores the manifest
    in MANIFEST_CACHE_DIR and the layer + config blobs in
    LAYER_CACHE_DIR using the same digests we transmit here.

    Registry traffic uses verified HTTPS unless *insecure* is set. With
    *insecure* a custom registry is reached over HTTPS with certificate
    verification disabled, falling back to plain HTTP when the registry only
    speaks HTTP (Docker Hub stays verified-HTTPS regardless). When enforcing
    HTTPS, an untrusted certificate or an HTTP-only registry surfaces a
    RuntimeError pointing the user at ``--allow-insecure`` — the same handling
    as the install command.
    """
    # The grammar first, as pull_image does, and a digest is no name to
    # push under. The repository comes from the reference and not from
    # the cache entry's `repo`: the entry is a file a guest can write on
    # Termux, and the repository is where the upload, the push-scoped
    # token and the tag all go -- so the entry used to decide which of
    # the user's repositories `push <ref>` overwrote.
    parsed = parse_tag_reference(image_ref)
    registry, repo, tag = parsed.registry, parsed.repo, parsed.tag

    manifest, _cached_repo, image_config = load_manifest_cache(
        image_ref, arch)
    if manifest is None:
        raise RuntimeError(
            f"No cached manifest for '{image_ref}' ({arch}). Build image "
            f"first with: {PROGRAM_NAME} build -t {image_ref}"
        )

    # The cache entry is a file on disk, and on Termux that directory is
    # guest-writable; a manifest that is not the shape the loop below
    # subscripts is a traceback rather than a message without this.
    layers = manifest_layers(manifest, image_ref)
    if not layers:
        raise RuntimeError(
            f"Cached manifest for '{image_ref}' has no filesystem layers."
        )
    manifest_media = _manifest_media(manifest, image_ref)

    # Asked of the layer cache's own descriptor, not of a composed
    # path: `oci_layers` is a name a guest can leave behind as a
    # symlink, and os.path.isfile() follows one -- so a host directory's
    # files answered for the blobs this push is about to upload.
    missing = [
        layer["digest"] for layer in layers
        if not blob_present(layer["digest"])
    ]
    if missing:
        raise RuntimeError(
            f"Cannot push '{image_ref}': {len(missing)} layer blob(s) are "
            f"missing from the local cache (first missing: {missing[0]}). "
            f"Rebuild the image to repopulate the cache."
        )

    # Docker Hub is verified HTTPS whatever --allow-insecure says (see
    # transport.insecure_for); every upload helper below gets this answer.
    insecure = insecure_for(registry, insecure)

    # Re-canonicalize the image config and verify the digest. The manifest
    # carries config.digest, which the registry verifies against the bytes
    # we PUT. Round-tripping the dict through json.dump+json.load preserves
    # all keys, so the canonical form is reproducible here.
    config_bytes = canonical_json(image_config)
    cached_config = manifest.get("config", {})
    expected_cfg_digest = (
        cached_config.get("digest", "")
        if isinstance(cached_config, dict) else ""
    )
    if not isinstance(expected_cfg_digest, str):
        expected_cfg_digest = ""
    actual_cfg_digest = "sha256:" + hashlib.sha256(config_bytes).hexdigest()
    if expected_cfg_digest != actual_cfg_digest:
        raise IntegrityFailure(
            f"Image config digest mismatch (cached manifest expects "
            f"{expected_cfg_digest}, regenerated bytes hash to "
            f"{actual_cfg_digest}). The local cache appears corrupted; "
            f"rebuild the image."
        )

    log_info(
        f"Authenticating with registry{auth_note()}...",
        phase="authentication", resource=registry or "docker.io",
    )
    try:
        # Resolve the scheme/base for this registry. Under --allow-insecure a
        # bad certificate is tolerated and an HTTP-only registry falls back to
        # http://; otherwise a cert/plaintext failure raises a RuntimeError
        # pointing at --allow-insecure (handled inside get_auth_token).
        auth, base = get_auth_token(
            repo, registry, actions="pull,push", insecure=insecure,
        )
    except urllib.error.HTTPError as exc:
        refusal = _refusal_msg(image_ref, parsed, exc)
        if refusal:
            error = (RegistryAuthenticationError
                     if exc.code in (401, 403) else RuntimeError)
            raise error(refusal) from exc
        raise

    n_layers = len(layers)
    bytes_uploaded = 0

    for i, layer in enumerate(layers):
        digest = layer["digest"]
        short_id = digest.split(":")[-1][:12]

        try:
            if _blob_exists(repo, digest, auth, base, insecure):
                log_info(
                    f"{short_id}: Layer {i + 1}/{n_layers} already exists "
                    f"on registry, skipping upload.",
                    phase="upload", resource=digest,
                )
                continue

            # The registry hashes what we PUT and rejects a mismatch with
            # an opaque 400; checking here names the real problem, and
            # keeps a cache blob that was swapped for someone else's
            # content from being published under this image's digest.
            # The upload then streams the descriptor the check was made
            # on, so the name cannot be re-pointed in between.
            src_fd = open_required_layer(digest)
            try:
                size = os.fstat(src_fd).st_size
                log_info(
                    f"{short_id}: Uploading layer {i + 1}/{n_layers} "
                    f"({fmt_size(size)})...",
                    phase="upload", resource=digest,
                )
                _upload_blob_fd(
                    repo, digest, src_fd, auth, base, insecure,
                    label=short_id,
                )
            finally:
                os.close(src_fd)
            bytes_uploaded += size
        except urllib.error.HTTPError as exc:
            refusal = _refusal_msg(image_ref, parsed, exc)
            if refusal:
                error = (RegistryAuthenticationError
                         if exc.code in (401, 403) else RuntimeError)
                raise error(refusal) from exc
            raise

    cfg_short = expected_cfg_digest.split(":")[-1][:12]
    try:
        if _blob_exists(repo, expected_cfg_digest, auth, base, insecure):
            log_info(
                f"{cfg_short}: Image config already exists on registry, "
                f"skipping upload.",
                phase="upload", resource=expected_cfg_digest,
            )
        else:
            log_info(
                f"{cfg_short}: Uploading image config "
                f"({fmt_size(len(config_bytes))})...",
                phase="upload", resource=expected_cfg_digest,
            )
            _upload_blob_bytes(
                repo, expected_cfg_digest, config_bytes, auth, base, insecure,
            )
            bytes_uploaded += len(config_bytes)
    except urllib.error.HTTPError as exc:
        refusal = _refusal_msg(image_ref, parsed, exc)
        if refusal:
            error = (RegistryAuthenticationError
                     if exc.code in (401, 403) else RuntimeError)
            raise error(refusal) from exc
        raise

    manifest_bytes = canonical_json(_strip_private_keys(manifest))
    manifest_digest = "sha256:" + hashlib.sha256(manifest_bytes).hexdigest()
    log_info(
        f"Uploading manifest for tag '{tag}' "
        f"({fmt_size(len(manifest_bytes))})...",
        phase="upload", resource=tag,
    )
    try:
        answer = _put_manifest(
            repo, tag, manifest_bytes, manifest_media, auth, base, insecure,
        )
    except urllib.error.HTTPError as exc:
        refusal = _refusal_msg(image_ref, parsed, exc)
        if refusal:
            error = (RegistryAuthenticationError
                     if exc.code in (401, 403) else RuntimeError)
            raise error(refusal) from exc
        raise
    _check_answer(answer, manifest_digest, image_ref)
    bytes_uploaded += len(manifest_bytes)

    return {
        "manifest_digest": manifest_digest,
        "bytes_uploaded": bytes_uploaded,
        "registry": registry or "docker.io",
        "repo": repo,
        "tag": tag,
    }


__all__ = ("push_image",)
