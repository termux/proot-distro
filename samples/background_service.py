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

"""Run a server or daemon in the background, check on it, and stop it.

A detached session keeps running after this script exits. Its input is
/dev/null and its output goes to an append-only log file (or nowhere).

Start a command as a service, wait until its port answers, then stop it::

    python samples/background_service.py start my-alpine --log web.log \\
        --port 8080 -- busybox httpd -f -p 8080
    python samples/background_service.py status
    python samples/background_service.py stop 12345

``--entrypoint`` starts the image's own Entrypoint and Cmd instead, the way
``docker run`` does; arguments after ``--`` then replace the image's Cmd::

    python samples/background_service.py start my-nginx --entrypoint \\
        --redirect-ports --port 80

Android does not let ordinary apps listen on ports below 1024.
``--redirect-ports`` moves such a port up by 2000 (80 becomes 2080), and
``--port`` then waits on the moved port. ``--dry-run`` prints the prepared
proot command without starting anything.

``stop`` takes the PID that ``start`` and ``status`` print, or
``--container NAME`` to stop every session of a container, interactive
shells included. The API sends the signal to the whole process tree,
waits a moment, and escalates by itself if the service ignores it.

The sessions are the same ones ``proot-distro`` lists and stops, because
the sample uses the CLI's storage.
"""

import argparse
import os
import shlex
import socket
import subprocess
import sys
import time
from typing import List, Optional, Sequence, Tuple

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
    EventKind,
    NotFoundError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
)

# Privileged ports move up by this much under redirect_ports. The offset
# is built into proot.
_REDIRECT_OFFSET = 2000
# How often to try the port, and to ask whether the session still runs.
# Every list_sessions() starts a worker process, so it is asked less often.
_PORT_INTERVAL = 0.25
_SESSION_INTERVAL = 1.0


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    A service writes its log, and other sessions' command lines are
    whatever they were given; an error or a setup warning can quote what
    the container holds. Printed raw, an escape sequence in any of them
    could rewrite the terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def _warn(event: OperationEvent) -> None:
    """Show setup warnings; detached sessions report them as events."""
    if event.kind is EventKind.WARNING:
        print(f"warning: {_clean(event.message)}", file=sys.stderr)


def _port(text: str) -> int:
    """argparse type: a TCP port number."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a port: {text!r}") from None
    if not 1 <= value <= 65535:
        raise argparse.ArgumentTypeError(f"not a port: {text!r}")
    return value


def _positive(kind):
    def convert(text: str):
        try:
            value = kind(text)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"not a number: {text!r}"
            ) from None
        if not 0 < value < float("inf"):
            raise argparse.ArgumentTypeError(
                f"must be a positive number: {text!r}"
            )
        return value
    return convert


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    commands = parser.add_subparsers(dest="action", required=True)

    start = commands.add_parser(
        "start", usage="%(prog)s [options] container [-- command ...]",
        help="start a detached service",
    )
    start.add_argument("container", help="installed container")
    start.add_argument(
        "--entrypoint", action="store_true",
        help="run the image's Entrypoint/Cmd; a command replaces the Cmd",
    )
    start.add_argument("--log", help="append the service's output here")
    start.add_argument(
        "--port", type=_port,
        help="wait until this TCP port on 127.0.0.1 answers",
    )
    start.add_argument(
        "--wait", type=_positive(float), default=30.0,
        help="seconds to wait for --port (default: 30)",
    )
    start.add_argument(
        "--redirect-ports", action="store_true",
        help="move ports below 1024 up by 2000 (needed on Android)",
    )
    start.add_argument(
        "--dry-run", action="store_true",
        help="print the prepared proot command instead of starting it",
    )

    status = commands.add_parser("status", help="list detached sessions")
    status.add_argument("container", nargs="?", help="only this container")

    stop = commands.add_parser("stop", help="stop a session")
    target = stop.add_mutually_exclusive_group(required=True)
    target.add_argument("pid", nargs="?", type=_positive(int),
                        help="PID printed by start or status")
    target.add_argument("--container",
                        help="stop every session of this container")
    stop.add_argument(
        "--signal", default="TERM",
        help="signal to send first, such as TERM, INT or HUP (default: TERM)",
    )
    return parser


def _split(arguments: Sequence[str]) -> Tuple[List[str], List[str]]:
    """Split off the guest command, which follows the first ``--``."""
    arguments = list(arguments)
    if "--" in arguments:
        separator = arguments.index("--")
        return arguments[:separator], arguments[separator + 1:]
    return arguments, []


def _failed(exc: ProotDistroError, default: str) -> int:
    print(f"{exc.operation or default} failed: {_clean(exc)}",
          file=sys.stderr)
    return 1


def _log_tail(path: Optional[str], lines: int = 10) -> List[str]:
    """The last *lines* lines of the service's log, cleaned for printing."""
    if path is None:
        return []
    try:
        with open(path, "rb") as log:
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 4096))
            data = log.read()
    except OSError:
        return []
    text = data.decode("utf-8", "replace")
    return [_clean(line) for line in text.splitlines()[-lines:]]


