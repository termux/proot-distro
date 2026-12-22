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

# Architecture: Path helpers for the container storage layout and the
# `[container:]path` spec accepted by `copy` / `sync`.
#
#   container_dir / container_rootfs / container_manifest
#       Compose the per-container paths under CONTAINERS_DIR so no
#       caller has to spell out the layout (containers/<name>/...).
#
#   open_container_dir / open_container_rootfs
#       The same two paths as a descriptor, reached by statedir's
#       O_NOFOLLOW walk down from the trust root. Composing the path is
#       not the same as trusting it: CONTAINERS_DIR is guest-writable on
#       Termux, so `containers/<name>` is a name a session can leave
#       behind as a symlink, and every command that creates, fills or
#       removes a container used to name it. open_container_pair opens
#       both, the rootfs descended from the container's own descriptor.
#
#   container_is_installed / installed_container_names /
#   container_entry_lstat
#       "Is there such a container" decided by that same walk instead of
#       os.path.isdir() on a composed path. container_entry_lstat is the
#       odd one out: it is `remove`'s, and reports an entry a guest left
#       behind that the other two rightly refuse to walk.
#
#   open_container_manifest / read_container_manifest /
#   container_image_config / container_image_origin
#       containers/<name>/manifest.json, opened as a regular file by
#       descriptor, read under a size cap and shape-checked field by
#       field: the file is a stranger's to rewrite on Termux.
#
#   container_from_spec / resolve_container_path
#       Decode the `[container:]path` spec format. The container side is
#       resolved with chroot semantics (see _resolve_within_root) so a
#       symlink planted in the rootfs cannot redirect the operation onto
#       the host filesystem; the host side goes through realpath (see
#       _host_path) so both ends name the entry that will really be
#       touched.
#
#   refuse_src_dest_overlap
#       Reject a destination that is the source, or sits inside it, once
#       both have been resolved — the point at which a planted symlink can
#       no longer hide the overlap.
#
#   pin_path
#       Re-walk an already-resolved container path with O_NOFOLLOW and
#       keep the directory fd open, so the I/O that follows cannot be
#       redirected by a symlink planted after the resolve (TOCTOU).
#       With create=True the same walk also makes the missing parents,
#       so no caller has to create them by path beforehand.
#
#   resolve_container_child
#       Re-resolve a destination that has been extended with the source's
#       base name, so the appended component gets the same chroot walk as
#       one that was written in the spec.
#
#   container_locks_for_spec_pair
#       Build the ContainerLock list a copy/sync invocation needs:
#       shared on the source, exclusive on the destination, with
#       same-container same-lock dedup and deterministic ordering.

import os
import stat
import sys
from contextlib import contextmanager

from proot_distro import dirfd, statedir
from proot_distro.constants import CONTAINERS_DIR
from proot_distro.json_input import parse_json
from proot_distro.message import crit_error, quote_path
from proot_distro.locking import ContainerLock
from proot_distro.names import is_valid_name
from proot_distro.operation_errors import NotFoundFailure, OperationFailure


def container_dir(name: str) -> str:
    """Return the absolute path to a container's top-level directory."""
    return os.path.join(CONTAINERS_DIR, name)


def container_rootfs(name: str) -> str:
    """Return the absolute path to a container's rootfs directory."""
    return os.path.join(container_dir(name), "rootfs")


def container_manifest(name: str) -> str:
    """Return the absolute path to a container's manifest.json sentinel."""
    return os.path.join(container_dir(name), "manifest.json")


def _open_container_path(
    path: str, name: str, create: bool, raise_errors: bool = False,
) -> int:
    """Open a container directory, optionally raising instead of exiting.

    FileNotFoundError is left to the caller: "there is no such container"
    and "there is no such container yet" are both ordinary answers, and
    only the caller knows which one it asked for. Anything else this walk
    reports is not: the components below CONTAINERS_DIR are guest content
    on Termux, where the runtime tree sits under the $TERMUX_PREFIX bound
    read-write into every non-isolated container, so a `containers/<name>`
    that is not a plain directory is something a session left behind. The
    callers are all about to write into that directory or remove it, and
    following a link there is exactly how a container's contents end up in
    a host directory instead -- so it stops the command rather than
    degrading to the name.
    """
    try:
        return statedir.open_state_dir(path, create=create)
    except FileNotFoundError:
        raise
    except OSError as exc:
        message = (
            f"the storage of container '{name}' is not usable: "
            f"'{quote_path(path)}' is not a directory this program "
            f"created ({exc.strerror}). Refusing to follow it; remove or "
            f"move that entry and try again."
        )
        if raise_errors:
            raise OperationFailure(message) from exc
        crit_error(message)
        sys.exit(1)


