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

# Architecture: What `backup` does differently for its two portable types,
# `raw` (a plain tar of the rootfs, as `docker export` writes) and `oci`
# (an image `docker load` and `install` take). operations/backup.py walks
# and packs the container for every type; this module decides what a
# portable archive leaves out and what the image says about itself.
#
# A default backup is the container, to be restored as it was. A portable
# one is made for somewhere else, often for somebody else, so what this
# program and proot added for this device stays behind:
#
#   - /etc/profile.d/termux-profile.sh, which exports what the last
#     session was given: the values of its --env options, tokens
#     included, and Termux paths. Every login writes it anew.
#   - The aid_* entries `install` adds to passwd, shadow, group and
#     gshadow. They carry the invoking user's name and groups.
#     Installing the archive adds the ones of the device it is
#     installed on.
#   - The files behind proot's emulated hard links. Their content is
#     packed under the names the guest knows it by.
#
# The image has one layer holding the whole rootfs. Adding a layer to the
# base image's would need those layers still in the cache, a second copy of
# the rootfs to compare with, and the changes `install` made told apart
# from the user's.
#
# What the image says about itself (its Env, Entrypoint and so on) comes
# from the container's manifest.json, which install wrote but which a guest
# can rewrite on Termux. Only the settings an image config has are taken,
# and only in the shape the OCI specification gives them. One of another
# shape is left out and named in a warning.

import functools
import os
import re
import stat
import time

from proot_distro.arch import detect_installed_arch, get_device_cpu_arch
from proot_distro.constants import PROGRAM_NAME
from proot_distro.execenv import is_exportable
from proot_distro.helpers.docker import (
    ARCH_TO_DOCKER, InvalidReference, fit_path_component,
    parse_tag_reference, with_explicit_tag,
)
from proot_distro.helpers.docker.refs import NAME_MAX
from proot_distro.helpers.oci_writer import build_manifest_and_config
from proot_distro.helpers.rootfs import ID_FILE_NAMES, strip_android_ids
from proot_distro.l2s import is_l2s_store_name
from proot_distro.message import quote_error, quote_path
from proot_distro.operation_errors import OperationFailure
from proot_distro.paths import read_container_manifest_at
from proot_distro.session_env import PROFILE_SNIPPETS

# "localhost/" is the registry an image nobody can pull is named under.
# Without it the name would be one on Docker Hub, and loading a container
# called `ubuntu` would take over the tag of the real ubuntu image.
_LOCAL_REGISTRY = "localhost"

_SNIPPETS = frozenset(f"etc/profile.d/{name}" for name in PROFILE_SNIPPETS)
_ID_FILES = {f"etc/{name}": name for name in ID_FILE_NAMES}

# An image layer deletes with a file of this name prefix (OCI "whiteouts").
_WHITEOUT_PREFIX = ".wh."

_VARIANT_RE = re.compile(r"v[0-9]{1,2}")


# ---------------------------------------------------------------------------
# What a portable archive leaves out
# ---------------------------------------------------------------------------

def is_left_out(arcname: str, st) -> bool:
    """True for a file a portable archive does not hold (see above).

    *arcname* is relative to the rootfs, *st* the entry's lstat.
    """
    if stat.S_ISDIR(st.st_mode):
        return False
    return arcname in _SNIPPETS or is_l2s_store_name(
        os.path.basename(arcname)
    )


def content_filter(arcname: str):
    """The function *arcname*'s content goes through first, or None.

    It takes and returns the whole content as bytes.
    """
    name = _ID_FILES.get(arcname)
    if name is None:
        return None
    return functools.partial(strip_android_ids, name)


def is_whiteout(name: str) -> bool:
    """True for a file name that deletes in a layer instead of adding.

    `.wh.passwd` removes the `passwd` beside it when the layer is applied,
    so a file really called that cannot be stored in one.
    """
    return name.startswith(_WHITEOUT_PREFIX)


# ---------------------------------------------------------------------------
# The image's name
# ---------------------------------------------------------------------------

def default_image_name(container_name: str) -> str:
    """'localhost/<name>:latest', with the name made to fit a reference."""
    room = NAME_MAX - len(_LOCAL_REGISTRY) - 1
    name = fit_path_component(container_name)[:room].rstrip("._-")
    return f"{_LOCAL_REGISTRY}/{name}:latest"


def image_name(container_name: str, tag=None) -> str:
    """The reference the image is stored under: *tag*, or the default."""
    if tag is None:
        return default_image_name(container_name)
    try:
        parse_tag_reference(tag)
    except InvalidReference as exc:
        raise OperationFailure(
            f"tag '{quote_path(str(tag))}' is not valid: {quote_error(exc)}."
        ) from exc
    return with_explicit_tag(tag)


# ---------------------------------------------------------------------------
# What the image says about itself
# ---------------------------------------------------------------------------

