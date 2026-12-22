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

# Architecture: Creates a TAR archive of an installed proot container.
# There are three types of archive:
#
#   - normal: <name>/manifest.json + <name>/rootfs/..., so that restore
#     can faithfully reconstruct the container directory.
#   - raw: the content of the rootfs at the root of the archive, as
#     `docker export` writes it.
#   - oci: an OCI image whose one layer is that same rootfs.
#
# All three walk and pack the container with the code below. What the last
# two leave out, and what the image says about itself, is decided by
# backup_image.py. The layer of an image is packed into a temporary file
# first (helpers/layer_spool.py), because the archive names it by digest
# before it holds it.
#
# Compression is determined by file extension or by --compress flag, and
# is always that of the archive. The layer inside an image is gzipped when
# the archive is not compressed and a plain tar when it is. Progress is
# written to stderr so it doesn't corrupt piped archive data on stdout.
#
# The container directory is opened once -- through paths.open_container_pair(),
# the same O_NOFOLLOW walk the installed check makes -- and everything below
# it is named as (dir_fd, entry). The three passes used to reopen
# containers/<name> by path, which is guest-writable on Termux, so a session
# that re-pointed it after the check had the permission pass chmod, and the
# archiver pack, a host directory of its choosing under the container's name.
#
# The rootfs is walked through directory descriptors (see proot_distro.dirfd),
# never by path. `backup` holds only a *shared* lock, so a `login` session
# can be running against the same container while the archive is written,
# and every path-based step here was two acts on two possibly-different
# files: _fix_permissions() stat'ed a name and then chmod'ed it, and the
# archiver lstat'ed a name and then opened it. A guest that swaps a
# directory or a regular file for a symlink in between had the chmod land
# on a host file and the host file's bytes packed into the archive under an
# innocent name. Carrying (dir_fd, name) instead means every call names an
# inode the walk itself opened with O_NOFOLLOW.
#
# The three passes -- relax permissions, measure, archive -- each walk the
# tree with _walk_tree(), which visits an entry before descending into it.
# That ordering is what lets the first pass chmod a directory it is about
# to enter, so a chmod-000 subtree is now reachable at all: os.walk() gave
# up on one silently and left its contents out of the backup.
#
# The shared lock also means a file can shrink between the fstat that sizes
# its member and the read that fills it. File content goes in through
# helpers/tar_pack.add_file_member(), which always writes the size the
# header states and pads a short file with zeros. The archive stays aligned,
# and the file is named in a warning. Catching tarfile's own "unexpected end
# of data" after the header was out lost every later member with no error.
#
# A problem with one entry does not end the backup, and does not go unsaid.
# What cannot be read is left out and named in a warning. A file written to
# while it was being read is named too, since its copy is not what the file
# held. The archive is finished either way. The warnings are counted on
# their way out (_WarningLog) rather than where they are raised, so there is
# no way to give one without it showing in ArchiveBackup.warnings, which is
# what makes the command exit non-zero. What still ends the backup is an
# archive that cannot be written, and a directory moved while the walk is so
# far down in it that the way back up is lost (dirfd.Levels).

import contextlib
import dataclasses
import errno
import io
import os
import stat
import tarfile

from proot_distro import dirfd
from proot_distro.atomic import atomic_replace
from proot_distro.compress import (
    ZSTD_AVAILABLE, open_tar_writer, unavailable_msg, unsupported_msg,
)
from proot_distro.guestfile import MAX_ID_FILE_BYTES
from proot_distro.helpers.layer_spool import LayerSpool
from proot_distro.helpers.oci_writer import write_image_layout
from proot_distro.helpers.tar_pack import add_file_member
from proot_distro.helpers.whiteouts import cannot_be_stored, is_whiteout
from proot_distro.l2s import (
    is_l2s_target, open_l2s_backing, resolve_l2s_target,
)
from proot_distro.message import (
    quote_error, quote_path, tty_safe_for_writes,
)
from proot_distro.operation_errors import (
    AlreadyExistsFailure,
    NotFoundFailure,
    OperationFailure,
    UnsupportedFailure,
)
from proot_distro.operations import backup_image
from proot_distro.operations.context import OperationContext
from proot_distro.operations.locks import operation_lock
from proot_distro.operations.models import ArchiveBackup
from proot_distro.progress import (
    REDRAW_THRESHOLD_BYTES, clear_bar, draw_bytes_bar,
)
from proot_distro.locking import ContainerLock
from proot_distro.names import NAME_RULE_HINT, is_valid_name
from proot_distro.paths import (
    container_is_installed, container_manifest, container_rootfs,
    open_container_pair,
)
from proot_distro.statedir import read_state_file


# Maps file-extension suffixes to tarfile compression identifiers.
_COMPRESS_EXTS = (
    ('.tar.gz',   'gz'),
    ('.tgz',      'gz'),
    ('.tar.bz2',  'bz2'),
    ('.tbz2',     'bz2'),
    ('.tar.xz',   'xz'),
    ('.txz',      'xz'),
    ('.tar.lzma', 'xz'),
    ('.tlzma',    'xz'),
    ('.tar.zst',  'zst'),
    ('.tzst',     'zst'),
    ('.tar',      ''),
)