def open_container_dir(
    name: str, *, create: bool = False, raise_errors: bool = False,
) -> int:
    """Open containers/<name> as a descriptor. The caller closes it."""
    return _open_container_path(
        container_dir(name), name, create, raise_errors
    )


def open_container_rootfs(
    name: str, *, create: bool = False, raise_errors: bool = False,
) -> int:
    """Open containers/<name>/rootfs as a descriptor. The caller closes it."""
    return _open_container_path(
        container_rootfs(name), name, create, raise_errors
    )


def open_container_pair(
    name: str, *, create: bool = False, raise_errors: bool = False,
):
    """Open containers/<name> and its rootfs. (container_fd, rootfs_fd).

    For a caller that needs both -- `login` reads the guest's passwd out
    of the rootfs and writes the container's sysdata/ and shm/ beside
    it, `install` unpacks into one and writes the stubs into the other.
    The rootfs is *descended from* the container directory's own
    descriptor rather than walked to from the trust root a second time,
    so the two cannot end up describing different containers, and the
    second walk cannot disagree with the first about a name that changed
    in between.

    FileNotFoundError means the container, or its rootfs, is not there
    -- both ordinary answers, and both left to the caller the way
    _open_container_path leaves them. An entry that must not be followed
    stops the command, again as it does there: every caller of this is
    about to write into one of the two directories.

    The caller owns both descriptors and closes them; nothing is left
    open if this raises.
    """
    container_fd = _open_container_path(
        container_dir(name), name, create, raise_errors
    )
    try:
        if create:
            return container_fd, dirfd.descend_at(
                container_fd, ("rootfs",), create=True,
            )
        try:
            return container_fd, dirfd.opendir_at(container_fd, "rootfs")
        except FileNotFoundError:
            raise
        except OSError as exc:
            message = (
                f"the storage of container '{name}' is not usable: "
                f"'{quote_path(container_rootfs(name))}' is not a "
                f"directory this program created ({exc.strerror}). "
                f"Refusing to follow it; remove or move that entry and "
                f"try again."
            )
            if raise_errors:
                raise OperationFailure(message) from exc
            crit_error(message)
            sys.exit(1)
    except BaseException:
        os.close(container_fd)
        raise


def container_is_installed(name: str, *, raise_errors: bool = False) -> bool:
    """True when containers/<name>/rootfs is a directory reachable as one.

    os.path.isdir() on the composed path was the old spelling and it
    followed whatever stood in the way; this walks down to it instead.
    A planted entry never reaches here -- _open_container_path stops the
    command first -- so False means the container is genuinely not
    installed.
    """
    try:
        fd = open_container_rootfs(name, raise_errors=raise_errors)
    except FileNotFoundError:
        return False
    os.close(fd)
    return True


def container_entry_lstat(name: str):
    """lstat containers/<name> without following it. The stat, or None.

    The question `remove` asks, and the only command that asks it: not
    "is this a container" but "is there anything under that name at
    all". Both of the other spellings answer no for an entry a guest
    left behind -- container_is_installed() because it refuses to walk
    a planted name, rightly, since every other caller is about to run
    against it, and os.path.isdir() on the composed path because it
    follows the link and finds no rootfs at the far end. So the one
    command whose job is to get rid of such an entry reported it as not
    installed, and nothing in the program could remove it -- while
    _open_container_path tells the user to do exactly that.

    The name is lstat'ed off the CONTAINERS_DIR descriptor, which is
    walked down to like every other state path, so what comes back
    describes the entry itself: a planted symlink is a symlink here,
    never the directory it names. None means there is nothing to
    remove -- no such entry, or no containers directory this program
    can reach at all.
    """
    try:
        root_fd = statedir.open_state_dir(CONTAINERS_DIR)
    except OSError:
        return None
    try:
        return dirfd.lstat_at(root_fd, name)
    except OSError:
        return None
    finally:
        os.close(root_fd)


def _has_rootfs(root_fd: int, name: str) -> bool:
    """True when containers/<name>/rootfs is reachable as a directory."""
    try:
        sub = dirfd.opendir_at(root_fd, name)
    except OSError:
        return False
    try:
        os.close(dirfd.opendir_at(sub, "rootfs"))
        return True
    except OSError:
        return False
    finally:
        os.close(sub)


