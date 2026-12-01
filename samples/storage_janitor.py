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

"""Find cached images that no container uses, and free their space.

Every install leaves the image's layers in the cache, so that the next
install or reset of that image is quick. On a phone the cache can grow
larger than the containers themselves. This sample shows what the cache
holds and which images no installed container came from::

    python samples/storage_janitor.py

Nothing is removed without ``--apply``. Then the unused images are removed
one by one, after a confirmation, and the layers no remaining image uses
are deleted; ``--build-cache`` also clears the Dockerfile build cache::

    python samples/storage_janitor.py --apply
    python samples/storage_janitor.py --apply --older-than 30 \\
        --keep 'alpine:*' --build-cache

An image counts as used when an installed container records it as its
origin (the same image ID). Removing a cached image never touches an
installed container: a later install or reset just downloads it again.
A container can rewrite the metadata that records its origin, so "used
by" is a good guide, not a guarantee.

The sample works on the same cache as the ``proot-distro`` command. It
never calls ``clear_cache()`` without arguments, which would empty the
whole cache.
"""

import argparse
import fnmatch
import os
import sys
import time
from typing import Dict, List, Optional, Sequence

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
    ImageInfo,
    NotFoundError,
    ProotDistro,
    ProotDistroError,
)

_DAY = 24 * 60 * 60


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    Image references and architectures come from cache metadata, which a
    registry or an image archive supplied, and an error can quote them.
    Printed raw, an escape sequence in them could rewrite the terminal
    screen or title.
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


def _days(text: str) -> float:
    """argparse type: a number of days, zero or more."""
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not 0 <= value < float("inf"):
        raise argparse.ArgumentTypeError(
            f"must be zero or more days: {text!r}"
        )
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="remove the unused images (default: only report)",
    )
    parser.add_argument(
        "--yes", action="store_true",
        help="do not ask for confirmation (needed without a terminal)",
    )
    parser.add_argument(
        "--older-than", type=_days, metavar="DAYS",
        help="only images cached at least this many days ago",
    )
    parser.add_argument(
        "--keep", action="append", default=[], metavar="PATTERN",
        help="never remove images whose reference matches this shell "
             "pattern, such as 'alpine:*'; repeatable",
    )
    parser.add_argument(
        "--build-cache", action="store_true",
        help="with --apply, also clear the Dockerfile build cache",
    )
    return parser


def _label(image: ImageInfo) -> str:
    return _clean(image.reference or image.identifier)


def _removable(image: ImageInfo) -> Optional[str]:
    """Why *image* cannot be removed precisely, or None when it can.

    remove_image() addresses a reference or ID and, without an
    architecture, removes every variant of it -- a variant a container
    uses among them. Without an image ID nothing tells whether any
    container uses it. Both cases are left alone.
    """
    if image.image_id is None:
        return "no image ID recorded"
    if image.architecture is None:
        return "no architecture recorded"
    return None


def _report(images: Sequence[ImageInfo], users: Dict[str, List[str]],
            selected: Sequence[ImageInfo], now: float) -> None:
    total = sum(image.size_bytes for image in images)
    print(f"Cached images: {len(images)}, {_size(total)}")
    for image in images:
        age = max(0, int((now - image.cached_at) // _DAY))
        names = users.get(image.image_id or "", [])
        if names:
            use = "used by " + ", ".join(names)
        elif _removable(image) is not None:
            use = f"kept: {_removable(image)}"
        elif image in selected:
            use = "unused, would be removed"
        else:
            use = "unused, kept"
        layers = f"{image.layer_count} layer{'s' if image.layer_count != 1 else ''}"
        if not image.complete:
            layers += f", {image.missing_layers} missing"
        print(f"  {_label(image)} [{_clean(image.architecture or '?')}] "
              f"{_size(image.size_bytes)}, {layers}, {age} days old: {use}")
    if not images:
        print("  (none)")


def _confirm(question: str) -> bool:
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


def _apply(pd: ProotDistro, selected: Sequence[ImageInfo],
           build_cache: bool) -> int:
    """Remove *selected*, then whatever layers no image uses any more."""
    status = 0
    removed = 0
    for image in selected:
        try:
            pd.remove_image(image.identifier, architecture=image.architecture)
        except NotFoundError:
            # Removed by someone else since the listing: nothing to do.
            continue
        except BusyError as exc:
            # An install, build or push is using it right now.
            print(f"Kept {_label(image)}: {_clean(exc)}", file=sys.stderr)
            status = 1
            continue
        removed += 1
    print(f"Removed {removed} image(s).")

    # remove_image() deleted each image's manifest and those of its layers
    # no other cached image uses; shared layers stay. (While another
    # operation used the cache, those layers were left for the first one
    # to find it free, and the sweep below takes them too.) orphan=True
    # then deletes layers that nothing uses for other reasons, such as an
    # interrupted download. clear_cache() with no flag would empty the
    # whole cache.
    cleanups = [("orphan layers", {"orphan": True})]
    if build_cache:
        cleanups.append(("build cache", {"build_cache": True}))
    for what, flags in cleanups:
        try:
            result = pd.clear_cache(**flags)
        except BusyError as exc:
            print(f"Left the {what}: {_clean(exc)}", file=sys.stderr)
            status = 1
            continue
        print(f"Freed {_size(result.bytes_reclaimed)} of {what}.")
    return status


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.apply and not args.yes and not sys.stdin.isatty():
        print("--apply asks for confirmation on a terminal; add --yes to "
              "run without one.", file=sys.stderr)
        return 2
    try:
        pd = ProotDistro()
        images = pd.list_images()
        containers = pd.list_containers()
        # Image ID -> the containers installed from it. Records can be
        # joined on this field: list_containers() and list_images() both
        # report the image's configuration digest as image_id.
        users: Dict[str, List[str]] = {}
        for container in containers:
            if container.image_id is not None:
                users.setdefault(container.image_id, []).append(
                    container.name
                )
        now = time.time()
        selected = [
            image for image in images
            if _removable(image) is None
            and image.image_id not in users
            and not any(
                fnmatch.fnmatchcase(image.reference or image.identifier,
                                    pattern)
                for pattern in args.keep
            )
            and (args.older_than is None
                 or now - image.cached_at >= args.older_than * _DAY)
        ]
        _report(images, users, selected, now)
        size = sum(image.size_bytes for image in selected)
        print(f"Unused: {len(selected)} image(s), {_size(size)} "
              "(layers they share with other images stay).")
        if not args.apply:
            if selected:
                print("Nothing was removed. Run again with --apply to "
                      "remove them.")
            return 0
        plan = [f"remove {len(selected)} image(s)"] if selected else []
        plan.append("delete the layers no image uses")
        if args.build_cache:
            plan.append("clear the build cache")
        question = " and ".join(plan)
        if not args.yes and not _confirm(
                question[0].upper() + question[1:] + "?"):
            print("Nothing was removed.")
            return 0
        return _apply(pd, selected, args.build_cache)
    except ProotDistroError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
