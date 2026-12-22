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

"""Shared OCI-backed container reset service."""

import functools

from proot_distro.arch import get_device_cpu_arch, normalize_arch
from proot_distro.constants import PROGRAM_NAME
from proot_distro.container_staging import Replacement
from proot_distro.helpers.docker.cache import (
    blob_present, load_manifest_cache, manifest_config_digest, manifest_layers,
)
from proot_distro.helpers.docker.pull import (
    is_registry_manifest, require_manifest,
)
from proot_distro.helpers.docker.refs import InvalidReference, parse_reference
from proot_distro.locking import ContainerLock
from proot_distro.message import quote_path
from proot_distro.names import NAME_RULE_HINT, is_valid_name
from proot_distro.operation_errors import (
    NotFoundFailure, UnsupportedFailure, attach_recovery,
)
from proot_distro.operations.context import OperationContext
from proot_distro.operations.install import install_container
from proot_distro.operations.locks import operation_lock
from proot_distro.paths import (
    FROM_ARCHIVE,
    FROM_IMAGE,
    INSTALLED_FROM,
    container_is_installed,
    manifest_image_origin,
    read_container_manifest,
)


def _from_archive(name):
    """The refusal for a container that was installed from an archive."""
    return UnsupportedFailure(
        f"container '{name}' was installed from an archive, not from an OCI "
        f"registry, so it cannot be reset. {PROGRAM_NAME} is unable to "
        f"discover custom rootfs archives. Reinstall the container manually: "
        f"run '{PROGRAM_NAME} remove {name}', then '{PROGRAM_NAME} install "
        f"--name {name} /path/to/archive'."
    )


def _from_archive_or_build(name):
    """The refusal for one that came from an archive or a local build."""
    return UnsupportedFailure(
        f"container '{name}' was not installed from an OCI registry, but "
        f"from an archive, or from an image built on this device that has "
        f"since been removed or rebuilt, so it cannot be reset. "
        f"{PROGRAM_NAME} is unable to discover custom rootfs archives. "
        f"Reinstall the container manually: run '{PROGRAM_NAME} remove "
        f"{name}', then '{PROGRAM_NAME} install --name {name} IMAGE', where "
        f"IMAGE is the path to the archive or the name of the built image."
    )


def _build_command(image_ref, arch):
    """The command that puts a locally built image back into the cache."""
    option = ("" if arch == get_device_cpu_arch()
              else f" --architecture {quote_path(arch)}")
    return f"'{PROGRAM_NAME} build{option} -t {quote_path(image_ref)} PATH'"


def _build_is_gone(name, image_ref, arch, found=""):
    """The refusal for a container whose locally built image is gone."""
    return UnsupportedFailure(
        f"container '{name}' cannot be reset. Its image "
        f"'{quote_path(image_ref)}' was built locally and is no longer in "
        f"the cache{found}. Build it again with "
        f"{_build_command(image_ref, arch)}, then reset the container."
    )


def _content(manifest, image_ref):
    """What makes an image the image it is, or None for a broken manifest.

    The digests of its config and its layers: they cover every byte of it.
    The manifests themselves can differ, in the media type a pull adds or
    in how a registry or another client writes the same image down.
    """
    config = manifest_config_digest(manifest)
    try:
        layers = manifest_layers(manifest, image_ref)
    except RuntimeError:
        return None
    if not config or not layers:
        return None
    return config, [layer["digest"] for layer in layers]


def _layers_are_cached(manifest, image_ref):
    """Whether *manifest*'s layers are all here. No registry has them."""
    try:
        layers = manifest_layers(manifest, image_ref)
        return bool(layers) and all(
            blob_present(layer["digest"]) for layer in layers)
    except RuntimeError:
        return False


def _find_same(name, image_ref, arch, manifest):
    """Get the image of a container that does not say what it came from.

    Only the very image it was made from will do, and only out of the
    cache: a registry is not asked about what may have been an archive.
    """
    cached, _repo, image_config = load_manifest_cache(image_ref, arch)
    if cached != manifest or not _layers_are_cached(cached, image_ref):
        raise _from_archive_or_build(name)
    return cached, image_config


def _find_built(name, image_ref, arch, manifest, ask_registry=True):
    """Get the image of a container made from a locally built one.

    The name belongs to the image only on this device. So what a build
    has left under it in the cache will do, a later build included. An
    image from a registry, cached or not, has to be the one the container
    was made from: it is there when the user has pushed it, and otherwise
    the name is someone else's.

    Without *ask_registry* None is returned when the cache has no answer.
    """
    wanted = _content(manifest, image_ref)

    def accept(found):
        if wanted is None or _content(found, image_ref) != wanted:
            raise _build_is_gone(
                name, image_ref, arch,
                ", and the registry has a different image under that name")

    cached, _repo, image_config = load_manifest_cache(image_ref, arch)
    if isinstance(cached, dict) and is_registry_manifest(cached):
        accept(cached)
        return cached, image_config
    if cached is not None:
        if not _layers_are_cached(cached, image_ref):
            raise _build_is_gone(name, image_ref, arch)
        return cached, image_config
    if not ask_registry:
        return None
    try:
        return require_manifest(image_ref, arch, accept=accept)
    except UnsupportedFailure:
        raise
    except (OSError, RuntimeError) as exc:
        # The registry has no such image, wants a login for it, or cannot
        # be reached. Its answer says nothing about a local build.
        attach_recovery(
            exc,
            f"The image '{quote_path(image_ref)}' was built locally and is "
            f"no longer in the cache. Build it again with "
            f"{_build_command(image_ref, arch)}, then reset the container."
        )
        raise


