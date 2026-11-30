#!/usr/bin/env python3
#
# Proot-Distro - manage proot containers.
#
# Created by Sylirre <sylirre@termux.dev> for Termux project.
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

"""Back up or restore a container through caller-owned binary streams.

Passing an open binary object instead of a path is useful for sockets,
in-memory buffers, hashing pipelines, and application-managed files. This
sample wraps a host file to calculate its SHA-256 digest while the API writes
or reads it.

Examples::

    python samples/stream_archives.py backup my-container backup.tar.gz
    python samples/stream_archives.py restore backup.tar.gz

Because a stream has no filename, backup compression cannot be inferred from
the suffix. The ``backup`` command therefore defaults to gzip and passes it
explicitly. It opens the destination exclusively and removes partial output if
the operation fails. The API does not close, seek, or flush caller-owned
streams; this script owns those responsibilities through ``with`` blocks.

Restore installs the container under the name stored in the archive. If a
container with that name already exists, it is replaced in place and its
current contents are lost. Back it up first, or rename it, if you need it.
"""

import argparse
import hashlib
import os
from pathlib import Path
import sys
from typing import BinaryIO, Optional, Sequence

# --- Sample preamble: the same in every sample, a test keeps it so. ---
# Run from a source checkout, a sample imports the package beside it, so it
# exercises that checkout rather than an installed copy. A sample copied
# anywhere else adds nothing to the import path: the folder above it could
# hold any module (a json.py, say) that would then shadow Python's own.
_CHECKOUT = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
if __package__ in (None, "") and os.path.isfile(
    os.path.join(_CHECKOUT, "proot_distro", "api", "__init__.py")
):
    sys.path.insert(0, _CHECKOUT)

# Say what is missing instead of failing with a traceback. A new major API
# version may change what the sample relies on, so stop before using one.
try:
    from proot_distro.api import API_VERSION
except ModuleNotFoundError as exc:
    if exc.name not in ("proot_distro", "proot_distro.api"):
        raise
    raise SystemExit(
        "This sample needs a proot-distro package with the Python API: "
        "install it, or run the sample from a source checkout."
    ) from None
if API_VERSION.split(".")[0] != "1":
    raise SystemExit(
        "This sample is written for PRoot-Distro API 1.x, but the installed "
        f"package provides API {API_VERSION}."
    )
# --- End of the sample preamble. ---

from proot_distro.api import ProotDistro, ProotDistroError


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    An error can quote names from the container or the archive, which their
    authors chose. Printed raw, an escape sequence in them could rewrite the
    terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


class HashingWriter:
    """Writable binary stream adapter that counts and hashes accepted bytes."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.digest = hashlib.sha256()
        self.bytes_written = 0

    def writable(self) -> bool:
        return True

    def write(self, data: bytes) -> int:
        # Hash only bytes accepted by the wrapped stream. This remains correct
        # if a custom stream performs a short write.
        written = self.stream.write(data)
        if written is None:
            # BinaryIO.write normally returns an int. Keep the adapter's
            # contract explicit because the API validates short writes.
            raise OSError("archive stream did not report its write count")
        self.digest.update(bytes(data[:written]))
        self.bytes_written += written
        return written

    def hexdigest(self) -> str:
        return self.digest.hexdigest()


class HashingReader:
    """Readable binary stream adapter that hashes bytes consumed by restore."""

    def __init__(self, stream: BinaryIO) -> None:
        self.stream = stream
        self.digest = hashlib.sha256()
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        # Restore controls read sizes, so the adapter forwards every request
        # and hashes exactly the bytes returned to the API.
        data = self.stream.read(size)
        self.digest.update(data)
        self.bytes_read += len(data)
        return data

    def hexdigest(self) -> str:
        return self.digest.hexdigest()


def _parser() -> argparse.ArgumentParser:
    """Build the backup/restore subcommand parser."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="command", required=True)

    backup = commands.add_parser("backup", help="stream a container backup")
    backup.add_argument("container", help="installed container name")
    backup.add_argument("archive", type=Path, help="new host archive path")
    backup.add_argument(
        "--compression",
        choices=("none", "gzip", "bzip2", "xz", "zstd"),
        default="gzip",
        help="stream compression (default: gzip)",
    )

    restore = commands.add_parser(
        "restore",
        help="restore a streamed backup (replaces a container of the same "
             "name)",
    )
    restore.add_argument("archive", type=Path, help="existing host archive path")
    return parser


def _backup(pd: ProotDistro, container: str, archive: Path, compression: str) -> int:
    created = False
    try:
        # Exclusive creation (``x``) prevents the example from overwriting an
        # existing archive. The caller, not the API, owns and closes ``raw``.
        with archive.open("xb") as raw:
            created = True
            stream = HashingWriter(raw)
            result = pd.backup(
                container,
                stream,
                compression=None if compression == "none" else compression,
            )
            # The API does not flush caller-owned streams. Flush and fsync here
            # before reporting that the archive was saved successfully.
            raw.flush()
            os.fsync(raw.fileno())
        print(
            f"Wrote {stream.bytes_written} bytes for {result.container} "
            f"using {result.compression}."
        )
        print(f"SHA-256: {stream.hexdigest()}")
        return 0
    except (OSError, ProotDistroError, KeyboardInterrupt) as exc:
        if created:
            # Stream destinations cannot be published with the API's atomic
            # path replacement. Remove this sample's partial file on failure.
            try:
                archive.unlink()
            except OSError:
                pass
        if isinstance(exc, KeyboardInterrupt):
            print("Interrupted; the partial archive was removed.",
                  file=sys.stderr)
            return 130
        operation = getattr(exc, "operation", "") or "backup"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1


def _restore(pd: ProotDistro, archive: Path) -> int:
    try:
        # HashingReader remains owned by this function. restore() consumes it
        # sequentially but does not close or seek the underlying file.
        with archive.open("rb") as raw:
            stream = HashingReader(raw)
            result = pd.restore(stream)
        print(
            f"Restored {result.container.name} from {stream.bytes_read} bytes."
        )
        print(f"SHA-256: {stream.hexdigest()}")
        return 0
    except KeyboardInterrupt:
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130
    except (OSError, ProotDistroError) as exc:
        operation = getattr(exc, "operation", "") or "restore"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Dispatch one streamed archive operation."""
    args = _parser().parse_args(argv)
    try:
        # No RuntimeConfig means backups operate on the CLI's container state.
        pd = ProotDistro()
    except ProotDistroError as exc:
        print(f"{exc.operation or 'initialize'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    if args.command == "backup":
        return _backup(pd, args.container, args.archive, args.compression)
    return _restore(pd, args.archive)


if __name__ == "__main__":
    raise SystemExit(main())
