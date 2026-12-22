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

from proot_distro.arch import get_device_cpu_arch
from proot_distro.constants import PROGRAM_NAME
from proot_distro.container_staging import Replacement
from proot_distro.helpers.docker.cache import load_manifest_cache
from proot_distro.helpers.docker.pull import is_registry_manifest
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

    Version 5.12.0 and older did not record which it was. What they stored
    still tells: a manifest that has layers and did not come from a
    registry (is_registry_manifest) was read out of an archive, or made by
    `build` on this device. Those two look the same. So such a container
    is reset only while the cache has, under its name, the very image it
    was made from. Then the result is right whichever it was, and no other
    image, from a registry or a later build, can take its place.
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
        parse_reference(image_ref)
        usable = True
    except InvalidReference:
        usable = False

    manifest = data.get("manifest")
    if (source != FROM_IMAGE and isinstance(manifest, dict)
            and manifest.get("layers")
            and not is_registry_manifest(manifest)):
        if not usable:
            # A built image always has a name. An archive need not, and
            # one installed from an URL had the URL recorded for it.
            raise _from_archive(name)

        def find_image():
            cached, _repo, image_config = load_manifest_cache(
                image_ref, architecture or get_device_cpu_arch()
            )
            if cached != manifest:
                raise _from_archive_or_build(name)
            return cached, image_config

        find_image()
        return image_ref, architecture, find_image

    if not image_ref:
        raise UnsupportedFailure(
            f"container '{name}' has no OCI manifest. Reset is supported "
            f"for OCI images only."
        )
    if not usable:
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
