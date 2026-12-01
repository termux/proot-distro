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

"""Build an image with events, cancellation, credentials, and custom storage.

At least one ``--tag`` is required. OCI archives can be exported with repeated
``--output`` options, and ``--install-as`` also installs the result as a
container. ``--push`` explicitly publishes every requested tag after a
successful build.

Examples::

    python samples/build_image.py ./context --tag example/app:dev
    python samples/build_image.py ./context --tag example/app:1 \
        --build-arg VERSION=1 --output app.oci.tar --install-as app-test
    python samples/build_image.py ./context --tag registry.example/app:1 \
        --push --cancel-after 300 --login registry.example=me

``--dockerfile -`` reads the Dockerfile from standard input, and
``--output -`` writes an uncompressed OCI archive to standard output, so a
build can sit in a pipeline. Messages then go to standard error::

    printf 'FROM scratch\nCOPY rootfs/ /\n' |
        python samples/build_image.py ./context --tag app:1 \
        --dockerfile - --output - | gzip > app.oci.tar.gz

Registry credentials come from one of two credential providers; secrets are
never accepted as command-line arguments:

* ``--login REGISTRY=USER`` asks for that user's password on the terminal,
  and only when an operation is about to authenticate with that registry.
* The variables ``PD_SAMPLE_REGISTRY``, ``PD_SAMPLE_REGISTRY_USERNAME`` and
  ``PD_SAMPLE_REGISTRY_TOKEN`` supply a token for one registry. All three
  must be set.

Either provider answers only for the registry it was given.

Supplying ``--runtime-dir`` and ``--cache-dir`` creates an isolated
``RuntimeConfig``. Both are required together. Without them, the script uses
the same state as the PRoot-Distro CLI.

Cancellation is cooperative. If its deadline expires, an operation can have
already changed state or written partial stream output. Path outputs retain the
API's atomic publication behavior.
"""

import argparse
import getpass
import math
import os
from pathlib import Path
import sys
import threading
from typing import Callable, Dict, List, Optional, Sequence, TextIO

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
    CredentialProvider,
    CredentialRequest,
    EventKind,
    OperationCancelledError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
    RegistryCredentials,
    RuntimeConfig,
)


def _clean(text: object) -> str:
    """Replace control characters in text that came from outside.

    Event messages carry the output of RUN steps and text from registries
    and base images, and an error can quote a registry's reply. Printed
    raw, an escape sequence in any of them could rewrite the terminal
    screen or title. The pushed digest is cleaned as well: the library
    works it out from what it sent, but this sample does not rely on that.
    """
    return "".join(
        char if char.isprintable() else "?" for char in str(text)
    )


def event_printer(out: TextIO) -> Callable[[OperationEvent], None]:
    """Return an event handler that writes to *out*."""

    def show_event(event: OperationEvent) -> None:
        """Render structured events without parsing their display messages."""
        # operation and phase are stable structured fields. message is
        # intended for display and should not be parsed to infer progress.
        context = "/".join(
            value for value in (event.operation, event.phase) if value
        )
        message = _clean(event.message)
        if event.kind is EventKind.PROGRESS and event.current is not None:
            progress = str(event.current)
            if event.total is not None:
                progress += f"/{event.total}"
            if event.unit:
                progress += f" {event.unit}"
            print(f"[{context}] {progress}: {message}", file=out, flush=True)
        else:
            print(f"[{context}] {event.kind.value}: {message}", file=out,
                  flush=True)

    return show_event


def credentials_from_environment() -> Optional[CredentialProvider]:
    """Create a one-registry credential provider, or return ``None``."""
    registry = os.environ.get("PD_SAMPLE_REGISTRY")
    username = os.environ.get("PD_SAMPLE_REGISTRY_USERNAME")
    token = os.environ.get("PD_SAMPLE_REGISTRY_TOKEN")
    configured = (registry, username, token)
    if not any(configured):
        return None
    if not all(configured):
        raise ValueError(
            "PD_SAMPLE_REGISTRY, PD_SAMPLE_REGISTRY_USERNAME, and "
            "PD_SAMPLE_REGISTRY_TOKEN must be set together"
        )

    # RegistryCredentials redacts its password/token representation, but the
    # secret should still be sourced outside command-line arguments.
    # registry= scopes it: the API never sends it to any other host, even
    # when the Dockerfile names several registries.
    credentials = RegistryCredentials(username, token, registry=registry)

    def provide(request: CredentialRequest) -> Optional[RegistryCredentials]:
        # Requests name the registry in lowercase, "docker.io" for Docker
        # Hub. Returning None requests anonymous authentication.
        if request.registry == credentials.registry:
            return credentials
        return None

    return provide


def _have_terminal() -> bool:
    """Whether the controlling terminal can be opened to ask a question."""
    try:
        descriptor = os.open("/dev/tty", os.O_RDWR | os.O_NOCTTY)
    except OSError:
        return False
    os.close(descriptor)
    return True