def installed_container_names() -> list:
    """The names of the installed containers, sorted.

    A container is a plain directory under CONTAINERS_DIR holding a
    plain `rootfs` directory, and both halves are decided by descriptor.
    os.listdir() plus os.path.isdir(container_rootfs(name)) followed
    whatever stood in the way, so a `containers/<name> -> <host dir>`
    that happened to hold a `rootfs` was listed as installed -- and
    every command that then names it refuses, which makes for a
    confusing inventory rather than a dangerous one.

    A name this program would not accept is skipped too: nothing it
    creates carries one, so such an entry was planted, and the listing
    is printed to a terminal that reads control characters as commands.

    An entry that cannot be walked is skipped rather than fatal. An
    inventory is the one place a planted entry must not stop the
    command, since listing it is how the user finds out it is there --
    and `remove` is what gets rid of it.
    """
    try:
        root_fd = statedir.open_state_dir(CONTAINERS_DIR)
    except OSError:
        return []
    try:
        return sorted(
            name for name in dirfd.listdir_at(root_fd)
            if is_valid_name(name) and _has_rootfs(root_fd, name)
        )
    except OSError:
        return []
    finally:
        os.close(root_fd)


def open_container_manifest(name: str):
    """Open containers/<name>/manifest.json. Returns (fd, stat).

    The sentinel is read at every `login` and `run`: its Env goes into
    the child environment and its Entrypoint/Cmd is what `run` executes.
    It was opened by its composed path, and the container directory is
    guest-writable on Termux -- it sits under the $TERMUX_PREFIX bound
    read-write into every non-isolated container -- so a session could
    leave the name behind as a symlink and have the image config come
    out of any file the user can read, or as a FIFO, where the open
    waits for a peer that never arrives. open_regular_at refuses both,
    off the descriptor the container directory is walked down to.

    Raises like the walk does: FileNotFoundError when there is no
    manifest (a plain-tarball install writes none, and neither does a
    legacy container), ENOTDIR when a component must not be followed,
    EINVAL when the name holds something other than a regular file.
    Nothing here exits the command -- the callers that must refuse a
    re-pointed container directory outright have already asked
    container_is_installed(), which does.
    """
    dir_fd = statedir.open_state_dir(container_dir(name))
    try:
        return dirfd.open_regular_at(dir_fd, "manifest.json", os.O_RDONLY)
    finally:
        os.close(dir_fd)


# The key of manifest.json that says what install made the container from:
# an image archive (a local file or an URL), or an image named by its
# reference (pulled from a registry, or built on this device). Containers
# installed by version 5.12.0 and older do not have it.
INSTALLED_FROM = "installed_from"
FROM_ARCHIVE = "archive"
FROM_IMAGE = "image"


def read_container_manifest(name: str) -> dict:
    """Return a container's manifest.json as a dict.

    Raises whatever open_container_manifest() raises, plus ValueError
    for a payload that is not a JSON object -- callers decide which of
    those is fatal and which is just "no image config".

    The read is capped (statedir.read_state_file). json.load() on the
    descriptor read until the file ended, and how long that is belongs
    to whoever wrote the file: on Termux `containers/<name>` sits under
    the bound $TERMUX_PREFIX, so a running guest chose what `login`,
    `run` and `reset` allocated. An oversized file comes back as an
    OSError, which is what every caller here already answers "no usable
    manifest" to.
    """
    dir_fd = statedir.open_state_dir(container_dir(name))
    try:
        return read_container_manifest_at(dir_fd)
    finally:
        os.close(dir_fd)


def read_container_manifest_at(container_fd: int) -> dict:
    """Read ``manifest.json`` relative to a pinned container descriptor."""
    fd, _st = dirfd.open_regular_at(
        container_fd, "manifest.json", os.O_RDONLY
    )
    try:
        raw = statedir.read_state_file(fd)
    finally:
        os.close(fd)
    data = parse_json(raw)
    if not isinstance(data, dict):
        raise ValueError("manifest.json does not hold an object")
    return data