# Extensions that look like compression requests but are not supported.
_UNSUPPORTED_EXTS = ('.tar.lz4', '.tar.lz')

# Maps --compress argument values to tarfile compression identifiers.
_COMPRESSION_ARG_MAP = {
    'gzip':  'gz',
    'bzip2': 'bz2',
    'xz':    'xz',
    'zstd':  'zst',
    'none':  '',
}

# The types of archive (see the top of this module).
BACKUP_TYPES = ("normal", "oci", "raw")

# Longest archive path, in bytes, that goes out whole in a warning: Linux's
# own PATH_MAX. The walk reaches entries far below that (each is opened off
# its parent's descriptor), and how deep they sit is the guest's choice. An
# event frame of the API is bounded, and one its path alone overflowed would
# end the backup over a warning.
_PATH_SHOWN_MAX = 4096


class _WarningLog:
    """The event emitter of one backup: passes events on, counts warnings.

    A warning given while another program holds the terminal (the
    passphrase prompt of `backup box | gpg -c`) would be dropped, as
    message.msg() drops everything then. Progress can be, but a warning is
    the only word of a file that is not in the archive, so it is kept and
    given with the next one, or by flush() at the end.

    An event about nothing in particular is about the container.
    """

    def __init__(self, emit, container_name) -> None:
        self._emit = emit
        self._container_name = container_name
        self._held = []
        self.count = 0

    def __call__(self, kind, message, phase, resource) -> None:
        resource = resource or self._container_name
        if kind != "warning":
            self._emit(kind, message, phase, resource)
            return
        self.count += 1
        self._held.append((kind, message, phase, resource))
        if tty_safe_for_writes():
            self.flush()

    def flush(self) -> None:
        """Give every warning still held."""
        held, self._held = self._held, []
        for event in held:
            self._emit(*event)


def _compression_mode(filename: str) -> str:
    """Return the tarfile compression suffix for *filename*'s extension.

    Raises ValueError for recognised-but-unsupported formats — which
    includes zstd on an interpreter that cannot write it, since the
    extension is what asked for the format.
    Falls back to uncompressed ('') for unknown extensions.
    """
    low = filename.lower()
    for ext, comp in _COMPRESS_EXTS:
        if low.endswith(ext):
            if comp == 'zst' and not ZSTD_AVAILABLE:
                raise ValueError(unsupported_msg(f"output format '{ext}'"))
            return comp
    for ext in _UNSUPPORTED_EXTS:
        if low.endswith(ext):
            raise ValueError(f"compression format '{ext}' is not supported.")
    return ''


def _ignore_missed(_arcname, _exc, _contents) -> None:
    """The *missed* of a pass that leaves reporting to the archiving one."""


def _open_level(parent_fd, name, arcname, missed):
    """Open the directory *name* for the walk: (fd, sorted names) or None.

    None when it could not be opened or listed, which *missed* was told.
    """
    try:
        fd = dirfd.opendir_at(parent_fd, name)
    except OSError as exc:
        missed(arcname, exc, True)
        return None
    try:
        names = dirfd.listdir_at(fd)
    except OSError as exc:
        os.close(fd)
        missed(arcname, exc, True)
        return None
    return fd, names


def _walk_tree(parent_fd, name, arcname, path, visit, skip=(),
               missed=_ignore_missed):
    """Visit *name* under parent_fd and everything below it, depth first.

    ``visit(dir_fd, entry, arcname, path, st)`` is called for the entry
    itself before anything it contains, so a directory member always
    precedes what it holds — which is what `restore` needs, and what lets
    the permission pass relax a directory just before this walk enters it.

    Every call is addressed as (directory fd, single name); *path* comes
    along only because resolve_l2s_target() has to know where a symlink sat
    to make sense of a relative target, and it is never opened by name —
    open_l2s_backing() re-walks it from a descriptor on the rootfs.

    Directories are carried on an explicit stack rather than by recursion:
    how deep the tree goes is the guest's choice, and one past the
    interpreter's limit would end the backup in a RecursionError. How many
    descriptors that costs is bounded too (dirfd.Levels): one per level
    ran the process out of them partway down a deep rootfs, and each
    directory the walk could then not open was skipped silently, so the
    archive came back missing everything below that depth and said so
    nowhere.

    *skip* names entries left out at the top level only — proot's `.l2s/`
    store, whose files are inlined into the symlinks that refer to them.

    ``missed(arcname, exc, contents)`` is called for what the walk could
    not reach, and the walk goes on: an entry that cannot be stat'ed, never
    visited, or with *contents* true a directory that was visited but whose
    contents cannot be read.
    """
    try:
        st = dirfd.lstat_at(parent_fd, name)
    except OSError as exc:
        missed(arcname, exc, False)
        return
    visit(parent_fd, name, arcname, path, st)
    if not stat.S_ISDIR(st.st_mode):
        return
    level = _open_level(parent_fd, name, arcname, missed)
    if level is None:
        return

    fd, names = level
    pending = [n for n in names if n not in skip]
    pending.reverse()
    # Frame layout: [fd, None, arcname, path, pending, owned] — the two
    # descriptor slots first and `owned` last, so close_frames() unwinds it.
    stack = [[fd, None, arcname, path, pending, True]]
    levels = dirfd.Levels(stack)
    try:
        while stack:
            fd, _, arc_dir, dir_path, pending, _ = stack[-1]
            if not pending:
                levels.pop()
                os.close(fd)
                continue
            child = pending.pop()
            child_arc = os.path.join(arc_dir, child)
            child_path = os.path.join(dir_path, child)
            try:
                cst = dirfd.lstat_at(fd, child)
            except OSError as exc:
                missed(child_arc, exc, False)
                continue
            visit(fd, child, child_arc, child_path, cst)
            if not stat.S_ISDIR(cst.st_mode):
                continue
            level = _open_level(fd, child, child_arc, missed)
            if level is None:
                continue
            sub, names = level
            names.reverse()
            levels.push([sub, None, child_arc, child_path, names, True])
    except BaseException:
        dirfd.close_frames(stack)
        raise


