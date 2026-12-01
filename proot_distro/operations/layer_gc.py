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

# Architecture: The layers of a removed image are deleted only while
# nothing else uses the cache.
#
# `remove --image` used to unlink every layer the removed image listed
# and no other cached image did, holding the cache lock shared like any
# writer. "No cached image lists it" is not "nothing uses it": a build
# names its FROM image's layers, and the cached layers it replays, only
# in the image it stores last of all. Removing the base image while the
# build ran left it storing an image whose layers were gone -- one that
# `push`, `build --output` and an offline `install` could not use, and
# that no registry would give back. A fresh pull sharing a layer with the
# removed image was hit too, more mildly: its new entry named a blob that
# was no longer there.
#
# The rule now: a layer blob is unlinked only by a holder of the
# exclusive CacheLock (locking.py), which no install, build, push or
# image removal holds at the same time. A removal comes in two steps.
#
#   1. Under the shared lock, the image's manifest entries go -- the
#      image is gone from `list --image` at once -- and schedule()
#      records every layer they listed as a pending removal: one empty
#      file per blob in PENDING_REMOVAL_DIR, named as the blob is in
#      oci_layers. Created O_EXCL, so recording is no read-modify-write
#      and needs no lock of its own.
#   2. collect() takes the exclusive lock without waiting for it. Had --
#      and with busy_locks() seeing no command of an older version, which
#      does not take the cache lock -- it unlinks every pending blob no
#      cached image lists and drops the records. Not had, the records
#      stay and the caller says why.
#
# Whatever finds the cache free next finishes the job. install, build
# and push call collect_pending() once they have released their own
# shared lock; `remove --image` collects every earlier record with its
# own; the clear-cache sweeps collect them under the lock they already
# hold exclusively, and a full clear deletes them with everything else.
# Writers retry their shared lock for a moment (CACHE_WRITER_WAIT), so
# one starting while a collection runs is not refused for it.
#
# "Listed" means what it always meant to `remove --image`: named by a
# manifest entry that can be read. An entry too malformed to read is
# skipped, as the inventory skips it, so one planted file does not stop
# every removal; and the build index is no reference, so removing an
# image reclaims its layers even where a build step recorded them (the
# step runs again next time). The manifest *directory* being unreadable
# is different -- it hides every entry -- and puts the collection off.
#
# The records live in the cache, which is guest-writable on Termux. A
# record is only a request: the directory is reached by statedir's
# O_NOFOLLOW walk, a name counts only if a layer digest maps to it, it
# is looked up in oci_layers and nowhere else, and only a plain file
# that no readable entry lists is unlinked. All a planted record can get
# deleted is an unlisted blob, which its planter can unlink directly.

import errno
import os
import stat
from typing import NamedTuple

from proot_distro import dirfd, statedir
from proot_distro.constants import (
    LAYER_CACHE_DIR, MANIFEST_CACHE_DIR, PENDING_REMOVAL_DIR, PROGRAM_NAME,
)
from proot_distro.helpers.docker.cache import (
    layer_cache_name, referenced_blob_digests,
)
from proot_distro.locking import CacheLock, LockStateUnknown, busy_locks
from proot_distro.message import quote_error, quote_path
from proot_distro.operations.context import OperationContext
from proot_distro.progress import fmt_size

_PHASE = "remove-image"


class Collection(NamedTuple):
    """What one collection did.

    *ran* is False when the cache was not free; *reason* then says why,
    as a clause. *deleted* and *reclaimed* count the blobs unlinked and
    their bytes. *failed* is True when something could not be removed;
    each such failure was reported.
    """

    ran: bool
    deleted: int = 0
    reclaimed: int = 0
    failed: bool = False
    reason: str = ""


def layer_names(digests) -> set:
    """Map *digests* to their layer-cache file names, dropping bad ones.

    A digest too malformed to map names no file in the cache: every
    writer validates one before creating a blob under it.
    """
    names = set()
    for digest in digests:
        try:
            names.add(layer_cache_name(digest))
        except RuntimeError:
            continue
    return names


def _digest_of(name: str) -> str:
    """The digest a layer-cache file *name* stands for, or ''.

    The reverse of layer_cache_name(), checked by mapping forward again:
    the hex part cannot hold '_', so the last one is the separator, and
    any name that does not come back unchanged is not a layer's.
    """
    algorithm, sep, encoded = name.rpartition("_")
    if not sep:
        return ""
    digest = f"{algorithm}:{encoded}"
    try:
        return digest if layer_cache_name(digest) == name else ""
    except RuntimeError:
        return ""