def manifest_image_config(data: dict) -> dict:
    """Return a manifest payload's image_config.config mapping, or {}.

    Both levels are checked, not just the inner one. `or {}` covers a
    missing key and a JSON null and nothing else, so an `image_config`
    that is a string or a list had `.get` called on it -- and the file
    it comes out of is the container directory's, which on Termux sits
    under the $TERMUX_PREFIX bound read-write into every non-isolated
    container. That AttributeError ended `login` (which takes the
    image's Env from here) and `run` (which takes the Entrypoint and Cmd
    it executes), neither of which catches one.
    """
    image_config = data.get("image_config")
    if not isinstance(image_config, dict):
        return {}
    config = image_config.get("config")
    return config if isinstance(config, dict) else {}


def container_image_config(name: str) -> dict:
    """Return the image_config.config mapping, or {} for anything else.

    The forgiving form, for a caller to whom a missing or unreadable
    manifest simply means "no image config": `login` applying the
    image's Env, and its check for an Entrypoint before it complains
    about a missing shell.
    """
    try:
        data = read_container_manifest(name)
    except (OSError, ValueError):
        return {}
    return manifest_image_config(data)


def manifest_image_origin(data: dict) -> tuple:
    """Return (image_ref, arch) out of a manifest payload, as strings.

    Each field is answered independently: '' for one that is absent and
    for one that is present but is not a string, which is the same thing
    to every caller and is what each already did with a missing key.
    None can use a value of another type: `reset` hands the reference
    back to `install`, which asks it whether it startswith('/');
    `remove --image` and the manifest cache's _ref_hints() both run it
    through canonical_ref(), which splits it. A number under either name
    was an AttributeError out of all three -- and for `remove --image`
    and `list --image` it came from a container that need have nothing
    to do with the image being addressed, since both walk every
    installed container looking for one that names it.

    That the file is a stranger's is the point: `containers/<name>` is
    guest-writable on Termux, so a running session chooses what these
    two say.
    """
    ref, arch = data.get("image_ref"), data.get("arch")
    return (ref if isinstance(ref, str) else "",
            arch if isinstance(arch, str) else "")


def container_image_origin(name: str) -> tuple:
    """Return (image_ref, arch) a container was installed from, as strings.

    See manifest_image_origin(). Both are '' when there is no manifest,
    or none that can be read.
    """
    try:
        data = read_container_manifest(name)
    except (OSError, ValueError):
        return "", ""
    return manifest_image_origin(data)


def container_from_spec(spec: str):
    """Return the container name in a `name:path` spec, or None.

    A colon separates a container from a path only when nothing before it
    is a directory separator, which is the rule scp and rsync use:
    `box:/etc` names a container, while `/tmp/a:b` and `./a:b` are host
    paths that happen to have a colon in the name. Treating every colon as
    a separator left such a path unreachable — the whole prefix was taken
    for a container name and rejected as invalid — with no spelling that
    could say otherwise. A bare `a:b` is still a container spec, so a host
    file named that way in the current directory is addressed as `./a:b`,
    exactly as scp requires.
    """
    head, sep, _ = spec.partition(":")
    if not sep or "/" in head:
        return None
    return head


# Upper bound on symlink hops taken while resolving one spec, mirroring
# the kernel's ELOOP limit. Guards against link cycles (a -> b -> a).
_MAX_SYMLINK_HOPS = 40


def _resolve_within_root(
    root: str, rel_path: str, spec: str, *, raise_errors: bool = False,
) -> str:
    """Resolve *rel_path* under *root* the way the guest would see it.

    Path components are consumed one at a time and every symlink met on
    the way is expanded with *root* standing in for `/`: an absolute link
    target restarts the walk at *root*, a relative one continues from the
    directory holding the link, and `..` is clamped so it can never climb
    above *root*. The returned path is therefore always inside *root* and
    contains no symlink components.

    Purely lexical normalisation is not enough here. `os.path.normpath`
    collapses `..` without looking at the filesystem, so a symlink planted
    inside the rootfs — `escape -> /`, which is perfectly ordinary as seen
    from inside the container — would pass a `startswith(rootfs)` check
    and then be followed by the copy, reading from or writing to the host
    filesystem outside the container.
    """
    resolved = root
    pending = rel_path.split("/")
    hops = 0

    while pending:
        part = pending.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            # Clamped: at the root, `..` is the root (same as chroot).
            if resolved != root:
                resolved = os.path.dirname(resolved)
            continue

        candidate = os.path.join(resolved, part)
        try:
            target = os.readlink(candidate)
        except OSError:
            # Not a symlink, or does not exist yet (the destination of a
            # copy usually does not) — take the component literally.
            resolved = candidate
            continue

        hops += 1
        if hops > _MAX_SYMLINK_HOPS:
            message = f"too many symbolic links while resolving '{spec}'."
            if raise_errors:
                raise OperationFailure(message)
            crit_error(message)
            sys.exit(1)
        if target.startswith("/"):
            resolved = root
        # Re-queue the link target so its own components (including any
        # further symlinks) go through exactly the same treatment.
        pending = target.split("/") + pending

    return resolved