class _Progress:
    """The progress bar of one pass over *total* bytes."""

    def __init__(self, total: int, container_name: str) -> None:
        self._total = total
        self._container_name = container_name
        self._done = 0
        self._shown = 0

    def draw(self) -> None:
        draw_bytes_bar(
            self._done, self._total, phase="archive",
            resource=self._container_name,
        )
        self._shown = self._done

    def add(self, count: int) -> None:
        """Count *count* more bytes, redrawing at most once per 256 KiB.

        It is called for every piece read, and a write to stderr for each
        would be excessive.
        """
        self._done += count
        if self._done - self._shown >= REDRAW_THRESHOLD_BYTES:
            self.draw()


def _each_entry(container_fd, container_name, rootfs_dir, manifest_path,
                visit, missed=_ignore_missed, *, portable=False):
    """Call *visit* for manifest.json, then for every entry of the rootfs.

    Both live directly under the container directory, and *container_fd*
    is the descriptor the whole command holds on it -- opened once, by
    the O_NOFOLLOW walk, and never resolved again. Opening
    `containers/<name>` here was the one step of this command still done
    by name, and it was done three times (relax, measure, archive): the
    directory is guest-writable on Termux and `backup` holds only a
    shared lock, so a live session could re-point it between the
    installed check and any of them and have the pass run against a host
    directory of its choosing.

    *missed* is _walk_tree()'s, and hears of a manifest left out as well.

    A *portable* archive (raw, oci) holds what is in the rootfs and no
    more: no manifest.json, no member for the rootfs directory itself, and
    names relative to it. *visit* is not called for what such an archive
    leaves out (backup_image.is_left_out).
    """
    manifest_name = os.path.basename(manifest_path)
    rootfs_name = os.path.basename(rootfs_dir)
    if portable:
        def visit_kept(dir_fd, name, arcname, path, st) -> None:
            if arcname and not backup_image.is_left_out(arcname, st):
                visit(dir_fd, name, arcname, path, st)

        _walk_tree(container_fd, rootfs_name, "", rootfs_dir, visit_kept,
                   skip=(".l2s",), missed=missed)
        return
    # manifest.json is optional (legacy containers have none) and is
    # only ever a plain file; anything else under that name is left out
    # rather than followed.
    manifest_arc = os.path.join(container_name, manifest_name)
    try:
        mst = dirfd.lstat_at(container_fd, manifest_name)
        if not stat.S_ISREG(mst.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
    except FileNotFoundError:
        pass
    except OSError as exc:
        missed(manifest_arc, exc, False)
    else:
        visit(container_fd, manifest_name, manifest_arc, manifest_path, mst)
    _walk_tree(container_fd, rootfs_name,
               os.path.join(container_name, rootfs_name), rootfs_dir,
               visit, skip=(".l2s",), missed=missed)


def _warn_entry(context, arcname: str, problem: str) -> None:
    """Warn that '*arcname*' *problem*, naming it so that it can be shown.

    The arcname carries names the guest chose, so it is quoted: an ESC in
    one repaints the terminal. A path longer than _PATH_SHOWN_MAX is cut in
    its middle, and the event is then about the container. So is one about
    the rootfs itself in a portable archive, where it has no name.
    """
    where = quote_path(arcname) or "/"
    resource = arcname or None
    if len(where) > _PATH_SHOWN_MAX:
        quarter = _PATH_SHOWN_MAX // 4
        where = f"{where[:quarter]}...{where[-quarter:]}"
    if len(os.fsencode(arcname)) > _PATH_SHOWN_MAX:
        resource = None
    context.warning(
        f"'{where}' {problem}", phase="archive", resource=resource,
    )


def _warn_missed(context, arcname: str, exc: OSError,
                 contents: bool = False) -> None:
    """Say that *arcname*, or a directory's *contents*, is not archived."""
    if isinstance(exc, FileNotFoundError):
        reason = "was removed during the backup"
    elif dirfd.is_refusal(exc):
        # An O_NOFOLLOW open of what the walk's lstat, a moment before,
        # saw as a file or a directory.
        reason = "was replaced by another kind of file during the backup"
    else:
        reason = f"cannot be read ({quote_error(exc)})"
    what = "its contents are" if contents else "it is"
    _warn_entry(context, arcname,
                f"{reason}; {what} missing from the archive.")


def _warn_inexact(context, arcname: str, info, short, before, fd,
                  size=None) -> None:
    """Say how *arcname*'s copy in the archive differs from the file, if so.

    Called once the member *info* is written. The archive is intact in
    every case. Only this one file's copy is not what the file held, and
    the user hears which one it is and why.

    *short* is what add_file_member() returned: the file supplied fewer
    bytes than the header states and the rest are zeros. Otherwise the
    file is compared with *before*, the fstat taken as it was opened. One
    that has grown past the size in the header is cut off at that size,
    and one whose modification time moved was written to somewhere
    between the first byte read and the last.

    What was written before the file was opened, or after its last byte
    was read, is not this: the copy is what the file held at that moment.
    Two writes within one tick of the kernel's clock leave the same time
    behind, so an overwrite in place that close to the open can be missed.
    Growing cannot.

    *size* is how much of the file was read, when the member does not hold
    all of it.
    """
    size = info.size if size is None else size
    if short is not None:
        if short.error is not None:
            reason = (
                f"could not be read to the end ({quote_error(short.error)})"
            )
        else:
            reason = "shrank while it was being archived"
        _warn_entry(context, arcname,
                    f"{reason}; its last {short.missing} byte(s) in the "
                    f"archive are zeros.")
        return
    if not info.isreg():
        return      # a second name of a file already in the archive
    try:
        after = os.fstat(fd)
    except OSError:
        return
    if after.st_size > size:
        _warn_entry(context, arcname,
                    f"was being written to: it grew from {size} to "
                    f"{after.st_size} byte(s) while it was being archived. "
                    f"Its copy is truncated to the first {size}.")
    elif (after.st_size != size
            or after.st_mtime_ns != before.st_mtime_ns):
        _warn_entry(context, arcname,
                    "was being written to while it was being archived; its "
                    "copy may mix old and new content.")


def _strip_owner(info: tarfile.TarInfo) -> None:
    """Zero the ownership fields: a restore must not depend on host ids."""
    info.uid = 0
    info.gid = 0
    info.uname = ''
    info.gname = ''


def _add_content(tf, info, fd, before, on_read, context,
                 portable) -> bool:
    """Write the member *info* with the content of the open file *fd*.

    *before* is the fstat taken when it was opened. Returns whether a
    member was written: only a file read whole first can fail to be.

    That is one of the few whose content a *portable* archive changes
    (backup_image.content_filter): the header states the size, so what is
    taken out has to be known before it is written. Such a file is always
    a member of its own. As a hard link it would stand for the unchanged
    content of the file it links to.
    """
    arcname = info.name
    strip = backup_image.content_filter(arcname) if portable else None
    if strip is not None:
        try:
            data = read_state_file(fd, limit=MAX_ID_FILE_BYTES)
        except OSError as exc:
            if exc.errno != errno.EFBIG:
                # tarfile already took this name for the one later hard
                # links to the file point at.
                tf.inodes.pop((before.st_ino, before.st_dev), None)
                _warn_missed(context, arcname, exc)
                return False
            _warn_entry(context, arcname,
                        "is too large to look for entries made for this "
                        "device in; it is archived as it is.")
            os.lseek(fd, 0, os.SEEK_SET)
        else:
            kept = strip(data)
            info.type = tarfile.REGTYPE
            info.linkname = ""
            info.size = len(kept)
            tf.addfile(info, io.BytesIO(kept))
            if on_read is not None:
                on_read(len(data))
            _warn_inexact(context, arcname, info, None, before, fd,
                          size=len(data))
            return True
    with open(fd, 'rb', closefd=False) as fh:
        short = add_file_member(tf, info, fh, on_read)
    _warn_inexact(context, arcname, info, short, before, fd)
    return True


def _add_path(
    tf: tarfile.TarFile, dir_fd: int, name: str, arcname: str,
    path: str, st, rootfs: str, rootfs_fd: int, on_read=None,
    context=None, *, portable=False,
) -> bool:
    """Add *name* under dir_fd to *tf* as *arcname*, stripping ownership.

    Returns whether a member was written for it.

    Block/character devices, FIFOs, and sockets are silently skipped.
    Symlinks are stored as symlinks (not followed) unless they are
    proot link2symlink emulated hard links — i.e. symlinks whose target
    basename matches the link2symlink prefix (see resolve_l2s_target).
    Those are resolved to the backing file's content and packed as
    regular files so the archive is self-contained and survives being
    restored to a different path. Regular files and directories are
    stored with their permissions intact.

    *st* is the lstat the walk already took, and it decides the member's
    type; *path* is the entry's host path, used only to make sense of a
    relative l2s target. Every filesystem call goes through (dir_fd, name),
    so nothing here can be redirected by an entry swapped for a symlink
    since the walk saw it — which a live session sharing the container's
    shared lock is free to do.

    *rootfs* is the container's rootfs root, used to confine resolved
    l2s targets to the rootfs subtree; *rootfs_fd* is the descriptor the
    command pinned it as, which is what the backing file is then opened
    through — resolving the rootfs path again would undo the pin.

    *on_read*, when provided, is called with the byte count of each chunk
    read from a regular file so callers can track progress during compression.

    A file's content goes in through tar_pack.add_file_member(), which
    writes exactly the size the header states. A file that shrinks after
    its size is taken (a live session may truncate it, since only a shared
    lock is held), or whose read fails partway, is padded with zeros and
    named in a warning through *context*. So is one that was written to
    while it was read, whose copy may be cut short or mixed. An entry that
    cannot be opened in the first place is left out before anything of it
    is written, and named in a warning too.

    An error writing to *tf* is not caught: it is the archive failing.
    Swallowing it, like swallowing tarfile's own "unexpected end of data"
    for a short file, left a header with only part of its data behind.
    Every member after it was then read as part of that data: lost
    without an error, or parsed out of a later file's guest-written
    bytes.

    With *portable* the entry goes into a raw or oci archive: the id files
    are packed without this device's entries (see _add_content), and a
    hard link whose content is gone is left out. All there is to store of
    one is a symlink holding a path of this host.
    """
    context = context if context is not None else OperationContext()
    m = st.st_mode
    if (stat.S_ISBLK(m) or stat.S_ISCHR(m)
            or stat.S_ISFIFO(m) or stat.S_ISSOCK(m)):
        return False

    if stat.S_ISLNK(m):
        try:
            target = os.readlink(name, dir_fd=dir_fd)
        except OSError as exc:
            if exc.errno == errno.EINVAL:
                # How readlink() says that the entry is something else now.
                exc = OSError(errno.EINVAL, "no longer a symbolic link")
            _warn_missed(context, arcname, exc)
            return False
        # Detect proot link2symlink symlinks (regardless of whether their
        # intermediate is stashed in <rootfs>/.l2s/ or alongside the
        # original) and pack their backing files' content as regular
        # files. Multiple l2s symlinks sharing one backing file become
        # independent regular files in the archive — the guest-side
        # hard-link semantics are lost, file content is preserved, and
        # the archive carries no absolute paths into the source rootfs
        # that would dangle after restore.
        l2s_path = resolve_l2s_target(path, target, rootfs)
        if l2s_path is not None:
            # Through a descriptor, not the name: the resolve and the
            # read are two steps and backup holds only a shared lock,
            # so a live session could re-point a component in between
            # (see l2s.open_l2s_backing).
            try:
                cfd, cst = open_l2s_backing(
                    rootfs, l2s_path, rootfs_fd=rootfs_fd, raise_errors=True,
                )
            except OSError as exc:
                # Missing, unreadable or non-regular: fall through and
                # store the symlink as it is.
                lost = f"cannot be read ({quote_error(exc)})"
            else:
                try:
                    info = tarfile.TarInfo(arcname)
                    info.type = tarfile.REGTYPE
                    info.size = cst.st_size
                    info.mode = stat.S_IMODE(cst.st_mode)
                    info.mtime = int(cst.st_mtime)
                    _strip_owner(info)
                    return _add_content(
                        tf, info, cfd, cst, on_read, context, portable
                    )
                finally:
                    os.close(cfd)
        elif is_l2s_target(target):
            # A stand-in leading out of the rootfs. What it leads to is
            # not this container's to pack, so only the symlink is.
            lost = "is outside the container"
        else:
            lost = None
        if lost is not None and portable:
            _warn_entry(context, arcname,
                        f"is a hard link whose content {lost}; it is "
                        f"missing from the archive.")
            return False
        if lost is not None:
            # The store these links lead into is left out of the archive,
            # so the symlink restores as a dangling one.
            _warn_entry(context, arcname,
                        f"is a hard link whose content {lost}; only the "
                        f"link itself is in the archive.")
        info = tarfile.TarInfo(arcname)
        info.type = tarfile.SYMTYPE
        info.linkname = target
        info.size = 0
        info.mode = stat.S_IMODE(m)
        info.mtime = int(st.st_mtime)
        _strip_owner(info)
        tf.addfile(info)
        return True

    if stat.S_ISDIR(m):
        info = tarfile.TarInfo(arcname)
        info.type = tarfile.DIRTYPE
        info.size = 0
        info.mode = stat.S_IMODE(m)
        info.mtime = int(st.st_mtime)
        _strip_owner(info)
        tf.addfile(info)
        return True

    if not stat.S_ISREG(m):
        return False

    try:
        fd, before = dirfd.open_regular_at(dir_fd, name, os.O_RDONLY)
    except OSError as exc:
        _warn_missed(context, arcname, exc)
        return False
    try:
        with open(fd, 'rb', closefd=False) as fh:
            # gettarinfo off the open descriptor rather than the name. It
            # is what keeps tarfile's (dev, ino) table, so a second name
            # for a file already in the archive becomes a hard-link member
            # instead of a second copy of the content; and taking the size
            # from the fd we are about to read means the header describes
            # the very inode whose bytes follow it. Its failure (an fstat)
            # leaves only this file out: nothing of the member is written
            # yet.
            try:
                info = tf.gettarinfo(arcname=arcname, fileobj=fh)
            except OSError as exc:
                _warn_missed(context, arcname, exc)
                return False
            _strip_owner(info)
        return _add_content(
            tf, info, fd, before, on_read, context, portable
        )
    finally:
        os.close(fd)


def _relax_permissions(
    dir_fd, name, arcname, _path, st, context=None,
) -> None:
    """Make one entry readable by its owner, best effort.

    Called for every entry *before* the walk descends into it, so a
    directory the backup could not otherwise enter is opened on the next
    step. os.walk() could not do that: it lists a directory before handing
    it over, so a chmod-000 one was skipped outright and its whole subtree
    stayed out of the archive.

    The chmod goes through a descriptor (dirfd.chmod_at): naming the entry
    would hand the mode change to whatever a symlink planted since the
    lstat points at, which is a host file with bits of the guest's
    choosing.

    A regular file carrying more than one link is left exactly as it is.
    A hardlink is the file itself under a second name -- O_NOFOLLOW says
    nothing about one and no descriptor can tell a link a guest made to a
    *host* file from an ordinary rootfs entry -- so this pass, which is
    the one place `backup` writes to an inode it did not create, would
    hand the container owner bits on any file the host had put within its
    reach. That the guest can reach it at all is what makes the link
    possible, so the file may well be one it could chmod directly; the
    rule the rest of the program follows is not to be the instrument
    either way. The count is read twice, and each read has its own job:
    the walk's lstat is what can still say in a warning why the file was
    left unreadable -- the archiving pass only finds that it is -- while
    single_link=True re-reads it off the descriptor chmod_at itself
    opens, which is what actually refuses, since an entry can gain a link
    between the two.
    """
    context = context if context is not None else OperationContext()
    m = st.st_mode
    if stat.S_ISDIR(m):
        needed = stat.S_IRUSR | stat.S_IXUSR
    elif stat.S_ISREG(m):
        needed = stat.S_IRUSR
        if m & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH):
            needed |= stat.S_IXUSR
    else:
        return
    mode = stat.S_IMODE(m)
    if mode | needed == mode:
        return
    if stat.S_ISREG(m) and st.st_nlink != 1:
        _warn_entry(context, arcname,
                    "is unreadable and has more than one hard link; "
                    "leaving its permissions alone. It may be missing "
                    "from the archive.")
        return
    dirfd.chmod_at(dir_fd, name, mode | needed,
                   single_link=stat.S_ISREG(m))


