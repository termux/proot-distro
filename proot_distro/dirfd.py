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

# Architecture: openat(2)-based filesystem access. Born for `copy` and
# `sync`, it is now the layer under every command that touches container,
# image or cache content: the state-directory walk (statedir.py), atomic
# writes, locks, sessions, `backup`, `remove`, layer extraction and the
# build engine all build on it.
#
# Every helper here names a file as (directory fd, entry name) instead of
# as a path, and opens directories with O_NOFOLLOW. Path-based walking
# cannot be made safe against a hostile container: a path is resolved
# once and used later, and in between a process inside the container can
# replace a component with a symlink so the operation lands on the host.
# paths.pin_path() closes that window for the two endpoints; carrying fds
# closes it for everything below them, because an fd refers to an inode
# rather than to a name, and a descent that meets a symlink fails instead
# of following it.
#
# Note that Linux reports O_NOFOLLOW|O_DIRECTORY on a symlink as ENOTDIR,
# not ELOOP, so REFUSED covers both.
#
# Three rules here are easy to break by accident, because in each case the
# obvious call looks fd-based but is not proof against a planted entry:
#
#   - chmod. Linux has no AT_SYMLINK_NOFOLLOW for fchmodat(2), so naming an
#     entry in os.chmod() hands the mode change to whatever a symlink
#     planted since the lstat points at — a host file. Every chmod below
#     therefore goes through _chmod_fd() on a descriptor that an
#     O_NOFOLLOW open has already validated.
#   - O_NOFOLLOW refuses a symlink but says nothing about a named pipe, and
#     opening one waits for a peer that a hostile container never has to
#     provide. Regular-file endpoints are opened with open_regular_at(),
#     which adds O_NONBLOCK so the open returns and then refuses every type
#     but a regular file.
#   - A hardlink is not a link at all as far as openat() is concerned: it is
#     the file, under a second name, and nothing distinguishes one a guest
#     made to a host file from an ordinary rootfs entry. Writing through a
#     name can therefore always land outside the container, so every write
#     creates a *new* inode instead — open_new_at() is O_EXCL, and a
#     destination that may already exist is renamed into place.
#
# The tree walks keep their directories on an explicit stack rather than
# in recursion, and Levels (below) parks the shallow ones, so the number
# of fds open at any moment depends on neither the depth of the tree nor
# its size.

import errno
import os
import shutil
import stat

# Directories are opened readable because scandir() needs it; O_PATH is
# not enough. A directory that cannot be opened this way (execute-only)
# surfaces as PermissionError, which callers report and skip.
_O_RD_DIR = os.O_RDONLY | os.O_DIRECTORY

# O_PATH opens an entry whatever its permission bits say, which is what
# lets chmod_at() relax a file or directory it cannot otherwise open. Such
# an fd cannot be read or fchmod'ed, only pointed at (see _chmod_fd).
_O_PATH_ANY = getattr(os, "O_PATH", 0) or os.O_RDONLY
_O_PATH_DIR = _O_PATH_ANY | os.O_DIRECTORY

# openat() declining to follow a symlink reports one of these.
REFUSED = frozenset((errno.ELOOP, errno.ENOTDIR))

# Suffix for the sibling file a replacing copy writes before renaming it
# into place. `sync` has its own (.~pd_sync) so a leftover says which pass
# left it behind.
TMP_SUFFIX = ".~pd_copy"

# Longest single path component Linux accepts, in bytes.
NAME_MAX = 255

_BUFSIZE = 256 * 1024

# Compared against, never written: see _copy_skipping_zeros.
_ZERO_CHUNK = bytes(_BUFSIZE)

# A file split into more data extents than this is not worth mapping one
# lseek pair at a time; the zero scan covers it in one pass.
_MAX_EXTENTS = 1 << 20


def is_refusal(exc: OSError) -> bool:
    """True when *exc* is openat() refusing to follow a symlink."""
    return exc.errno in REFUSED


def temp_name(name: str, suffix: str) -> str:
    """*name* with *suffix* appended, trimmed to fit in one component.

    A name is already at the filesystem's limit as often as not — 255
    bytes is a lot of characters but not an unreachable number for a
    cache key, a mangled build artefact or an encrypted filename — and
    appending nine more bytes to one turns the write into ENAMETOOLONG.
    Trimming the stem instead keeps a temp file that fits next to any
    entry the source can hold, whatever its name.

    The trim is done on the encoded bytes, since NAME_MAX counts those,
    and a multi-byte character cut in half comes back through
    os.fsdecode() as surrogates that re-encode to exactly the bytes it
    was cut to. Uniqueness costs nothing here: entries are written one
    at a time, and the temp file is renamed into place before the next
    one is opened.
    """
    room = NAME_MAX - len(os.fsencode(suffix))
    encoded = os.fsencode(name)
    if len(encoded) <= room:
        return name + suffix
    return os.fsdecode(encoded[:room]) + suffix


# ---------------------------------------------------------------------------
# Opening
# ---------------------------------------------------------------------------

def opendir(path: str) -> int:
    """Open *path* as a directory fd."""
    return os.open(path, _O_RD_DIR)


def opendir_at(dir_fd: int, name: str) -> int:
    """Open subdirectory *name* under dir_fd, refusing a symlink."""
    return os.open(name, _O_RD_DIR | os.O_NOFOLLOW, dir_fd=dir_fd)


def reopen(dir_fd: int, name: str = "") -> int:
    """Return a readable directory fd for *name* under dir_fd.

    With no name, re-opens the directory dir_fd itself refers to. That
    is how a pin taken with O_PATH (which cannot be scanned) is turned
    into something this module can walk, without going through /proc.
    """
    if name:
        return opendir_at(dir_fd, name)
    return os.open(os.curdir, _O_RD_DIR, dir_fd=dir_fd)


def open_file_at(dir_fd: int, name: str, flags: int, mode: int = 0o644) -> int:
    """Open the file *name* under dir_fd, never following a symlink."""
    return os.open(name, flags | os.O_NOFOLLOW, mode, dir_fd=dir_fd)


