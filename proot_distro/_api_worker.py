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

"""Short-lived configured executor for stateful API operations.

Shared services own migrated mutation pipelines, while the remaining session
adapters still use process-oriented command handlers.
Neither their global state nor control flow may leak into an embedding
application. This module runs one operation in a fresh process, applies that
instance's paths before importing stateful modules, streams bounded event
frames through a private descriptor, and reports a small JSON result to its
parent. It is an implementation detail, not a daemon or client-server
protocol.

It sits beside the package rather than inside ``proot_distro.api`` because
every call starts one, and importing a module runs its package's
``__init__`` first. The public package's one loads the whole facade
(models, configuration, credentials and what they import), none of which
a worker uses; it was the larger part of every worker's start-up.
"""

import json
import os
import socket
import sys
import urllib.parse
from contextlib import contextmanager
from dataclasses import asdict

from proot_distro.message import capture_log_events, quote_error, set_quiet
from proot_distro.progress import capture_progress_events


_MAX_INPUT_BYTES = 1024 * 1024
_MAX_EVENT_BYTES = 64 * 1024
_MAX_CREDENTIAL_RESPONSE_BYTES = 1024 * 1024


class _WorkerFailure(Exception):
    """A structured operation failure returned to the API parent."""

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


class _CredentialChannel:
    """Synchronous registry credential requests over a private socket."""

    def __init__(self, fd: int) -> None:
        os.set_inheritable(fd, False)
        self._socket = socket.socket(fileno=fd)
        self._buffer = bytearray()
        self._cache = {}

    def close(self) -> None:
        self._socket.close()

    def _readline(self) -> bytes:
        while b"\n" not in self._buffer:
            chunk = self._socket.recv(65536)
            if not chunk:
                raise RuntimeError("credential provider channel closed")
            self._buffer.extend(chunk)
            if len(self._buffer) > _MAX_CREDENTIAL_RESPONSE_BYTES:
                raise RuntimeError("credential provider response is too large")
        line, _, remainder = self._buffer.partition(b"\n")
        self._buffer[:] = remainder
        return bytes(line)

    def __call__(self, registry: str, repository: str, actions: str):
        key = (registry, repository, actions)
        if key in self._cache:
            return self._cache[key]
        request = json.dumps({
            "registry": registry,
            "repository": repository,
            "actions": actions,
        }, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        self._socket.sendall(request)
        try:
            response = json.loads(self._readline())
        except (TypeError, ValueError, UnicodeDecodeError, RecursionError):
            raise RuntimeError(
                "credential provider response is invalid"
            ) from None
        if not isinstance(response, dict):
            raise RuntimeError("credential provider response is invalid")
        if response.get("error"):
            raise RuntimeError("credential provider failed")
        credentials = response.get("credentials")
        if credentials is None:
            result = None
        elif isinstance(credentials, dict):
            username = credentials.get("username")
            password = credentials.get("password")
            if not isinstance(username, str) or not isinstance(password, str):
                raise RuntimeError("credential provider response is invalid")
            result = (username, password)
        else:
            raise RuntimeError("credential provider response is invalid")
        self._cache[key] = result
        return result


def _credential_channel_from_env():
    raw = os.environ.pop("_PROOT_DISTRO_CREDENTIAL_FD", "")
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit():
        raise RuntimeError("credential provider descriptor is invalid")
    return _CredentialChannel(int(raw))


def _open_stream(options: dict, name: str, mode: str):
    """Open one inherited API stream descriptor and prevent exec leakage."""
    streams = options.get("_stream_fds")
    if not isinstance(streams, dict):
        return None
    fd = streams.get(name)
    if isinstance(fd, bool) or not isinstance(fd, int) or fd <= 2:
        return None
    os.set_inheritable(fd, False)
    return os.fdopen(fd, mode)


def _channel_fd_from_env(name: str):
    """Take an inherited API channel descriptor from the environment."""
    raw = os.environ.pop(name, "")
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit():
        raise ValueError(f"{name} is not a valid descriptor")
    fd = int(raw)
    if fd <= 2:
        raise ValueError(f"{name} is not a valid descriptor")
    os.set_inheritable(fd, False)
    return fd


def _encode_event(event: dict) -> bytes:
    """Return one newline-terminated, ASCII-only JSON event frame."""
    return json.dumps(
        event, ensure_ascii=True, separators=(",", ":")
    ).encode("ascii") + b"\n"


def _write_event(fd: int, event: dict) -> None:
    """Write one bounded newline-delimited event frame."""
    data = _encode_event(event)
    if len(data) > _MAX_EVENT_BYTES:
        # A long log line or registry error body must not abort an
        # otherwise healthy operation: shorten the free-form message
        # until the frame fits. Only a frame that is oversized even
        # without its message (a pathological resource/phase) is fatal.
        message = event.get("message")
        if not isinstance(message, str):
            raise RuntimeError("operation event is too large")
        marker = "... [truncated]"
        keep = len(message)
        while keep > 0:
            keep //= 2
            shortened = dict(event, message=message[:keep] + marker)
            data = _encode_event(shortened)
            if len(data) <= _MAX_EVENT_BYTES:
                break
        else:
            raise RuntimeError("operation event is too large")
    while data:
        written = os.write(fd, data)
        data = data[written:]


def _safe_source_resource(source):
    """Return a display-safe source without URL credentials or queries."""
    if not isinstance(source, str) or not source:
        return None
    try:
        parsed = urllib.parse.urlsplit(source)
    except ValueError:
        return None
    if not parsed.scheme or not parsed.netloc:
        return source
    authority = parsed.netloc.rsplit("@", 1)[-1]
    return urllib.parse.urlunsplit((
        parsed.scheme, authority, parsed.path, "", "",
    ))


def _default_event_resource(operation: str, options: dict):
    """Identify the operation's primary subject for otherwise bare events."""
    if operation == "install":
        return options.get("name") or _safe_source_resource(
            options.get("source")
        )
    if operation in ("remove_container", "reset_container"):
        return options.get("name")
    if operation == "rename_container":
        return options.get("new_name")
    if operation in ("copy", "move", "sync"):
        return options.get("destination")
    if operation == "backup":
        return options.get("name")
    if operation == "restore":
        return options.get("archive")
    if operation == "build":
        tags = options.get("tags")
        if isinstance(tags, list) and tags:
            return tags[0]
        return options.get("install_as") or options.get("path")
    if operation == "push":
        return options.get("image_ref")
    if operation == "remove_image":
        return options.get("identifier")
    if operation in (
        "start_detached", "run_detached", "inspect_start", "inspect_run",
    ):
        return options.get("container")
    if operation == "kill_session":
        return options.get("target")
    return None


def _enable_structured_locks() -> None:
    """Turn context-manager lock conflicts into structured failures."""
    from proot_distro.locking import _FlockBase

    def enter(lock):
        if not lock.acquire():
            detail = lock.blocked_detail()
            if detail:
                message = (
                    f"cannot lock {lock._label} '{lock._display}': {detail}"
                )
            else:
                message = (
                    f"{lock._label} '{lock._display}' is busy"
                    f"{lock.holder_hint()}."
                )
            raise _WorkerFailure("busy", message)
        return lock

    _FlockBase.__enter__ = enter


def _write_error(kind: str, message: str) -> None:
    _write_result({"_error": {"kind": kind, "message": message}})


def _recovery(exc: BaseException) -> str:
    """The note attach_recovery() left on *exc*, or ''."""
    note = getattr(exc, "recovery", None)
    return note if isinstance(note, str) else ""


def _no_credentials(_registry: str, _repository: str, _actions: str):
    """Anonymous registry access for a caller that configured none."""
    return None


@contextmanager
def _registry_credentials():
    """Resolve registry credentials only through the parent's channel.

    The worker never reads PD_DOCKER_AUTH and never receives a secret in
    its request. Each registry it is about to authenticate with is named
    to the parent, which applies the caller's scoping rules and answers
    with credentials for that registry or with none. Asking at the moment
    of use matters for reset: the registry comes out of the container's
    manifest, which a guest can rewrite, so credentials chosen earlier for
    the registry it said then must not go to the one it says now.
    """
    from proot_distro.helpers.docker.transport import use_basic_auth_provider

    os.environ.pop("PD_DOCKER_AUTH", None)
    channel = _credential_channel_from_env()
    try:
        with use_basic_auth_provider(channel or _no_credentials):
            yield
    finally:
        if channel is not None:
            channel.close()


def _image_result(image) -> dict:
    """Serialize an internal cached-image record to the public API shape."""
    return {
        "identifier": image.identifier,
        "reference": image.reference or None,
        "repository": image.repository or None,
        "architecture": image.architecture or None,
        "image_id": image.image_id or None,
        "size_bytes": image.size_bytes,
        "layer_count": image.layer_count,
        "missing_layers": image.missing_layers,
        "created": image.created or None,
        "cached_at": image.cached_at,
    }


def _list_containers(_options: dict) -> dict:
    from proot_distro.operations import list_containers

    return {"items": [asdict(item) for item in list_containers()]}


def _list_images(_options: dict) -> dict:
    from proot_distro.operations import list_images

    return {"items": [_image_result(item) for item in list_images()]}


def _list_sessions(_options: dict) -> dict:
    from proot_distro.operations import list_sessions

    return {"items": [asdict(item) for item in list_sessions()]}


def _container_result(name: str) -> dict:
    """The inventory record of *name*, as list_containers reports it.

    Returned by every operation that leaves a container behind, so the
    parent describes it without starting a second, listing worker.
    """
    from proot_distro.operations.inventory import container_record

    return asdict(container_record(name))


def _install(options: dict) -> dict:
    from proot_distro.operations.install import install_container

    with _registry_credentials():
        result = install_container(
            options["source"],
            name=options.get("name"),
            architecture=options.get("architecture"),
            allow_insecure=options.get("allow_insecure", False),
        )
    return {"container": _container_result(result.name)}


def _remove(options: dict) -> dict:
    from proot_distro.operations import remove_container

    name = options["name"]
    # Read before the removal: afterwards there is nothing to describe.
    # The service takes the lock and checks existence itself.
    former = _container_result(name)
    result = remove_container(name)
    former["name"] = result.name
    return {"container": former}


def _rename(options: dict) -> dict:
    from proot_distro.operations import rename_container

    old_name = options["old_name"]
    new_name = options["new_name"]
    result = rename_container(old_name, new_name)
    return {"container": _container_result(result.new_name)}


def _reset(options: dict) -> dict:
    from proot_distro.operations.reset import reset_container

    with _registry_credentials():
        result = reset_container(options["name"])
    return {"container": _container_result(result.name)}


def _copy(options: dict) -> dict:
    from proot_distro.operations.copy import copy_path, move_path

    if options.get("move", False):
        result = move_path(options["source"], options["destination"])
    else:
        result = copy_path(
            options["source"],
            options["destination"],
            recursive=options.get("recursive", False),
        )
    return {
        "source": result.source,
        "destination": result.destination,
    }


def _sync(options: dict) -> dict:
    from proot_distro.operations.sync import sync_path

    result = sync_path(
        options["source"],
        options["destination"],
        checksum=options.get("checksum", False),
        delete=options.get("delete", False),
    )
    return {
        "source": result.source,
        "destination": result.destination,
    }


def _backup(options: dict) -> dict:
    from proot_distro.operations.backup import backup_container

    output = options["output"]
    output_stream = _open_stream(options, "backup_output", "wb")
    compression = options.get("compression")
    if output is None:
        if output_stream is None:
            raise ValueError("backup output is not valid")
    try:
        result = backup_container(
            options["name"],
            output_path=output,
            output_file=output_stream,
            archive_type=options.get("archive_type", "normal"),
            compression=compression,
            tag=options.get("tag"),
        )
    finally:
        if output_stream is not None:
            output_stream.close()
    return {
        "container_name": result.container_name,
        "output": result.output,
        "compression": result.compression,
        "size_bytes": result.size_bytes,
    }


def _restore(options: dict) -> dict:
    from proot_distro.operations.restore import restore_container

    archive = options["archive"]
    archive_stream = _open_stream(options, "restore_input", "rb")
    if archive is None and archive_stream is None:
        raise ValueError("restore input is not valid")
    try:
        result = restore_container(
            archive_path=archive, archive_file=archive_stream
        )
    finally:
        if archive_stream is not None:
            archive_stream.close()
    return {
        "container": _container_result(result.container_name),
        "archive": result.archive,
    }


def _build(options: dict) -> dict:
    from proot_distro.operations.build import build_image

    build_output_fd = _channel_fd_from_env(
        "_PROOT_DISTRO_BUILD_OUTPUT_FD"
    )
    build_path = options["path"]
    dockerfile = options.get("dockerfile")
    dockerfile_stream = _open_stream(
        options, "dockerfile_input", "rb"
    )
    service_outputs = []
    output_files = []
    for index, output in enumerate(options.get("outputs") or []):
        if output is not None:
            service_outputs.append(output)
        else:
            stream = _open_stream(options, f"build_output_{index}", "wb")
            if stream is None:
                raise ValueError("build output stream is not valid")
            output_files.append(stream)
            service_outputs.append(stream)
    try:
        with _registry_credentials():
            result = build_image(
                build_path,
                dockerfile_path=dockerfile,
                dockerfile_file=dockerfile_stream,
                tags=options.get("tags") or (),
                build_args=options.get("build_args") or {},
                architecture=options.get("architecture"),
                target_stage=options.get("target"),
                emulator=options.get("emulator"),
                outputs=service_outputs,
                install_as=options.get("install_as"),
                no_cache=options.get("no_cache", False),
                quiet=True,
                build_output_fd=build_output_fd,
            )
    finally:
        if dockerfile_stream is not None and not dockerfile_stream.closed:
            dockerfile_stream.close()
        for output_file in output_files:
            output_file.close()
        if build_output_fd is not None:
            os.close(build_output_fd)

    return {
        "images": [_image_result(image) for image in result.images],
        "outputs": list(result.outputs),
        "installed_container": (
            _container_result(result.installed_container.name)
            if result.installed_container is not None else None
        ),
    }


def _push(options: dict) -> dict:
    from proot_distro.operations.push import push_image

    with _registry_credentials():
        result = push_image(
            options["image_ref"],
            architecture=options.get("architecture"),
            allow_insecure=options.get("allow_insecure", False),
        )
    return {
        "registry": result.registry,
        "repo": result.repository,
        "tag": result.tag,
        "manifest_digest": result.manifest_digest,
        "bytes_uploaded": result.bytes_uploaded,
    }


def _remove_image(options: dict) -> dict:
    from proot_distro.operations import remove_image

    result = remove_image(
        options["identifier"], architecture=options.get("architecture")
    )
    return {
        "removed": [_image_result(image) for image in result.removed],
    }


def _clear_cache(options: dict) -> dict:
    from proot_distro.operations import clear_cache

    result = clear_cache(
        orphan=options.get("orphan", False),
        build_cache=options.get("build_cache", False),
    )
    return {
        "bytes_before": result.bytes_before,
        "bytes_after": result.bytes_after,
    }


def _kill_session(options: dict) -> dict:
    from proot_distro.operations.session_signals import signal_sessions

    result = signal_sessions(
        options.get("target"),
        all_sessions=options.get("all", False),
        signal_name=options.get("signal"),
    )
    return {"pids": list(result.pids)}


def _open_detached_logs(session_options: dict):
    """Open the caller's append-only log paths; return (stdout, stderr).

    The paths are the caller's own host paths, opened as the caller asked.
    One that cannot be opened (a directory, a missing parent, no
    permission) is the caller's argument at fault, so it is reported as
    such rather than as an operation failure.
    """
    stdout_fd = stderr_fd = None
    # O_NONBLOCK only for the open: a FIFO with no reader would otherwise
    # block it forever, with the container lock held; this way it fails
    # with ENXIO. The descriptor is made blocking again for the session.
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NONBLOCK
    flags |= getattr(os, "O_CLOEXEC", 0)
    stdout_path = session_options.get("detach_stdout")
    stderr_path = session_options.get("detach_stderr")
    current = "stdout"

    def open_log(path):
        fd = os.open(path, flags, 0o666)
        try:
            os.set_blocking(fd, True)
        except OSError:
            os.close(fd)
            raise
        return fd

    try:
        if stdout_path is not None:
            stdout_fd = open_log(stdout_path)
        current = "stderr"
        if stderr_path == "stdout":
            stderr_fd = stdout_fd
        elif stderr_path is not None:
            stderr_fd = open_log(stderr_path)
    except OSError as exc:
        if stdout_fd is not None:
            os.close(stdout_fd)
        raise _WorkerFailure(
            "invalid_argument",
            f"cannot open the {current} log: {quote_error(exc)}",
        ) from exc
    return stdout_fd, stderr_fd


def _start_detached(options: dict) -> dict:
    from proot_distro.operations.session_prepare import prepare_session
    from proot_distro.session_runtime import detach_session

    session_options = options.get("options") or {}
    kind = options.get("kind")
    with prepare_session(
        kind,
        options.get("container"),
        options.get("arguments") or (),
        options=session_options,
    ) as prepared:
        # Opened only once the container is known and locked, so a call
        # naming a missing container creates no log files.
        stdout_fd, stderr_fd = _open_detached_logs(session_options)
        try:
            pid = detach_session(
                prepared, stdout_fd=stdout_fd, stderr_fd=stderr_fd
            )
        finally:
            for fd in {stdout_fd, stderr_fd} - {None}:
                os.close(fd)
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError("detached session did not return a valid PID")
    return {"pid": pid, "container": options["container"], "kind": kind}


def _inspect_session(options: dict) -> dict:
    from proot_distro.operations.session_prepare import prepare_session

    kind = options.get("kind")
    with prepare_session(
        kind,
        options.get("container"),
        options.get("arguments") or (),
        options=options.get("options") or {},
        inspect=True,
    ) as prepared:
        launch = prepared.launch
        return {
            "container": launch.container,
            "kind": launch.kind,
            "executable": launch.executable,
            "argv": list(launch.argv),
            "environment": [list(item) for item in launch.environment],
            "inner_command": list(launch.inner_command),
            "rootfs": launch.rootfs,
            "work_dir": launch.work_dir,
            "user": launch.user,
            "shell_command": launch.shell_command,
        }


_OPERATIONS = {
    "list_containers": _list_containers,
    "list_images": _list_images,
    "list_sessions": _list_sessions,
    "install": _install,
    "remove_container": _remove,
    "rename_container": _rename,
    "reset_container": _reset,
    "copy": _copy,
    "move": _copy,
    "sync": _sync,
    "backup": _backup,
    "restore": _restore,
    "build": _build,
    "push": _push,
    "remove_image": _remove_image,
    "clear_cache": _clear_cache,
    "kill_session": _kill_session,
    "start_detached": _start_detached,
    "run_detached": _start_detached,
    "inspect_start": _inspect_session,
    "inspect_run": _inspect_session,
}


def _read_request() -> tuple:
    raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
    if len(raw) > _MAX_INPUT_BYTES:
        raise ValueError("operation request is too large")
    request = json.loads(raw)
    if not isinstance(request, dict):
        raise ValueError("operation request must be an object")
    operation = request.get("operation")
    options = request.get("options")
    if operation not in _OPERATIONS or not isinstance(options, dict):
        raise ValueError("operation request is not valid")
    return operation, options


def _write_result(result: dict) -> None:
    data = json.dumps(result, ensure_ascii=True, separators=(",", ":"))
    sys.stdout.write(data + "\n")
    sys.stdout.flush()


def main() -> int:
    """Execute one operation read from stdin; return a process exit code."""
    os.umask(0o022)
    set_quiet(True)
    events = []
    errors = []
    operation = ""
    event_resource = None
    event_fd = _channel_fd_from_env("_PROOT_DISTRO_EVENT_FD")

    def record(kind, text, phase, resource):
        event = {
            "kind": "warning" if kind == "error" else kind,
            "message": text,
            "phase": phase,
            "resource": resource or event_resource,
        }
        if event_fd is None:
            events.append(event)
        else:
            _write_event(event_fd, event)
        if kind == "error":
            errors.append(text)

    def record_progress(
        message, current, total, unit, phase, resource,
    ):
        event = {
            "kind": "progress",
            "message": message,
            "current": current,
            "total": total,
            "unit": unit,
            "phase": phase,
            "resource": resource or event_resource,
        }
        if event_fd is None:
            # A directly-invoked worker has no live event consumer. Coalesce
            # adjacent updates so its fallback result remains bounded.
            if (events and events[-1].get("kind") == "progress"
                    and events[-1].get("message") == message
                    and events[-1].get("unit") == unit
                    and events[-1].get("phase") == phase
                    and events[-1].get("resource") == event["resource"]):
                events[-1] = event
            else:
                events.append(event)
        else:
            _write_event(event_fd, event)

    try:
        operation, options = _read_request()
        event_resource = _default_event_resource(operation, options)
        _enable_structured_locks()
        with capture_log_events(record):
            with capture_progress_events(record_progress):
                result = _OPERATIONS[operation](options)
    except _WorkerFailure as exc:
        _write_error(exc.kind, str(exc))
        return 1
    except SystemExit as exc:
        for message in errors:
            sys.stderr.write(f"Error: {message}\n")
        sys.stderr.flush()
        message = errors[-1] if errors else f"operation exited: {exc.code}"
        _write_error("operation", message)
        code = exc.code if isinstance(exc.code, int) else 1
        return code if code != 0 else 1
    except KeyboardInterrupt as exc:
        # A cancellation's message is the parent's to write, and the note
        # of what the cancel cost (operation_errors.attach_recovery) is
        # handed to it for that.
        recovery = _recovery(exc)
        if recovery:
            _write_error("cancelled", recovery)
        return 130
    except Exception as exc:
        # What the failure cost the user, appended to whichever message
        # is reported for it (operation_errors.attach_recovery).
        recovery = _recovery(exc)

        def report(kind: str, message: str) -> None:
            if recovery:
                message = f"{message} {recovery}"
            _write_error(kind, message)

        from proot_distro.operation_errors import (
            AlreadyExistsFailure,
            BusyFailure,
            IntegrityFailure,
            NetworkFailure,
            NotFoundFailure,
            RegistryAuthenticationError,
            UnsupportedFailure,
        )
        if isinstance(exc, RegistryAuthenticationError):
            report("authentication", quote_error(exc))
            return 1
        if isinstance(exc, AlreadyExistsFailure):
            report("already_exists", quote_error(exc))
            return 1
        for failure_type, kind in (
            (BusyFailure, "busy"),
            (IntegrityFailure, "integrity"),
            (NetworkFailure, "network"),
            (NotFoundFailure, "not_found"),
            (UnsupportedFailure, "unsupported"),
        ):
            if isinstance(exc, failure_type):
                report(kind, quote_error(exc))
                return 1
        from proot_distro.operations.errors import TransferPartialFailure
        if isinstance(exc, TransferPartialFailure):
            report("partial", quote_error(exc))
            return 1
        import tarfile
        if isinstance(exc, tarfile.TarError):
            report("integrity", quote_error(exc))
            return 1
        if operation == "push":
            from proot_distro.helpers.download import NETWORK_ERRORS
            if isinstance(exc, NETWORK_ERRORS):
                report("network", quote_error(exc))
                return 1
        report("operation", f"operation failed: {quote_error(exc)}")
        return 1
    result["_events"] = []
    for event in events:
        if event["kind"] == "error":
            event = {**event, "kind": "warning"}
        if event["kind"] in ("info", "warning", "progress", "retry"):
            result["_events"].append(event)
    _write_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
