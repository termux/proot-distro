#
# Proot-Distro - manage proot containers.
#
# Created by Sylirre <sylirre@termux.dev> for Termux project.
# Development assisted by Claude Code (https://claude.ai/code).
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

# Architecture: The one way this package parses JSON it did not just write
# itself: its state files, which a guest can rewrite on Termux, and what a
# registry, an image archive or a Dockerfile holds.
#
# json.loads() raises ValueError for text that is not JSON, and every
# reader catches that. For text nested too deeply (`[[[[...`) it raises
# RecursionError instead, which none of them did: one such manifest.json
# ended `list` in a traceback, whichever container the user meant.
#
# Turning that error into a ValueError is not enough. How deep the parser
# goes depends on the Python version, from about 1000 levels to tens of
# thousands, and json.dump() with an indent stops near 1000 on all of
# them. A document could so be read and then fail where it is written back
# or walked. The limit here is the same everywhere and far below any of
# those, so what has been parsed can also be handled.

import json

# An image manifest or config nests about five levels, the files of this
# program no more than two around one.
MAX_NESTING = 100


def parse_json(raw):
    """Return the value in the JSON text *raw*, a str or bytes.

    Raises ValueError for anything that is not JSON (UnicodeDecodeError
    is one) and for arrays and objects nested deeper than MAX_NESTING.
    """
    try:
        value = json.loads(raw)
    except RecursionError:
        raise ValueError("the JSON text is nested too deeply") from None
    # One level at a time rather than by recursion, which would have the
    # limit this is here to stay clear of.
    level = [value]
    for _ in range(MAX_NESTING + 1):
        level = [
            child for item in level if isinstance(item, (dict, list))
            for child in (item.values() if isinstance(item, dict) else item)
        ]
        if not level:
            return value
    raise ValueError("the JSON text is nested too deeply")


__all__ = ("MAX_NESTING", "parse_json")