def credentials_by_prompt(logins: Sequence[str]) -> Optional[CredentialProvider]:
    """Create a provider that asks for a password once it is needed.

    *logins* are REGISTRY=USER strings. The API asks a provider only when
    an operation is about to authenticate with a registry, so a build
    whose registries all let it in anonymously never asks, and nothing
    secret is typed in advance or kept in shell history. Each registry is
    asked once per run.
    """
    if not logins:
        return None
    # getpass talks to the terminal itself. Without one it would fall back
    # to standard input, which may be carrying the Dockerfile.
    if not _have_terminal():
        raise ValueError("--login needs a terminal to ask for the password")
    users: Dict[str, str] = {}
    for login in logins:
        registry, separator, username = login.partition("=")
        if not separator or not registry or not username:
            raise ValueError(f"--login must be REGISTRY=USER: {login!r}")
        # RegistryCredentials stores a registry the way requests name it:
        # lowercase, and docker.io for Docker Hub's other spellings. One
        # made with a placeholder password checks both names now and gives
        # the spelling to compare requests with.
        key = RegistryCredentials(
            username, "placeholder", registry=registry,
        ).registry
        if key in users:
            raise ValueError(f"--login names {key} more than once")
        users[key] = username
    answers: Dict[str, Optional[RegistryCredentials]] = {}

    def provide(request: CredentialRequest) -> Optional[RegistryCredentials]:
        username = users.get(request.registry)
        if username is None:
            return None
        if request.registry not in answers:
            try:
                password = getpass.getpass(
                    f"Password for {username} at "
                    f"{_clean(request.registry)}: "
                )
            except EOFError:
                password = ""
            # No password typed: go on anonymously; the registry decides.
            answers[request.registry] = (
                RegistryCredentials(
                    username, password, registry=request.registry,
                ) if password else None
            )
        return answers[request.registry]

    return provide


def _build_args(values: Sequence[str]) -> Dict[str, str]:
    """Parse repeated NAME=VALUE options into the API's mapping form."""
    result = {}
    for value in values:
        key, separator, item = value.partition("=")
        if not separator or not key:
            raise ValueError(f"build argument must use NAME=VALUE syntax: {value!r}")
        if key in result:
            raise ValueError(f"build argument was specified more than once: {key}")
        result[key] = item
    return result


def _parser() -> argparse.ArgumentParser:
    """Build the command-line interface for the advanced build sample."""
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("context", type=Path, help="Dockerfile build context")
    parser.add_argument(
        "--tag",
        action="append",
        required=True,
        help="image tag; repeat to create multiple tags",
    )
    parser.add_argument(
        "--dockerfile",
        help="alternate Dockerfile, or - to read it from standard input",
    )
    parser.add_argument(
        "--build-arg",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="Dockerfile build argument; repeat as needed (never put "
        "secrets here: they are visible to RUN steps and image history)",
    )
    parser.add_argument(
        "--output",
        action="append",
        default=[],
        help="new OCI archive path, or - for standard output; repeat as "
        "needed",
    )
    parser.add_argument("--install-as", help="also install this container name")
    parser.add_argument("--architecture", help="target image architecture")
    parser.add_argument("--target", help="target Dockerfile stage")
    parser.add_argument("--no-cache", action="store_true", help="disable build cache")
    parser.add_argument(
        "--push",
        action="store_true",
        help="push every tag after a successful build",
    )
    parser.add_argument(
        "--allow-insecure",
        action="store_true",
        help="allow plain HTTP for an explicitly configured registry",
    )
    parser.add_argument(
        "--login",
        action="append",
        default=[],
        metavar="REGISTRY=USER",
        help="ask for USER's password when REGISTRY wants one; repeatable",
    )
    parser.add_argument("--runtime-dir", type=Path, help="isolated runtime root")
    parser.add_argument("--cache-dir", type=Path, help="isolated cache root")
    parser.add_argument("--proot-path", type=Path, help="specific proot executable")
    parser.add_argument(
        "--cancel-after",
        type=float,
        help="cooperatively cancel after this many seconds",
    )
    return parser


def _config(args: argparse.Namespace) -> Optional[RuntimeConfig]:
    """Create optional isolated storage without changing process globals."""
    if (args.runtime_dir is None) != (args.cache_dir is None):
        raise ValueError("--runtime-dir and --cache-dir must be supplied together")
    if args.runtime_dir is not None:
        return RuntimeConfig(args.runtime_dir, args.cache_dir, args.proot_path)
    if args.proot_path is not None:
        default = RuntimeConfig.default()
        return RuntimeConfig(default.runtime_dir, default.cache_dir, args.proot_path)
    return None