def _alive(pd: ProotDistro, pid: int) -> bool:
    return any(session.pid == pid for session in pd.list_sessions())


def _answers(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _wait_for_port(pd: ProotDistro, pid: int, port: int, seconds: float,
                   log: Optional[str]) -> int:
    """Wait until *port* answers while session *pid* is alive."""
    print(f"Waiting up to {seconds:g} seconds for port {port}...")
    deadline = time.monotonic() + seconds
    next_check = time.monotonic() + _SESSION_INTERVAL
    while time.monotonic() < deadline:
        if _answers(port):
            print(f"Port {port} answers.")
            return 0
        if time.monotonic() >= next_check:
            if not _alive(pd, pid):
                print(f"The service exited before port {port} answered.",
                      file=sys.stderr)
                for line in _log_tail(log):
                    print(f"  | {line}", file=sys.stderr)
                return 1
            next_check = time.monotonic() + _SESSION_INTERVAL
        time.sleep(_PORT_INTERVAL)
    print(
        f"Port {port} did not answer within {seconds:g} seconds. The "
        f"service is still running as PID {pid}.",
        file=sys.stderr,
    )
    return 1


def _start(pd: ProotDistro, args: argparse.Namespace,
           command: List[str]) -> int:
    if not command and not args.entrypoint:
        print("Give the service's command after --, or use --entrypoint.",
              file=sys.stderr)
        return 2
    options = {"redirect_ports": args.redirect_ports}
    if args.dry_run:
        # inspect_* prepare the same launch without starting proot.
        inspect = pd.inspect_run if args.entrypoint else pd.inspect_start
        prepared = inspect(args.container, command, **options)
        print(_clean(prepared.shell_command))
        return 0
    port = args.port
    if port is not None and args.redirect_ports and port < 1024:
        port += _REDIRECT_OFFSET
    # Something else answering already would pass for the service later.
    if port is not None and _answers(port):
        print(f"Port {port} already answers; another program is using it.",
              file=sys.stderr)
        return 1
    # The log is appended to, never truncated, so restarts keep history.
    # Without one, output goes to /dev/null. A detached session cannot
    # write to a pipe: nothing would be left to read it.
    log = os.path.abspath(args.log) if args.log else None
    launch = pd.run_detached if args.entrypoint else pd.start_detached
    session = launch(
        args.container, command, stdout=log,
        stderr=subprocess.STDOUT if log else None, **options,
    )
    print(f"Started PID {session.pid} in {session.container} "
          f"({session.kind} session).")
    if log is not None:
        print(f"Log: {log}")
    print(f"Stop it with: {os.path.basename(__file__)} stop {session.pid}")
    if port is None:
        return 0
    try:
        return _wait_for_port(pd, session.pid, port, args.wait, log)
    except KeyboardInterrupt:
        print(f"Stopped waiting. The service is still running as PID "
              f"{session.pid}.", file=sys.stderr)
        return 130


def _status(pd: ProotDistro, container: Optional[str]) -> int:
    sessions = [
        session for session in pd.list_sessions()
        if session.detached and container in (None, session.container)
    ]
    if not sessions:
        print("No detached sessions are running.")
        return 0
    now = time.time()
    print(f"{'PID':>8}  {'UPTIME':>9}  {'CONTAINER':<20} COMMAND")
    for session in sessions:
        # A session record is checked to hold a finite start time, but not
        # one in the past: a clock change can make it lie ahead.
        uptime = max(0, int(now - session.start_time))
        hours, rest = divmod(uptime, 3600)
        command = shlex.join(session.command) or f"({session.kind})"
        print(f"{session.pid:>8}  {hours:>3}:{rest // 60:02}:{rest % 60:02}  "
              f"{_clean(session.container):<20} {_clean(command)}")
    return 0


def _stop(pd: ProotDistro, args: argparse.Namespace) -> int:
    target = args.container if args.container is not None else args.pid
    # A terminating signal is followed through: the API waits for the
    # tree to exit and escalates if it does not, then reports survivors
    # as an error. It never touches a process that is not a session.
    result = pd.kill_session(target, signal_name=args.signal)
    if not result.pids:
        print(f"No running session matches {target}.", file=sys.stderr)
        return 1
    pids = ", ".join(str(pid) for pid in result.pids)
    print(f"Stopped with {result.signal}: {pids}.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    own, command = _split(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(own)
    if command and args.action != "start":
        print("Only start takes a command after --.", file=sys.stderr)
        return 2
    try:
        # The CLI's storage: these are the sessions proot-distro lists.
        pd = ProotDistro(event_handler=_warn)
        if args.action == "start":
            return _start(pd, args, command)
        if args.action == "status":
            return _status(pd, args.container)
        return _stop(pd, args)
    except NotFoundError as exc:
        _failed(exc, args.action)
        print("list_containers.py shows the installed containers.",
              file=sys.stderr)
        return 1
    except ProotDistroError as exc:
        return _failed(exc, args.action)
    except KeyboardInterrupt:
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