def _origin(name):
    """Return ``(image_ref, arch, find_image)`` to reinstall *name* from.

    Raises when it is not installed, or cannot be reset. *find_image* is
    what install is to get the image with (container_staging.Replacement),
    or None to have it asked for by its name.

    The reference comes out of the container's manifest.json, which a
    guest can rewrite on Termux, and it is handed to the install service,
    which also installs from a local path or a URL. A recorded reference
    is honoured only when it parses as a registry reference: anything else
    (a host path, a URL) would have reset extract a file of the guest's
    choosing from the host, or fetch one, into the guest's own rootfs.

    A container installed from an archive is refused. A plain rootfs has
    no manifest.json at all. An image archive has a reference, but that is
    only what the archive calls itself: the registry has no such image,
    and reset would have removed the container for nothing, or it has
    someone else's under that name.

    The name of an image built on this device is no better once the image
    has left the cache, so it is not simply asked for either (_find_built).
    Its manifest is one that has layers and did not come from a registry
    (is_registry_manifest).

    Version 5.12.0 and older did not record an archive, and the manifest
    of one looks the same as that of a built image. A container they made
    from either is reset only while the cache has, under its name, the
    very image it was made from (_find_same). Then the result is right
    whichever it was, and no other image can take its place.
    """
    if not container_is_installed(name, raise_errors=True):
        raise NotFoundFailure(f"container '{name}' is not installed.")
    try:
        data = read_container_manifest(name)
    except FileNotFoundError:
        raise _from_archive(name) from None
    except (OSError, ValueError):
        data = {}

    source = data.get(INSTALLED_FROM)
    if source == FROM_ARCHIVE:
        raise _from_archive(name)
    image_ref, architecture = manifest_image_origin(data)
    try:
        ref = parse_reference(image_ref)
    except InvalidReference:
        ref = None

    manifest = data.get("manifest")
    pulled = not (isinstance(manifest, dict) and manifest.get("layers")
                  and not is_registry_manifest(manifest))
    # A built image has a name, and the name is a tag. An archive need not
    # have one, may be named by a digest, and had the URL it was
    # downloaded from recorded for it.
    named_by_tag = ref is not None and not ref.digest
    if not pulled and source != FROM_IMAGE and not named_by_tag:
        raise _from_archive(name)
    if not pulled and named_by_tag:
        # As install reads it, so that both mean the same cache entry.
        arch = (normalize_arch(architecture) or architecture
                or get_device_cpu_arch())
        if source == FROM_IMAGE:
            find = functools.partial(
                _find_built, name, image_ref, arch, manifest)
            find(ask_registry=False)
        else:
            find = functools.partial(
                _find_same, name, image_ref, arch, manifest)
            find()
        return image_ref, architecture, find

    if not image_ref:
        raise UnsupportedFailure(
            f"container '{name}' has no OCI manifest. Reset is supported "
            f"for OCI images only."
        )
    if ref is None:
        raise UnsupportedFailure(
            f"container '{name}' records '{quote_path(image_ref)}', which is "
            "not a registry image reference. Reset only reinstalls images "
            "from a registry."
        )
    return image_ref, architecture, None


def reset_container(name, *, context=None):
    """Replace a container rootfs from its recorded OCI image origin."""
    context = context if context is not None else OperationContext()
    if not isinstance(name, str) or not is_valid_name(name):
        raise NotFoundFailure(
            f"container name '{name}' is not valid. {NAME_RULE_HINT}"
        )

    # Checked before the lock for a quick refusal, and read again under
    # it, so the reference reinstalled is the one the manifest holds once
    # this container's own sessions are gone. Another non-isolated
    # container can still rewrite the file, which is why the value is
    # validated where it is read and only that in-memory value is used.
    _origin(name)

    lock = ContainerLock(name, exclusive=True, command="reset")
    with operation_lock(lock):
        image_ref, architecture, find_image = _origin(name)
        # The old container is removed completely before the new one is
        # built (install_container(replace=...), container_staging.
        # clear_container), so the two never take up space at the same
        # time; on a phone that is the difference between a reset that
        # fits and one that does not. The whole container goes, not just
        # its rootfs: shm/, sysdata/ and manifest.json belonged to the old
        # rootfs and are made anew. At no point is a half container under
        # the name. The image's manifest is obtained first, so a registry
        # that cannot be reached or has no such image costs nothing. But
        # once the old one is gone a failure loses it -- a layer that
        # cannot be downloaded, a full disk, Ctrl-C -- and with it
        # manifest.json, the record a second reset would need. So the
        # user is told the install that brings it back, and so is an API
        # caller that reads no events (attach_recovery). Whether it is
        # gone is recorded as the two renames happen (Replacement), not
        # read off what the name holds once the reset has failed.
        replacement = Replacement(find_image)
        try:
            return install_container(
                image_ref,
                name=name,
                architecture=architecture,
                context=context,
                replace=replacement,
            )
        except BaseException as exc:
            if replacement.lost:
                arch = (f" --architecture {quote_path(architecture)}"
                        if architecture else "")
                note = (
                    f"Container '{name}' was removed, but its new copy "
                    f"was not installed. Install it again with "
                    f"'{PROGRAM_NAME} install --name {name}{arch} "
                    f"{quote_path(image_ref)}'."
                )
                context.error(note, phase="reset", resource=name)
                attach_recovery(exc, note)
            raise


__all__ = ("reset_container",)
