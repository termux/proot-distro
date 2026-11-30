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

"""Run one foreground command in an existing container.

Install a container first, then provide its name and a command::

    python samples/run_command.py beginner-alpine uname -a

Place ``--`` before a command option that should not be interpreted by this
sample::

    python samples/run_command.py beginner-alpine -- ls -la /

If no command is supplied, the sample runs ``uname -a``. Standard input,
standard output, and standard error remain connected to the current terminal.
"""

import argparse
import os
import sys
from typing import List, Optional, Sequence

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

    An error can quote what the container holds, such as its configured
    shell or working directory. Printed raw, an escape sequence there could
    rewrite the terminal screen or title. The guest command's own output is
    not filtered: it goes to this terminal as if the command were run here.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def _parser() -> argparse.ArgumentParser:
    """Build the command-line interface used by the example."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("container", help="name of an installed container")
    parser.add_argument(
        "command",
        nargs=argparse.REMAINDER,
        help="guest command and its arguments (default: uname -a)",
    )
    return parser


def _command(values: Sequence[str]) -> List[str]:
    """Remove argparse's optional separator and provide a useful default."""
    command = list(values)
    if command and command[0] == "--":
        command.pop(0)
    return command or ["uname", "-a"]


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Start the command, wait for it, and return a simple status code."""
    args = _parser().parse_args(argv)
    command = _command(args.command)

    try:
        api = ProotDistro()

        # start() creates a login-style session. With no stdout or stderr
        # arguments, the child inherits this script's terminal streams.
        #
        # SessionProcess is a context manager. Leaving the block terminates and
        # reaps the tracked process tree if waiting raises an exception.
        with api.start(args.container, command) as process:
            returncode = process.wait()
    except ProotDistroError as exc:
        operation = exc.operation or "start"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130

    if returncode != 0:
        print(
            f"Guest command exited with status {returncode}.",
            file=sys.stderr,
        )
        # Pass the guest's own status on, like a normal wrapper. A negative
        # value means it was killed by a signal; use the shell convention.
        return 128 - returncode if returncode < 0 else returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
