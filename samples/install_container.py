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

The new container is stored in the same location used by the PRoot-Distro
command-line utility. You can inspect it afterward with::

    proot-distro list
"""

import argparse
import os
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

from proot_distro.api import ProotDistro, ProotDistroError


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    The image reference and architecture are read from the image, which a
    registry or an archive supplies, and an error can quote a registry's
    reply. Printed raw, an escape sequence in them could rewrite the
    terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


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

    try:
        # The facade shares state with the CLI when no RuntimeConfig is passed.
        api = ProotDistro()

        # install() returns ContainerInfo; there is no need to query the
        # inventory again or parse command-line output.
        container = api.install(args.image, name=args.name)
    except ProotDistroError as exc:
        operation = exc.operation or "install"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1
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