def _host_path(path: str, deref_leaf: bool) -> str:
    """Resolve a host path's symlinks, keeping the final name when asked.

    Host paths are not walked component by component the way container ones
    are — the host filesystem is not what the chroot walk defends against —
    but their links still decide what an operation touches, and two of those
    decisions have to come out right.

    An endpoint that *is* a link is acted on by what it points at, as cp and
    rsync both do; `sync /sdcard box:/x` is the ordinary way to ask for it on
    Termux. And every parent link has to be gone before two paths can be
    weighed for overlap: `sync <dir> <link>/inner` with `link -> <dir>` is a
    directory copied into itself, and only resolution shows it.

    With deref_leaf=False just the parents are resolved, for `copy --move`,
    which renames the final name rather than following it.
    """
    if deref_leaf:
        return os.path.realpath(path)
    parent = os.path.dirname(path) or os.sep
    return os.path.join(os.path.realpath(parent), os.path.basename(path))


def _walk_spec(
    rootfs: str, rel_path: str, spec: str, deref_leaf: bool, *,
    raise_errors: bool = False,
) -> str:
    """Resolve *rel_path* under *rootfs*, optionally keeping the last name.

    With deref_leaf=False only the parents are walked, for an operation
    that acts on the final component itself rather than on what it names.
    `.` and `..` name no entry of their own, so there is nothing to keep
    and the full walk collapses them as usual.
    """
    if not deref_leaf:
        head, _, tail = rel_path.rstrip("/").rpartition("/")
        if tail and tail not in (os.curdir, os.pardir):
            return os.path.join(
                _resolve_within_root(
                    rootfs, head, spec, raise_errors=raise_errors,
                ),
                tail,
            )
    return _resolve_within_root(
        rootfs, rel_path, spec, raise_errors=raise_errors,
    )


def resolve_container_path(
    spec: str, *, deref_leaf: bool = True, raise_errors: bool = False,
) -> str:
    """Resolve a `name:path` or plain host path to an absolute host path.

    For a `name:path` spec the result is forced to stay inside the
    container's rootfs. An attempt to traverse out with `..` segments
    written in the spec itself is rejected with a fatal error; symlinks
    stored in the rootfs are instead resolved against the rootfs as if it
    were `/`, matching what the container sees and denying any escape
    (see _resolve_within_root). An empty name (`:path`) is also
    rejected: without the check rootfs would degenerate to CONTAINERS_DIR
    itself and the spec would silently scribble into a stranger area
    of the runtime tree. For a plain path the spec is just expanded
    to its absolute form.

    Pass deref_leaf=False for an operation that acts on the last component
    *itself* rather than on what it names — `copy --move`, which renames the
    entry, as mv does. Only the parents then get the chroot walk. Without
    it, moving a container symlink would resolve to the link's target and
    move that instead, leaving the link behind and dangling.

    A host path is resolved to the same depth (see _host_path), so both
    sides of a transfer name the entry that will really be touched — a
    container path from the walk below, a host path from realpath().
    """
    name = container_from_spec(spec)
    if name is None:
        return _host_path(os.path.abspath(spec), deref_leaf)

    rel_path = spec.partition(":")[2]
    if not is_valid_name(name):
        message = f"invalid container name '{name}' in spec '{spec}'."
        if raise_errors:
            raise OperationFailure(message)
        crit_error(message)
        sys.exit(1)
    rootfs = os.path.normpath(container_rootfs(name))
    # The walk, not os.path.isdir(): the rootfs of a container whose
    # directory a guest re-pointed is a host directory, and answering
    # "it exists" is how a transfer ends up reading or writing there.
    if not container_is_installed(name):
        message = f"container '{name}' does not exist."
        if raise_errors:
            raise NotFoundFailure(message)
        crit_error(message)
        sys.exit(1)
    rel_path = rel_path.lstrip("/")
    # A `..` typed into the spec is a user mistake, not container content:
    # report it instead of silently clamping it to the rootfs.
    lexical = os.path.normpath(os.path.join(rootfs, rel_path))
    if lexical != rootfs and not lexical.startswith(rootfs + os.sep):
        message = "destination path escapes the container directory."
        if raise_errors:
            raise OperationFailure(message)
        crit_error(message)
        sys.exit(1)
    return _walk_spec(
        rootfs, rel_path, spec, deref_leaf, raise_errors=raise_errors,
    )


