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

"""CLI adapter for the shared synchronization operation service."""

import sys

from proot_distro.message import crit_error
from proot_distro.operation_errors import (
    BusyFailure,
    NotFoundFailure,
    OperationFailure,
)
from proot_distro.operations.context import OperationContext
from proot_distro.operations.errors import (
    TransferPartialFailure,
    TransferValidationFailure,
)
from proot_distro.operations.sync import sync_path


# Transitional internal name retained for exception classification by older
# worker integrations. It is not part of the public API.
SyncPartialError = TransferPartialFailure


def command_sync(args) -> None:
    """Validate CLI preferences and invoke shared synchronization logic."""
    context = OperationContext(verbose=getattr(args, "verbose", False))
    try:
        sync_path(
            args.source,
            args.destination,
            checksum=getattr(args, "checksum", False),
            delete=getattr(args, "delete", False),
            context=context,
        )
    except TransferPartialFailure:
        sys.exit(1)
    except (BusyFailure, NotFoundFailure, TransferValidationFailure) as exc:
        crit_error(str(exc))
        sys.exit(1)
    except OperationFailure as exc:
        # As in `copy`: what fails during the transfer is reported by the
        # service and marked; what reaches here unreported is a refusal
        # of the request (a path that escapes the container, a source
        # inside the destination it would prune), printed as one.
        if not getattr(exc, "reported", False):
            crit_error(str(exc))
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(1)


__all__ = ("command_sync",)
