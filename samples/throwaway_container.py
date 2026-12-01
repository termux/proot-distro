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

"""Run a command in a container that exists only while it runs.

Like ``docker run --rm``: the image is installed, its Entrypoint and Cmd
run (arguments after ``--`` replace the Cmd), and everything is deleted
afterwards, whether the command succeeded, failed or was interrupted::

    python samples/throwaway_container.py alpine:3.21 -- cat /etc/os-release
    python samples/throwaway_container.py --shell debian:stable

Files can be copied in before the command and out after it, so a tool
from another distribution can work on a host file without a container
left behind::

    python samples/throwaway_container.py alpine:3.21 \\
        --copy-in ./data.csv /tmp/data.csv \\
        --copy-out /tmp/sorted.csv ./sorted.csv \\
        -- sh -c 'sort /tmp/data.csv > /tmp/sorted.csv'

By default the container lives in its own temporary storage, image cache
included, so the image is downloaded on every run and nothing outside a
temporary folder is touched. ``--store DIR`` keeps a storage of its own in
DIR instead: the image cache survives between runs, and only the container
is thrown away. Your normal containers are never involved.

Why not install into the normal storage, or share its image cache? A
cache is protected by locks that live in its runtime folder. Two runtime
folders sharing one cache would not see each other's locks, so one could
clear the cache under the other's install.

A run that is killed (SIGKILL, a power cut) cannot clean up. In a
temporary storage the folder stays in the temporary directory; with
--store, the next run removes the leftover container: each run holds a
lock on a lease file for its container, and a container whose lease is
free has no run left.

``temporary_container()`` is the reusable part: copy it into a program
that needs a short-lived container.
"""

import argparse
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import secrets
import shutil
import sys
import tempfile
from typing import Iterator, List, Optional, Sequence, Tuple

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
    ContainerInfo,
    EventHandler,
    EventKind,
    NotFoundError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
    RuntimeConfig,
)

_PREFIX = "throwaway-"


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    Events and errors can quote the image, a registry's reply or what the
    container holds. Printed raw, an escape sequence in them could
    rewrite the terminal screen or title. The command's own output is not
    filtered: it goes to this terminal as if the command were run here.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def _show(event: OperationEvent) -> None:
    """Report install steps, and warnings and retries from anything.

    The cleanup's own steps ("Removing container...") are left out, as
    docker run --rm leaves them out, and so are progress ticks.
    """
    if event.kind in (EventKind.WARNING, EventKind.RETRY) or (
            event.kind is EventKind.INFO and event.operation == "install"):
        print(_clean(event.message), file=sys.stderr, flush=True)


def _lease_path(store: Path, name: str) -> Path:
    return store / "leases" / f"{name}.lock"