def open_regular_at(dir_fd: int, name: str, flags: int, mode: int = 0o644):
    """Open *name* under dir_fd as a regular file. Returns (fd, stat).

    O_NOFOLLOW alone is not enough for an endpoint a container can prepare.
    It keeps a planted symlink from being followed but says nothing about a
    named pipe, and opening one blocks until a peer appears — a peer a
    hostile guest simply never provides, which hangs the command for as long
    as the user leaves it running. O_NONBLOCK makes that open return instead
    (with ENXIO for a write to a readerless pipe), and the fstat that follows
    refuses every remaining type, so a device, a socket, or a pipe that does
    have a reader attached cannot be read or written either.

    The flag has no effect on a regular file, which is all that gets past
    here, so it is left set rather than cleared again.
    """
    fd = open_file_at(dir_fd, name, flags | os.O_NONBLOCK, mode)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file", name)
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def open_new_at(dir_fd: int, name: str, mode: int = 0o644, *,
                readable: bool = False):
    """Create *name* under dir_fd as a brand-new file. Returns (fd, stat).

    O_EXCL, so no entry already carrying the name is ever written *through*.
    That is the one thing O_NOFOLLOW cannot give: a hardlink is
    indistinguishable from an ordinary file, and a guest that links a host
    file into its own rootfs under the name a transfer is about to write
    leaves nothing to refuse — an O_TRUNC write lands on the host's inode
    and rewrites it. Creating a fresh inode instead keeps every write inside
    the directory the caller pinned.

    A leftover from an interrupted run is unlinked and the create retried
    once. Unlinking removes the *name*; whatever else the inode is linked
    from keeps its content, which is exactly the point.

    *readable* opens O_RDWR instead of O_WRONLY, for a writer that has to
    read its own bytes back through the same descriptor — a layer blob
    whose content is handed straight to the extractor, where re-opening
    the name would be the very step the descriptor exists to avoid.
    """
    access = os.O_RDWR if readable else os.O_WRONLY
    flags = access | os.O_CREAT | os.O_EXCL
    try:
        return open_regular_at(dir_fd, name, flags, mode)
    except FileExistsError:
        os.unlink(name, dir_fd=dir_fd)
        return open_regular_at(dir_fd, name, flags, mode)


def makedirs_under(root: str, parts, mode: int = None):
    """Create the directory *parts* names under *root*. Path, or None.

    Every level is made with mkdirat off the descriptor of the level above
    and reopened with O_NOFOLLOW, so a component that is a symlink is
    refused instead of followed. os.makedirs() addresses each level by its
    path, so a link the image shipped -- or a guest planted -- sends the
    whole tree wherever it points, and the mode applied afterwards goes
    with it. That matters here because these directories are made on the
    *host* side, before proot is exec'd, so nothing confines the write.

    None means the directory could not be made inside *root*: a component
    is a symlink or is not a directory, or the mkdir itself failed.
    Callers treat that as "do not use this path" rather than falling back
    to the name, since one that could not be validated is not one to hand
    to proot as a bind source.

    *mode* is applied to the leaf through its descriptor, never through
    its name -- Linux has no AT_SYMLINK_NOFOLLOW for fchmodat(2), so a
    named chmod is the very hole this is closing.

    The name still has to be resolved once more by proot itself when it
    binds it, so a session running against the same container can in
    principle re-point a component in between. That window cannot be shut
    from here; what this removes is the persistent case, where the image
    ships the link or a guest leaves one behind between sessions.
    """
    fd = opendir_under(root, parts, create=True, mode=mode)
    if fd is None:
        return None
    os.close(fd)
    return os.path.join(root, *parts)


def makedirs_at(dir_fd: int, root: str, parts, mode: int = None):
    """makedirs_under() starting from a descriptor the caller holds.

    Same walk, same refusals, same mode-through-the-descriptor; the
    difference is where it starts. A caller that has pinned the root --
    login holding the rootfs it is about to hand proot, say -- keeps
    that guarantee only by descending from the descriptor, since going
    back to the path re-resolves the very components the pin settled.

    The answer is still a *path*, composed from *root*, because that is
    what the callers need it for: a bind source, or PROOT_L2S_DIR. proot
    resolves that name itself when it mounts it, which no descriptor
    here can change. What the walk buys is the half that is ours: the
    directory is created, and its mode applied, under the inode the
    caller pinned rather than under whatever the name leads to now.

    None means the directory could not be made inside the pinned root,
    which callers treat as "do not use this path" -- see
    makedirs_under(), whose contract this shares.
    """
    try:
        fd = descend_at(dir_fd, parts, create=True, mode=mode)
    except OSError:
        return None
    os.close(fd)
    return os.path.join(root, *parts)


def opendir_under(root: str, parts, *, create: bool = False,
                  mode: int = None):
    """Open the directory *parts* names under *root*. Descriptor, or None.

    The descriptor form of makedirs_under(), and the walk both of them
    are: each level is opened O_NOFOLLOW off the descriptor of the level
    above, so a component that is a symlink is refused rather than
    followed. What comes back names the *inode* the walk validated, so a
    caller that keeps addressing entries as (dir_fd, name) is proof
    against the directory being re-pointed afterwards -- which is why
    every user of the program's own state directories (locks, sessions,
    a container's sysdata) holds one of these instead of a path. Those
    directories live under $TERMUX_PREFIX on Termux, bound read-write
    into every non-isolated container, so their components are guest
    content the same way a rootfs's are.

    With create=True the missing levels are made on the way down;
    without it a missing level is simply a refusal. None means the
    directory is not reachable inside *root*: a component is a symlink
    or is not a directory, is missing (create=False), or the mkdir
    failed. *mode* is applied to the leaf through its descriptor.

    The caller owns the returned descriptor and must close it.
    """
    try:
        root_fd = opendir(root)
    except OSError:
        return None
    try:
        return descend_at(root_fd, parts, create=create, mode=mode)
    except OSError:
        return None
    finally:
        os.close(root_fd)


