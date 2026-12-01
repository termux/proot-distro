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

"""Install one container from an OCI image.

This beginner sample demonstrates one state-changing API call. For example::

    python samples/install_container.py alpine:latest beginner-alpine

The first argument is an image reference. The second is the new local
container name. The operation downloads data when it is not already cached.
It refuses to replace an existing container.

While it works, the API reports what it is doing as structured events. The
sample shows them on standard error; on a terminal, download progress
updates a single line.

When installation fails, the class of the error says why. The sample
catches the common classes one by one and suggests what to try next.

The new container is stored in the same location used by the PRoot-Distro
command-line utility. You can inspect it afterward with::

    proot-distro list
"""

import argparse
import os
import shutil
import sys
from typing import Optional, Sequence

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
    AlreadyExistsError,
    AuthenticationError,
    BusyError,
    EventKind,
    NetworkError,
    NotFoundError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
)


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    The image reference and architecture are read from the image, which a
    registry or an archive supplies, and an event or an error can quote a
    registry's reply. Printed raw, an escape sequence in them could
    rewrite the terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


class _Progress:
    """Show API events on standard error while the install runs.

    Events are records rather than text to parse: ``kind`` says what sort
    of news an event is, and progress events carry ``current`` and
    ``total``. On a terminal, progress rewrites one line. In a log or a
    pipe only the steps are written, so the output stays short.
    """

    def __init__(self) -> None:
        self.terminal = sys.stderr.isatty()
        self.line_open = False

    def __call__(self, event: OperationEvent) -> None:
        if event.kind is EventKind.PROGRESS:
            if self.terminal:
                line = _clean(event.message)
                if event.current is not None and event.total:
                    percent = min(100, max(0, int(
                        100 * event.current / event.total
                    )))
                    line += f" ({percent}%)"
                width = shutil.get_terminal_size().columns - 1
                # Carriage return, then ESC [ K: clear the line and redraw.
                print(f"\r\x1b[K{line[:width]}", end="", file=sys.stderr,
                      flush=True)
                self.line_open = True
            return
        self.finish()
        label = "" if event.kind is EventKind.INFO else f"{event.kind.value}: "
        print(f"{label}{_clean(event.message)}", file=sys.stderr, flush=True)

    def finish(self) -> None:
        """Clear a progress line left on the terminal."""
        if self.line_open:
            print("\r\x1b[K", end="", file=sys.stderr, flush=True)
            self.line_open = False


def _failed(exc: ProotDistroError, hint: Optional[str] = None) -> int:
    """Report an API error, and what to try next when there is advice."""
    operation = exc.operation or "install"
    print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
    if hint:
        print(hint, file=sys.stderr)
    return 1


def _parser() -> argparse.ArgumentParser:
    """Build the small command-line interface used by this sample."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("image", help="OCI image reference, such as alpine:latest")
    parser.add_argument("name", help="name for the new local container")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Install the requested image and report the resulting metadata."""
    args = _parser().parse_args(argv)
    progress = _Progress()

    try:
        # The facade shares state with the CLI when no RuntimeConfig is
        # passed. The event handler runs in this thread while install()
        # works.
        api = ProotDistro(event_handler=progress)
        try:
            # install() returns ContainerInfo; there is no need to query
            # the inventory again or parse command-line output.
            container = api.install(args.image, name=args.name)
        finally:
            # Leave the terminal on a clean line, however install ended.
            progress.finish()
    # Catch errors by class, never by message: the text is for people and
    # may change between releases. Every class below is a ProotDistroError,
    # so the last clause catches whatever the others leave.
    except AlreadyExistsError as exc:
        return _failed(exc, "Choose another name, or remove the existing "
                            "container first.")
    except AuthenticationError as exc:
        return _failed(exc, "Check the image name: registries answer a "
                            "missing image like a private one. A private "
                            "image needs credentials (see build_image.py).")
    except NotFoundError as exc:
        return _failed(exc, "Check the image name or the archive path. A "
                            "local archive path starts with /, ./, ../ "
                            "or ~.")
    except NetworkError as exc:
        return _failed(exc, "Check the network connection and try again.")
    except BusyError as exc:
        return _failed(exc, "Another operation is using that container or "
                            "image. Try again once it has finished.")
    except ProotDistroError as exc:
        return _failed(exc)
    except KeyboardInterrupt:
        # The API has already cleaned up its worker before re-raising.
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130

    source = _clean(container.image_reference or args.image)
    architecture = _clean(container.architecture or "unknown architecture")
    print(f"Installed {container.name} from {source} ({architecture}).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