def _text(value):
    return value if isinstance(value, str) else None


def _text_list(value):
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return value
    return None


def _environment(value):
    entries = _text_list(value)
    if entries is None:
        return None
    # An entry no process could be given is not worth passing on; it
    # reaches no session of this container either (session_env).
    return [
        entry for entry in entries
        if "=" in entry and is_exportable(*entry.partition("=")[::2])
    ]


def _name_set(value):
    # The keys are all there is to one: the specification's value is an
    # empty object.
    return {name: {} for name in value} if isinstance(value, dict) else None


def _labels(value):
    if isinstance(value, dict) and all(
            isinstance(v, str) for v in value.values()):
        return value
    return None


def _healthcheck(value):
    if not isinstance(value, dict):
        return None
    check = {}
    for key, item in value.items():
        if key == "Test":
            if _text_list(item) is None:
                return None
        elif key not in ("Interval", "Timeout", "StartPeriod",
                         "StartInterval", "Retries"):
            continue
        elif (isinstance(item, bool) or not isinstance(item, int)
                or not -1 << 63 <= item < 1 << 63):
            return None         # a duration or a count is an int64
        check[key] = item
    return check


# Each setting an image config has, and what returns its value when that
# has the right shape and None when it does not.
_SETTINGS = {
    "Cmd": _text_list,
    "Entrypoint": _text_list,
    "Env": _environment,
    "ExposedPorts": _name_set,
    "Healthcheck": _healthcheck,
    "Labels": _labels,
    "OnBuild": _text_list,
    "Shell": _text_list,
    "StopSignal": _text,
    "User": _text,
    "Volumes": _name_set,
    "WorkingDir": _text,
}


def _settings(config):
    """(settings, names left out) out of an image_config's `config`.

    A setting that is absent or null is not set, as registries write it.
    """
    if config is None:
        return {}, []
    if not isinstance(config, dict):
        return {}, ["config"]
    settings, refused = {}, []
    for key, check in _SETTINGS.items():
        if config.get(key) is None:
            continue
        value = check(config[key])
        if value is None:
            refused.append(key)
        else:
            settings[key] = value
    return settings, refused


class ImageSettings:
    """What the container's own files say about the image made of it."""

    def __init__(self, settings: dict, arch: str, variant: str) -> None:
        self._settings = settings
        self._arch = arch
        self._variant = variant

    def documents(self, layer: dict):
        """(manifest, config) of an image whose one layer is *layer*."""
        created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        config = {
            "config": self._settings,
            "created": created,
            "history": [{
                "created": created,
                "created_by": f"{PROGRAM_NAME} backup --type oci",
            }],
        }
        if self._variant:
            config["variant"] = self._variant
        return build_manifest_and_config(config, [layer], self._arch)


def _read_manifest(container_fd: int, warn) -> dict:
    """The container's manifest.json, or {} with *warn* told why not.

    A container installed from a plain tarball has none, which is nothing
    to warn about.
    """
    try:
        return read_container_manifest_at(container_fd)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        reason = (quote_error(exc) if isinstance(exc, OSError)
                  else "it does not hold what install writes")
        warn(f"manifest.json cannot be used ({reason}); the image has no "
             f"settings such as environment variables or a default command.")
        return {}


def read_settings(container_fd: int, rootfs_dir: str, rootfs_fd: int,
                  warn) -> ImageSettings:
    """Collect the image's settings from the container.

    *warn* is called with a sentence for each thing that has to be left
    out. The architecture is the one recorded at install, or the one the
    container's programs are built for when that is not one this program
    knows.
    """
    data = _read_manifest(container_fd, warn)
    image_config = data.get("image_config")
    if image_config is None:
        image_config = {}
    if isinstance(image_config, dict):
        settings, refused = _settings(image_config.get("config"))
    else:
        image_config, settings, refused = {}, {}, ["image_config"]
    if refused:
        warn(f"manifest.json holds image settings that are not valid; "
             f"they are left out of the image: {', '.join(refused)}.")

    arch = data.get("arch")
    if not isinstance(arch, str) or arch not in ARCH_TO_DOCKER:
        arch = detect_installed_arch(rootfs_dir, rootfs_fd=rootfs_fd)
        if arch == "unknown":
            arch = get_device_cpu_arch()
    docker_arch, variant = ARCH_TO_DOCKER.get(arch, (arch, ""))
    recorded = image_config.get("variant")
    if (image_config.get("architecture") == docker_arch
            and isinstance(recorded, str)
            and _VARIANT_RE.fullmatch(recorded)):
        variant = recorded
    return ImageSettings(settings, docker_arch, variant)


__all__ = (
    "ImageSettings",
    "content_filter",
    "default_image_name",
    "image_name",
    "is_left_out",
    "is_whiteout",
    "read_settings",
)