def _lock_lease(path: Path) -> Optional[int]:
    """Lock the lease file at *path*; None while a live run holds it.

    O_NOFOLLOW: a symbolic link planted at the lease path is not
    followed. The lock goes when its process does, however it ends.
    """
    descriptor = os.open(
        str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _release_lease(path: Path, descriptor: int) -> None:
    # Unlinked while still locked, so no other run can lock this file
    # and take it for a leftover's.
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    finally:
        os.close(descriptor)


def _sweep(pd: ProotDistro, store: Path) -> None:
    """Remove the containers of runs that were killed."""
    for container in pd.list_containers():
        if not container.name.startswith(_PREFIX):
            continue
        path = _lease_path(store, container.name)
        descriptor = _lock_lease(path)
        if descriptor is None:
            continue    # its run is alive
        try:
            # A killed run may have left a detached session behind. Only
            # this container's sessions are signalled; other runs share
            # the storage.
            pd.kill_session(container.name, signal_name="KILL")
            pd.remove_container(container.name)
            print(f"Removed {container.name}, which a killed run left.",
                  file=sys.stderr)
        except NotFoundError:
            pass
        finally:
            _release_lease(path, descriptor)


def _teardown(pd: ProotDistro, name: str, *, private: bool) -> None:
    """Stop what still runs in the container, then remove it."""
    if private:
        # The storage is this run's alone: every session in it is ours.
        pd.kill_all_sessions(signal_name="KILL")
    else:
        pd.kill_session(name, signal_name="KILL")
    pd.remove_container(name)


@contextmanager
def temporary_container(
    source: str,
    *,
    store: Optional[Path] = None,
    architecture: Optional[str] = None,
    event_handler: Optional[EventHandler] = None,
) -> Iterator[Tuple[ProotDistro, ContainerInfo]]:
    """Install *source* as a container that is deleted on leaving the block.

    Yields the ProotDistro bound to the private storage and the installed
    ContainerInfo. Without *store*, that storage is a temporary folder,
    deleted at the end. With it, *store* keeps a runtime and cache of its
    own and leftovers of killed runs are swept first. A cleanup failure
    is raised; an exception from the block is then its __context__.
    """
    root = None
    lease = None
    name = _PREFIX + secrets.token_hex(6)
    if store is None:
        root = Path(tempfile.mkdtemp(prefix="pd-throwaway-"))
        base = root
    else:
        base = Path(store)
        (base / "leases").mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        # The same proot as the command line uses: RuntimeConfig.default()
        # reads it from PD_PROOT_BIN.
        pd = ProotDistro(
            RuntimeConfig(base / "runtime", base / "cache",
                          RuntimeConfig.default().proot_path),
            event_handler=event_handler,
        )
        if store is not None:
            # The lease is taken before the container exists, so a
            # sweeping run never finds the container without its lock.
            lease = _lock_lease(_lease_path(base, name))
            _sweep(pd, base)
        # A failed install removes what it made, so nothing to undo here.
        info = pd.install(source, name=name, architecture=architecture)
        try:
            yield pd, info
        finally:
            _teardown(pd, name, private=store is None)
    finally:
        if lease is not None:
            _release_lease(_lease_path(base, name), lease)
        if root is not None:
            # Container trees are removed by the API above; what is left
            # is the storage's own bookkeeping. rmtree does not follow
            # symbolic links. A failure here is only reported: raising it
            # would hide whatever exception is already on its way out.
            try:
                shutil.rmtree(root)
            except OSError as exc:
                print(f"Could not delete the temporary storage {root}: "
                      f"{_clean(exc)}. Delete it by hand.", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        usage="%(prog)s [options] image [-- argument ...]",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "image", help="image reference, URL, or local archive path",
    )
    parser.add_argument(
        "--shell", action="store_true",
        help="open a login shell (or run the arguments in one) instead of "
             "the image's Entrypoint and Cmd",
    )
    parser.add_argument(
        "--copy-in", nargs=2, action="append", default=[],
        metavar=("HOST", "CONTAINER"),
        help="copy a host file or folder in before running; repeatable",
    )
    parser.add_argument(
        "--copy-out", nargs=2, action="append", default=[],
        metavar=("CONTAINER", "HOST"),
        help="copy a file or folder out after running; repeatable",
    )
    parser.add_argument(
        "--store", type=Path,
        help="keep a storage (and its image cache) here between runs",
    )
    parser.add_argument("--architecture", help="image architecture to use")
    return parser


def _split(arguments: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Split off the arguments for the container, after the first ``--``."""
    arguments = list(arguments)
    if "--" in arguments:
        separator = arguments.index("--")
        return arguments[:separator], arguments[separator + 1:]
    return arguments, []


def _run(pd: ProotDistro, info: ContainerInfo, args: argparse.Namespace,
         arguments: List[str]) -> int:
    for host, guest in args.copy_in:
        # A Path is always a host path; NAME:PATH names the container's.
        pd.copy(Path(host), f"{info.name}:{guest}", recursive=True)
    launch = pd.run
    if args.shell:
        launch = pd.start
    elif info.image_id is None:
        # A plain root filesystem archive carries no image configuration,
        # so there is no Entrypoint or Cmd to run.
        print("The archive has no image configuration; using a login "
              "shell.", file=sys.stderr)
        launch = pd.start
    # With no stream arguments the command uses this terminal.
    with launch(info.name, arguments) as process:
        returncode = process.wait()
    status = 128 - returncode if returncode < 0 else returncode
    for guest, host in args.copy_out:
        # Copied even after a failure: logs and partial results help.
        try:
            pd.copy(f"{info.name}:{guest}", Path(host), recursive=True)
        except ProotDistroError as exc:
            print(f"copy failed: {_clean(exc)}", file=sys.stderr)
            status = status or 1
    return status


def main(argv: Optional[Sequence[str]] = None) -> int:
    own, arguments = _split(sys.argv[1:] if argv is None else argv)
    parser = _parser()
    args = parser.parse_args(own)
    # Container paths are absolute: relative to what would be unclear.
    for guest in [pair[1] for pair in args.copy_in] + [
            pair[0] for pair in args.copy_out]:
        if not guest.startswith("/"):
            parser.error(f"container paths start with /: {guest!r}")
    try:
        with temporary_container(
            args.image, store=args.store, architecture=args.architecture,
            event_handler=_show,
        ) as (pd, info):
            return _run(pd, info, args, arguments)
    except ProotDistroError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    except OSError as exc:
        # The temporary folder or the --store folder.
        print(f"storage failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted. If the cleanup was cut short too, the next run "
              "with the same --store removes the container; a temporary "
              "storage stays in the temporary folder.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