def schedule(digests) -> bool:
    """Record a pending removal for every blob in *digests*.

    True when all of them are recorded (or need no record). Called with
    the cache lock held shared, so no collection runs meanwhile. A name
    already taken counts as recorded, whatever stands under it: the
    collection decides by the name alone.
    """
    names = layer_names(digests)
    if not names:
        return True
    try:
        dir_fd = statedir.open_state_dir(PENDING_REMOVAL_DIR, create=True)
    except OSError:
        return False
    complete = True
    try:
        for name in sorted(names):
            try:
                fd = dirfd.open_file_at(
                    dir_fd, name, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                )
            except FileExistsError:
                continue
            except OSError:
                complete = False
                continue
            os.close(fd)
    finally:
        os.close(dir_fd)
    return complete


def _open_pending():
    """PENDING_REMOVAL_DIR's descriptor, or None when it cannot be had.

    None covers "not there" as well as "not to be followed": a record
    that cannot be read is a removal put off, never a reason to delete.
    """
    try:
        return statedir.open_state_dir(PENDING_REMOVAL_DIR)
    except OSError:
        return None


def _recorded(pending_fd) -> list:
    """The names recorded under *pending_fd*, or [] when unreadable."""
    if pending_fd is None:
        return []
    try:
        return dirfd.listdir_at(pending_fd)
    except OSError:
        return []


def anything_pending() -> bool:
    """True when at least one removal is recorded. Takes no lock."""
    pending_fd = _open_pending()
    if pending_fd is None:
        return False
    try:
        return bool(_recorded(pending_fd))
    finally:
        os.close(pending_fd)


def _listed_names():
    """Layer-cache names a readable manifest entry lists, or None.

    None when the manifest directory itself cannot be read: that hides
    every entry, and an empty answer would say every blob is unlisted.
    An entry that cannot be read is skipped, as `list --image` skips it.
    """
    digests, unreadable = referenced_blob_digests()
    if MANIFEST_CACHE_DIR in unreadable:
        return None
    return layer_names(digests)


def unlisted(digests) -> tuple:
    """(count, bytes) of the blobs in *digests* no cached image lists.

    Only blobs present as plain files count. Read without a lock, for a
    message: what a collection would free if it ran now.
    """
    keep = _listed_names() or set()
    try:
        layer_fd = statedir.open_state_dir(LAYER_CACHE_DIR)
    except OSError:
        return 0, 0
    count = total = 0
    try:
        for name in sorted(layer_names(digests) - keep):
            try:
                st = dirfd.lstat_at(layer_fd, name)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode):
                count += 1
                total += st.st_size
    finally:
        os.close(layer_fd)
    return count, total


def _drop_record(pending_fd, name: str) -> None:
    """Remove the record *name*, whatever stands under it, quietly.

    Nothing but schedule() writes here, and it writes plain files, so a
    directory under a record's name was planted; it goes too if empty.
    """
    if pending_fd is None:
        return
    try:
        os.unlink(name, dir_fd=pending_fd)
        return
    except OSError as exc:
        if exc.errno not in (errno.EISDIR, errno.EPERM):
            return
    try:
        os.rmdir(name, dir_fd=pending_fd)
    except OSError:
        pass


def _remove_pending_dir() -> None:
    """Remove PENDING_REMOVAL_DIR if it is empty, quietly."""
    try:
        parent_fd, name = statedir.open_state_parent(PENDING_REMOVAL_DIR)
    except (OSError, ValueError):
        return
    try:
        os.rmdir(name, dir_fd=parent_fd)
    except OSError:
        pass
    finally:
        os.close(parent_fd)


def collect(
    context: OperationContext = None, *, command: str, names=(),
    errors: str = "error",
) -> Collection:
    """Delete the pending blobs no cached image lists, if the cache is free.

    *names* are layer-cache file names to consider besides the recorded
    ones: a caller's own, in case recording them failed. Never waits for
    the lock; a cache in use puts the whole collection off. *errors* is
    the kind ("error" or "warning") a blob that cannot be removed is
    reported as.
    """
    context = context if context is not None else OperationContext()
    lock = CacheLock(exclusive=True, command=command)
    if not lock.acquire():
        detail = lock.blocked_detail()
        if detail:
            return Collection(
                False, reason=f"the image cache cannot be locked: {detail}"
            )
        return Collection(False, reason=(
            f"another {PROGRAM_NAME} command is using the image "
            f"cache{lock.holder_hint()}"
        ))
    try:
        try:
            busy = busy_locks(ignore_own=True)
        except LockStateUnknown as exc:
            return Collection(False, reason=(
                f"the lock state at '{quote_path(str(exc))}' cannot be "
                f"read"
            ))
        if busy:
            return Collection(False, reason=(
                f"another {PROGRAM_NAME} command is running{busy[0][1]}"
            ))
        return collect_locked(context, names=names, errors=errors)
    finally:
        lock.release()