def descend_at(dir_fd: int, parts, *, create: bool = False,
               mode: int = None) -> int:
    """Open the directory *parts* names under dir_fd. Descriptor, or raises.

    The walk opendir_under() performs, starting from a descriptor the
    caller already holds rather than from a path. A caller that has
    pinned a directory -- a container's own directory, a rootfs -- keeps
    the guarantee that pin gives it only by descending from the
    descriptor: going back to the path re-resolves every component above,
    which is the part that was validated in the first place.

    Each level is opened O_NOFOLLOW off the level above, so a component
    that is a symlink (ELOOP, or ENOTDIR for O_NOFOLLOW|O_DIRECTORY on
    Linux) or a plain file raises rather than being followed. A missing
    level raises FileNotFoundError unless create=True, which makes it
    with mkdirat off the same validated descriptor. *mode* is applied to
    the leaf through its descriptor.

    dir_fd itself is left open; with no parts the answer is a fresh
    descriptor on the same directory, so the caller owns and closes what
    comes back either way.
    """
    fd = None
    try:
        for part in parts:
            src = dir_fd if fd is None else fd
            try:
                nxt = opendir_at(src, part)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o777, dir_fd=src)
                except FileExistsError:
                    pass            # lost a race with another writer
                nxt = opendir_at(src, part)
            if fd is not None:
                os.close(fd)
            fd = nxt
        if fd is None:
            fd = reopen(dir_fd)
        if mode is not None:
            _chmod_fd(fd, mode)
        opened, fd = fd, None
        return opened
    finally:
        if fd is not None:
            os.close(fd)


def unlink_quietly(dir_fd: int, name: str) -> None:
    """Remove *name* under dir_fd, ignoring failure — for temp-file cleanup."""
    try:
        os.unlink(name, dir_fd=dir_fd)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Inspecting
# ---------------------------------------------------------------------------

def listdir_at(dir_fd: int) -> list:
    """Return the sorted entry names of the directory dir_fd refers to."""
    with os.scandir(dir_fd) as it:
        return sorted(entry.name for entry in it)


def lstat_at(dir_fd: int, name: str):
    """stat *name* under dir_fd without following a final symlink."""
    return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)


def exists_at(dir_fd: int, name: str) -> bool:
    """True when *name* exists under dir_fd, symlinks included."""
    try:
        lstat_at(dir_fd, name)
        return True
    except OSError:
        return False


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------

def _copy_xattrs(src_fd: int, dst_fd: int) -> None:
    if not hasattr(os, "listxattr"):
        return
    try:
        names = os.listxattr(src_fd)
    except OSError:
        return
    for name in names:
        try:
            os.setxattr(dst_fd, name, os.getxattr(src_fd, name))
        except OSError:
            pass


def copy_metadata(src_fd: int, dst_fd: int, src_st=None) -> None:
    """Apply src's mode, timestamps and xattrs to the open dst fd.

    This is shutil.copystat() expressed against file descriptors, so no
    path — and therefore no symlink — is involved.
    """
    if src_st is None:
        src_st = os.fstat(src_fd)
    try:
        os.fchmod(dst_fd, stat.S_IMODE(src_st.st_mode))
    except OSError:
        pass
    try:
        os.utime(dst_fd, ns=(src_st.st_atime_ns, src_st.st_mtime_ns))
    except OSError:
        pass
    _copy_xattrs(src_fd, dst_fd)


def set_times_at(dir_fd: int, name: str, src_st) -> None:
    """Apply src_st's timestamps to *name* without following a symlink."""
    try:
        os.utime(name, ns=(src_st.st_atime_ns, src_st.st_mtime_ns),
                 dir_fd=dir_fd, follow_symlinks=False)
    except (OSError, NotImplementedError):
        pass


def _chmod_fd(fd: int, mode: int) -> bool:
    """Set *mode* on the inode *fd* refers to. True when it took.

    fchmod() covers an ordinary descriptor but fails with EBADF on an
    O_PATH one — and O_PATH is what paths.pin_path() hands out, so every
    chmod aimed at a copy or sync *endpoint* used to be silently swallowed
    by the caller's `except OSError`. The fallback names the same descriptor
    through /proc, which works whatever the flags and whatever the
    directory's own permission bits are.

    Both forms name a descriptor rather than a path, so neither can be
    redirected by a symlink appearing under the entry's name.
    """
    try:
        os.fchmod(fd, mode)
        return True
    except OSError:
        pass
    try:
        os.chmod(f"/proc/self/fd/{fd}", mode)
        return True
    except OSError:
        return False


def make_writable(dir_fd: int) -> None:
    """Add u+rwx to the directory dir_fd refers to, best effort."""
    try:
        st = os.fstat(dir_fd)
    except OSError:
        return
    _chmod_fd(dir_fd, stat.S_IMODE(st.st_mode) | stat.S_IRWXU)


def chmod_at(dir_fd: int, name: str, mode: int, *,
             only_dir: bool = False, single_link: bool = False) -> bool:
    """Set *mode* on *name* under dir_fd, best effort, never following a link.

    The mode is applied to a descriptor, never to the name: os.chmod() on
    the name follows a symlink (Linux has no AT_SYMLINK_NOFOLLOW for
    fchmodat), so an entry the caller lstat'ed as a file or a directory and
    that a guest then replaced with a link would have its target chmod'ed —
    an arbitrary host file, with bits the guest chose by picking the mode of
    what it planted. Opening O_PATH|O_NOFOLLOW instead refuses the link
    outright and needs no permission on the entry itself, which is usually
    the whole reason this is reached.

    O_PATH says nothing about the file *type*, so a caller that has already
    decided the entry is a directory passes only_dir=True to have the open
    refuse anything else as well.

    A hardlink is still the file itself under a second name and cannot be
    told from an ordinary entry, so this reaches whatever inode the guest
    linked in. That is not something a descriptor can fix; writes avoid it
    by creating a new inode (see open_new_at), and a caller that would
    rather not relax an inode it did not create passes single_link=True,
    which refuses an entry carrying more than one link -- the state a
    planted hardlink to a host file is in, and one nothing else about the
    entry shows. The count is taken from the descriptor just opened, not
    from an lstat of the name, so a link made after the caller looked is
    refused too.

    Returns True when the mode was applied.
    """
    flags = (_O_PATH_DIR if only_dir else _O_PATH_ANY) | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        if single_link:
            try:
                st = os.fstat(fd)
            except OSError:
                return False
            if not stat.S_ISDIR(st.st_mode) and st.st_nlink != 1:
                return False
        return _chmod_fd(fd, mode)
    finally:
        os.close(fd)