def _fix_permissions(
    container_fd: int, rootfs_dir: str, context=None, *, portable=False,
) -> None:
    """Ensure all dirs and files in *rootfs_dir* are readable by owner.

    Named off the container directory's own descriptor, like the two
    passes that follow it: this one *writes* -- it chmods what it walks
    -- so resolving `containers/<name>` again would hand those mode
    changes to whatever the name led to by then.
    """
    context = context if context is not None else OperationContext()

    def relax(dir_fd, name, arcname, path, st):
        _relax_permissions(
            dir_fd, name, arcname, path, st, context
        )

    # Under the names the archive will hold, so that a warning of this pass
    # and one of the archiving pass name the same file the same way.
    rootfs_name = os.path.basename(rootfs_dir)
    container_name = os.path.basename(os.path.dirname(rootfs_dir))
    arcname = "" if portable else os.path.join(container_name, rootfs_name)
    _walk_tree(container_fd, rootfs_name, arcname, rootfs_dir, relax)


def backup_container(
    container_name,
    *,
    output_path=None,
    output_file=None,
    archive_type="normal",
    compression=None,
    tag=None,
    context=None,
) -> ArchiveBackup:
    """Archive an installed container to a path or binary stream.

    *archive_type* is one of BACKUP_TYPES. *tag* names the image of an
    "oci" archive, which is called localhost/<name>:latest without one.

    A file that cannot be read, or that is written to while it is being
    read, is warned about and does not stop the backup. The result says how
    many warnings there were.
    """
    context = context if context is not None else OperationContext()
    log = _WarningLog(context.emit, container_name)
    context = dataclasses.replace(context, emit=log)
    if not isinstance(container_name, str) or not is_valid_name(container_name):
        raise OperationFailure(
            f"container name '{container_name}' is not valid. {NAME_RULE_HINT}"
        )
    if compression not in (None, *_COMPRESSION_ARG_MAP):
        raise UnsupportedFailure(
            "compression must be gzip, bzip2, xz, zstd, none, or None"
        )
    if archive_type not in BACKUP_TYPES:
        raise UnsupportedFailure(
            "archive type must be normal, oci, or raw"
        )
    image_ref = None
    if archive_type == "oci":
        image_ref = backup_image.image_name(container_name, tag)
    elif tag is not None:
        raise OperationFailure(
            "a tag can only be given to an archive of type 'oci'."
        )
    rootfs_dir = container_rootfs(container_name)
    manifest_path = container_manifest(container_name)

    if not container_is_installed(container_name, raise_errors=True):
        raise NotFoundFailure(
            f"container '{container_name}' does not exist."
        )

    if output_path is not None and not output_path:
        raise OperationFailure("output file path cannot be empty.")
    if output_path is None and output_file is None:
        raise OperationFailure("backup output is not specified.")

    if output_path:
        if os.path.isdir(output_path):
            raise AlreadyExistsFailure(
                f"cannot write to '{output_path}' because this path is a "
                f"directory."
            )
        if os.path.lexists(output_path):
            raise AlreadyExistsFailure(
                f"file '{output_path}' already exists. Please specify a "
                f"different name."
            )
        if compression is not None:
            compression_mode = _COMPRESSION_ARG_MAP[compression]
        else:
            try:
                compression_mode = _compression_mode(output_path)
            except ValueError as exc:
                raise UnsupportedFailure(str(exc)) from exc
    else:
        compression_mode = (
            _COMPRESSION_ARG_MAP[compression]
            if compression is not None else ""
        )

    if compression_mode == "zst" and not ZSTD_AVAILABLE:
        raise UnsupportedFailure(unavailable_msg("compression type 'zstd'"))

    lock = ContainerLock(container_name, exclusive=False, command="backup")
    with operation_lock(lock):
        # One descriptor on containers/<name> for the whole run, taken
        # by the same O_NOFOLLOW walk the installed check used, and one
        # on the rootfs below it. Everything after this is named as
        # (dir_fd, entry): the three passes used to reopen
        # containers/<name> by path, and `backup` holds only a shared
        # lock on purpose, so a live session was free to re-point it in
        # between and have the permission pass chmod -- and the archiver
        # pack -- a host directory of its choosing.
        try:
            container_fd, rootfs_fd = open_container_pair(
                container_name, raise_errors=True
            )
        except FileNotFoundError as exc:
            raise NotFoundFailure(
                f"container '{container_name}' does not exist."
            ) from exc
        try:
            if output_path:
                # Every step of writing the file is under this net, not
                # only the archiving _run_backup() does: making the
                # temporary (EACCES, EROFS, a directory that is not there
                # -- not made, create_dirs=False) and renaming it into
                # place fail here, and each is the archive not written.
                # They went uncaught, so an output path that could not be
                # created ended in a traceback.
                try:
                    with atomic_replace(
                        output_path, suffix=".pd-backup", create_dirs=False,
                    ) as output_fd:
                        _run_backup(
                            container_fd, rootfs_fd, container_name,
                            rootfs_dir, manifest_path, output_path,
                            compression_mode, context, output_fd,
                            stream_output=False,
                            archive_type=archive_type, image_ref=image_ref,
                        )
                        # Off the descriptor: the name, once renamed, is
                        # anyone's to replace before a stat of it.
                        size_bytes = os.fstat(output_fd).st_size
                except OSError as exc:
                    raise _archive_failure(
                        exc, container_name, context
                    ) from exc
            else:
                _run_backup(
                    container_fd, rootfs_fd, container_name, rootfs_dir,
                    manifest_path, None, compression_mode, context,
                    output_file, stream_output=True,
                    archive_type=archive_type, image_ref=image_ref,
                )
                size_bytes = None
        finally:
            os.close(rootfs_fd)
            os.close(container_fd)

    # Before the last word, not after it. Whatever still holds the terminal
    # by now cannot be waited for: it may be reading this very archive.
    log.flush()
    # Only now: a file is finished once it is renamed into place.
    context.info(
        "Finished backing up.",
        phase="archive", resource=container_name,
    )
    warnings = log.count
    if warnings:
        # Says why the command exits non-zero, --quiet or not.
        context.warning(
            f"The backup finished with {warnings} warning(s). Some files "
            f"are missing from the archive or may not match the originals.",
            phase="archive", resource=container_name,
        )
        log.flush()

    compression_name = {
        "": "none", "gz": "gzip", "bz2": "bzip2",
        "xz": "xz", "zst": "zstd",
    }[compression_mode]
    return ArchiveBackup(
        container_name, output_path, compression_name, size_bytes, warnings
    )