def collect_locked(
    context: OperationContext = None, *, names=(), errors: str = "error",
) -> Collection:
    """collect()'s work, for a caller holding the cache lock exclusively."""
    context = context if context is not None else OperationContext()
    report = context.warning if errors == "warning" else context.error
    pending_fd = _open_pending()
    try:
        recorded = set(_recorded(pending_fd))
        wanted = recorded | set(names)
        if not wanted:
            return Collection(True)
        keep = _listed_names()
        if keep is None:
            return Collection(
                False, reason="the cached image entries cannot be read",
            )
        try:
            layer_fd = statedir.open_state_dir(LAYER_CACHE_DIR)
        except FileNotFoundError:
            layer_fd = None
        except OSError as exc:
            # The records stay: nothing was looked at, so nothing is done.
            report(f"Cannot read the layer cache: {quote_error(exc)}",
                   phase=_PHASE)
            return Collection(True, failed=True)
        try:
            result = _unlink_unlisted(
                layer_fd, pending_fd, sorted(wanted), recorded, keep,
                context, report,
            )
        finally:
            if layer_fd is not None:
                os.close(layer_fd)
    finally:
        if pending_fd is not None:
            os.close(pending_fd)
    if recorded:
        _remove_pending_dir()
    return result


def _unlink_unlisted(layer_fd, pending_fd, names, recorded, keep,
                     context, report) -> Collection:
    """Unlink each unlisted plain blob in *names*; drop every record.

    A record goes whatever became of its blob -- deleted, listed again,
    already gone, or not deletable (reported once, and left to
    `clear-cache --orphan`) -- so a blob that cannot be removed does not
    bring a message with every later command.
    """
    deleted = reclaimed = 0
    failed = False
    for name in names:
        digest = _digest_of(name)
        if digest and name not in keep and layer_fd is not None:
            outcome = _unlink_blob(layer_fd, name, digest, context, report)
            if outcome is None:
                failed = True
            elif outcome >= 0:
                deleted += 1
                reclaimed += outcome
        if name in recorded:
            _drop_record(pending_fd, name)
    return Collection(True, deleted, reclaimed, failed)


def _unlink_blob(layer_fd, name, digest, context, report):
    """Unlink the plain file *name*. Its size; -1 when absent; None: failed.

    Anything that is not a plain file is left alone, as the sweep leaves
    it: nothing writes one here, and unlinking a symlink named after a
    blob is no business of a removal.
    """
    path = os.path.join(LAYER_CACHE_DIR, name)
    try:
        st = dirfd.lstat_at(layer_fd, name)
    except FileNotFoundError:
        return -1
    except OSError as exc:
        report(f"Cannot remove '{quote_path(path)}': {quote_error(exc)}",
               phase=_PHASE, resource=digest)
        return None
    if not stat.S_ISREG(st.st_mode):
        return -1
    try:
        os.unlink(name, dir_fd=layer_fd)
    except FileNotFoundError:
        return -1
    except OSError as exc:
        report(f"Cannot remove '{quote_path(path)}': {quote_error(exc)}",
               phase=_PHASE, resource=digest)
        return None
    if context.verbose:
        context.info(f"Removed: '{quote_path(path)}'",
                     phase=_PHASE, resource=digest)
    return st.st_size


def collect_pending(context: OperationContext = None, *,
                    command: str) -> None:
    """Finish earlier removals if any are pending and the cache is free.

    For install, build and push, once their own shared lock is released.
    Best effort: a cache in use, or anything going wrong, leaves the
    records for the next command and never fails the one calling, whose
    work is done. Speaks only when it deleted something, and reports a
    blob it could not remove as a warning.

    A Ctrl-C here -- or an API cancellation, which arrives as SIGINT --
    stops the collection and nothing else: the operation it follows has
    committed, and the API reports a worker that finished its work as
    finished. What was not collected stays recorded; a blob unlinked
    before its record was dropped is simply gone by the next attempt.
    """
    context = context if context is not None else OperationContext()
    try:
        if not anything_pending():
            return
        result = collect(context, command=command, errors="warning")
    except (OSError, RuntimeError, ValueError, KeyboardInterrupt):
        return
    announce(context, result)


def announce(context: OperationContext, result: Collection) -> None:
    """Say what a collection finishing earlier removals deleted, if any."""
    if result.deleted:
        context.info(
            f"Deleted {result.deleted} layer(s) of removed images "
            f"({fmt_size(result.reclaimed)}).",
            phase=_PHASE,
        )


__all__ = (
    "Collection", "announce", "anything_pending", "collect",
    "collect_locked", "collect_pending", "layer_names", "schedule",
    "unlisted",
)
