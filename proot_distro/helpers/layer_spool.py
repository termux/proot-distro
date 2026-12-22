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

# Architecture: The layer of the image `backup --type oci` writes, kept in
# a temporary file until the archive around it can be written. An OCI
# archive names the layer by its digest in documents that come before it,
# and a tar header states the size of what follows, so neither can be
# written until the layer is complete.
#
# The file has no name. It is created in RUNTIME_DIR, or in the system
# temporary directory when that one takes no file, and unlinked before a
# byte is written. A backup that is killed outright therefore leaves
# nothing to sweep, and there is no name for a guest to replace while the
# backup runs: RUNTIME_DIR is guest-writable on Termux.
#
# A process of the same user can still reach the open file through
# /proc/<pid>/fd, and on Termux a guest is one. So the bytes that go into
# the archive are hashed as they are copied, and a copy that is no longer
# what was packed fails the backup.
#
# The file always holds the gzipped layer. In an archive that is itself
# compressed the blob is the plain tar instead, since gzip data does not
# compress a second time and would cost most of what xz or zstd is chosen
# for. It is gunzipped on its way into the archive: spooling the tar as it
# is would take as much room as the whole container.

import contextlib
import errno
import gzip
import hashlib
import os
import tempfile
import zlib

from proot_distro import dirfd, statedir
from proot_distro.constants import RUNTIME_DIR
from proot_distro.helpers.docker.media import (
    OCI_LAYER_MEDIA, OCI_LAYER_TAR_MEDIA,
)
from proot_distro.helpers.layer_diff import layer_stream
from proot_distro.helpers.oci_writer import blob_member
from proot_distro.interrupts import defer_interrupts
from proot_distro.message import quote_error, quote_path

# Compression level of a layer the archive holds gzipped, the one a
# build's layers get, and of one that is gunzipped again: there it only
# has to keep the temporary file small.
_KEPT_LEVEL = 9
_SPOOL_LEVEL = 1


def _create_unnamed_in_runtime_dir() -> int:
    """Create a file in RUNTIME_DIR and unlink it. Returns its descriptor."""
    dir_fd = statedir.open_state_dir(RUNTIME_DIR)
    try:
        name = f".backup-layer.{os.getpid()}.{os.urandom(4).hex()}"
        fd, _st = dirfd.open_new_at(dir_fd, name, 0o600, readable=True)
        try:
            os.unlink(name, dir_fd=dir_fd)
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(dir_fd)


def _open_spool():
    """Open the temporary file. Returns (descriptor, its directory).

    An OSError names both directories and why each refused.
    """
    with defer_interrupts():
        try:
            return _create_unnamed_in_runtime_dir(), RUNTIME_DIR
        except OSError as exc:
            refused = exc
        try:
            where = tempfile.gettempdir()
            with tempfile.TemporaryFile(dir=where) as handle:
                return os.dup(handle.fileno()), where
        except OSError as exc:
            raise OSError(
                exc.errno,
                f"no temporary file for the image layer can be made in "
                f"'{quote_path(RUNTIME_DIR)}' ({quote_error(refused)}) or "
                f"in the system temporary directory ({quote_error(exc)})",
            ) from exc


class _SpoolWriter:
    """The temporary file as the layer is written to it.

    Names the temporary file in an error. It can be on another filesystem
    than the archive, and "No space left on device" alone would send the
    user looking at the wrong one.
    """

    def __init__(self, handle, where: str) -> None:
        self._handle = handle
        self._where = where

    def _failed(self, exc: OSError) -> OSError:
        return OSError(
            exc.errno,
            f"cannot write the temporary copy of the image layer in "
            f"'{quote_path(self._where)}': {quote_error(exc)}",
        )

    def write(self, data) -> int:
        try:
            return self._handle.write(data)
        except OSError as exc:
            raise self._failed(exc) from exc

    def flush(self) -> None:
        try:
            self._handle.flush()
        except OSError as exc:
            raise self._failed(exc) from exc


class _SpoolReader:
    """The layer blob as it is copied into the archive, hashed on the way.

    tarfile asks for the exact number of bytes it still needs, so a short
    answer means the file no longer holds what was written to it.
    """

    def __init__(self, source, on_read) -> None:
        self._source = source
        self._on_read = on_read
        self._hasher = hashlib.sha256()

    def read(self, size: int) -> bytes:
        try:
            data = self._source.read(size)
        except (EOFError, zlib.error, gzip.BadGzipFile) as exc:
            raise _changed() from exc
        except OSError as exc:
            raise OSError(
                exc.errno,
                f"cannot read the temporary copy of the image layer: "
                f"{quote_error(exc)}",
            ) from exc
        if len(data) < size:
            raise _changed()
        self._hasher.update(data)
        if self._on_read is not None:
            self._on_read(len(data))
        return data

    @property
    def digest(self) -> str:
        return "sha256:" + self._hasher.hexdigest()


def _changed() -> OSError:
    return OSError(
        errno.EIO,
        "the temporary copy of the image layer was changed by another "
        "program",
    )


class LayerSpool:
    """One image layer in a temporary file. Use it as a context manager.

    ``pack()`` writes the layer, ``descriptor()`` then describes its blob
    for the image manifest, and ``add_to()`` copies the blob into the
    archive. With *gzipped* the blob is the gzipped layer, otherwise the
    plain tar.
    """

    def __init__(self, *, gzipped: bool) -> None:
        self._gzipped = gzipped
        self._fd = None
        self._where = ""
        self._layer = None

    def __enter__(self):
        self._fd, self._where = _open_spool()
        return self

    def __exit__(self, *_exc) -> bool:
        os.close(self._fd)
        self._fd = None
        return False

    @contextlib.contextmanager
    def pack(self):
        """Yield the TarFile whose members become the layer."""
        handle = open(self._fd, "wb", closefd=False)
        try:
            with layer_stream(
                _SpoolWriter(handle, self._where),
                level=_KEPT_LEVEL if self._gzipped else _SPOOL_LEVEL,
            ) as (tf, layer):
                yield tf
        finally:
            # Flushed by now, or the pack failed and what is buffered
            # goes nowhere; a second ENOSPC must not replace the first.
            with contextlib.suppress(OSError):
                handle.close()
        self._layer = layer

    def descriptor(self) -> dict:
        """The packed layer as build_manifest_and_config() takes one."""
        layer = self._layer
        if self._gzipped:
            return {
                "digest": layer.digest, "size": layer.size,
                "diff_id": layer.diff_id, "media_type": OCI_LAYER_MEDIA,
            }
        return {
            "digest": layer.diff_id, "size": layer.tar_size,
            "diff_id": layer.diff_id, "media_type": OCI_LAYER_TAR_MEDIA,
        }

    def add_to(self, tf, arcname: str, *, on_read=None) -> None:
        """Add the layer blob to the archive *tf* as *arcname*.

        *on_read* is called with the size of each piece copied. Raises
        OSError when the bytes copied are not the ones packed.
        """
        blob = self.descriptor()
        os.lseek(self._fd, 0, os.SEEK_SET)
        with contextlib.ExitStack() as stack:
            source = stack.enter_context(
                open(self._fd, "rb", closefd=False)
            )
            if not self._gzipped:
                source = stack.enter_context(
                    gzip.GzipFile(fileobj=source, mode="rb")
                )
            reader = _SpoolReader(source, on_read)
            tf.addfile(blob_member(arcname, blob["size"]), reader)
        if reader.digest != blob["digest"]:
            raise _changed()


__all__ = ("LayerSpool",)