def _make_readable_at(dir_fd: int, name: str, mode: int) -> None:
    """Add u+rwx to the directory *name* under dir_fd, best effort."""
    chmod_at(dir_fd, name, mode, only_dir=True)


# ---------------------------------------------------------------------------
# Copying
# ---------------------------------------------------------------------------

def _looks_sparse(st) -> bool:
    """True when *st* describes a file stored in fewer blocks than its size.

    st_blocks counts 512-byte units whatever the filesystem's own block
    size is. A compressing filesystem reports fewer blocks for a file with
    no holes at all, which only costs the scan below — the copy is correct
    either way.
    """
    return st.st_blocks * 512 < st.st_size


def _write_all(fd: int, data, offset: int) -> None:
    """pwrite *data* at *offset*, which may take more than one call."""
    written = 0
    while written < len(data):
        written += os.pwrite(fd, data[written:], offset + written)


def _data_extents(fd: int, size: int):
    """Ask the filesystem where the file's data is. None when it will not say.

    SEEK_DATA / SEEK_HOLE give the hole map exactly, which reading cannot:
    a hole shorter than the copy buffer, or one not aligned to it, is
    indistinguishable from written zeros once it has been read. Not every
    filesystem implements them — some fail outright, and the generic
    kernel fallback answers "it is all data" — so the result is checked
    against the file's length by the caller before it is trusted.
    """
    if not hasattr(os, "SEEK_DATA") or not hasattr(os, "SEEK_HOLE"):
        return None
    extents = []
    offset = 0
    try:
        while offset < size:
            try:
                start = os.lseek(fd, offset, os.SEEK_DATA)
            except OSError as exc:
                if exc.errno == errno.ENXIO:
                    break       # no data at or after here: hole to the end
                return None
            if start >= size:
                break
            end = os.lseek(fd, start, os.SEEK_HOLE)
            if end <= start:
                return None     # no progress; do not trust the answer
            extents.append((start, min(end, size)))
            offset = end
            if len(extents) > _MAX_EXTENTS:
                return None     # pathological fragmentation; just scan
    except OSError:
        return None
    finally:
        os.lseek(fd, 0, os.SEEK_SET)
    return extents


def _copy_extents(src_fd: int, dst_fd: int, extents, size: int) -> None:
    """Copy the ranges holding data, leaving the rest of the file a hole."""
    for start, end in extents:
        pos = start
        while pos < end:
            chunk = os.pread(src_fd, min(_BUFSIZE, end - pos), pos)
            if not chunk:
                break           # truncated under us; stop at what is there
            _write_all(dst_fd, chunk, pos)
            pos += len(chunk)
    # Nothing was written past the last extent, so a file ending in a hole
    # needs its length set explicitly.
    os.ftruncate(dst_fd, size)


def _copy_skipping_zeros(src_fd: int, dst_fd: int) -> None:
    """Copy a file, leaving a hole wherever a whole buffer reads back zero.

    The fallback for a filesystem that will not report its hole map. It
    can only find a hole as big as the copy buffer and aligned to it, so
    the result is a file that is sparse but not identically so — the
    content is exact either way, which is what matters.
    """
    pos = 0
    while True:
        chunk = os.pread(src_fd, _BUFSIZE, pos)
        if not chunk:
            break
        # A full-size chunk is compared whole (one memcmp, stopping at the
        # first non-zero byte); a short tail is counted instead.
        if len(chunk) == _BUFSIZE:
            hole = chunk == _ZERO_CHUNK
        else:
            hole = chunk.count(b"\0") == len(chunk)
        if not hole:
            _write_all(dst_fd, chunk, pos)
        pos += len(chunk)
    os.ftruncate(dst_fd, pos)


def copy_data(src_fd: int, dst_fd: int, src_st=None) -> None:
    """Copy the contents of one open file to another.

    Pass *src_st* to have a sparsely stored source copied hole for hole,
    so the destination takes the space the source actually occupied.
    Without this a rootfs's /var/log/lastlog — sparse, and nominally
    enormous because its length follows the highest uid on the system —
    was materialised in full, which on a phone can be the difference
    between a copy that fits and one that fills the device.

    The hole map is taken from the filesystem when it will give one, and
    the extents are only believed when they account for less than the
    file's length: a filesystem with no support answers "it is all data",
    which is indistinguishable from a file that really is, and falling
    through to _copy_skipping_zeros costs a read either way.
    """
    if src_st is not None and _looks_sparse(src_st):
        size = src_st.st_size
        extents = _data_extents(src_fd, size)
        if extents is not None and sum(e - s for s, e in extents) < size:
            _copy_extents(src_fd, dst_fd, extents, size)
        else:
            _copy_skipping_zeros(src_fd, dst_fd)
        return
    with open(src_fd, "rb", closefd=False) as fin, \
            open(dst_fd, "wb", closefd=False) as fout:
        shutil.copyfileobj(fin, fout, _BUFSIZE)


