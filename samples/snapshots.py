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

"""Keep dated snapshots of a container and roll it back when needed.

A snapshot is a backup archive with the date in its name and a SHA-256
checksum beside it. Take one before a risky change, and keep the newest
few::

    python samples/snapshots.py create my-debian --keep 5
    python samples/snapshots.py list my-debian
    python samples/snapshots.py rollback my-debian

``guard`` does all of it around one command: it takes a snapshot, runs the
command in the container on this terminal, and offers to roll back if the
command fails (``--auto`` rolls back without asking)::

    python samples/snapshots.py guard my-debian -- \\
        sh -c 'apt-get update && apt-get -y upgrade'

Rolling back replaces the container: whatever changed since the snapshot
is lost. The restore removes the current container before it writes the
old one, so if the restore itself fails, the container is gone until
rollback is run again; the snapshot stays where it was. A container with
running sessions cannot be backed up or restored: stop them first.

Snapshots live in ``$XDG_DATA_HOME/proot-distro-snapshots/<container>/``
(``~/.local/share/...`` without that variable), or under ``--store``. They
hold everything in the container, so the folders are private to you. The
checksum catches an archive damaged on disk or truncated by a copy; it is
no defence against someone who can rewrite both files.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import List, NamedTuple, Optional, Sequence, Tuple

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

from proot_distro.api import (
    BusyError,
    NotFoundError,
    ProotDistro,
    ProotDistroError,
)

# The API's rule for container names. The name becomes a folder name here,
# before any API call could refuse it, so the sample checks it itself:
# a name that passes holds no "/" and is never "." or "..".
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
# Backups to a path take their compression from the suffix.
_SUFFIXES = {
    "gzip": ".tar.gz", "bzip2": ".tar.bz2", "xz": ".tar.xz",
    "zstd": ".tar.zst", "none": ".tar",
}
_STAMP = "%Y%m%dT%H%M%S.%fZ"
_SNAPSHOT_TAIL = r"-(\d{8}T\d{6}\.\d{6}Z)\.tar(?:\.gz|\.bz2|\.xz|\.zst)?"


class Snapshot(NamedTuple):
    path: Path
    stamp: str
    size: int

    @property
    def taken(self) -> str:
        moment = datetime.strptime(self.stamp, _STAMP)
        return moment.strftime("%Y-%m-%d %H:%M:%S UTC")


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    An error can quote what the container or an archive holds. Printed
    raw, an escape sequence there could rewrite the terminal screen or
    title. The guarded command's own output is not filtered: it goes to
    this terminal as if the command were run here.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def _size(value: int) -> str:
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if amount < 1024:
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{amount:.1f} TiB"


def _container(text: str) -> str:
    """argparse type: a valid container name."""
    if not _NAME.fullmatch(text):
        raise argparse.ArgumentTypeError(
            f"not a container name: {text!r} (letters, digits, '_', '.' "
            "and '-', starting with a letter or digit)"
        )
    return text


def _count(text: str) -> int:
    """argparse type: how many snapshots to keep, at least one."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError("keep at least 1 snapshot")
    return value


def _default_store() -> Path:
    data = os.environ.get("XDG_DATA_HOME", "")
    # The specification ignores a relative value.
    if not os.path.isabs(data):
        data = os.path.join(os.path.expanduser("~"), ".local", "share")
    return Path(data, "proot-distro-snapshots")


def _folder(store: Path, container: str, *, create: bool = False) -> Path:
    folder = store / container
    if create:
        # Private: a snapshot holds whatever the container holds.
        store.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder.mkdir(mode=0o700, exist_ok=True)
    return folder


def _snapshots(store: Path, container: str) -> List[Snapshot]:
    """The container's snapshots, oldest first.

    Only regular files named the way this sample names them count, so
    rotation can never delete anything else that ends up in the folder,
    and a symbolic link is never followed.
    """
    pattern = re.compile(re.escape(container) + _SNAPSHOT_TAIL)
    try:
        entries = list(os.scandir(_folder(store, container)))
    except FileNotFoundError:
        return []
    found = []
    for entry in entries:
        match = pattern.fullmatch(entry.name)
        if match and entry.is_file(follow_symlinks=False):
            found.append(Snapshot(
                Path(entry.path), match.group(1),
                entry.stat(follow_symlinks=False).st_size,
            ))
    return sorted(found, key=lambda snapshot: snapshot.stamp)