def _archive_failure(exc, container_name, context) -> OperationFailure:
    """Report *exc* as the archive not written; return the failure to raise.

    Reported through *context* -- one error line for the CLI, an event
    for the API -- and marked so: the CLI adapter prints only a failure
    nothing reported.
    """
    clear_bar()
    message = f"Failed to create backup archive: {quote_error(exc)}"
    context.error(message, phase="archive", resource=container_name)
    failure = OperationFailure(message)
    failure.reported = True
    return failure


def _open_sink(output, stream_output):
    """Return the context manager producing the file the archive goes to.

    A stream is the caller's: used as it is, and left open. Otherwise
    *output* is the descriptor of backup_container()'s temporary, and the
    buffered file wrapped around it is this function's caller's to close
    inside its failure net. That close writes whatever is still buffered
    -- the end of the archive -- so a disk filling up on those last bytes
    fails as the archive it is, before "Finished backing up." rather
    than as a traceback after it.
    """
    if stream_output:
        return contextlib.nullcontext(output)
    return open(output, "wb", closefd=False)


def _open_archive(sink, compression, stream_output):
    """Return the context manager producing the TarFile to write."""
    if compression == 'zst':
        # Not tarfile's own zstd mode: `w|zst` refuses a compression
        # level, so a piped backup would be stuck at libzstd's
        # default while `-o file.tar.zst` could pick one. See
        # proot_distro.compress.
        return open_tar_writer(None, sink)
    mode = f"w|{compression}" if stream_output else f"w:{compression}"
    return tarfile.open(fileobj=sink, mode=mode)