def copy_file_at(src_dir_fd: int, src_name: str,
                 dst_dir_fd: int, dst_name: str, *,
                 replace: bool = False) -> None:
    """Copy one regular file between two pinned directories.

    Both ends go through open_regular_at(), so neither a symlink nor a pipe
    planted at either name is followed, written through, or waited on, and
    the destination is always a new inode (see open_new_at) so neither is a
    hardlink.

    Mode and times are the open source descriptor's, never a stat the
    caller took of the name beforehand. Every caller has one — the walk
    decides what an entry *is* by lstat — but that is a moment earlier,
    and a file replaced in between had its new content written out under
    the old entry's mode: swapped from 0644 to 0600, it arrived readable
    by everyone. What is stamped on the copy has to describe the inode
    whose bytes went into it.

    Pass replace=True when the destination may already exist — a copy onto
    a named file. The content then goes to a sibling temp file that is
    renamed into place, which also makes the write atomic: an interrupted
    copy leaves the old file rather than a truncated one. The cost is that a
    hardlinked destination loses its link, the unavoidable price of not
    being able to tell a guest's planted link from a legitimate one.

    A destination that is anything *but* a regular file is refused rather
    than replaced. The rename could not have followed it either, so this is
    for the message and for declining to win a race quietly: the resolve
    already followed whatever link stood there, so one standing there now
    was planted since, and a pipe or a device is not something a copy has
    any business overwriting without saying so.

    Without replace the create is plain O_EXCL, which is all a fresh tree
    needs: every directory copy_tree_at made itself is empty, so nothing
    can legitimately be there. Merging into a tree that already exists
    passes replace=True, since there quite legitimately can be.
    """
    sfd, sfd_st = open_regular_at(src_dir_fd, src_name, os.O_RDONLY)
    try:
        if replace:
            try:
                dst_st = lstat_at(dst_dir_fd, dst_name)
            except OSError:
                dst_st = None
            if dst_st is not None and not stat.S_ISREG(dst_st.st_mode):
                raise OSError(errno.EEXIST,
                              "destination exists and is not a regular file",
                              dst_name)
        name = temp_name(dst_name, TMP_SUFFIX) if replace else dst_name
        try:
            dfd, _ = open_new_at(dst_dir_fd, name,
                                 stat.S_IMODE(sfd_st.st_mode))
            try:
                copy_data(sfd, dfd, sfd_st)
                copy_metadata(sfd, dfd, sfd_st)
            finally:
                os.close(dfd)
            if replace:
                os.replace(name, dst_name,
                           src_dir_fd=dst_dir_fd, dst_dir_fd=dst_dir_fd)
        except BaseException:
            if replace:
                unlink_quietly(dst_dir_fd, name)
            raise
    finally:
        os.close(sfd)


def copy_symlink_at(src_dir_fd: int, src_name: str,
                    dst_dir_fd: int, dst_name: str, src_st=None, *,
                    replace: bool = False) -> None:
    """Recreate a symlink at the destination, target verbatim.

    Pass replace=True when the destination name may already be taken —
    symlink(2) has no O_TRUNC and would only report EEXIST. The old name is
    unlinked first, which removes a *name* and never writes through what it
    held, so a hardlink to a file outside the container is not touched
    either. A directory standing there is left for the unlink to refuse,
    since emptying one is not this call's decision to make.
    """
    target = os.readlink(src_name, dir_fd=src_dir_fd)
    if replace:
        try:
            os.symlink(target, dst_name, dir_fd=dst_dir_fd)
        except FileExistsError:
            os.unlink(dst_name, dir_fd=dst_dir_fd)
            os.symlink(target, dst_name, dir_fd=dst_dir_fd)
    else:
        os.symlink(target, dst_name, dir_fd=dst_dir_fd)
    if src_st is not None:
        set_times_at(dst_dir_fd, dst_name, src_st)


def close_frames(stack) -> None:
    """Close the fds an interrupted walk still holds, ignoring failures.

    Every walk that carries directories on an explicit stack — here and in
    `sync` — lays its frames out the same way: the first two slots are the
    level's descriptors (the second None for a walk that needs only one),
    and the last is an `owned` flag, True for a level the walk opened for
    itself and False for the caller's fds, which stay open. A frame is
    pushed before its second descriptor is filled in, so that slot may
    still be None when an error lands between the two opens.
    """
    for frame in stack:
        if not frame[-1]:
            continue
        for fd in (frame[1], frame[0]):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass


# How many levels of a walk keep their descriptors open at once. Deeper
# ancestors are parked -- closed, and reopened through ".." as the walk
# unwinds -- so the fds a walk holds stop being the depth of the tree.
#
# That mattered because how deep a tree goes is guest or image content
# like everything else in one, and a few thousand levels take a second to
# create. An EMFILE partway down is not a walk that can finish, and every
# one of these answered a different way, none of them well: `backup` left
# the deepest members out of the archive without a word, a build's layer
# came out missing whatever was below the limit, `clear-cache` reported
# the space it had *not* reclaimed, and `remove` could not delete the
# container at all. The soft limit is 1024 on Android and on most
# distributions, so the tree needed is an ordinary one.
#
# Sixty-four is far past any real tree -- a rootfs is a dozen or so
# levels -- so nothing ordinary ever parks a level, and a walk that does
# pays one openat and one fstat for each level it later climbs back up.
MAX_OPEN_LEVELS = 64


def _dir_key(fd: int):
    """(device, inode) of the directory *fd* refers to."""
    st = os.fstat(fd)
    return (st.st_dev, st.st_ino)


class Levels:
    """The directory levels of one walk, holding a bounded number of fds.

    A walk keeps its frames in the layout close_frames() describes and
    reads only the top of the stack, so every level between the root and
    the deepest few is holding a descriptor open for nothing but the
    moment the walk climbs back through it. Past MAX_OPEN_LEVELS live
    levels the shallowest is *parked*: its descriptors are closed and its
    identity kept, and it is reopened when the walk pops back down to it.

    Reopening is `openat(child, "..")`, which the kernel answers from the
    directory's own parent link rather than by resolving a name, so
    nothing a guest plants can redirect it -- but a directory it *moves*
    has a different parent, and a walk that followed one would leave the
    tree it was pointed at. Every level is therefore checked against the
    (device, inode) taken when it was parked, and one that does not match
    raises ESTALE rather than being walked.

    The top two levels are never parked: a walk that abandons a
    half-pushed frame resumes on the one below it, with no descendant
    left to reopen it through.

    Frames are the caller's own lists and are mutated in place, so
    close_frames() still unwinds an interrupted walk: a parked level
    carries None in both descriptor slots and has nothing left to close.
    """

    __slots__ = ("stack", "_budget", "_keys", "_low")

    def __init__(self, stack, budget: int = None):
        self.stack = stack
        self._budget = MAX_OPEN_LEVELS if budget is None else budget
        # Per frame: None while it holds its own descriptors, or the
        # (key0, key1) it was parked with.
        self._keys = [None] * len(stack)
        # Index of the shallowest level that still holds descriptors.
        # Level 0 is the caller's and is never parked.
        self._low = 1

    def push(self, frame) -> None:
        """Add a level, parking the shallowest ones beyond the budget."""
        self.stack.append(frame)
        self._keys.append(None)
        limit = len(self.stack) - 2
        while len(self.stack) - self._low > self._budget and self._low < limit:
            if not self._park(self._low):
                break               # parked levels stay a prefix
            self._low += 1

    def pop(self):
        """Remove the top level, reviving the one below it. Returns it.

        The revived descriptors come through the popped level's own, so
        this must be called while it still holds them -- before the walk
        does whatever it does with the level on the way out and closes
        them.
        """
        frame = self.stack.pop()
        self._keys.pop()
        if self.stack:
            keys = self._keys[-1]
            if keys is not None:
                _revive_level(self.stack[-1], keys, frame)
                self._keys[-1] = None
                self._low = len(self.stack) - 1
        return frame

    def truncate(self, depth: int) -> None:
        """Drop the levels from *depth* up, closing what they hold.

        For a walk that abandons a level it had only half opened. The
        level below is live by construction -- see the class docstring --
        so nothing has to be revived through the frames being dropped.
        """
        close_frames(self.stack[depth:])
        del self.stack[depth:]
        del self._keys[depth:]

    def _park(self, index: int) -> bool:
        """Close a level's descriptors, keeping what it takes to reopen them.

        Both identities are taken before either descriptor is closed, so a
        level that cannot answer for itself is simply left as it was
        rather than half parked -- which would leave the walk holding one
        descriptor of a level it can no longer reopen.
        """
        frame = self.stack[index]
        keys = []
        for slot in (0, 1):
            fd = frame[slot]
            if fd is None:
                keys.append(None)
                continue
            try:
                keys.append(_dir_key(fd))
            except OSError:
                return False
        for slot in (0, 1):
            fd = frame[slot]
            if fd is None:
                continue
            frame[slot] = None
            try:
                os.close(fd)
            except OSError:
                pass
        self._keys[index] = tuple(keys)
        return True


