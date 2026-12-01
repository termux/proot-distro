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

"""A guided tour of the PRoot-Distro Python API, one step at a time.

Each step says what it shows, prints its own code, waits for Enter, and
runs that code -- so what you read is exactly what runs::

    python samples/tour.py

The tour works in a storage of its own, in a temporary folder that is
deleted at the end, so it never sees or changes your containers. It
installs a small image (``--image``, default alpine:3.21), which needs the
network the first time, and it starts sessions, which need a working proot.

``--yes`` runs every step without waiting. ``--offline`` skips the Docker
Hub search, and with a local archive for ``--image`` the tour needs no
network at all; steps that need an image's configuration are then skipped,
and the reset step shows how a specific error class is caught.

Press q at a prompt, or Ctrl-C at any time, to stop. The storage is
deleted either way.
"""

import argparse
import inspect
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from typing import Callable, List, NamedTuple, Optional, Sequence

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
    OperationCancelledError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
    RuntimeConfig,
    UnsupportedOperationError,
)


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    Image metadata, Docker Hub descriptions, events and errors are chosen
    by third parties. Printed raw, an escape sequence in them could
    rewrite the terminal screen or title. Guest commands' own output is
    printed as it is, as if the commands were run here.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def show_event(event: OperationEvent) -> None:
    """The tour's event handler: one line per step the API reports."""
    if event.kind is not EventKind.PROGRESS:
        print(f"    | {_clean(event.message)}", flush=True)


class Tour:
    """What the steps share. In the code shown, it is called ``t``."""

    def __init__(self, image: str, workdir: Path, offline: bool) -> None:
        self.image = image
        self.workdir = workdir
        self.offline = offline
        self.name = "tour"
        self.pd: Optional[ProotDistro] = None
        self.container = None


class Step(NamedTuple):
    title: str
    about: str
    run: Callable[[Tour], None]
    when: Callable[[Tour], bool]


STEPS: List[Step] = []


def step(title: str, about: str, when: Callable[[Tour], bool] = lambda t: True):
    """Register a function as the next step of the tour."""
    def register(function: Callable[[Tour], None]):
        STEPS.append(Step(title, about, function, when))
        return function
    return register


# --- The steps. Each body is printed before it runs. --------------------

@step("Storage of its own",
      "A RuntimeConfig names the folders the API uses. The tour's are in a "
      "temporary folder, so it cannot touch your containers. Without one, "
      "ProotDistro() shares the command line's storage.")
def create_storage(t):
    config = RuntimeConfig(
        t.workdir / "runtime", t.workdir / "cache",
        RuntimeConfig.default().proot_path,  # the CLI's proot
    )
    t.pd = ProotDistro(config, event_handler=show_event)
    print("API version:", API_VERSION)
    print("Containers live in:", t.pd.config.runtime_dir)


@step("Search Docker Hub",
      "search() asks Docker Hub directly. It is the one method that runs in "
      "your own process rather than in a worker.",
      when=lambda t: not t.offline)
def search(t):
    result = t.pd.search("alpine", limit=3)
    for hit in result.hits:
        print(_clean(hit.name), "-", hit.stars, "stars")


@step("Install a container",
      "install() takes an image reference, a URL or a local archive and "
      "returns a ContainerInfo record. The lines starting with | are the "
      "events it reports on the way.")
def install(t):
    t.container = t.pd.install(t.image, name=t.name)
    print("Installed:", t.container)


@step("What is installed",
      "Inventories return tuples of frozen records. Read their fields; "
      "never parse the command line's output.")
def inventory(t):
    for container in t.pd.list_containers():
        origin = container.image_reference or "a local archive"
        print(container.name, "from", _clean(origin))
    for image in t.pd.list_images():
        print("cached:", _clean(image.reference), image.size_bytes, "bytes")


@step("Prepare without starting",
      "inspect_start() prepares a session as start() would and returns "
      "the command, without running anything.")