def _overlap_path(spec: str, path: str, deref_leaf: bool) -> str:
    """The form of *path* to weigh an overlap against.

    Two paths can only be compared as strings once both are spelled the
    same way, and the two sides arrive spelled differently. A host path is
    fully resolved by _host_path, which is where resolve_container_path()
    already sent it — repeating it costs nothing (realpath of a resolved
    path is itself) and keeps this guard sound for a caller that resolved
    less thoroughly.

    A container path cannot simply be handed to realpath(): below the
    rootfs the chroot walk has already resolved every component, and
    re-resolving those with *host* semantics would undo the very thing that
    walk is for. But the walk starts at a rootfs that was only ever
    composed lexically (see container_rootfs), and a symlink *above* the
    rootfs — a symlinked $HOME or ~/.local/share, ordinary enough — then
    left the two sides incomparable: `copy -r box:/data <the same directory
    named as a host path>` did not look like a directory copied into
    itself, and recursed until it ran out of stack. So the prefix is
    resolved and the walked remainder, which realpath must not touch,
    joined back on.
    """
    name = container_from_spec(spec)
    if name is None:
        return _host_path(path, deref_leaf)
    rootfs = os.path.normpath(container_rootfs(name))
    if path == rootfs:
        return os.path.realpath(rootfs)
    if not path.startswith(rootfs + os.sep):
        # resolve_container_path() guarantees otherwise, so this is only
        # reached by a caller that resolved the spec some other way. Leave
        # such a path alone rather than splicing it onto the wrong root.
        return path
    return os.path.join(os.path.realpath(rootfs),
                        os.path.relpath(path, rootfs))


def refuse_src_dest_overlap(src_spec: str, src_path: str,
                            dest_spec: str, dest_path: str, *,
                            deref_leaf: bool = True,
                            pruning: bool = False,
                            raise_errors: bool = False) -> None:
    """Exit when the two ends of a transfer overlap.

    Both paths are already resolved, so this weighs what the transfer will
    really touch rather than what was typed. That matters: a symlink the
    guest planted in the rootfs (`backup -> /data`) is enough to make
    `copy -r box:/data box:/backup` a directory copied into itself, which
    recursed until the interpreter's stack gave out and left a partial tree
    behind. A host link does the same from the other side, including one
    standing *as* an endpoint: `sync <dir> <link>` with `link -> <dir>/sub`
    recursed just as far, and with `--delete` and a link to the source's
    parent the prune pass went on to delete the source itself.

    Source onto itself is refused for the reason cp refuses it too — the
    destination is opened with O_TRUNC while the source is still being
    read, so a 12-byte file came out empty. The stat follows a final
    symlink only when the operation itself would, so `copy f link` is
    refused and `copy --move f link` renames, matching cp and mv; a
    hardlinked pair is caught either way, as both of those catch it.

    With pruning=True (`sync --delete`) the reverse containment is refused
    as well. Entries of the destination that the source does not contain
    are removed, and a source *inside* the destination is exactly such an
    entry: `sync --delete box:/a/b box:/a` deleted box:/a/b itself.
    """
    src_cmp = _overlap_path(src_spec, src_path, deref_leaf)
    dest_cmp = _overlap_path(dest_spec, dest_path, deref_leaf)
    stat_at = os.stat if deref_leaf else os.lstat

    same = src_cmp == dest_cmp
    if not same:
        try:
            same = os.path.samestat(stat_at(src_path), stat_at(dest_path))
        except OSError:
            same = False            # one of them does not exist yet: fine
    if same:
        message = f"'{src_spec}' and '{dest_spec}' are the same file."
        if raise_errors:
            raise OperationFailure(message)
        crit_error(message)
        sys.exit(1)

    if dest_cmp.startswith(src_cmp.rstrip(os.sep) + os.sep):
        message = (
            f"cannot copy '{src_spec}' into itself: "
            f"'{dest_spec}' is inside it."
        )
        if raise_errors:
            raise OperationFailure(message)
        crit_error(message)
        sys.exit(1)

    if pruning and src_cmp.startswith(dest_cmp.rstrip(os.sep) + os.sep):
        message = (
            f"cannot sync '{src_spec}' into '{dest_spec}' with '--delete': "
            f"the source is inside the destination and would be deleted "
            f"as an orphan."
        )
        if raise_errors:
            raise OperationFailure(message)
        crit_error(message)
        sys.exit(1)