def _revive_level(frame, keys, child) -> None:
    """Reopen a parked level's descriptors through *child*'s."""
    for slot in (0, 1):
        key = keys[slot]
        if key is None:
            continue
        below = child[slot]
        if below is None:
            raise OSError(errno.ESTALE,
                          "the level below was closed before this one")
        up = os.open(os.pardir, _O_RD_DIR | os.O_NOFOLLOW, dir_fd=below)
        try:
            if _dir_key(up) != key:
                raise OSError(
                    errno.ESTALE,
                    "a directory was moved while the walk was inside it",
                )
        except BaseException:
            try:
                os.close(up)
            except OSError:
                pass
            raise
        frame[slot] = up


def count_tree_at(dir_fd: int, *, removing: bool = False) -> int:
    """Count the files, symlinks and special entries under dir_fd.

    A cheap first pass so a copy can show progress against a total, the
    way `sync` does. Directories are descended into but not counted:
    copy_tree_at reports an entry once it has *written* one, which for a
    directory is only true after its contents are in, so counting them
    would leave the bar short of the end by the number of directories.
    Anything unreadable counts as nothing and is left for the copy itself
    to report — this is the denominator, not the work.

    With *removing* it is the denominator of rmtree_at(force=True), which
    differs on both points: a directory is reported too, once it is gone,
    and one that cannot be opened is made readable and emptied, so that is
    done here already. Only for a tree about to be removed, then (see
    count_removal_at).
    """
    total = 0
    # Frame layout: [fd, None, pending names, owned].
    stack = [[dir_fd, None, None, False]]
    levels = Levels(stack)
    try:
        while stack:
            frame = stack[-1]
            fd, _, pending, owned = frame
            if pending is None:
                try:
                    pending = frame[2] = listdir_at(fd)
                except OSError:
                    pending = frame[2] = []
            if not pending:
                levels.pop()
                if owned:
                    os.close(fd)
                continue
            name = pending.pop()
            sub = None
            try:
                st = lstat_at(fd, name)
                if stat.S_ISDIR(st.st_mode):
                    sub = (_opendir_for_removal(fd, name, st, True)
                           if removing else opendir_at(fd, name))
            except OSError:
                pass
            if sub is None or removing:
                total += 1
            if sub is not None:
                levels.push([sub, None, None, True])
    except BaseException:
        close_frames(stack)
        raise
    return total


