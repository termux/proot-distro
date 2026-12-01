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

# Architecture: The one way a file on disk becomes a member of an archive
# being written. A tar member is a header that states the size, followed
# by exactly that many bytes. The size has to be read before the content,
# so the file can supply fewer bytes than its header promised: a live
# session truncates it after the fstat (`backup` holds only a shared lock
# on purpose), or the read fails partway with EIO.
#
# tarfile.addfile() writes the header first and then raises "unexpected
# end of data" partway through the content. Both callers caught that
# OSError and went on to the next entry, as if nothing had been written.
# But the header and part of the data already were. Every member after
# that one starts inside the space the reader still counts as the short
# member's data. A reader skips over it, so it loses those members without
# an error. Worse, it parses whatever sits at the offset it expects as the
# next header, and that is the content of a later file, which the guest
# wrote.
#
# add_file_member() gives tarfile exactly the number of bytes the header
# promised. What the file does not supply is written as zeros, and the
# shortfall is returned to the caller, so the archive stays well formed and
# the caller decides what a short file means: `backup` warns and goes on, a
# build layer fails. Errors writing the *archive* are not caught here. They
# are the archive's own failure, and swallowing one left it misaligned the
# same way.

import tarfile
from typing import NamedTuple, Optional


class ShortMember(NamedTuple):
    """A member whose file supplied fewer bytes than its header states.

    *missing* is how many bytes were written as zeros in their place.
    *error* is the OSError that stopped the read, or None when the file
    simply ended early (it shrank after its size was taken).
    """

    missing: int
    error: Optional[OSError]


class _ExactReader:
    """Read exactly *size* bytes out of *fh*, padding with zeros.

    tarfile copies a member's content with fixed-size reads that add up to
    the header's size, and treats any short read as fatal. This hands back
    every byte asked for, whatever the file does. Once the file stops
    supplying bytes (an early end of file or an OSError), it is not read
    again. A file truncated and then rewritten would otherwise splice new
    content into the zeros.
    """

    def __init__(self, fh, size: int, on_read=None) -> None:
        self._fh = fh
        self._left = size
        self._on_read = on_read
        self._stopped = False
        self.missing = 0
        self.error: Optional[OSError] = None

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0 or n > self._left:
            n = self._left
        data = b""
        if n and not self._stopped:
            try:
                data = self._fh.read(n) or b""
            except OSError as exc:
                self.error = exc
                data = b""
            if len(data) < n:
                self._stopped = True
        if len(data) < n:
            self.missing += n - len(data)
            data = bytes(data) + bytes(n - len(data))
        self._left -= n
        if n and self._on_read is not None:
            self._on_read(n)
        return data


def add_file_member(
    tf: tarfile.TarFile, info: tarfile.TarInfo, fh, on_read=None,
) -> Optional[ShortMember]:
    """Add *info* to *tf* with its content read from the open file *fh*.

    Exactly ``info.size`` bytes follow the header, so the archive stays
    well formed however the file changes while it is read. Returns None
    when *fh* supplied all of them, otherwise a ShortMember saying how
    many were written as zeros and why.

    *on_read*, when given, is called with the byte count of each slice
    handed to tarfile, padding included, so a progress bar measured from
    ``info.size`` still ends at its total.

    An OSError raised while writing to *tf* propagates. That is the
    archive failing, and nothing after it can be trusted to line up.
    """
    reader = _ExactReader(fh, info.size, on_read)
    tf.addfile(info, reader)
    if reader.missing:
        return ShortMember(reader.missing, reader.error)
    return None


__all__ = ("ShortMember", "add_file_member")