def inspect_session(t):
    prepared = t.pd.inspect_start(t.name, ["uname", "-a"])
    for line in prepared.shell_command.splitlines():
        print(_clean(line))


@step("Run a command with input and output",
      "start() runs a command in a login shell and returns a "
      "SessionProcess, which works like subprocess.Popen. Leaving the "
      "with block stops and reaps the whole process tree.")
def run_command(t):
    with t.pd.start(
        t.name, ["sh", "-c", "tr a-z A-Z; uname -m"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        out, _err = process.communicate(b"hello from the host\n", timeout=60)
    print(out.decode(errors="replace"), end="")
    print("exit status:", process.returncode)


@step("The image's own command",
      "run() starts the image's Entrypoint and Cmd, as docker run does; "
      "the arguments replace the Cmd.",
      when=lambda t: t.container.image_id is not None)
def run_entrypoint(t):
    with t.pd.run(t.name, ["echo", "Cmd replaced"],
                  stdout=subprocess.PIPE) as process:
        out, _err = process.communicate(timeout=60)
    print(out.decode(errors="replace"), end="")


@step("Files in and out",
      "copy(), sync() and move() use the command line's NAME:PATH syntax "
      "for container paths. A pathlib.Path is always a host path.")
def files(t):
    site = t.workdir / "site"
    (site / "css").mkdir(parents=True)
    (site / "index.html").write_text("<h1>hello</h1>\n")
    (site / "css" / "style.css").write_text("h1 { color: teal }\n")
    t.pd.sync(site, f"{t.name}:/srv/site", checksum=True, delete=True)
    t.pd.copy(site / "index.html", f"{t.name}:/root/index.html")
    t.pd.move(f"{t.name}:/root/index.html", t.workdir / "moved-back.html")
    print("Moved back:", (t.workdir / "moved-back.html").read_text(), end="")
    t.pd.copy(f"{t.name}:/srv/site", t.workdir / "site-check",
              recursive=True)
    print("Synced:", sorted(str(p.relative_to(t.workdir / "site-check"))
                            for p in (t.workdir / "site-check").rglob("*")))


@step("A background session",
      "start_detached() returns once proot runs; the session outlives "
      "your program, with its output appended to a host file. "
      "kill_session() stops its whole process tree.")
def background(t):
    log = t.workdir / "heartbeat.log"
    session = t.pd.start_detached(
        t.name, ["sh", "-c", "while true; do date; sleep 1; done"],
        stdout=log, stderr=subprocess.STDOUT,
    )
    time.sleep(2)
    print("Running:", [s.pid for s in t.pd.list_sessions()])
    print("Log lines so far:", log.read_text().count("\n"))
    print(t.pd.kill_session(session.pid))


@step("Back up into memory, rename, restore",
      "backup() and restore() take a path or any binary stream. restore() "
      "recreates the container named inside the archive.")
def snapshot(t):
    archive = io.BytesIO()
    t.pd.backup(t.name, archive, compression="gzip")
    print("Backup size:", archive.tell(), "bytes")
    t.pd.rename_container(t.name, "tour-before")
    archive.seek(0)
    restored = t.pd.restore(archive)
    print("Restored", restored.container.name, "beside",
          [c.name for c in t.pd.list_containers()])
    t.pd.remove_container("tour-before")


@step("Reset to the image, or not",
      "reset_container() reinstalls from the image. Catch errors by "
      "class: a container from a plain archive has no image, which is "
      "UnsupportedOperationError.")
def reset(t):
    try:
        t.pd.reset_container(t.name)
        print("Reset", t.name, "to its image.")
    except UnsupportedOperationError as exc:
        print("Not for this container:", _clean(exc))


@step("Cancel before it starts",
      "Every method except search() takes a cancel_event. One that is "
      "already set stops the call before any work.")
def cancel(t):
    token = threading.Event()
    token.set()
    try:
        t.pd.install(t.image, name="never-installed", cancel_event=token)
    except OperationCancelledError:
        print("Cancelled. Installed:", [c.name for c in t.pd.list_containers()])


@step("Tidy up",
      "kill_all_sessions() and clear_cache() without arguments act on the "
      "whole storage -- safe here, because the storage is the tour's own.")
def tidy(t):
    t.pd.kill_all_sessions(signal_name="KILL")
    t.pd.remove_container(t.name)
    for image in t.pd.list_images():
        t.pd.remove_image(image.identifier, architecture=image.architecture)
    print("Orphan layers freed:", t.pd.clear_cache(orphan=True).bytes_reclaimed)
    print("Cache emptied:", t.pd.clear_cache().bytes_reclaimed, "bytes")


# --- Running the tour -------------------------------------------------------

def _code(function: Callable) -> str:
    """The body of a step, as it appears in this file."""
    try:
        lines = inspect.getsource(function).splitlines()
    except (OSError, TypeError):
        return "    (the source of this step is not available)"
    start = next(index for index, line in enumerate(lines)
                 if line.startswith("def "))
    return textwrap.indent(textwrap.dedent("\n".join(lines[start + 1:])),
                           "    ")


def _proceed(automatic: bool) -> bool:
    if automatic:
        return True
    try:
        answer = input("Press Enter to run it, or q and Enter to stop: ")
    except EOFError:
        return False
    return answer.strip().lower() not in ("q", "quit")


def _clean_up(tour: Tour) -> None:
    """Stop and remove whatever the tour left, then delete its storage."""
    if tour.pd is not None:
        # The same storage without the event handler: the tour is over,
        # and the cleanup's own steps are not part of it.
        quiet = ProotDistro(tour.pd.config)
        try:
            quiet.kill_all_sessions(signal_name="KILL")
            for container in quiet.list_containers():
                quiet.remove_container(container.name)
        except ProotDistroError as exc:
            print(f"cleanup: {_clean(exc)}", file=sys.stderr)
    try:
        shutil.rmtree(tour.workdir)
    except OSError as exc:
        print(f"Could not delete {tour.workdir}: {_clean(exc)}. Delete it "
              "by hand.", file=sys.stderr)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--yes", action="store_true",
                        help="run every step without waiting")
    parser.add_argument("--offline", action="store_true",
                        help="skip the Docker Hub search")
    parser.add_argument(
        "--image", default="alpine:3.21",
        help="image reference or local archive to install "
             "(default: alpine:3.21)",
    )
    return parser


def _walk(tour: Tour, automatic: bool) -> int:
    """Show and run the steps; return the exit status."""
    print("In the code below, t is the tour's state: t.pd is the "
          "ProotDistro object, t.name the container.")
    try:
        for number, current in enumerate(STEPS, 1):
            print(f"\n== {number}/{len(STEPS)} {current.title} ==")
            print(textwrap.fill(current.about, 76))
            if not current.when(tour):
                print("(skipped here)")
                continue
            print(_code(current.run))
            if not _proceed(automatic):
                print("Stopped.")
                return 0
            current.run(tour)
    except ProotDistroError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    except OSError as exc:
        # The tour's own files, in its temporary folder.
        print(f"tour failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    print("\nThat was the tour. API.md has the details, and the other "
          "samples show each part at work.")
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if not args.yes and not sys.stdin.isatty():
        print("The tour waits for Enter between steps; add --yes to run it "
              "without a terminal.", file=sys.stderr)
        return 2
    tour = Tour(args.image, Path(tempfile.mkdtemp(prefix="pd-tour-")),
                args.offline)
    status = 1
    try:
        status = _walk(tour, args.yes)
    finally:
        # However the tour ended -- a bug included -- its storage goes.
        try:
            _clean_up(tour)
        except KeyboardInterrupt:
            print(f"Cleanup was interrupted. Delete {tour.workdir} by "
                  "hand.", file=sys.stderr)
            status = 130
    return status


if __name__ == "__main__":
    raise SystemExit(main())