def _run_backup(
    container_fd, rootfs_fd, container_name, rootfs_dir, manifest_path,
    output_path, compression, context, output, *, stream_output,
    archive_type="normal", image_ref=None,
):
    """Write the archive of the container to *output*.

    *output* is a binary stream when *stream_output* is true, and the
    descriptor of the file being written otherwise (see _open_sink).
    *image_ref* names the image of an "oci" archive.
    """
    portable = archive_type != "normal"
    context.info(
        f"Backing up '{container_name}'...",
        phase="archive", resource=container_name,
    )

    if output_path:
        context.info(
            f"Will write backup data to '{output_path}'.",
            phase="archive", resource=output_path,
        )
    else:
        context.info(
            "Will write backup data to an output stream.",
            phase="archive", resource=container_name,
        )

    context.info(
        "Fixing file permissions in rootfs...",
        phase="archive", resource=container_name,
    )
    if portable:
        _fix_permissions(container_fd, rootfs_dir, context, portable=True)
    else:
        _fix_permissions(container_fd, rootfs_dir, context)

    settings = None
    if archive_type == "oci":
        settings = backup_image.read_settings(
            container_fd, rootfs_dir, rootfs_fd,
            lambda text: context.warning(
                text, phase="archive", resource=container_name,
            ),
        )

    # Pre-compute total size of payload bytes to drive the progress bar.
    # Regular files contribute their own size; l2s symlinks contribute
    # the size of their backing file (since _add_path will inline that
    # content in place of the symlink). The archive prefix is just the
    # container name (e.g. "ubuntu/"); `.l2s` is left out at the rootfs
    # root because its files are inlined into their referring symlinks.
    total_size = 0

    def _measure(dir_fd, name, _arc, path, st) -> None:
        nonlocal total_size
        if stat.S_ISREG(st.st_mode):
            total_size += st.st_size
            return
        if not stat.S_ISLNK(st.st_mode):
            return
        try:
            target = os.readlink(name, dir_fd=dir_fd)
        except OSError:
            return
        l2s_path = resolve_l2s_target(path, target, rootfs_dir)
        if l2s_path is None:
            return
        opened = open_l2s_backing(rootfs_dir, l2s_path,
                                  rootfs_fd=rootfs_fd)
        if opened is None:
            return
        cfd, cst = opened
        os.close(cfd)
        total_size += cst.st_size

    _each_entry(container_fd, container_name, rootfs_dir, manifest_path,
                _measure, portable=portable)

    context.info(
        "Archiving the container...",
        phase="archive", resource=container_name,
    )

    def _pack(tf) -> None:
        """Add the container to *tf*: the archive, or an image's layer."""
        progress = _Progress(total_size, container_name)

        def _archive(dir_fd, name, arc, path, st) -> None:
            if image_ref is not None and cannot_be_stored(arc):
                # What is below a directory named that way goes with it.
                if is_whiteout(name):
                    _warn_entry(context, arc,
                                "has a name that deletes files in an "
                                "image instead of adding one; it is "
                                "missing from the archive.")
                return
            if not _add_path(tf, dir_fd, name, arc, path, st, rootfs_dir,
                             rootfs_fd, on_read=progress.add,
                             context=context, portable=portable):
                return
            if context.verbose:
                # The arcname carries the rootfs entry's own name, which
                # the guest chose; an ESC in one repaints the terminal.
                context.info(
                    f"Adding: '{quote_path(arc)}'",
                    phase="archive", resource=container_name,
                )
            progress.draw()

        def _missed(arc, exc, contents) -> None:
            _warn_missed(context, arc, exc, contents)

        _each_entry(container_fd, container_name, rootfs_dir,
                    manifest_path, _archive, _missed, portable=portable)

    try:
        if image_ref is None:
            with _open_sink(output, stream_output) as sink, \
                    _open_archive(sink, compression, stream_output) as tf:
                _pack(tf)
        else:
            # Gzip data does not compress twice: in a compressed archive
            # the layer is a plain tar (see layer_spool).
            with LayerSpool(gzipped=not compression) as spool:
                with spool.pack() as tf:
                    _pack(tf)
                clear_bar()
                _write_image(spool, settings, image_ref, output,
                             compression, stream_output, container_name,
                             context)

        clear_bar()

    except KeyboardInterrupt:
        clear_bar()
        context.error(
            "Aborted by user.", phase="archive", resource=container_name
        )
        raise
    except (OSError, tarfile.TarError) as exc:
        raise _archive_failure(exc, container_name, context) from exc


def _write_image(spool, settings, image_ref, output, compression,
                 stream_output, container_name, context) -> None:
    """Write the image archive around the layer packed into *spool*."""
    context.info(
        f"Writing the image '{image_ref}'...",
        phase="archive", resource=container_name,
    )
    layer = spool.descriptor()
    manifest, config = settings.documents(layer)
    progress = _Progress(layer["size"], container_name)
    with _open_sink(output, stream_output) as sink, \
            _open_archive(sink, compression, stream_output) as tf:
        write_image_layout(
            tf, manifest, config, image_ref,
            lambda archive, _layer, arcname: spool.add_to(
                archive, arcname, on_read=progress.add
            ),
        )


__all__ = ("BACKUP_TYPES", "backup_container")