def copy_tree_at(src_dir_fd: int, dst_dir_fd: int, *, rel: str = "",
                 merge: bool = False,
                 on_entry=None, on_skip=None, on_error=None) -> None:
    """Recursively copy the contents of one directory into another.

    Mirrors shutil.copytree(symlinks=True): symlinks are recreated as
    symlinks and never descended into, and modes and timestamps are
    preserved. Unlike copytree, a device/FIFO/socket is reported to
    on_skip and left out rather than aborting the whole transfer — the
    same choice `backup` and `sync` already make.

    With merge=True an entry the destination already holds is written over
    rather than refused, which is what `cp -a` does and what a second run
    of the same copy needs: a directory already there is descended into
    instead of ending the entry on mkdir's EEXIST, a file is replaced
    through the temp-and-rename path (see copy_file_at), and a symlink is
    unlinked and recreated. A destination whose *type* disagrees with the
    source's is still refused and reported, as cp refuses to overwrite a
    directory with a file or the reverse. Without merge every create is
    exclusive, which is what a move's cross-device fallback wants:
    rename(2) would not have overwritten a populated directory either.

    on_entry(rel_path) is called for each file and symlink written.

    on_error(rel_path, exc) is called for an entry that could not be
    copied, which is then stepped over: one unreadable file or directory
    in a tree must not end the transfer, since the point of the command
    is usually to save what *can* be saved. That is `cp -r`'s behaviour
    (and rsync's, and the `sync` command's), where letting the error
    propagate stopped at the first locked directory and left everything
    after it uncopied. A caller with no on_error still gets the exception,
    so nothing silently swallows an error by default.

    The descent is an explicit stack rather than recursion. How deep a
    tree goes is the guest's to decide, and a thousand nested directories
    — which a container can create in a second — used to exhaust the
    interpreter's own stack and end the command in a traceback, since
    RecursionError is not an OSError and no caller's net caught it. One
    frame per level holds that level's two fds and the entries it has
    left, and Levels parks the shallow ones, so the fds open at any
    moment stay bounded however deep the tree goes.
    """
    # Frame layout: [src_fd, dst_fd, rel, pending names, src_st, owned].
    # src_st is the source directory's lstat, applied to the destination
    # once that level's contents are in; the caller's frame carries None
    # for it and owns its own fds (see close_frames).
    stack = [[src_dir_fd, dst_dir_fd, rel, None, None, False]]
    levels = Levels(stack)
    try:
        while stack:
            frame = stack[-1]
            src_fd, dst_fd, cur, pending, dir_st, owned = frame
            if pending is None:
                try:
                    pending = frame[3] = listdir_at(src_fd)
                except OSError as exc:
                    if on_error is None:
                        raise
                    on_error(cur, exc)
                    pending = frame[3] = []
                pending.reverse()       # pop() from the end, in name order
            if not pending:
                # Popped before the level's own descriptors are used and
                # closed: the level below is revived through them.
                levels.pop()
                if owned:
                    try:
                        # After the contents: writing them bumps the
                        # mtime, and the mode must not be applied any
                        # earlier — a source directory that is not
                        # writable itself (0555 and friends) would
                        # reject its own contents. copytree had the same
                        # two-step shape: makedirs() then copystat().
                        copy_metadata(src_fd, dst_fd, dir_st)
                    finally:
                        os.close(dst_fd)
                        os.close(src_fd)
                continue

            name = pending.pop()
            child = f"{cur}/{name}" if cur else name
            depth = len(stack)
            try:
                src_st = lstat_at(src_fd, name)
                mode = src_st.st_mode

                if stat.S_ISLNK(mode):
                    copy_symlink_at(src_fd, name, dst_fd, name, src_st,
                                    replace=merge)
                    if on_entry:
                        on_entry(child)
                elif stat.S_ISDIR(mode):
                    # Created writable, sealed on the way back up: mkdir's
                    # mode is masked by the umask and so cannot preserve
                    # the source mode on its own.
                    fresh = True
                    try:
                        os.mkdir(name, 0o700, dir_fd=dst_fd)
                    except FileExistsError:
                        if not merge:
                            raise
                        fresh = False
                    sub_src = opendir_at(src_fd, name)
                    # Pushed before the second open, so a failure there
                    # leaves the first fd on the stack for close_frames.
                    levels.push([sub_src, None, child, None, src_st, True])
                    # O_NOFOLLOW, so a name the merge did not create refuses
                    # a symlink and reports a plain file as ENOTDIR — cp
                    # declines to overwrite a non-directory with one too.
                    sub_dst = stack[-1][1] = opendir_at(dst_fd, name)
                    if not fresh:
                        # A directory left by an earlier copy carries the
                        # source's own mode, which need not be writable.
                        # copy_metadata puts it back on the way up.
                        make_writable(sub_dst)
                elif stat.S_ISREG(mode):
                    copy_file_at(src_fd, name, dst_fd, name, replace=merge)
                    if on_entry:
                        on_entry(child)
                elif on_skip:
                    on_skip(child)
            except OSError as exc:
                if on_error is None:
                    raise
                # A directory whose descent failed is half-pushed: drop the
                # frame and close what it holds, so the walk resumes at
                # the level this entry was found on. The directory itself
                # stays where mkdir put it, empty — what cp -r leaves too.
                if len(stack) > depth:
                    levels.truncate(depth)
                on_error(child, exc)
    except BaseException:
        close_frames(stack)
        raise


# ---------------------------------------------------------------------------
# Removing
# ---------------------------------------------------------------------------

def _unlink_at(dir_fd: int, name: str, is_dir: bool, force: bool) -> None:
    try:
        if is_dir:
            os.rmdir(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)
    except PermissionError:
        if not force:
            raise
        # Only the *containing* directory's mode governs an unlink; the
        # entry's own is irrelevant, so there is nothing to relax on it.
        make_writable(dir_fd)
        if is_dir:
            os.rmdir(name, dir_fd=dir_fd)
        else:
            os.unlink(name, dir_fd=dir_fd)


def _opendir_for_removal(dir_fd: int, name: str, st, force: bool) -> int:
    """Open the directory *name* under dir_fd so its contents can go."""
    try:
        return opendir_at(dir_fd, name)
    except PermissionError:
        if not force:
            raise
        # Cannot descend: make the entry itself readable from here. Through
        # a descriptor, not through its name — see _make_readable_at.
        _make_readable_at(dir_fd, name,
                          stat.S_IMODE(st.st_mode) | stat.S_IRWXU)
        return opendir_at(dir_fd, name)


def _removal_failed(rel: str, exc: OSError, on_error) -> None:
    """Report *exc* against *rel*, or re-raise when nobody is listening."""
    if on_error is None:
        raise exc
    on_error(rel, exc)


def _unlink_reporting(dir_fd: int, name: str, rel: str, force: bool,
                      on_error, on_remove) -> bool:
    """Unlink one non-directory, reporting through the walk's callbacks."""
    try:
        _unlink_at(dir_fd, name, False, force)
    except FileNotFoundError:
        return True
    except OSError as exc:
        _removal_failed(rel, exc, on_error)
        return False
    if on_remove is not None:
        on_remove(rel)
    return True