def _checksum_file(path: Path) -> Path:
    return path.with_name(path.name + ".sha256")


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as archive:
        for chunk in iter(lambda: archive.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _record_checksum(path: Path, digest: str) -> None:
    """Write PATH.sha256 the way sha256sum does, atomically.

    A temporary file in the same folder is renamed over the final name,
    so a crash leaves either no checksum file or a complete one.
    """
    descriptor, temporary = tempfile.mkstemp(
        dir=str(path.parent), prefix=".sha256-",
    )
    try:
        with os.fdopen(descriptor, "w") as out:
            out.write(f"{digest}  {path.name}\n")
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, str(_checksum_file(path)))
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _recorded_checksum(path: Path) -> Optional[str]:
    try:
        text = _checksum_file(path).read_text(encoding="ascii")
    except (OSError, UnicodeError):
        return None
    digest, _, name = text.strip().partition("  ")
    if name != path.name or not re.fullmatch(r"[0-9a-f]{64}", digest):
        return None
    return digest


def _create(pd: ProotDistro, container: str, store: Path, keep: int,
            compression: str) -> Snapshot:
    """Take a snapshot, then delete the oldest beyond *keep*."""
    folder = _folder(store, container, create=True)
    stamp = datetime.now(timezone.utc).strftime(_STAMP)
    path = folder / f"{container}-{stamp}{_SUFFIXES[compression]}"
    # A path output is written aside and renamed into place by the API,
    # so a failed or interrupted backup leaves no half archive. A Path,
    # unlike a string, can never be read as container:path.
    result = pd.backup(container, path)
    _record_checksum(path, _digest(path))
    print(f"Saved {path.name} ({_size(result.size_bytes)}).")
    for old in _snapshots(store, container)[:-keep]:
        for doomed in (old.path, _checksum_file(old.path)):
            try:
                doomed.unlink()
            except FileNotFoundError:
                pass
        print(f"Removed the old snapshot {old.path.name}.")
    return Snapshot(path, stamp, result.size_bytes)


def _list(store: Path, container: str) -> int:
    snapshots = _snapshots(store, container)
    if not snapshots:
        print(f"No snapshots of {container} in {_clean(store)}.")
        return 0
    print(f"Snapshots of {container}, newest last:")
    for snapshot in snapshots:
        checked = (
            "checksum recorded" if _recorded_checksum(snapshot.path)
            else "no checksum file"
        )
        print(f"  {snapshot.path.name}  {snapshot.taken}  "
              f"{_size(snapshot.size)}  {checked}")
    return 0


def _confirm(question: str) -> bool:
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _restore(pd: ProotDistro, container: str, snapshot: Snapshot,
             ask: bool) -> int:
    """Verify *snapshot*, confirm if *ask*, and restore it."""
    expected = _recorded_checksum(snapshot.path)
    if expected is None:
        print(f"warning: {snapshot.path.name} has no checksum file; it "
              "cannot be verified.", file=sys.stderr)
    elif _digest(snapshot.path) != expected:
        print(f"{snapshot.path.name} does not match its checksum: it is "
              "damaged. Nothing was changed.", file=sys.stderr)
        return 1
    else:
        print("Checksum verified.")
    if ask:
        if not sys.stdin.isatty():
            print("Rolling back asks for confirmation on a terminal; add "
                  "--yes to run without one.", file=sys.stderr)
            return 2
        if not _confirm(f"Replace {container} with the snapshot from "
                        f"{snapshot.taken}? Changes made since are lost."):
            print("Nothing was changed.")
            return 0
    result = pd.restore(snapshot.path)
    restored = result.container.name
    if restored != container:
        # The name comes from inside the archive; a file moved between
        # folders brings its own.
        print(f"warning: the archive held the container {restored}, which "
              f"is what was restored.", file=sys.stderr)
    print(f"Rolled {restored} back to {snapshot.taken}.")
    return 0