def _discard_stdout() -> None:
    """Point standard output at /dev/null after its reader went away.

    Bytes the failed write left in Python's buffer would otherwise be
    flushed again at exit, and fail again, with an "Exception ignored"
    report.
    """
    try:
        devnull = os.open(os.devnull, os.O_WRONLY)
        try:
            os.dup2(devnull, sys.stdout.fileno())
        finally:
            os.close(devnull)
    except (OSError, ValueError):
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Build and optionally push, returning a process-style status code."""
    args = _parser().parse_args(argv)
    if args.cancel_after is not None and (
        not math.isfinite(args.cancel_after) or args.cancel_after < 0
    ):
        print("--cancel-after must be finite and not negative", file=sys.stderr)
        return 2
    # With --output -, standard output carries the archive, and every
    # message a person reads goes to standard error instead.
    streamed = args.output.count("-")
    if streamed > 1:
        print("--output - can be given only once", file=sys.stderr)
        return 2
    if streamed and sys.stdout.isatty():
        print("Refusing to write an OCI archive to a terminal. Redirect "
              "standard output to a file or a pipe.", file=sys.stderr)
        return 2
    out = sys.stderr if streamed else sys.stdout

    try:
        build_args = _build_args(args.build_arg)
        config = _config(args)
        from_environment = credentials_from_environment()
        by_prompt = credentials_by_prompt(args.login)
        if from_environment is not None and by_prompt is not None:
            raise ValueError(
                "use either the PD_SAMPLE_REGISTRY variables or --login"
            )
        # Event and credential callbacks run synchronously in this caller's
        # thread. Stateful work itself is isolated by the API's worker process.
        pd = ProotDistro(
            config,
            event_handler=event_printer(out),
            credential_provider=from_environment or by_prompt,
        )
    except (ProotDistroError, ValueError) as exc:
        print(f"configuration failed: {_clean(exc)}", file=sys.stderr)
        return 2

    # "-" stands for a standard stream. The API reads and writes it like
    # any binary stream, and never closes it.
    outputs: List[object] = [
        sys.stdout.buffer if output == "-" else Path(output)
        for output in args.output
    ]
    dockerfile: Optional[object] = None
    if args.dockerfile == "-":
        if sys.stdin.isatty():
            print("Reading the Dockerfile from standard input; end it with "
                  "Ctrl-D.", file=sys.stderr)
        dockerfile = sys.stdin.buffer
    elif args.dockerfile is not None:
        dockerfile = Path(args.dockerfile)

    # threading.Event satisfies the API's structural CancellationToken
    # protocol because it supplies is_set(). The timer only requests
    # cancellation; the build cooperatively stops at a safe point.
    cancel = threading.Event()
    timer = None
    if args.cancel_after is not None:
        timer = threading.Timer(args.cancel_after, cancel.set)
        timer.daemon = True
        timer.start()

    try:
        # Path outputs are published atomically by the API. Repeated --output
        # values become a list of requested OCI archives.
        result = pd.build(
            args.context,
            dockerfile=dockerfile,
            tags=args.tag,
            build_args=build_args,
            architecture=args.architecture,
            target=args.target,
            outputs=outputs,
            install_as=args.install_as,
            no_cache=args.no_cache,
            cancel_event=cancel,
        )
        if streamed:
            # The API does not flush caller-owned streams.
            sys.stdout.buffer.flush()
        for image in result.images:
            print(
                f"Built {image.reference or image.identifier} "
                f"({image.size_bytes} bytes, {image.layer_count} layers).",
                file=out,
            )
        for output in result.outputs:
            # A None entry denotes a caller-owned stream output.
            if output is None:
                print("Streamed an OCI archive to standard output.", file=out)
            else:
                print(f"Exported {output}.", file=out)
        if result.installed_container is not None:
            print(f"Installed {result.installed_container.name}.", file=out)

        if args.push:
            # Pushing is intentionally separate from building. A successful
            # local build is not published unless --push was requested.
            for tag in args.tag:
                pushed = pd.push(
                    tag,
                    architecture=args.architecture,
                    allow_insecure=args.allow_insecure,
                    cancel_event=cancel,
                )
                digest = _clean(pushed.manifest_digest or "digest unavailable")
                print(
                    f"Pushed {pushed.registry}/{pushed.repository}:{pushed.tag} "
                    f"as {digest}; uploaded {pushed.bytes_uploaded} bytes.",
                    file=out,
                )
    except BrokenPipeError:
        # The program reading standard output exited before the end.
        _discard_stdout()
        print("build failed: standard output was closed by the program "
              "reading it.", file=sys.stderr)
        return 1
    except OperationCancelledError as exc:
        print(f"{exc.operation or 'operation'} cancelled: {_clean(exc)}",
              file=sys.stderr)
        return 2
    except ProotDistroError as exc:
        print(f"{exc.operation or 'operation'} failed: {_clean(exc)}",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # No signal handler is needed: the API forwards Ctrl-C to its worker,
        # waits for it to clean up, then re-raises. Pressing Ctrl-C again
        # kills the worker at once, without cleanup. cancel_event (see
        # --cancel-after) is the way to stop a build from another thread.
        print("Interrupted after PRoot-Distro cleanup.", file=sys.stderr)
        return 130
    finally:
        if timer is not None:
            timer.cancel()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