def rmtree_at(dir_fd: int, name: str, *, force: bool = False,
              on_error=None, on_remove=None) -> bool:
    """Remove *name* under dir_fd, descending without following symlinks.

    A symlink is unlinked, never traversed, so this cannot reach outside
    the tree it was pointed at. With force=True an unwritable directory
    is chmod'ed and retried, which is what `sync --delete` needs.

    The descent is an explicit stack for the reason copy_tree_at's is: the
    tree is guest content, and one deeper than the interpreter's recursion
    limit used to end `sync --delete` in a traceback rather than a message.

    on_error(rel, exc) is called for an entry that would not go, which is
    then stepped over so the rest of the tree still goes — the same bargain
    copy_tree_at offers, and the one every cleanup path wants, since a
    single stubborn entry must not strand a whole partial rootfs. A caller
    with no on_error still gets the exception, and the walk stops where it
    stands. on_remove(rel) is called for each entry that did go. Both name
    the entry relative to *name*, which is "" for the root itself.

    Returns True when nothing of the tree is left. A directory whose
    contents did not all go is not rmdir'ed — the ENOTEMPTY that would
    follow says nothing the failure below it has not already said.

    The descriptors held are bounded (see Levels), so how deep the tree
    goes is the guest's business rather than the descriptor table's: one
    per level meant a tree past the soft limit could not be removed at
    all, which for a rootfs is a container the user cannot get rid of.
    """
    try:
        st = lstat_at(dir_fd, name)
    except FileNotFoundError:
        return True
    except OSError as exc:
        _removal_failed("", exc, on_error)
        return False

    if not stat.S_ISDIR(st.st_mode):
        return _unlink_reporting(dir_fd, name, "", force, on_error, on_remove)

    try:
        root_fd = _opendir_for_removal(dir_fd, name, st, force)
    except OSError as exc:
        _removal_failed("", exc, on_error)
        return False

    ok = True
    # Frame layout: [fd, None, own name, own rel, pending, emptied,
    # owned]. The two descriptor slots come first and `owned` last so
    # close_frames() unwinds an interrupted walk; `emptied` stays True
    # only while everything below the level has gone, and it is what
    # decides whether the level itself may be rmdir'ed.
    #
    # The directory a level is removed *from* is the level below it,
    # taken from the stack rather than kept in the frame: a parked level
    # has closed its descriptors, so a copy of one made on the way down
    # would name a closed fd -- or, once the number is reused, some other
    # file entirely -- by the time the rmdir needs it.
    stack = [[root_fd, None, name, "", None, True, True]]
    levels = Levels(stack)
    try:
        while stack:
            frame = stack[-1]
            fd, _, entry, rel, pending, _, _ = frame
            if pending is None:
                try:
                    pending = listdir_at(fd)
                except OSError as exc:
                    _removal_failed(rel, exc, on_error)
                    pending, frame[5] = [], False
                pending.reverse()
                frame[4] = pending

            if not pending:
                # Popped first: the level below is revived through this
                # one's descriptor, and it is what the rmdir names.
                try:
                    levels.pop()
                except OSError as exc:
                    # The level below moved out from under the walk, so
                    # there is no directory left to remove this one
                    # *from*. Nothing below can be addressed either, so
                    # the walk stops here rather than stepping over it —
                    # reported like any other entry that would not go,
                    # and raised for a caller that asked for no reports.
                    os.close(fd)
                    _removal_failed(rel, exc, on_error)
                    close_frames(stack)
                    del stack[:]
                    return False
                parent_fd = stack[-1][0] if stack else dir_fd
                os.close(fd)
                if frame[5]:
                    try:
                        _unlink_at(parent_fd, entry, True, force)
                    except OSError as exc:
                        _removal_failed(rel, exc, on_error)
                        frame[5] = False
                    else:
                        if on_remove is not None:
                            on_remove(rel)
                if not frame[5]:
                    ok = False
                    if stack:
                        stack[-1][5] = False
                continue

            child = pending.pop()
            child_rel = f"{rel}/{child}" if rel else child
            try:
                child_st = lstat_at(fd, child)
            except FileNotFoundError:
                continue            # went away on its own; nothing to do
            except OSError as exc:
                _removal_failed(child_rel, exc, on_error)
                frame[5] = False
                continue

            if not stat.S_ISDIR(child_st.st_mode):
                if not _unlink_reporting(fd, child, child_rel, force,
                                         on_error, on_remove):
                    frame[5] = False
                continue

            try:
                sub = _opendir_for_removal(fd, child, child_st, force)
            except OSError as exc:
                _removal_failed(child_rel, exc, on_error)
                frame[5] = False
                continue
            levels.push([sub, None, child, child_rel, None, True, True])
    except BaseException:
        close_frames(stack)
        raise

    return ok


def count_removal_at(dir_fd: int, name: str) -> int:
    """How many entries rmtree_at(dir_fd, name, force=True) will remove.

    *name* itself is one of them, as it is for on_remove, so a removal
    that leaves nothing behind calls on_remove this many times. Nothing is
    followed that the removal would not descend into. Raises OSError when
    the tree cannot be walked.
    """
    st = lstat_at(dir_fd, name)
    if not stat.S_ISDIR(st.st_mode):
        return 1
    root_fd = _opendir_for_removal(dir_fd, name, st, True)
    try:
        return 1 + count_tree_at(root_fd, removing=True)
    finally:
        os.close(root_fd)


def remove_tree(path: str, *, on_error=None, on_remove=None) -> bool:
    """Remove *path* and everything under it, best effort. True when gone.

    The path-taking front door to rmtree_at, for the cleanup paths that
    hold a path rather than a descriptor: a half-extracted container, a
    build's scratch directory, a rootfs about to be replaced. Only the
    *parent* is named — a directory this program owns — and everything
    below it is walked as (dir_fd, name), so a tree of image or guest
    content cannot redirect the removal.

    shutil.rmtree() is what this replaces, and it was wrong here twice
    over. It recurses, so a tree deeper than the interpreter's limit —
    which an image ships in a second — raised RecursionError instead of
    removing anything, and RecursionError is not an OSError, so neither
    the `except OSError` nor the ignore_errors=True around those calls
    caught it. And it cannot chmod its way into a directory the image
    sealed, so whatever was under one stayed there.

    This never raises: every caller is a cleanup path, and one stubborn
    entry must not strand the rest of a partial tree. Pass on_error to
    report what would not go; the walk steps over it either way. That
    covers the one failure rmtree_at does report by raising even with an
    on_error to hand -- a level that moved out from under the walk, which
    is not an entry it can step over but the walk losing its footing.
    """
    if on_error is None:
        def on_error(_rel, _exc):
            return None

    path = os.path.abspath(path)
    name = os.path.basename(path)
    if not name:                    # "/" — nothing any caller should pass
        return False
    try:
        parent_fd = opendir(os.path.dirname(path))
    except FileNotFoundError:
        return True                 # already gone, along with its parent
    except OSError as exc:
        on_error("", exc)
        return False
    try:
        return rmtree_at(parent_fd, name, force=True,
                         on_error=on_error, on_remove=on_remove)
    except OSError as exc:
        on_error("", exc)
        return False
    finally:
        os.close(parent_fd)