def _rollback(pd: ProotDistro, container: str, store: Path,
              name: Optional[str], yes: bool) -> int:
    snapshots = _snapshots(store, container)
    if name is not None:
        snapshots = [s for s in snapshots if s.path.name == name]
    if not snapshots:
        wanted = f"named {_clean(name)} " if name is not None else ""
        print(f"No snapshot of {container} {wanted}in {_clean(store)}.",
              file=sys.stderr)
        return 1
    return _restore(pd, container, snapshots[-1], ask=not yes)


def _guard(pd: ProotDistro, args: argparse.Namespace,
           command: List[str]) -> int:
    snapshot = _create(pd, args.container, args.store, args.keep,
                       args.compression)
    try:
        # The command uses this terminal, like run_command.py.
        with pd.start(args.container, command) as process:
            returncode = process.wait()
    except KeyboardInterrupt:
        # The session tree is stopped by now; treat it as a failure.
        print("The command was interrupted.", file=sys.stderr)
        returncode = -2
    if returncode == 0:
        print(f"The command succeeded. {snapshot.path.name} stays as a "
              "restore point.")
        return 0
    status = 128 - returncode if returncode < 0 else returncode
    print(f"The command failed (exit status {status}).", file=sys.stderr)
    if not args.auto:
        if not sys.stdin.isatty():
            print(f"To undo its changes: {os.path.basename(__file__)} "
                  f"rollback {args.container} {snapshot.path.name}",
                  file=sys.stderr)
            return status
        if not _confirm("Roll back to the snapshot taken before it?"):
            return status
    rolled = _restore(pd, args.container, snapshot, ask=False)
    return status if rolled == 0 else rolled


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    # Every command takes --store, after its own name like its other
    # options.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--store", type=Path, default=_default_store(),
        help="folder that holds the snapshots (default: %(default)s)",
    )
    commands = parser.add_subparsers(dest="action", required=True)

    def with_container(name, **options):
        command = commands.add_parser(name, parents=[common], **options)
        command.add_argument("container", type=_container)
        return command

    for name, text in (("create", "take a snapshot"),
                       ("guard", "snapshot, run a command, roll back on "
                                 "failure")):
        command = with_container(name, help=text)
        command.add_argument(
            "--keep", type=_count, default=5,
            help="snapshots to keep for the container (default: 5)",
        )
        command.add_argument(
            "--compression", choices=sorted(_SUFFIXES), default="gzip",
            help="archive compression (default: gzip; zstd needs "
                 "Python 3.14)",
        )
    commands.choices["guard"].add_argument(
        "--auto", action="store_true",
        help="roll back without asking when the command fails",
    )
    commands.choices["guard"].usage = (
        "%(prog)s [options] container -- command ..."
    )
    with_container("list", help="list snapshots, oldest first")
    rollback = with_container("rollback", help="restore a snapshot")
    rollback.add_argument(
        "snapshot", nargs="?",
        help="file name shown by list (default: the newest)",
    )
    rollback.add_argument("--yes", action="store_true",
                          help="do not ask for confirmation")
    return parser


def _split(arguments: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Split off the guarded command, which follows the first ``--``."""
    arguments = list(arguments)
    if "--" in arguments:
        separator = arguments.index("--")
        return arguments[:separator], arguments[separator + 1:]
    return arguments, []


def main(argv: Optional[Sequence[str]] = None) -> int:
    own, command = _split(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(own)
    if (args.action == "guard") != bool(command):
        print("guard needs a command after --, and only guard takes one.",
              file=sys.stderr)
        return 2
    try:
        if args.action == "list":
            return _list(args.store, args.container)
        pd = ProotDistro()
        if args.action == "create":
            _create(pd, args.container, args.store, args.keep,
                    args.compression)
            return 0
        if args.action == "rollback":
            return _rollback(pd, args.container, args.store, args.snapshot,
                             args.yes)
        return _guard(pd, args, command)
    except BusyError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        print("Stop the container's sessions first; background_service.py "
              "status lists the detached ones.", file=sys.stderr)
        return 1
    except NotFoundError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        print("list_containers.py shows the installed containers.",
              file=sys.stderr)
        return 1
    except ProotDistroError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    except OSError as exc:
        # The snapshot folder: unreadable, full, not a folder at all.
        print(f"snapshots failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