def resolve_container_child(
    spec: str, resolved: str, child: str, *, deref_leaf: bool = True,
    raise_errors: bool = False,
) -> str:
    """Resolve *child* under the already-resolved container path *resolved*.

    `copy` and `sync` extend a destination directory with the source's
    base name, so that `copy f box:/dir` writes to `box:/dir/f`. That
    appended component is container content like any other and has to go
    through the same chroot walk as one written in the spec: `/dir/f` may
    itself be a symlink, and joining it literally would leave an
    unresolved link at the leaf, which the O_NOFOLLOW open then refuses —
    failing an operation that succeeds when spelled `box:/dir/f`.

    deref_leaf carries the same meaning as in resolve_container_path, and
    for the same reason: `copy --move f box:/dir` renames onto `box:/dir/f`
    and must replace a link planted there rather than follow it. Resolving
    the appended name unconditionally let the guest redirect the move
    somewhere else in its rootfs and keep the link.

    A host destination gets the name joined on and the result resolved to
    the same depth (see _host_path), so an appended link is followed exactly
    where one written in the spec would be.
    """
    joined = os.path.join(resolved, child)
    name = container_from_spec(spec)
    if name is None:
        return _host_path(joined, deref_leaf)
    rootfs = os.path.normpath(container_rootfs(name))
    return _walk_spec(
        rootfs, os.path.relpath(joined, rootfs), spec, deref_leaf,
        raise_errors=raise_errors,
    )


# O_PATH opens a directory without needing read permission on it, which
# matters for the execute-only directories `sync` deliberately tolerates.
# dirfd.reopen() turns such a pin into a readable fd when one is needed.
# O_PATH is Linux-only; fall back to a plain directory open elsewhere.
_O_DIR = (getattr(os, "O_PATH", 0) or os.O_RDONLY) | os.O_DIRECTORY


class PinnedPath:
    """A resolved path together with an fd pinning the directory it is in.

    `str(pin)` is the real path, for messages. `pin.dir_fd` and
    `pin.leaf` are what every filesystem call should use: the fd refers
    to a directory *inode* that an O_NOFOLLOW walk has just validated, so
    renaming a directory cannot re-point it, and `leaf` is the single
    remaining name, which callers open with O_NOFOLLOW themselves (see
    dirfd.open_file_at). A pin taken with inside=True has an empty leaf
    and its fd refers to the path itself.
    """

    __slots__ = ("path", "dir_fd", "leaf")

    def __init__(self, path: str, dir_fd: int, leaf: str = "") -> None:
        self.path = path
        self.dir_fd = dir_fd
        self.leaf = leaf

    def __str__(self) -> str:
        return self.path


class _Refused(OSError):
    """A walk component is a symlink now, and was not at resolve time."""


def _is_link_at(fd: int, part: str) -> bool:
    """True when *part* under *fd* is a symlink right now."""
    try:
        return stat.S_ISLNK(dirfd.lstat_at(fd, part).st_mode)
    except OSError:
        return False


def _descend(fd: int, part: str, create: bool) -> int:
    """Open *part* under *fd*, close *fd*, and return the new fd.

    With create=True a missing component is made on the way down. The
    mkdir is relative to a directory fd the walk has already validated
    and the open that follows is O_NOFOLLOW, so a component created here
    is no more redirectable than one that was already present — which is
    the whole reason the parents are not made by path beforehand.

    A refusal is raised as _Refused only once the component has been
    confirmed to be a symlink. ENOTDIR covers two unrelated things — the
    O_NOFOLLOW open declining a link, and a component that is simply not a
    directory (`copy x box:/etc/passwd/y`, a plain mistake) — and reporting
    the second as a race would send the user hunting for an attack.
    """
    try:
        nxt = os.open(part, _O_DIR | os.O_NOFOLLOW, dir_fd=fd)
    except FileNotFoundError:
        if not create:
            raise
        try:
            # 0o777 & ~umask, the mode os.makedirs() used to apply here.
            os.mkdir(part, 0o777, dir_fd=fd)
        except FileExistsError:
            pass                # lost a race with another writer; open it
        nxt = os.open(part, _O_DIR | os.O_NOFOLLOW, dir_fd=fd)
    except OSError as exc:
        if dirfd.is_refusal(exc) and _is_link_at(fd, part):
            raise _Refused(exc.errno, exc.strerror, part) from None
        raise
    os.close(fd)
    return nxt


