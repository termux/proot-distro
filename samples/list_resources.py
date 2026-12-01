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

"""List resources through the basic PRoot-Distro Python API.

This is the safest sample to run first. Inventory calls only read local
PRoot-Distro state. Supplying ``--search`` additionally performs a public
Docker Hub search.

Examples::

    python samples/list_resources.py
    python samples/list_resources.py --search alpine --limit 5
    python samples/list_resources.py --json > inventory.json

The records returned by the API are immutable dataclasses. Applications should
use their fields, rather than parsing the human-readable output of the CLI.
``--json`` shows the other direction: ``dataclasses.asdict()`` turns the same
records into JSON that another program can read. All documented API failures
derive from ``ProotDistroError`` and include the operation name that failed.
"""

import argparse
from dataclasses import asdict
import json
import os
import shlex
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

    Docker Hub descriptions, the command lines of other sessions, and the
    image references and architectures recorded in a container's or the
    cache's metadata are chosen by third parties -- a container can rewrite
    its own metadata -- and an error can quote any of them, or a registry's
    reply. Printed raw, an escape sequence in them could rewrite the
    terminal screen or title.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def _size(value: int) -> str:
    """Format a byte count without requiring a third-party dependency."""
    amount = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if amount < 1024 or unit == "TiB":
            return f"{amount:.0f} {unit}" if unit == "B" else f"{amount:.1f} {unit}"
        amount /= 1024
    return f"{value} B"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _parser() -> argparse.ArgumentParser:
    """Build this sample's command-line parser."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--search",
        metavar="QUERY",
        help="also search public Docker Hub repositories",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=5,
        help="maximum search results to display (default: 5)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print one JSON document instead of text",
    )
    return parser


def _print_json(containers, images, sessions, search) -> None:
    """Print every record as JSON, field for field.

    asdict() follows nested records (a search's hits) and keeps tuples,
    which json writes as arrays. complete is a property, not a field, so
    it is added by hand. ensure_ascii escapes every control and non-ASCII
    character as \\uXXXX: the text arrives exact, and printing the
    document cannot drive the terminal.
    """
    document = {
        "api_version": API_VERSION,
        "containers": [asdict(container) for container in containers],
        "images": [
            dict(asdict(image), complete=image.complete) for image in images
        ],
        "sessions": [asdict(session) for session in sessions],
    }
    if search is not None:
        document["search"] = asdict(search)
    print(json.dumps(document, indent=2, ensure_ascii=True))


def _print_text(containers, images, sessions, search) -> None:
    """Print the records for people, cleaning third-party text."""
    print(f"Containers ({len(containers)}):")
    for container in containers:
        origin = _clean(container.image_reference or "local archive")
        architecture = _clean(container.architecture or "unknown architecture")
        print(f"  {container.name}: {origin} [{architecture}]")
    if not containers:
        print("  (none)")

    print(f"\nCached images ({len(images)}):")
    for image in images:
        state = (
            "complete" if image.complete
            else f"{image.missing_layers} missing"
        )
        reference = _clean(image.reference or image.identifier)
        print(
            f"  {reference}: {_size(image.size_bytes)}, "
            f"{_plural(image.layer_count, 'layer')}, {state}"
        )
    if not images:
        print("  (none)")

    print(f"\nLive sessions ({len(sessions)}):")
    for session in sessions:
        # shlex.join quotes each argument, so "sh -c 'a b'" stays readable
        # as the three arguments it is.
        command = _clean(shlex.join(session.command)) or "(interactive)"
        mode = "detached" if session.detached else "foreground"
        print(
            f"  pid {session.pid}: {session.container} "
            f"[{session.kind}, {mode}] {command}"
        )
    if not sessions:
        print("  (none)")

    if search is not None:
        print(f"\nDocker Hub results ({search.total} total):")
        for hit in search.hits:
            marker = " [official]" if hit.official else ""
            print(f"  {_clean(hit.name)}{marker}: {_clean(hit.description)}")
        if not search.hits:
            print("  (none)")


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Print local inventories and return a process-style status code."""
    args = _parser().parse_args(argv)

    try:
        # With no RuntimeConfig, this facade reads the same local state as the
        # proot-distro command-line utility.
        pd = ProotDistro()

        # Inventory methods return tuples of immutable records. Use their
        # fields directly instead of parsing human-readable CLI output.
        containers = pd.list_containers()
        images = pd.list_images()
        sessions = pd.list_sessions()

        # Unlike the inventory calls above, search() makes a network
        # request to the public Docker Hub search service.
        search = None
        if args.search is not None:
            search = pd.search(args.search, limit=args.limit)
    except ProotDistroError as exc:
        # Specific subclasses can be caught when an application has a recovery
        # strategy. This reporting-only sample handles the common base class.
        operation = exc.operation or "operation"
        print(f"{operation} failed: {_clean(exc)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted.", file=sys.stderr)
        return 130

    if args.json:
        _print_json(containers, images, sessions, search)
    else:
        _print_text(containers, images, sessions, search)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
