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

# Architecture: The file names that mean "delete" in an image layer (the
# OCI image spec's whiteouts), for the one reader of layers and for every
# writer of them.
#
# A layer can only add entries, so it deletes with a name: `etc/.wh.passwd`
# removes the `etc/passwd` of the layers below, `etc/.wh..wh..opq` removes
# all they put into `etc`. There is no way to escape such a name. The spec
# says it outright: no image can hold a file whose name starts with
# `.wh.`. A rootfs can, and packing such a file as it is turns it into an
# order to delete the file next to it, wherever the image is unpacked.
# Docker and containerd write it out like that, without a word.
#
# So a layer written here never holds an entry named that way unless it
# is a deletion the writer means, and whoever packs a tree says which
# files stayed behind: `backup --type oci` names them in warnings, a
# build does in BuildEngine.leave_out().
#
# The same goes for deleting a file with such a name. No layer holds it,
# so there is nothing to delete, and the marker could do harm: the one for
# `.wh..opq` is spelled `.wh..wh..opq`.

WHITEOUT_PREFIX = ".wh."
OPAQUE_WHITEOUT = ".wh..wh..opq"


def is_whiteout(name: str) -> bool:
    """True when *name*, one path component, deletes in a layer."""
    return name.startswith(WHITEOUT_PREFIX)


def cannot_be_stored(path: str) -> bool:
    """True when no layer can hold *path*: a component of it deletes.

    What is below a directory named that way goes with the directory.
    """
    return any(is_whiteout(part) for part in path.split("/"))


def outermost_unstorable(paths) -> list:
    """The entries that keep any of *paths* out of a layer, sorted.

    One entry stands for everything below it: a file stands for itself,
    `srv/.wh.dir/a` and `srv/.wh.dir/b` for `srv/.wh.dir`.
    """
    found = set()
    for path in paths:
        parts = path.split("/")
        for i, part in enumerate(parts):
            if is_whiteout(part):
                found.add("/".join(parts[:i + 1]))
                break
    return sorted(found)
