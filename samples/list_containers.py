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

"""List installed containers with the smallest practical API example.

This sample only reads local PRoot-Distro state. It does not download images
or change containers. Run it without arguments::

    python samples/list_containers.py

Each item returned by ``list_containers()`` is a ``ContainerInfo`` record.
Applications should read fields from these records instead of parsing output
from the ``proot-distro`` command-line utility.
"""

import os
import sys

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

    A container's image reference and architecture are recorded in its
    metadata, which the container itself can rewrite. Printed raw, an
    escape sequence there could rewrite the terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def main() -> int:
    """Print every installed container and return a shell status code."""
    try:
        # ProotDistro() uses the same runtime and cache directories as the CLI.
        api = ProotDistro()
        containers = api.list_containers()
    except ProotDistroError as exc:
        # One base exception catches all documented API failures. The
        # operation field identifies which API call reported the error.
        operation = exc.operation or "list_containers"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130

    if not containers:
        print("No containers are installed.")
        return 0

    print("Installed containers:")
    for container in containers:
        # Metadata can be absent for containers restored from older backups or
        # installed from a plain root filesystem archive.
        source = _clean(container.image_reference or "local archive")
        architecture = _clean(
            container.architecture or "unknown architecture"
        )
        print(f"- {container.name}: {source} ({architecture})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