@contextmanager
def pin_path(spec: str, resolved: str, *, inside: bool = False,
             create: bool = False, raise_errors: bool = False):
    """Yield a PinnedPath for *resolved*, the result of resolving *spec*.

    resolve_container_path() returns a path with no symlink components,
    but resolving and then using it are two steps: a process inside the
    container can swap a directory for a symlink in between, and the
    copy would follow it out to the host. Re-walking the components with
    O_NOFOLLOW closes that window twice over — it *detects* the swap (a
    component that is now a symlink fails, and the command aborts) and it
    *pins* what it validated, since the returned fd keeps naming the same
    directory inode no matter what happens to the name.

    By default the *parent* is pinned and the final component is carried
    as `leaf`, which is what a caller operating on the path itself needs
    (copy, move, and any O_NOFOLLOW open of the leaf). Pass inside=True
    for a path the caller only ever works *underneath* — sync's source
    and destination roots — to walk the final component too and pin that
    directory itself. inside=True therefore also *refuses* a root that
    has become a symlink, which the default cannot do: everything written
    below it would go straight through.

    Pass create=True when the caller needs the walked directories to
    exist. Making them here rather than with os.makedirs() beforehand is
    what keeps the guarantee whole: makedirs() addresses each level by
    path, so a component swapped for a symlink between the resolve and
    the call is followed, and directories land outside the container
    before the pin gets its chance to refuse.

    A host path (no container prefix) is not walked component by
    component — the host filesystem is not the threat — but its parent is
    still opened, so callers get the same (dir_fd, leaf) pair either way.
    """
    name = container_from_spec(spec)
    fd = None
    try:
        try:
            if name is None:
                base = resolved if inside else (
                    os.path.dirname(resolved) or os.sep
                )
                leaf = "" if inside else os.path.basename(resolved)
                if create:
                    os.makedirs(base, exist_ok=True)
                fd = os.open(base, _O_DIR)
            else:
                rootfs = os.path.normpath(container_rootfs(name))
                rel = os.path.relpath(resolved, rootfs)
                parts = [] if rel == os.curdir else rel.split(os.sep)
                leaf = "" if inside else (parts.pop() if parts else "")
                # The rootfs is where the O_NOFOLLOW walk starts, so it
                # is the one directory the descent below cannot vouch
                # for; open_container_rootfs walks down to it from the
                # trust root for the same reason everything under it is
                # walked from there.
                fd = open_container_rootfs(name, raise_errors=raise_errors)
                for part in parts:
                    fd = _descend(fd, part, create)
        except OSError as exc:
            if fd is not None:
                os.close(fd)
                fd = None
            if isinstance(exc, _Refused):
                # A component is a symlink now and was not at resolve
                # time — exactly the race this guards against.
                message = (
                    f"path '{spec}' changed while it was being resolved "
                    f"({exc.strerror}); refusing to continue."
                )
            else:
                message = f"cannot open '{spec}': {exc.strerror}."
            if raise_errors:
                raise OperationFailure(message) from exc
            crit_error(message)
            sys.exit(1)
        yield PinnedPath(resolved, fd, leaf)
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass


def container_locks_for_spec_pair(src_spec: str, dst_spec: str, command: str):
    """Return ContainerLock instances needed for a `src -> dst` op.

    Used by `copy` and `sync`. The destination side always needs an
    exclusive lock; the source side needs a shared lock. When both
    specs name the same container, a single exclusive lock suffices.
    The list is returned in sorted-name order so concurrent invocations
    acquire locks in a consistent sequence (no theoretical deadlock).
    """
    src_name = container_from_spec(src_spec)
    dst_name = container_from_spec(dst_spec)
    if src_name and dst_name:
        if src_name == dst_name:
            return [ContainerLock(src_name, exclusive=True, command=command)]
        return [
            ContainerLock(name, exclusive=(name == dst_name), command=command)
            for name in sorted({src_name, dst_name})
        ]
    if dst_name:
        return [ContainerLock(dst_name, exclusive=True, command=command)]
    if src_name:
        return [ContainerLock(src_name, exclusive=False, command=command)]
    return []
