import hashlib
import importlib.util
import inspect
import io
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from proot_distro.api import (
    AlreadyExistsError,
    AuthenticationError,
    BackupResult,
    BusyError,
    ContainerInfo,
    CredentialRequest,
    EventKind,
    ImageInfo,
    NetworkError,
    NotFoundError,
    OperationCancelledError,
    OperationEvent,
    ProotDistro,
    ProotDistroError,
    SearchHit,
    SearchResult,
    SessionInfo,
    SessionSignalResult,
    SessionStartupTimeoutError,
)


SAMPLES = Path(__file__).parents[2] / "samples"


def _load(name):
    path = SAMPLES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"sample_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Checked:
    """A fake API object that refuses what the real ProotDistro refuses.

    A fake accepts whatever it was written to accept, so a sample (or a
    fake) could drift from the API and these tests would not notice.
    Every attribute a sample uses must exist on ProotDistro, and every
    call is bound against the real method's signature before the fake
    runs. tests/integration/test_samples_e2e.py runs the samples against
    the real thing.
    """

    def __init__(self, fake):
        object.__setattr__(self, "_fake", fake)

    def __getattr__(self, name):
        real = getattr(ProotDistro, name, None)
        assert real is not None, f"ProotDistro has no attribute {name!r}"
        value = getattr(self._fake, name)
        if isinstance(real, property) or not callable(real):
            return value
        signature = inspect.signature(real)

        def call(*args, **kwargs):
            signature.bind(None, *args, **kwargs)
            return value(*args, **kwargs)
        return call


def _facade(fake_class):
    """Stand in for the ProotDistro class, checking constructor calls too."""
    signature = inspect.signature(ProotDistro.__init__)

    def make(*args, **kwargs):
        signature.bind(None, *args, **kwargs)
        return _Checked(fake_class(*args, **kwargs))
    return make


def test_fakes_refuse_calls_the_real_api_would_refuse():
    class FakeApi:
        def __init__(self, *_args, **_kwargs):
            pass

        def install(self, *_args, **_kwargs):
            return "installed"

        def no_such_method(self):
            pass

    api = _facade(FakeApi)()
    assert api.install("alpine:3.21", name="box") == "installed"
    with pytest.raises(TypeError):
        api.install("alpine:3.21", nmae="box")
    with pytest.raises(AssertionError):
        api.no_such_method()
    with pytest.raises(TypeError):
        _facade(FakeApi)(event_handlr=print)


def test_list_containers_is_a_small_read_only_example(monkeypatch, capsys):
    module = _load("list_containers")

    class FakeApi:
        def list_containers(self):
            return (SimpleNamespace(
                name="demo",
                image_reference="alpine:latest",
                architecture="arm64",
            ),)

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main() == 0
    assert (
        "- demo: alpine:latest (arm64)"
        in capsys.readouterr().out
    )


def test_install_container_passes_image_and_name(monkeypatch, capsys):
    module = _load("install_container")
    calls = []

    class FakeApi:
        def __init__(self, **_options):
            pass

        def install(self, image, *, name):
            calls.append((image, name))
            return SimpleNamespace(
                name=name,
                image_reference=image,
                architecture="amd64",
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["alpine:latest", "demo"]) == 0
    assert calls == [("alpine:latest", "demo")]
    assert (
        "Installed demo from alpine:latest (amd64)."
        in capsys.readouterr().out
    )


def test_run_command_uses_a_managed_foreground_process(monkeypatch):
    module = _load("run_command")
    calls = []

    class FakeProcess:
        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            calls.append("exit")

        def wait(self):
            calls.append("wait")
            return 0

    class FakeApi:
        def start(self, container, command):
            calls.append((container, command))
            return FakeProcess()

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["demo", "--", "uname", "-a"]) == 0
    assert calls == [
        ("demo", ["uname", "-a"]),
        "enter",
        "wait",
        "exit",
    ]


def test_container_manager_tui_installs_lists_and_removes(monkeypatch):
    module = _load("container_manager_tui")
    items = [SimpleNamespace(
        name="first",
        image_reference="alpine:latest",
        architecture="arm64",
    )]
    calls = []

    class FakeScreen:
        def keypad(self, enabled):
            calls.append(("keypad", enabled))

        def timeout(self, value):
            calls.append(("timeout", value))

        def getmaxyx(self):
            return 24, 80

    class FakeApi:
        def list_containers(self):
            calls.append("list")
            return tuple(items)

        def install(self, source, *, name, cancel_event):
            calls.append(("install", source, name))
            container = SimpleNamespace(
                name=name,
                image_reference=source,
                architecture="amd64",
            )
            items.append(container)
            return container

        def remove_container(self, name, *, cancel_event):
            calls.append(("remove", name))
            items[:] = [item for item in items if item.name != name]

    monkeypatch.setattr(module.curses, "has_colors", lambda: False)
    monkeypatch.setattr(module.curses, "curs_set", lambda value: None)
    manager = module.ContainerManager(FakeScreen(), _Checked(FakeApi()))
    monkeypatch.setattr(manager, "_draw", lambda: None)
    manager._reload_containers()

    answers = iter(("debian:stable", "second"))
    monkeypatch.setattr(manager, "_prompt", lambda label: next(answers))
    # Operations run in a background thread; _settle() waits for one and
    # applies its outcome, as the main loop would.
    manager._install_container()
    manager._settle()
    assert [item.name for item in manager.containers] == ["first", "second"]
    assert manager.containers[manager.selected].name == "second"

    monkeypatch.setattr(manager, "_confirm", lambda question: True)
    manager._remove_container()
    manager._settle()
    assert [item.name for item in manager.containers] == ["first"]
    assert ("install", "debian:stable", "second") in calls
    assert ("remove", "second") in calls


def test_container_manager_tui_restores_terminal_after_shell(monkeypatch):
    module = _load("container_manager_tui")
    calls = []
    container = SimpleNamespace(
        name="demo",
        image_reference="alpine:latest",
        architecture="arm64",
    )

    class FakeScreen:
        def keypad(self, enabled):
            calls.append(("keypad", enabled))

        def timeout(self, value):
            calls.append(("timeout", value))

        def getmaxyx(self):
            return 24, 80

        def clear(self):
            calls.append("clear")

        def refresh(self):
            calls.append("refresh")

    class FakeProcess:
        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            calls.append("exit")

        def wait(self):
            calls.append("wait")
            return 0

    class FakeApi:
        def list_containers(self):
            return (container,)

        def start(self, name):
            calls.append(("start", name))
            return FakeProcess()

    monkeypatch.setattr(module.curses, "has_colors", lambda: False)
    for name in (
        "curs_set",
        "def_prog_mode",
        "endwin",
        "reset_prog_mode",
        "noecho",
        "cbreak",
    ):
        monkeypatch.setattr(module.curses, name, lambda *args: None)

    manager = module.ContainerManager(FakeScreen(), _Checked(FakeApi()))
    manager._reload_containers()
    monkeypatch.setattr(manager, "_draw", lambda: None)
    manager._launch_shell()

    assert ("start", "demo") in calls
    assert calls.index("enter") < calls.index("wait") < calls.index("exit")
    assert "clear" in calls
    assert manager.status == "Shell in demo closed."
    assert manager.terminal_suspended is False


def test_list_resources_displays_inventory_and_optional_search(monkeypatch, capsys):
    module = _load("list_resources")

    class FakeApi:
        def list_containers(self):
            return (SimpleNamespace(
                name="demo", image_reference="alpine:3.21",
                architecture="arm64",
            ),)

        def list_images(self):
            return (SimpleNamespace(
                reference="alpine:3.21", identifier="cached-image",
                complete=True, missing_layers=0, size_bytes=2048,
                layer_count=2,
            ),)

        def list_sessions(self):
            return (SimpleNamespace(
                pid=123, container="demo", kind="login",
                detached=False, command=("uname", "-a"),
            ),)

        def search(self, query, *, limit):
            assert (query, limit) == ("alpine", 3)
            return SimpleNamespace(
                total=1,
                hits=(SimpleNamespace(
                    name="library/alpine", official=True,
                    description="A minimal image",
                ),),
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
    assert module.main(["--search", "alpine", "--limit", "3"]) == 0
    output = capsys.readouterr().out
    assert "demo: alpine:3.21 [arm64]" in output
    assert "alpine:3.21: 2.0 KiB, 2 layers, complete" in output
    assert "pid 123: demo [login, foreground] uname -a" in output
    assert "library/alpine [official]: A minimal image" in output


def test_install_and_run_uses_process_context_and_optional_cleanup(
    monkeypatch, capsys,
):
    module = _load("install_and_run")
    calls = []

    class FakeProcess:
        returncode = 0

        def __enter__(self):
            calls.append("enter")
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            calls.append("exit")

        def communicate(self, *, timeout):
            assert timeout == 8
            return b"sample output\n", b""

    class FakeApi:
        def install(self, source, *, name, architecture):
            calls.append(("install", source, name, architecture))
            return SimpleNamespace(
                name=name, image_reference=source, architecture=architecture,
            )

        def inspect_start(self, name, command, *, environment):
            calls.append(("inspect", name, tuple(command), environment))
            return SimpleNamespace(inner_command=tuple(command), work_dir="/root")

        def start(self, name, command, **options):
            calls.append(("start", name, tuple(command), options))
            return FakeProcess()

        def remove_container(self, name):
            calls.append(("remove", name))

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
    assert module.main([
        "image:1", "demo", "--remove", "--command-timeout", "8",
        "--", "uname", "-a",
    ]) == 0
    assert calls[0] == ("install", "image:1", "demo", None)
    assert calls[-1] == ("remove", "demo")
    assert calls.count("enter") == calls.count("exit") == 1
    assert "sample output" in capsys.readouterr().out


def test_stream_archives_hashes_backup_and_restore(monkeypatch, tmp_path, capsys):
    module = _load("stream_archives")
    archive = tmp_path / "demo.tar.gz"
    restored = []

    class FakeApi:
        def backup(self, container, stream, *, compression):
            assert (container, compression) == ("demo", "gzip")
            assert stream.write(b"archive-data") == len(b"archive-data")
            return SimpleNamespace(container=container, compression=compression)

        def restore(self, stream):
            restored.append(stream.read())
            return SimpleNamespace(container=SimpleNamespace(name="demo"))

        def list_containers(self):
            return ()

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
    assert module.main(["backup", "demo", str(archive)]) == 0
    assert archive.read_bytes() == b"archive-data"
    backup_output = capsys.readouterr().out
    assert "Wrote 12 bytes for demo using gzip" in backup_output
    assert "SHA-256:" in backup_output

    assert module.main(["restore", str(archive)]) == 0
    assert restored == [b"archive-data"]
    assert "Restored demo from 12 bytes" in capsys.readouterr().out


def test_build_image_wires_events_credentials_config_and_push(
    monkeypatch, tmp_path, capsys,
):
    module = _load("build_image")
    runtime = tmp_path / "runtime"
    cache = tmp_path / "cache"
    captured = {}

    monkeypatch.setenv("PD_SAMPLE_REGISTRY", "registry.example")
    monkeypatch.setenv("PD_SAMPLE_REGISTRY_USERNAME", "sample-user")
    monkeypatch.setenv("PD_SAMPLE_REGISTRY_TOKEN", "sample-token")

    class FakeApi:
        def __init__(self, config, *, event_handler, credential_provider):
            captured["config"] = config
            captured["provider"] = credential_provider
            event_handler(OperationEvent(
                "build", EventKind.PROGRESS, "packing", 1, 2, "layers",
                "layer-pack", "example/app:1",
            ))

        def build(self, context, **options):
            captured["build"] = (context, options)
            return SimpleNamespace(
                images=(SimpleNamespace(
                    reference="registry.example/app:1", identifier="image-id",
                    size_bytes=10, layer_count=1,
                ),),
                outputs=(),
                installed_container=None,
            )

        def push(self, tag, **options):
            captured["push"] = (tag, options)
            return SimpleNamespace(
                registry="registry.example", repository="app", tag="1",
                manifest_digest="sha256:abc", bytes_uploaded=10,
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
    assert module.main([
        str(tmp_path), "--tag", "registry.example/app:1",
        "--build-arg", "VERSION=1", "--runtime-dir", str(runtime),
        "--cache-dir", str(cache), "--push",
    ]) == 0

    assert captured["config"].runtime_dir == str(runtime)
    assert captured["config"].cache_dir == str(cache)
    request = CredentialRequest("registry.example", "app", "build")
    credentials = captured["provider"](request)
    assert credentials.username == "sample-user"
    assert credentials.password == "sample-token"
    assert captured["build"][1]["build_args"] == {"VERSION": "1"}
    assert captured["push"][0] == "registry.example/app:1"
    output = capsys.readouterr().out
    assert "[build/layer-pack] 1/2 layers: packing" in output
    assert "Pushed registry.example/app:1 as sha256:abc" in output


def _process_returning(code):
    class FakeProcess:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def wait(self):
            return code

    return FakeProcess()


def test_run_command_passes_guest_status_through_on_stderr(
    monkeypatch, capsys,
):
    """Regression: the guest's exit status used to collapse to 1."""
    module = _load("run_command")

    class FakeApi:
        def start(self, container, command):
            return _process_returning(7)

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["demo", "false"]) == 7
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "status 7" in captured.err


def test_run_command_maps_signal_death_to_shell_status(monkeypatch):
    module = _load("run_command")

    class FakeApi:
        def start(self, container, command):
            return _process_returning(-9)

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["demo", "sleep", "9"]) == 137


def test_samples_report_keyboard_interrupt_without_traceback(
    monkeypatch, capsys,
):
    """Regression: Ctrl-C used to print a raw traceback in these samples."""
    for name, argv, method in (
        ("install_container", ["alpine", "box"], "install"),
        ("list_containers", [], "list_containers"),
    ):
        module = _load(name)

        class FakeApi:
            def __init__(self, **_options):
                pass

            def __getattr__(self, _name):
                def interrupted(*_args, **_kwargs):
                    raise KeyboardInterrupt
                return interrupted

        monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
        call = module.main(argv) if argv else module.main()
        assert call == 130, name
    assert "Traceback" not in capsys.readouterr().err


def test_install_and_run_handles_interrupt_and_cleans_up(
    monkeypatch, capsys,
):
    module = _load("install_and_run")
    removed = []

    class FakeApi:
        def install(self, *_args, **_kwargs):
            return SimpleNamespace(name="box", image_reference="img")

        def inspect_start(self, *_args, **_kwargs):
            raise KeyboardInterrupt

        def remove_container(self, name):
            removed.append(name)

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["alpine", "box", "--remove"]) == 130
    assert removed == ["box"]
    assert "Interrupted" in capsys.readouterr().err


def test_install_and_run_survives_ctrl_c_during_its_cleanup(
    monkeypatch, capsys,
):
    """Regression: a second Ctrl-C while --remove cleaned up escaped main().

    The first stops the guest command; the second lands in the removal
    the finally block runs, which caught only ProotDistroError, so the
    interrupt left main() as a traceback.
    """
    module = _load("install_and_run")

    class FakeProcess:
        returncode = None

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def communicate(self, *, timeout):
            raise KeyboardInterrupt

    class FakeApi:
        def install(self, source, *, name, architecture):
            return SimpleNamespace(
                name=name, image_reference=source, architecture=None,
            )

        def inspect_start(self, name, command, *, environment):
            return SimpleNamespace(inner_command=tuple(command), work_dir="/")

        def start(self, name, command, **options):
            return FakeProcess()

        def remove_container(self, name):
            raise KeyboardInterrupt

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["alpine", "box", "--remove"]) == 130
    captured = capsys.readouterr()
    assert "Removed box" not in captured.out
    assert "box may still be installed" in captured.err
    assert "proot-distro remove box" in captured.err


def test_stream_archives_interrupt_removes_partial_backup(
    monkeypatch, tmp_path, capsys,
):
    module = _load("stream_archives")
    archive = tmp_path / "partial.tar.gz"

    class FakeApi:
        def backup(self, container, stream, *, compression):
            stream.write(b"partial")
            raise KeyboardInterrupt

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["backup", "demo", str(archive)]) == 130
    assert not archive.exists()
    assert "Traceback" not in capsys.readouterr().err


def test_list_resources_strips_terminal_escapes_from_search_hits(
    monkeypatch, capsys,
):
    """A hostile Hub description must not reach the terminal raw."""
    module = _load("list_resources")

    class FakeApi:
        def list_containers(self):
            return ()

        def list_images(self):
            return ()

        def list_sessions(self):
            return ()

        def search(self, query, *, limit):
            hit = SimpleNamespace(
                name="evil\x1b]0;pwned\x07", official=False,
                description="hi\x1b[2Jthere",
            )
            return SimpleNamespace(total=1, hits=(hit,))

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main(["--search", "evil"]) == 0
    output = capsys.readouterr().out
    assert "\x1b" not in output and "\x07" not in output
    assert "hi?[2Jthere" in output


def test_list_resources_strips_escapes_from_recorded_metadata(
    monkeypatch, capsys,
):
    """Regression: container and image references were printed raw.

    A container can rewrite its own manifest.json (and the cache entries
    are under the same guest-writable tree on Termux), so these are a
    third party's text as much as a Hub description is.
    """
    module = _load("list_resources")

    class FakeApi:
        def list_containers(self):
            return (SimpleNamespace(
                name="box", image_reference="evil\x1b]0;pwned\x07:1",
                architecture="x86\x1b[2J64",
            ),)

        def list_images(self):
            return (SimpleNamespace(
                reference="img\x1b[31m:1", identifier="abc", complete=True,
                missing_layers=0, size_bytes=1, layer_count=1,
            ),)

        def list_sessions(self):
            return ()

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))

    assert module.main([]) == 0
    output = capsys.readouterr().out
    assert "\x1b" not in output and "\x07" not in output
    assert "evil?]0;pwned?:1" in output


def test_install_and_run_strips_escapes_from_guest_derived_fields(
    monkeypatch, capsys,
):
    """The inspected shell and home come from the guest's /etc/passwd."""
    module = _load("install_and_run")

    class FakeProcess:
        returncode = 0

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def communicate(self, *, timeout):
            return b"", b""

    class FakeApi:
        def install(self, source, *, name, architecture):
            return SimpleNamespace(
                name=name, image_reference=source, architecture=None,
            )

        def inspect_start(self, name, command, *, environment):
            return SimpleNamespace(
                inner_command=("/bin/\x1b]0;x\x07sh", "-c", "true"),
                work_dir="/home/\x1b[2Jme",
            )

        def start(self, name, command, **options):
            return FakeProcess()

    monkeypatch.setattr(module, "ProotDistro", _facade(FakeApi))
    assert module.main(["image:1", "demo"]) == 0
    output = capsys.readouterr().out
    assert "\x1b" not in output and "\x07" not in output


def test_tui_fit_uses_display_width():
    module = _load("container_manager_tui")

    assert module._fit("ab", 4) == "ab  "
    assert module._fit("abcdef", 4) == "abcd"
    # A wide character takes two columns and is never split.
    assert module._fit("中文", 3) == "中 "
    assert module._fit("éx", 2) == "éx"


def test_tui_printable_replaces_what_a_terminal_acts_on():
    module = _load("container_manager_tui")

    assert module._printable(
        "a\x00b\nc\td\re\bf\x1b[2J\x9b\u202e\u2066\udc80\ue000"
    ) == "a?b c d e?f?[2J?????"
    # Printable text, wide and combining characters included, is kept.
    assert module._printable("alpine:3.21 \u4e2d e\u0301") == (
        "alpine:3.21 \u4e2d e\u0301"
    )


def test_tui_fit_counts_controls_and_zero_width_marks():
    module = _load("container_manager_tui")

    assert module._fit("a\nb", 4) == "a b "
    assert module._fit("ab\x1b", 4) == "ab? "
    # Marks with no combining class still draw over the previous cell.
    assert module._fit("a\u20dd", 2) == "a\u20dd "
    assert module._fit("a\u034fb", 2) == "a\u034fb"


def test_tui_draws_every_string_printable_and_within_its_row(monkeypatch):
    module = _load("container_manager_tui")
    drawn = []

    class FakeScreen:
        def keypad(self, enabled):
            pass

        def timeout(self, value):
            pass

        def getmaxyx(self):
            return 24, 80

        def erase(self):
            pass

        def refresh(self):
            pass

        def addstr(self, y, x, text, attribute=0):
            drawn.append((y, x, text))

    class FakeApi:
        def list_containers(self):
            return (SimpleNamespace(
                name="box", image_reference="evil\x00\n\u4e2d" * 30,
                architecture="x\r\x1b",
            ),)

    monkeypatch.setattr(module.curses, "has_colors", lambda: False)
    monkeypatch.setattr(module.curses, "curs_set", lambda value: None)
    manager = module.ContainerManager(FakeScreen(), _Checked(FakeApi()))
    manager._reload_containers()
    manager._handle_event(OperationEvent(
        "install", EventKind.PROGRESS, "\u4e2d\n" * 80,
    ))

    assert drawn
    for y, x, text in drawn:
        assert text.isprintable(), (y, text)
        assert x + sum(map(module._cell_width, text)) <= 80, (y, text)


def _raw_error(error_type, text, **kwargs):
    """An *error_type* whose str() is *text*, controls and all.

    ProotDistroError escapes its message when it is made, so no error
    the library raises carries raw controls any more. The samples clean
    what they print all the same: each stands alone, may run against
    another version of the library, and catches more than its errors.
    So the raw text is put back after the error is made.
    """
    error = error_type("placeholder", **kwargs)
    error.args = (text,)
    return error


def test_tui_cleans_the_error_it_prints_after_curses(monkeypatch, capsys):
    module = _load("container_manager_tui")

    class Tty:
        def isatty(self):
            return True

    def fail(_main):
        raise _raw_error(module.ProotDistroError, "bad\x1b]0;title\x07 value")

    monkeypatch.setattr(module.sys, "stdin", Tty())
    monkeypatch.setattr(module.sys, "stdout", Tty())
    monkeypatch.setattr(module.curses, "wrapper", fail)

    assert module.main() == 1
    assert "bad?]0;title? value" in capsys.readouterr().err


def test_tui_cleans_the_name_it_prints_before_a_shell(monkeypatch, capsys):
    module = _load("container_manager_tui")
    calls = []

    class FakeScreen:
        def keypad(self, enabled):
            pass

        def timeout(self, value):
            pass

        def getmaxyx(self):
            return 24, 80

        def clear(self):
            pass

        def refresh(self):
            pass

    class FakeProcess:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def wait(self):
            return 0

    class FakeApi:
        # An adapted copy may list containers from another source.
        def start(self, name):
            calls.append(name)
            return FakeProcess()

    monkeypatch.setattr(module.curses, "has_colors", lambda: False)
    for name in ("curs_set", "def_prog_mode", "endwin", "reset_prog_mode",
                 "noecho", "cbreak"):
        monkeypatch.setattr(module.curses, name, lambda *args: None)
    manager = module.ContainerManager(FakeScreen(), _Checked(FakeApi()))
    manager.containers = [SimpleNamespace(name="box\x1b[2J")]
    monkeypatch.setattr(manager, "_draw", lambda: None)
    manager._launch_shell()

    assert calls == ["box\x1b[2J"]
    assert "Opening shell in box?[2J." in capsys.readouterr().out


def test_tui_refuses_to_start_without_a_terminal(monkeypatch, capsys):
    module = _load("container_manager_tui")

    class NotATty:
        def isatty(self):
            return False

    def fail(*_args, **_kwargs):
        raise AssertionError("curses must not start without a terminal")

    monkeypatch.setattr(module.sys, "stdin", NotATty())
    monkeypatch.setattr(module.curses, "wrapper", fail)

    assert module.main() == 2
    assert "interactive terminal" in capsys.readouterr().err


# Text a third party chose: an OSC title sequence (ESC ... BEL), a C1 CSI
# and a right-to-left override. An HTTP reason phrase is decoded as
# Latin-1, so a registry's bytes 0x80-0x9f arrive as C1 controls. The
# library escapes such text in its error and event messages, but results
# and build output carry it as it came, and errors are put together with
# it raw here (_raw_error) for the reasons given there.
HOSTILE = "bad\x1b]0;pwned\x07 \x9b2J\u202eend"
CLEANED = "bad?]0;pwned? ?2J?end"


def _assert_cleaned(text):
    for control in ("\x1b", "\x07", "\x9b", "\u202e"):
        assert control not in text, repr(text)
    assert CLEANED in text, repr(text)


class _FailingApi:
    """Every API method raises an error carrying HOSTILE."""

    def __init__(self, *_args, **_kwargs):
        pass

    def __getattr__(self, method):
        def fail(*_args, **_kwargs):
            raise _raw_error(ProotDistroError, HOSTILE, operation=method)
        return fail


@pytest.mark.parametrize("name, argv", [
    ("install_container", ["alpine", "box"]),
    ("list_containers", None),
    ("list_resources", []),
    ("run_command", ["box"]),
    ("install_and_run", ["alpine", "box"]),
    ("stream_archives", ["backup", "box", "{tmp}/new.tar.gz"]),
    ("stream_archives", ["restore", "{tmp}/old.tar.gz"]),
    ("build_image", ["{tmp}", "--tag", "app:1"]),
])
def test_samples_clean_the_error_they_print(
    monkeypatch, capsys, tmp_path, name, argv,
):
    """Regression: an error's text reached the terminal raw."""
    module = _load(name)
    (tmp_path / "old.tar.gz").write_bytes(b"archive")
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    if argv is None:
        status = module.main()
    else:
        status = module.main([arg.format(tmp=tmp_path) for arg in argv])

    assert status == 1
    _assert_cleaned(capsys.readouterr().err)


def test_samples_clean_errors_raised_while_setting_up(monkeypatch, capsys):
    for name, argv in (
        ("build_image", [".", "--tag", "app:1"]),
        ("stream_archives", ["restore", "old.tar.gz"]),
    ):
        module = _load(name)

        def refuse(*_args, **_kwargs):
            raise _raw_error(ProotDistroError, HOSTILE,
                             operation="initialize")

        monkeypatch.setattr(module, "ProotDistro", _facade(refuse))
        assert module.main(argv) in (1, 2), name
        _assert_cleaned(capsys.readouterr().err)


def test_build_image_cleans_a_cancellation_message(monkeypatch, capsys):
    module = _load("build_image")

    class CancelledApi(_FailingApi):
        def build(self, *_args, **_kwargs):
            raise _raw_error(OperationCancelledError, HOSTILE,
                             operation="build")

    monkeypatch.setattr(module, "ProotDistro", _facade(CancelledApi))

    assert module.main([".", "--tag", "app:1"]) == 2
    _assert_cleaned(capsys.readouterr().err)


def test_install_and_run_cleans_an_error_during_cleanup(monkeypatch, capsys):
    module = _load("install_and_run")

    class Api(_FailingApi):
        def install(self, source, *, name, architecture):
            return SimpleNamespace(
                name=name, image_reference=source, architecture=None,
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["alpine", "box", "--remove"]) == 1
    err = capsys.readouterr().err
    assert "failed during cleanup: " + CLEANED in err
    _assert_cleaned(err)


def test_build_image_cleans_event_messages_and_the_pushed_digest(
    monkeypatch, tmp_path, capsys,
):
    """Regression: build events and the pushed digest were printed raw.

    A build-output event is what a RUN step printed. The digest used to
    be the registry's Docker-Content-Digest header; the library works it
    out itself now (test_push_registry_digest.py), and the sample still
    cleans it rather than rely on that.
    """
    module = _load("build_image")

    class Api:
        def __init__(self, _config, *, event_handler, credential_provider):
            event_handler(OperationEvent(
                "build", EventKind.INFO, HOSTILE, phase="build-output",
            ))
            event_handler(OperationEvent(
                "build", EventKind.PROGRESS, HOSTILE, 1, 2, "layers",
                "layer-pack",
            ))

        def build(self, context, **options):
            return SimpleNamespace(
                images=(), outputs=(), installed_container=None,
            )

        def push(self, tag, **options):
            return SimpleNamespace(
                registry="registry.example", repository="app", tag="1",
                manifest_digest=HOSTILE, bytes_uploaded=10,
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main([str(tmp_path), "--tag", "app:1", "--push"]) == 0
    out = capsys.readouterr().out
    _assert_cleaned(out)
    assert out.count(CLEANED) == 3


@pytest.mark.parametrize("name, argv, method", [
    ("list_containers", None, "list_containers"),
    ("install_container", ["alpine", "box"], "install"),
])
def test_samples_clean_recorded_image_metadata(
    monkeypatch, capsys, name, argv, method,
):
    """Regression: an image reference and architecture were printed raw.

    They come from the image, and a container can rewrite its own copy.
    """
    module = _load(name)
    container = SimpleNamespace(
        name="box", image_reference=HOSTILE, architecture=HOSTILE,
    )

    class Api:
        def __init__(self, **_options):
            pass

        def list_containers(self):
            return (container,)

        def install(self, image, *, name):
            return container

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert (module.main() if argv is None else module.main(argv)) == 0
    out = capsys.readouterr().out
    _assert_cleaned(out)
    assert out.count(CLEANED) == 2


def test_install_and_run_cleans_the_installed_image_reference(
    monkeypatch, capsys,
):
    module = _load("install_and_run")

    class Api(_FailingApi):
        def install(self, source, *, name, architecture):
            return SimpleNamespace(
                name=name, image_reference=HOSTILE, architecture=None,
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["alpine", "box"]) == 1
    _assert_cleaned(capsys.readouterr().out)


def test_list_resources_cleans_the_command_lines_of_sessions(
    monkeypatch, capsys,
):
    """Another session's command line is whatever that session was given."""
    module = _load("list_resources")

    class Api:
        def list_containers(self):
            return ()

        def list_images(self):
            return ()

        def list_sessions(self):
            return (SimpleNamespace(
                pid=7, container="box", kind="login", detached=False,
                command=("sh", "-c", HOSTILE),
            ),)

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main([]) == 0
    _assert_cleaned(capsys.readouterr().out)


@pytest.mark.parametrize("error_type, hint", [
    (AlreadyExistsError, "Choose another name"),
    (AuthenticationError, "registries answer a missing image like a private"),
    (NotFoundError, "starts with /, ./, ../ or ~"),
    (NetworkError, "Check the network connection"),
    (BusyError, "Try again once it has finished"),
])
def test_install_container_suggests_a_next_step_by_error_class(
    monkeypatch, capsys, error_type, hint,
):
    module = _load("install_container")

    class Api(_FailingApi):
        def install(self, image, *, name):
            raise error_type("refused", operation="install")

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["alpine", "box"]) == 1
    err = capsys.readouterr().err
    assert "install failed: refused" in err
    assert hint in err


def test_install_container_gives_no_advice_for_other_errors(
    monkeypatch, capsys,
):
    module = _load("install_container")
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main(["alpine", "box"]) == 1
    assert capsys.readouterr().err.count("\n") == 1


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def _install_reporting(module, monkeypatch, events):
    """Make install() report *events* to the sample's handler."""

    class Api:
        def __init__(self, *, event_handler):
            self.handler = event_handler

        def install(self, image, *, name):
            for event in events:
                self.handler(event)
            return SimpleNamespace(
                name=name, image_reference=image, architecture="x86_64",
            )

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))


def test_install_container_logs_steps_but_not_progress_off_a_terminal(
    monkeypatch, capsys,
):
    module = _load("install_container")
    _install_reporting(module, monkeypatch, [
        OperationEvent("install", EventKind.INFO, "Pulling alpine"),
        OperationEvent("install", EventKind.PROGRESS, "layer", 5, 10, "B"),
        OperationEvent("install", EventKind.WARNING, "slow mirror"),
    ])

    assert module.main(["alpine", "box"]) == 0
    captured = capsys.readouterr()
    assert captured.err == "Pulling alpine\nwarning: slow mirror\n"
    assert captured.out == "Installed box from alpine (x86_64).\n"


def test_install_container_redraws_one_progress_line_on_a_terminal(
    monkeypatch, capsys,
):
    module = _load("install_container")
    terminal = _Terminal()
    monkeypatch.setattr(sys, "stderr", terminal)
    _install_reporting(module, monkeypatch, [
        OperationEvent("install", EventKind.PROGRESS, "layer", 5, 10, "B"),
        OperationEvent("install", EventKind.PROGRESS, HOSTILE, 10, 10, "B"),
    ])

    assert module.main(["alpine", "box"]) == 0
    written = terminal.getvalue()
    assert written.startswith("\r\x1b[Klayer (50%)\r\x1b[K")
    _assert_cleaned(written.replace("\r\x1b[K", ""))
    assert "(100%)" in written
    # The line is cleared before the result is printed below it.
    assert written.endswith("\r\x1b[K")
    assert capsys.readouterr().out == "Installed box from alpine (x86_64).\n"


@pytest.mark.parametrize("argv, command", [
    (["box"], ["uname", "-a"]),
    (["box", "ls", "-la"], ["ls", "-la"]),
    (["box", "--", "ls", "-la"], ["ls", "-la"]),
    (["box", "--", "--version"], ["--version"]),
    # Regression: argparse already dropped the separator, and the sample
    # dropped a second one -- the guest's own.
    (["box", "--", "--", "x"], ["--", "x"]),
])
def test_run_command_passes_the_guest_command_through(
    monkeypatch, argv, command,
):
    module = _load("run_command")
    started = []

    class Api:
        def start(self, container, guest):
            started.append((container, guest))
            return _process_returning(0)

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(argv) == 0
    assert started == [("box", command)]


@pytest.mark.parametrize("error_type, hint", [
    (NotFoundError, "list_containers.py shows the installed containers"),
    (BusyError, "Try again once it has finished"),
])
def test_run_command_suggests_a_next_step_by_error_class(
    monkeypatch, capsys, error_type, hint,
):
    module = _load("run_command")

    class Api(_FailingApi):
        def start(self, container, command):
            raise error_type("refused", operation="start")

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["box"]) == 1
    err = capsys.readouterr().err
    assert "start failed: refused" in err and hint in err


@pytest.mark.parametrize("option", ["--startup-timeout", "--command-timeout"])
@pytest.mark.parametrize("value", ["nan", "inf", "-1", "0", "soon"])
def test_install_and_run_refuses_unusable_time_limits(
    capsys, option, value,
):
    module = _load("install_and_run")

    with pytest.raises(SystemExit) as exc:
        module.main(["alpine", "box", option, value])

    assert exc.value.code == 2
    assert option in capsys.readouterr().err


def test_install_and_run_explains_a_startup_timeout(monkeypatch, capsys):
    module = _load("install_and_run")

    class Api(_FailingApi):
        def install(self, source, *, name, architecture):
            return SimpleNamespace(
                name=name, image_reference=source, architecture=None,
            )

        def inspect_start(self, name, command, *, environment):
            return SimpleNamespace(inner_command=tuple(command), work_dir="/")

        def start(self, name, command, **options):
            raise SessionStartupTimeoutError("too slow", operation="start")

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["alpine", "box", "--startup-timeout", "2.5"]) == 1
    err = capsys.readouterr().err
    assert "start failed: too slow" in err
    assert "longer than 2.5 seconds" in err
    assert "--startup-timeout" in err


def _inventory_api(containers=(), images=(), sessions=(), search=None):
    class Api:
        def list_containers(self):
            return tuple(containers)

        def list_images(self):
            return tuple(images)

        def list_sessions(self):
            return tuple(sessions)

        def search(self, query, *, limit):
            return search
    return Api


def _image(**fields):
    """An ImageInfo as list_images() makes them: a tagged image's
    identifier is its reference."""
    values = dict(
        reference="alpine:3.21", repository="library/alpine",
        architecture="x86_64", image_id="sha256:" + "1" * 64,
        size_bytes=1024, layer_count=3, missing_layers=0,
        created=None, cached_at=time.time(),
    )
    values.update(fields)
    values.setdefault("identifier", values["reference"] or "abc")
    return ImageInfo(**values)


def _session(command):
    return SessionInfo(
        pid=42, container="box", kind="login", command=command, user="root",
        start_time=2.5, isolated=False, minimal=False, detached=True,
    )


def test_list_resources_quotes_session_commands_and_counts_missing_layers(
    monkeypatch, capsys,
):
    module = _load("list_resources")
    monkeypatch.setattr(module, "ProotDistro", _facade(_inventory_api(
        images=[_image(layer_count=1), _image(reference="b:1",
                                              missing_layers=2)],
        sessions=[_session(("sh", "-c", "echo hi there"))],
    )))

    assert module.main([]) == 0
    out = capsys.readouterr().out
    assert "alpine:3.21: 1.0 KiB, 1 layer, complete" in out
    assert "b:1: 1.0 KiB, 3 layers, 2 missing" in out
    assert "pid 42: box [login, detached] sh -c 'echo hi there'" in out


def test_list_resources_json_keeps_every_field_and_the_exact_text(
    monkeypatch, capsys,
):
    module = _load("list_resources")
    container = ContainerInfo("box", HOSTILE, "x86_64", None)
    session = _session(("sh", "-c", HOSTILE))
    search = SearchResult("alp", 1, (SearchHit(
        "library/alpine", HOSTILE, 10, 20, True, False,
    ),))
    monkeypatch.setattr(module, "ProotDistro", _facade(_inventory_api(
        containers=[container], images=[_image(missing_layers=1)],
        sessions=[session], search=search,
    )))

    assert module.main(["--json", "--search", "alp"]) == 0
    out = capsys.readouterr().out
    # The encoder escapes control and non-ASCII characters: the output is
    # plain ASCII, and loading it gives the text back exactly.
    assert out.isascii()
    for control in ("\x1b", "\x07", "\x9b"):
        assert control not in out
    document = json.loads(out)
    assert document["api_version"] == module.API_VERSION
    assert document["containers"] == [{
        "name": "box", "image_reference": HOSTILE, "architecture": "x86_64",
        "image_id": None,
    }]
    assert document["images"][0]["missing_layers"] == 1
    assert document["images"][0]["complete"] is False
    assert document["sessions"][0]["command"] == ["sh", "-c", HOSTILE]
    assert document["search"]["hits"][0]["description"] == HOSTILE
    assert document["search"]["total"] == 1


class _Stdio:
    """A standard stream: text written to it, bytes in .buffer."""

    def __init__(self, data=b"", *, tty=False, buffer=None):
        self.buffer = buffer if buffer is not None else io.BytesIO(data)
        self.tty = tty
        self.text = []

    def isatty(self):
        return self.tty

    def write(self, text):
        self.text.append(text)
        return len(text)

    def flush(self):
        pass


def _archive_api(written=b"archive-data", existing=(), restored=None,
                 fail_after_writing=None):
    class Api:
        def backup(self, container, stream, *, compression):
            stream.write(written)
            if fail_after_writing is not None:
                raise fail_after_writing
            return SimpleNamespace(container=container,
                                   compression=compression)

        def restore(self, stream):
            restored.append(stream.read())
            return SimpleNamespace(container=SimpleNamespace(name="demo"))

        def list_containers(self):
            return tuple(SimpleNamespace(name=name) for name in existing)
    return Api


def test_stream_archives_backs_up_to_standard_output(monkeypatch, capsys):
    module = _load("stream_archives")
    stdout = _Stdio()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(module, "ProotDistro", _facade(_archive_api()))

    assert module.main(["backup", "demo", "-", "--compression", "xz"]) == 0
    assert stdout.buffer.getvalue() == b"archive-data"
    # Not a word of text on standard output: it carries the archive.
    assert stdout.text == []
    err = capsys.readouterr().err
    assert "Wrote 12 bytes for demo using xz." in err
    assert hashlib.sha256(b"archive-data").hexdigest() in err


def test_stream_archives_refuses_to_write_an_archive_to_a_terminal(
    monkeypatch, capsys,
):
    module = _load("stream_archives")
    stdout = _Stdio(tty=True)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main(["backup", "demo", "-"]) == 2
    assert stdout.buffer.getvalue() == b""
    assert "Refusing to write a binary archive to a terminal" in (
        capsys.readouterr().err
    )


def test_stream_archives_reports_a_reader_that_stopped_early(
    monkeypatch, capsys,
):
    module = _load("stream_archives")
    discarded = []

    class ClosedPipe(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sys, "stdout", _Stdio(buffer=ClosedPipe()))
    monkeypatch.setattr(module, "_discard_stdout",
                        lambda: discarded.append(True))
    monkeypatch.setattr(module, "ProotDistro", _facade(_archive_api()))

    assert module.main(["backup", "demo", "-"]) == 1
    assert discarded == [True]
    err = capsys.readouterr().err
    assert "stopped before the end" in err
    assert "Traceback" not in err


def test_stream_archives_says_a_streamed_archive_is_incomplete(
    monkeypatch, capsys,
):
    module = _load("stream_archives")
    stdout = _Stdio()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(module, "ProotDistro", _facade(_archive_api(
        written=b"part", fail_after_writing=_raw_error(
            ProotDistroError, HOSTILE, operation="backup"),
    )))

    assert module.main(["backup", "demo", "-"]) == 1
    assert stdout.buffer.getvalue() == b"part"
    err = capsys.readouterr().err
    _assert_cleaned(err)
    assert "not a complete archive" in err


def test_stream_archives_restores_from_standard_input(monkeypatch, capsys):
    module = _load("stream_archives")
    restored = []
    monkeypatch.setattr(sys, "stdin", _Stdio(b"archive-data"))
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_archive_api(restored=restored)))

    assert module.main(["restore", "-"]) == 0
    assert restored == [b"archive-data"]
    assert "Restored demo from 12 bytes." in capsys.readouterr().out


def test_stream_archives_refuses_to_read_an_archive_from_a_terminal(
    monkeypatch, capsys,
):
    module = _load("stream_archives")
    monkeypatch.setattr(sys, "stdin", _Stdio(b"typed", tty=True))
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main(["restore", "-"]) == 2
    assert "Refusing to read an archive from a terminal" in (
        capsys.readouterr().err
    )


def test_stream_archives_says_when_a_restore_replaced_a_container(
    monkeypatch, tmp_path, capsys,
):
    module = _load("stream_archives")
    archive = tmp_path / "demo.tar.gz"
    archive.write_bytes(b"archive-data")
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_archive_api(
        existing=("other", "demo"), restored=restored,
    )))

    assert module.main(["restore", str(archive)]) == 0
    assert "Replaced the existing container demo from 12 bytes." in (
        capsys.readouterr().out
    )


def _build_api(record, *, write=None):
    """A build that records its options and may write to its outputs."""

    class Api:
        def __init__(self, _config, *, event_handler, credential_provider):
            record["provider"] = credential_provider
            event_handler(OperationEvent("build", EventKind.INFO, "step 1/2"))

        def build(self, context, **options):
            record["options"] = options
            for output in options["outputs"]:
                if write is not None and not isinstance(output, Path):
                    output.write(write)
            return SimpleNamespace(
                images=(SimpleNamespace(
                    reference="app:1", identifier="id", size_bytes=7,
                    layer_count=1,
                ),),
                outputs=tuple(
                    None if not isinstance(output, Path) else str(output)
                    for output in options["outputs"]
                ),
                installed_container=None,
            )
    return Api


def test_build_image_reads_the_dockerfile_from_standard_input(
    monkeypatch, tmp_path,
):
    module = _load("build_image")
    record = {}
    stdin = _Stdio(b"FROM scratch\n")
    monkeypatch.setattr(sys, "stdin", stdin)
    monkeypatch.setattr(module, "ProotDistro", _facade(_build_api(record)))

    assert module.main([str(tmp_path), "--tag", "app:1",
                        "--dockerfile", "-"]) == 0
    assert record["options"]["dockerfile"] is stdin.buffer


def test_build_image_streams_the_archive_to_standard_output(
    monkeypatch, tmp_path, capsys,
):
    module = _load("build_image")
    record = {}
    stdout = _Stdio()
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_build_api(record, write=b"oci-archive")))

    assert module.main([str(tmp_path), "--tag", "app:1", "--output", "-",
                        "--output", str(tmp_path / "copy.oci.tar")]) == 0
    assert stdout.buffer.getvalue() == b"oci-archive"
    # Events and results went to standard error, out of the archive's way.
    assert stdout.text == []
    err = capsys.readouterr().err
    assert "[build] info: step 1/2" in err
    assert "Streamed an OCI archive to standard output." in err
    assert f"Exported {tmp_path / 'copy.oci.tar'}." in err


@pytest.mark.parametrize("argv, message", [
    (["--output", "-", "--output", "-"], "only once"),
    (["--output", "-"], "Refusing to write an OCI archive to a terminal"),
])
def test_build_image_refuses_unusable_standard_output(
    monkeypatch, tmp_path, capsys, argv, message,
):
    module = _load("build_image")
    monkeypatch.setattr(sys, "stdout", _Stdio(tty=True))
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main([str(tmp_path), "--tag", "app:1", *argv]) == 2
    assert message in capsys.readouterr().err


def test_build_image_reports_a_reader_that_stopped_early(
    monkeypatch, tmp_path, capsys,
):
    module = _load("build_image")
    discarded = []

    class ClosedPipe(io.BytesIO):
        def write(self, data):
            raise BrokenPipeError(32, "Broken pipe")

    monkeypatch.setattr(sys, "stdout", _Stdio(buffer=ClosedPipe()))
    monkeypatch.setattr(module, "_discard_stdout",
                        lambda: discarded.append(True))
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_build_api({}, write=b"oci")))

    assert module.main([str(tmp_path), "--tag", "app:1",
                        "--output", "-"]) == 1
    assert discarded == [True]
    err = capsys.readouterr().err
    assert "closed by the program reading it" in err
    assert "Traceback" not in err


def _prompting(monkeypatch, module, answers):
    prompts = []

    def ask(prompt):
        prompts.append(prompt)
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(module, "_have_terminal", lambda: True)
    monkeypatch.setattr(module.getpass, "getpass", ask)
    return prompts


def test_build_image_asks_for_a_password_only_when_its_registry_asks(
    monkeypatch, tmp_path,
):
    module = _load("build_image")
    record = {}
    prompts = _prompting(monkeypatch, module, ["s3cret"])
    monkeypatch.setattr(module, "ProotDistro", _facade(_build_api(record)))

    assert module.main([str(tmp_path), "--tag", "app:1",
                        "--login", "GHCR.io=me"]) == 0
    provide = record["provider"]
    # Nothing is asked up front, nor for another registry.
    assert prompts == []
    assert provide(CredentialRequest("docker.io", "library/alpine",
                                     "build")) is None
    assert prompts == []

    first = provide(CredentialRequest("ghcr.io", "me/app", "build"))
    again = provide(CredentialRequest("ghcr.io", "me/other", "build"))

    assert prompts == ["Password for me at ghcr.io: "]
    assert (first.username, first.password, first.registry) == (
        "me", "s3cret", "ghcr.io",
    )
    assert again is first


def test_build_image_login_knows_docker_hub_by_its_other_names(
    monkeypatch, tmp_path,
):
    module = _load("build_image")
    record = {}
    prompts = _prompting(monkeypatch, module, ["token", EOFError()])
    monkeypatch.setattr(module, "ProotDistro", _facade(_build_api(record)))

    assert module.main([str(tmp_path), "--tag", "app:1",
                        "--login", "index.docker.io=me",
                        "--login", "ghcr.io=you"]) == 0
    provide = record["provider"]

    hub = provide(CredentialRequest("docker.io", "me/app", "build"))
    assert (hub.registry, hub.password) == ("docker.io", "token")
    # Ctrl-D at the prompt: no password, so the request goes anonymous.
    assert provide(CredentialRequest("ghcr.io", "you/app", "build")) is None
    assert len(prompts) == 2


@pytest.mark.parametrize("argv, environment, terminal, message", [
    (["--login", "ghcr.io=me"], {}, False, "needs a terminal"),
    (["--login", "ghcr.io"], {}, True, "REGISTRY=USER"),
    (["--login", "ghcr.io=a", "--login", "GHCR.IO=b"], {}, True,
     "more than once"),
    (["--login", "ghcr.io=me"], {
        "PD_SAMPLE_REGISTRY": "ghcr.io",
        "PD_SAMPLE_REGISTRY_USERNAME": "me",
        "PD_SAMPLE_REGISTRY_TOKEN": "t",
    }, True, "either"),
])
def test_build_image_refuses_unusable_logins(
    monkeypatch, tmp_path, capsys, argv, environment, terminal, message,
):
    module = _load("build_image")
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "_have_terminal", lambda: terminal)
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main([str(tmp_path), "--tag", "app:1", *argv]) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("argv, message", [
    (["start", "box"], "Give the service's command after --"),
    (["status", "--", "x"], "Only start takes a command"),
])
def test_background_service_refuses_incomplete_commands(
    monkeypatch, capsys, argv, message,
):
    module = _load("background_service")
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main(argv) == 2
    assert message in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["start", "box", "--port", "0", "--", "x"],
    ["start", "box", "--port", "65536", "--", "x"],
    ["start", "box", "--wait", "nan", "--", "x"],
    ["start", "box", "--wait", "-1", "--", "x"],
    ["stop"],
    ["stop", "0"],
    ["stop", "12", "--container", "box"],
])
def test_background_service_refuses_malformed_arguments(argv):
    module = _load("background_service")

    with pytest.raises(SystemExit) as exc:
        module.main(argv)

    assert exc.value.code == 2


def _sessions_api(sessions, signalled=None, pids=(7,)):
    class Api:
        def __init__(self, **_options):
            pass

        def list_sessions(self):
            return tuple(sessions)

        def kill_session(self, target, *, signal_name):
            signalled.append((target, signal_name))
            return SimpleNamespace(
                target=str(target), signal=f"SIG{signal_name}", pids=pids,
            )
    return Api


def test_background_service_status_lists_detached_sessions_cleanly(
    monkeypatch, capsys,
):
    module = _load("background_service")
    now = 1_000_000.0
    monkeypatch.setattr(module.time, "time", lambda: now)
    sessions = [
        SessionInfo(11, "web", "login", ("sh", "-c", HOSTILE), "root",
                    now - 3725, False, False, True),
        SessionInfo(12, "web", "login", (), "root", now, False, False, False),
        # A start time ahead of the clock shows as no uptime.
        SessionInfo(13, "db", "run", (), "root", now + 60, False, False,
                    True),
    ]
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_sessions_api(sessions)))

    assert module.main(["status"]) == 0
    out = capsys.readouterr().out
    _assert_cleaned(out)
    assert "      11    1:02:05  web" in out
    assert "      13    0:00:00  db                   (run)" in out
    # Foreground sessions are not services.
    assert "      12 " not in out

    assert module.main(["status", "db"]) == 0
    out = capsys.readouterr().out
    assert "      13 " in out and "      11 " not in out


def test_background_service_stops_a_pid_or_a_container(monkeypatch, capsys):
    module = _load("background_service")
    signalled = []
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_sessions_api([], signalled)))

    assert module.main(["stop", "42"]) == 0
    assert module.main(["stop", "--container", "web", "--signal", "INT"]) == 0

    assert signalled == [(42, "TERM"), ("web", "INT")]
    assert "Stopped with SIGTERM: 7." in capsys.readouterr().out


def test_background_service_says_when_nothing_matched(monkeypatch, capsys):
    module = _load("background_service")
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_sessions_api([], [], pids=())))

    assert module.main(["stop", "42"]) == 1
    assert "No running session matches 42." in capsys.readouterr().err


def test_background_service_stops_waiting_on_ctrl_c(monkeypatch, capsys):
    module = _load("background_service")

    class Api:
        def __init__(self, **_options):
            pass

        def start_detached(self, container, arguments, **options):
            assert options == {
                "stdout": None, "stderr": None, "redirect_ports": True,
            }
            return SimpleNamespace(pid=99, container=container, kind="login")

    def interrupted(*_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))
    monkeypatch.setattr(module, "_answers", lambda port: False)
    monkeypatch.setattr(module, "_wait_for_port", interrupted)

    assert module.main(["start", "box", "--port", "80", "--redirect-ports",
                        "--", "httpd"]) == 130
    err = capsys.readouterr().err
    assert "still running as PID 99" in err
    assert "Traceback" not in err


def test_background_service_waits_on_the_redirected_port(monkeypatch):
    module = _load("background_service")
    waited = []

    class Api:
        def __init__(self, **_options):
            pass

        def start_detached(self, container, arguments, **options):
            return SimpleNamespace(pid=5, container=container, kind="login")

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))
    monkeypatch.setattr(module, "_answers", lambda port: False)
    monkeypatch.setattr(module, "_wait_for_port",
                        lambda pd, pid, port, seconds, log:
                        waited.append(port) or 0)

    assert module.main(["start", "box", "--port", "80", "--redirect-ports",
                        "--", "httpd"]) == 0
    assert module.main(["start", "box", "--port", "8080", "--redirect-ports",
                        "--", "httpd"]) == 0
    assert waited == [2080, 8080]


def _janitor_api(images, containers=(), removed=None, failures=None,
                 cleared=None):
    failures = failures or {}

    class Api:
        def list_images(self):
            return tuple(images)

        def list_containers(self):
            return tuple(containers)

        def remove_image(self, identifier, *, architecture):
            if identifier in failures:
                raise failures[identifier]
            removed.append((identifier, architecture))
            return SimpleNamespace(removed=())

        def clear_cache(self, *, orphan=False, build_cache=False):
            cleared.append("build" if build_cache else "orphan")
            return SimpleNamespace(bytes_reclaimed=2048)
    return Api


def test_storage_janitor_asks_before_removing(monkeypatch, capsys):
    module = _load("storage_janitor")
    removed, cleared = [], []
    image = _image(reference="old:1", image_id="sha256:" + "2" * 64)
    monkeypatch.setattr(module, "ProotDistro", _facade(_janitor_api(
        [image], removed=removed, cleared=cleared,
    )))
    monkeypatch.setattr(sys, "stdin", _Stdio(tty=True))
    answers = iter(["n", "yes"])
    questions = []
    monkeypatch.setattr("builtins.input",
                        lambda question: questions.append(question)
                        or next(answers))

    assert module.main(["--apply", "--build-cache"]) == 0
    assert removed == [] and cleared == []
    assert "Nothing was removed." in capsys.readouterr().out

    assert module.main(["--apply", "--build-cache"]) == 0
    assert removed == [("old:1", "x86_64")]
    assert cleared == ["orphan", "build"]
    assert questions[0] == (
        "Remove 1 image(s) and delete the layers no image uses and clear "
        "the build cache? [y/N] "
    )
    out = capsys.readouterr().out
    assert "Freed 2.0 KiB of orphan layers." in out
    assert "Freed 2.0 KiB of build cache." in out


def test_storage_janitor_keeps_used_and_imprecise_images(monkeypatch, capsys):
    module = _load("storage_janitor")
    removed, cleared = [], []
    used = _image(reference="used:1", image_id="sha256:" + "3" * 64)
    no_id = _image(reference="old:1", image_id=None)
    no_arch = _image(reference="other:1", image_id="sha256:" + "4" * 64,
                     architecture=None)
    container = ContainerInfo("box", "used:1", "x86_64",
                              "sha256:" + "3" * 64)
    monkeypatch.setattr(module, "ProotDistro", _facade(_janitor_api(
        [used, no_id, no_arch], [container], removed, cleared=cleared,
    )))

    assert module.main(["--apply", "--yes"]) == 0
    # Only the orphan layers were cleared; no image could be removed
    # without risking one a container uses.
    assert removed == [] and cleared == ["orphan"]
    out = capsys.readouterr().out
    assert "used:1 [x86_64] 1.0 KiB, 3 layers, 0 days old: used by box" in out
    assert "old:1 [x86_64]" in out and "kept: no image ID recorded" in out
    assert "other:1 [?]" in out and "kept: no architecture recorded" in out


def test_storage_janitor_carries_on_past_a_busy_image(monkeypatch, capsys):
    module = _load("storage_janitor")
    removed, cleared = [], []
    images = [_image(reference=f"img{i}:1", image_id=f"sha256:{i}" * 1)
              for i in range(3)]
    monkeypatch.setattr(module, "ProotDistro", _facade(_janitor_api(
        images, removed=removed, cleared=cleared, failures={
            "img0:1": BusyError("locked by a build", operation="remove_image"),
            "img1:1": NotFoundError("gone", operation="remove_image"),
        },
    )))

    assert module.main(["--apply", "--yes"]) == 1
    assert removed == [("img2:1", "x86_64")]
    assert cleared == ["orphan"]
    captured = capsys.readouterr()
    assert "Kept img0:1: locked by a build" in captured.err
    assert "Removed 1 image(s)." in captured.out


def test_storage_janitor_cleans_what_it_prints(monkeypatch, capsys):
    module = _load("storage_janitor")
    image = _image(reference=HOSTILE, architecture=HOSTILE)
    monkeypatch.setattr(module, "ProotDistro", _facade(_janitor_api(
        [image], removed=[], cleared=[],
    )))

    assert module.main([]) == 0
    out = capsys.readouterr().out
    _assert_cleaned(out)
    assert out.count(CLEANED) == 2


@pytest.mark.parametrize("value", ["-1", "nan", "inf", "soon"])
def test_storage_janitor_refuses_unusable_ages(value):
    module = _load("storage_janitor")

    with pytest.raises(SystemExit) as exc:
        module.main(["--older-than", value])

    assert exc.value.code == 2


@pytest.mark.parametrize("name", ["../escape", "a/b", "", ".hidden", "-x",
                                  "box\x1b[2J"])
def test_snapshots_refuse_names_that_are_not_container_names(
    tmp_path, capsys, name,
):
    # The name becomes a folder name before any API call could refuse it.
    module = _load("snapshots")

    with pytest.raises(SystemExit) as exc:
        module.main(["create", name, "--store", str(tmp_path)])

    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []
    assert "\x1b" not in capsys.readouterr().err


@pytest.mark.parametrize("argv", [
    ["guard", "box"],
    ["create", "box", "--", "true"],
])
def test_snapshots_take_a_command_only_for_guard(
    tmp_path, capsys, argv,
):
    module = _load("snapshots")

    assert module.main([*argv[:2], "--store", str(tmp_path), *argv[2:]]) == 2
    assert "guard needs a command after --" in capsys.readouterr().err


def test_snapshots_refuse_to_keep_none(tmp_path):
    module = _load("snapshots")

    with pytest.raises(SystemExit) as exc:
        module.main(["create", "box", "--store", str(tmp_path),
                     "--keep", "0"])

    assert exc.value.code == 2


def _snapshot_store(tmp_path, checksum=True, stamp="20261201T101500.123456Z"):
    folder = tmp_path / "box"
    folder.mkdir()
    archive = folder / f"box-{stamp}.tar.gz"
    archive.write_bytes(b"archive")
    if checksum is True:
        checksum = hashlib.sha256(b"archive").hexdigest() + f"  {archive.name}\n"
    if checksum is not None:
        (folder / (archive.name + ".sha256")).write_text(checksum)
    return archive


def _restore_api(restored, name="box"):
    class Api:
        def restore(self, archive):
            restored.append(archive)
            return SimpleNamespace(container=SimpleNamespace(name=name))
    return Api


def test_snapshots_rollback_asks_on_a_terminal(monkeypatch, tmp_path, capsys):
    module = _load("snapshots")
    archive = _snapshot_store(tmp_path)
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_restore_api(restored)))
    monkeypatch.setattr(sys, "stdin", _Stdio(tty=True))
    answers = iter(["", "y"])
    questions = []
    monkeypatch.setattr("builtins.input",
                        lambda question: questions.append(question)
                        or next(answers))
    argv = ["rollback", "box", "--store", str(tmp_path)]

    assert module.main(argv) == 0
    assert restored == []
    assert "Nothing was changed." in capsys.readouterr().out

    assert module.main(argv) == 0
    assert restored == [archive]
    assert questions[0] == (
        "Replace box with the snapshot from 2026-12-01 10:15:00 UTC? "
        "Changes made since are lost. [y/N] "
    )


def test_snapshots_rollback_will_not_ask_without_a_terminal(
    monkeypatch, tmp_path, capsys,
):
    module = _load("snapshots")
    _snapshot_store(tmp_path)
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_restore_api(restored)))

    assert module.main(["rollback", "box", "--store", str(tmp_path)]) == 2
    assert restored == []
    assert "add --yes" in capsys.readouterr().err


@pytest.mark.parametrize("checksum", [
    None, "not a checksum\n", "0" * 64 + "  another-file.tar.gz\n",
])
def test_snapshots_restore_an_unverifiable_archive_with_a_warning(
    monkeypatch, tmp_path, capsys, checksum,
):
    module = _load("snapshots")
    archive = _snapshot_store(tmp_path, checksum=checksum)
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_restore_api(restored)))

    assert module.main(["rollback", "box", "--store", str(tmp_path),
                        "--yes"]) == 0
    assert restored == [archive]
    assert "cannot be verified" in capsys.readouterr().err


def test_snapshots_refuse_an_archive_that_fails_its_checksum(
    monkeypatch, tmp_path, capsys,
):
    module = _load("snapshots")
    _snapshot_store(tmp_path, checksum="0" * 64 + "  box-20261201T101500"
                                       ".123456Z.tar.gz\n")
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_restore_api(restored)))

    assert module.main(["rollback", "box", "--store", str(tmp_path),
                        "--yes"]) == 1
    assert restored == []
    assert "does not match its checksum" in capsys.readouterr().err


def test_snapshots_say_when_the_archive_held_another_container(
    monkeypatch, tmp_path, capsys,
):
    module = _load("snapshots")
    _snapshot_store(tmp_path)
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_restore_api([], name="other")))

    assert module.main(["rollback", "box", "--store", str(tmp_path),
                        "--yes"]) == 0
    assert "held the container other" in capsys.readouterr().err


def test_snapshots_pick_a_snapshot_by_its_name(monkeypatch, tmp_path, capsys):
    module = _load("snapshots")
    old = _snapshot_store(tmp_path)
    restored = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_restore_api(restored)))
    argv = ["rollback", "box", "--store", str(tmp_path), "--yes"]

    assert module.main([*argv[:2], old.name, *argv[2:]]) == 0
    assert restored == [old]
    assert module.main([*argv[:2], "../../etc/passwd", *argv[2:]]) == 1
    assert "No snapshot of box named ../../etc/passwd" in (
        capsys.readouterr().err
    )


@pytest.mark.parametrize("error, hint", [
    (BusyError, "Stop the container's sessions first"),
    (NotFoundError, "list_containers.py shows the installed containers"),
])
def test_snapshots_explain_a_busy_or_missing_container(
    monkeypatch, tmp_path, capsys, error, hint,
):
    module = _load("snapshots")

    class Api(_FailingApi):
        def backup(self, name, output):
            raise error("refused", operation="backup")

    monkeypatch.setattr(module, "ProotDistro", _facade(Api))

    assert module.main(["create", "box", "--store", str(tmp_path)]) == 1
    err = capsys.readouterr().err
    assert "backup failed: refused" in err and hint in err


def test_snapshots_report_an_unusable_store(monkeypatch, tmp_path, capsys):
    module = _load("snapshots")
    store = tmp_path / "not-a-folder"
    store.write_text("")
    monkeypatch.setattr(module, "ProotDistro", _facade(_FailingApi))

    assert module.main(["create", "box", "--store", str(store)]) == 1
    err = capsys.readouterr().err
    assert err.startswith("snapshots failed:")
    assert "Traceback" not in err


def _throwaway_api(calls, *, image_id="sha256:" + "5" * 64, fail=None,
                   returncode=0):
    class Process:
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

        def wait(self):
            if isinstance(returncode, BaseException):
                raise returncode
            return returncode

    class Api:
        def __init__(self, config, *, event_handler):
            calls.append(("config", config.runtime_dir, config.cache_dir))

        def install(self, source, *, name, architecture):
            if fail is not None:
                raise fail
            calls.append(("install", source))
            return ContainerInfo(name, "img:1", "x86_64", image_id)

        def list_containers(self):
            return ()

        def run(self, container, arguments):
            calls.append(("run", tuple(arguments)))
            return Process()

        def start(self, container, arguments):
            calls.append(("start", tuple(arguments)))
            return Process()

        def kill_session(self, target, *, signal_name):
            calls.append(("kill_session", target.startswith("throwaway-")))

        def kill_all_sessions(self, *, signal_name):
            calls.append(("kill_all_sessions", signal_name))

        def remove_container(self, name):
            calls.append(("remove", name.startswith("throwaway-")))
    return Api


def _throwaway_roots():
    return sorted(Path(tempfile.gettempdir()).glob("pd-throwaway-*"))


@pytest.mark.parametrize("argv", [
    ["img", "--copy-in", "./a", "relative/b"],
    ["img", "--copy-out", "tmp/x", "./x"],
])
def test_throwaway_wants_absolute_container_paths(argv):
    module = _load("throwaway_container")

    with pytest.raises(SystemExit) as exc:
        module.main(argv)

    assert exc.value.code == 2


@pytest.mark.parametrize("argv, image_id, launched", [
    (["img", "--", "a", "b"], "sha256:" + "5" * 64, ("run", ("a", "b"))),
    (["img", "--shell"], "sha256:" + "5" * 64, ("start", ())),
    (["img", "--", "a"], None, ("start", ("a",))),
])
def test_throwaway_runs_the_entrypoint_unless_told_or_unable(
    monkeypatch, capsys, argv, image_id, launched,
):
    module = _load("throwaway_container")
    calls = []
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_throwaway_api(calls, image_id=image_id)))

    assert module.main(argv) == 0
    assert launched in calls
    # Private storage: every session in it is this run's to stop.
    assert calls[-2:] == [("kill_all_sessions", "KILL"), ("remove", True)]
    assert _throwaway_roots() == []
    if image_id is None:
        assert "using a login shell" in capsys.readouterr().err


def test_throwaway_with_a_store_stops_only_its_own_sessions(
    monkeypatch, tmp_path,
):
    module = _load("throwaway_container")
    calls = []
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_throwaway_api(calls)))

    assert module.main(["img", "--store", str(tmp_path)]) == 0
    assert ("config", str(tmp_path / "runtime"),
            str(tmp_path / "cache")) in calls
    assert calls[-2:] == [("kill_session", True), ("remove", True)]
    assert not any(call[0] == "kill_all_sessions" for call in calls)
    # The lease is gone with the run.
    assert list((tmp_path / "leases").iterdir()) == []


def test_throwaway_cleans_up_after_a_failed_install(monkeypatch, capsys):
    module = _load("throwaway_container")
    calls = []
    failure = _raw_error(ProotDistroError, HOSTILE, operation="install")
    monkeypatch.setattr(module, "ProotDistro",
                        _facade(_throwaway_api(calls, fail=failure)))

    assert module.main(["img"]) == 1
    _assert_cleaned(capsys.readouterr().err)
    # Nothing was installed, so nothing is removed; the folder still goes.
    assert not any(call[0] == "remove" for call in calls)
    assert _throwaway_roots() == []


def test_throwaway_cleans_up_after_ctrl_c(monkeypatch, capsys):
    module = _load("throwaway_container")
    calls = []
    monkeypatch.setattr(module, "ProotDistro", _facade(_throwaway_api(
        calls, returncode=KeyboardInterrupt(),
    )))

    assert module.main(["img"]) == 130
    assert ("remove", True) in calls
    assert _throwaway_roots() == []
    assert "Interrupted." in capsys.readouterr().err


def test_throwaway_reports_a_folder_it_could_not_delete(
    monkeypatch, capsys,
):
    module = _load("throwaway_container")
    monkeypatch.setattr(module, "ProotDistro", _facade(_throwaway_api([])))
    removed = []
    # module.shutil is the shutil module: patching it patches it here too.
    really_remove = shutil.rmtree

    def refuse(path):
        removed.append(path)
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(module.shutil, "rmtree", refuse)
    try:
        assert module.main(["img"]) == 0
        err = capsys.readouterr().err
        assert f"Could not delete the temporary storage {removed[0]}" in err
        assert "Delete it by hand." in err
    finally:
        for root in removed:
            really_remove(root)


class _Screen:
    """A curses window stand-in: records what is drawn, scripts getch()."""

    def __init__(self, keys=(), height=24, width=80):
        self.keys = list(keys)
        self.size = (height, width)
        self.drawn = []

    def keypad(self, enabled):
        pass

    def timeout(self, value):
        pass

    def getmaxyx(self):
        return self.size

    def erase(self):
        self.drawn = []

    def clear(self):
        self.drawn = []

    def refresh(self):
        pass

    def move(self, y, x):
        pass

    def clrtoeol(self):
        pass

    def addstr(self, y, x, text, attribute=0):
        self.drawn.append((y, x, text))

    def getch(self):
        if not self.keys:
            time.sleep(0.01)
            return -1
        key = self.keys.pop(0)
        if callable(key):
            key = key()
        if isinstance(key, BaseException):
            raise key
        return key

    def rows(self):
        lines = {}
        for y, x, text in sorted(self.drawn):
            lines[y] = lines.get(y, "").ljust(x) + text
        return lines


def _tui(monkeypatch, api, screen=None):
    module = _load("container_manager_tui")
    monkeypatch.setattr(module.curses, "has_colors", lambda: False)
    monkeypatch.setattr(module.curses, "curs_set", lambda value: None)
    for name in ("echo", "noecho"):
        monkeypatch.setattr(module.curses, name, lambda: None)
    manager = module.ContainerManager(screen or _Screen(), _Checked(api))
    return module, manager


class _Gate:
    """Lets a fake API call wait until the test (or a cancel) opens it."""

    def __init__(self):
        self.opened = threading.Event()
        self.entered = threading.Event()
        self.threads = []

    def wait(self, cancel_event=None):
        self.threads.append(threading.current_thread())
        self.entered.set()
        for _ in range(1000):
            if self.opened.is_set():
                return
            if cancel_event is not None and cancel_event.is_set():
                raise OperationCancelledError("stopped", operation="install")
            time.sleep(0.01)
        raise AssertionError("the gate was never opened")


def _tui_api(gate=None, calls=None, containers=None, images=(), sessions=()):
    calls = calls if calls is not None else []
    containers = containers if containers is not None else [
        ContainerInfo("box", "alpine:3.21", "x86_64", "sha256:" + "1" * 64),
    ]

    class Api:
        def list_containers(self, cancel_event=None):
            if gate is not None and cancel_event is not None:
                gate.wait(cancel_event)
            return tuple(containers)

        def list_images(self, cancel_event=None):
            return tuple(images)

        def list_sessions(self, cancel_event=None):
            return tuple(sessions)

        def install(self, source, *, name, cancel_event):
            if gate is not None:
                gate.wait(cancel_event)
            calls.append(("install", source, name))
            container = ContainerInfo(name or "derived", source, None, None)
            containers.append(container)
            return container

        def rename_container(self, old, new, *, cancel_event):
            calls.append(("rename", old, new))
            containers[:] = [
                ContainerInfo(new, c.image_reference, c.architecture,
                              c.image_id) if c.name == old else c
                for c in containers
            ]
            return containers[0]

        def backup(self, name, output, *, cancel_event):
            calls.append(("backup", name, output))
            return BackupResult(name, str(output), "gzip", 2048)

        def reset_container(self, name, *, cancel_event):
            calls.append(("reset", name))

        def remove_image(self, identifier, *, architecture, cancel_event):
            calls.append(("remove_image", identifier, architecture))
            return SimpleNamespace(removed=())

        def clear_cache(self, *, orphan, cancel_event):
            calls.append(("clear_cache", orphan))
            return SimpleNamespace(bytes_reclaimed=4096)

        def kill_session(self, target, *, signal_name, cancel_event):
            calls.append(("kill_session", target, signal_name))
            return SessionSignalResult(str(target), f"SIG{signal_name}",
                                       (target,))
    return Api()


def test_tui_runs_operations_in_a_background_thread(monkeypatch):
    gate = _Gate()
    calls = []
    _module, manager = _tui(monkeypatch, _tui_api(gate, calls))
    answers = iter(("alpine:3.21", "second"))
    monkeypatch.setattr(manager, "_prompt", lambda label: next(answers))

    manager._install_container()

    # install() has not returned, yet the interface is free: it draws and
    # moves the selection while the operation waits.
    assert gate.entered.wait(10)
    assert manager.operation is not None
    assert gate.threads[0] is not threading.main_thread()
    manager._dispatch(manager_key("KEY_DOWN"))
    manager._draw()
    # A second operation is refused, not queued.
    monkeypatch.setattr(manager, "_prompt", lambda label: pytest.fail(
        "asked for input while busy"))
    manager._install_container()
    assert manager.status.startswith("Busy: Installing alpine:3.21.")

    gate.opened.set()
    manager._settle()
    assert manager.operation is None
    assert calls == [("install", "alpine:3.21", "second")]
    assert [c.name for c in manager.containers] == ["box", "second"]
    assert manager.containers[manager.selected].name == "second"
    assert manager.status == "Installed second."


def manager_key(name):
    import curses
    return getattr(curses, name)


@pytest.mark.parametrize("key", [27, KeyboardInterrupt()])
def test_tui_esc_or_ctrl_c_cancels_the_running_operation(monkeypatch, key):
    gate = _Gate()
    screen = _Screen()
    module, manager = _tui(monkeypatch, _tui_api(gate), screen)

    def cancel_once_started():
        assert gate.entered.wait(10)
        return key

    # The first poll cancels the loading run() starts; when the operation
    # has ended, q quits -- with nothing running, without asking.
    screen.keys = [cancel_once_started] + [
        lambda: -1 if manager.operation is not None else ord("q")
    ] * 500
    manager.run()

    assert manager.operation is None
    assert manager.status == "Loading: cancelled."
    assert manager.status_is_error


def test_tui_ctrl_c_quits_when_nothing_runs(monkeypatch):
    screen = _Screen()
    _module, manager = _tui(monkeypatch, _tui_api(), screen)
    screen.keys = [
        lambda: -1 if manager.operation is not None else KeyboardInterrupt()
    ] * 500

    with pytest.raises(KeyboardInterrupt):
        manager.run()
    assert manager.containers and manager.operation is None


def test_tui_quitting_while_busy_cancels_and_waits(monkeypatch):
    gate = _Gate()
    _module, manager = _tui(monkeypatch, _tui_api(gate))
    monkeypatch.setattr(manager, "_confirm", lambda question: True)
    manager._refresh()
    assert gate.entered.wait(10)

    assert manager._dispatch(ord("q")) is False

    assert manager.operation is None
    assert manager.status == "Loading: cancelled."


def test_tui_declining_to_quit_keeps_the_operation(monkeypatch):
    gate = _Gate()
    _module, manager = _tui(monkeypatch, _tui_api(gate))
    monkeypatch.setattr(manager, "_confirm", lambda question: False)
    manager._refresh()
    assert gate.entered.wait(10)

    assert manager._dispatch(ord("q")) is True
    assert manager.operation is not None and not manager.operation.cancel.is_set()
    gate.opened.set()
    manager._settle()


def test_tui_shows_images_and_sessions_cleanly(monkeypatch):
    screen = _Screen(width=80)
    images = [_image(reference=HOSTILE, architecture=HOSTILE),
              _image(reference="partial:1", missing_layers=2)]
    sessions = [SessionInfo(77, "box", "login", ("sh", "-c", HOSTILE),
                            "root", 1.0, False, False, True)]
    _module, manager = _tui(monkeypatch, _tui_api(images=images,
                                                  sessions=sessions), screen)
    manager._refresh()
    manager._settle()

    for key, expected in ((ord("2"), "partial:1"), (ord("3"), "      77 box")):
        manager._dispatch(key)
        manager._draw()
        rows = screen.rows()
        found = [row for row in rows.values() if expected in row]
        assert found, rows
        if key == ord("2"):
            assert found[0].endswith("2 missing")
        for y, x, text in screen.drawn:
            assert text.isprintable(), (y, text)
            assert x + sum(map(_load_tui_width, text)) <= 80, (y, text)
        _assert_cleaned("\n".join(rows.values()))


def _load_tui_width(char):
    import unicodedata
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def test_tui_switches_views_with_tab_numbers_and_arrows(monkeypatch):
    _module, manager = _tui(monkeypatch, _tui_api())

    manager._dispatch(ord("\t"))
    assert manager.tab == "images"
    manager._dispatch(manager_key("KEY_LEFT"))
    assert manager.tab == "containers"
    manager._dispatch(manager_key("KEY_BTAB"))
    assert manager.tab == "sessions"
    manager._dispatch(ord("1"))
    assert manager.tab == "containers"


def test_tui_container_actions(monkeypatch, tmp_path):
    calls = []
    _module, manager = _tui(monkeypatch, _tui_api(calls=calls))
    manager._reload_containers()
    monkeypatch.setattr(manager, "_confirm", lambda question: True)

    monkeypatch.setattr(manager, "_prompt", lambda label: "renamed")
    manager._dispatch(ord("n"))
    manager._settle()
    assert calls[-1] == ("rename", "box", "renamed")
    assert manager.containers[manager.selected].name == "renamed"
    assert manager.status == "Renamed box to renamed."

    target = tmp_path / "copy.tar.gz"
    monkeypatch.setattr(manager, "_prompt", lambda label: str(target))
    manager._dispatch(ord("b"))
    manager._settle()
    assert calls[-1] == ("backup", "renamed", target)
    assert manager.status == f"Backed up renamed to {target} (2.0 KiB)."

    manager._dispatch(ord("R"))
    manager._settle()
    assert calls[-1] == ("reset", "renamed")
    # r stays refresh: only R, with a confirmation, resets.
    manager._dispatch(ord("r"))
    manager._settle()
    assert calls[-1] == ("reset", "renamed")


def test_tui_backup_defaults_to_a_file_named_after_the_container(
    monkeypatch,
):
    calls = []
    _module, manager = _tui(monkeypatch, _tui_api(calls=calls))
    manager._reload_containers()
    monkeypatch.setattr(manager, "_prompt", lambda label: "")

    manager._dispatch(ord("b"))
    manager._settle()

    assert calls[-1] == ("backup", "box", Path("box.tar.gz"))


def test_tui_image_and_session_actions(monkeypatch):
    calls = []
    images = [_image(reference="old:1")]
    sessions = [SessionInfo(77, "box", "login", (), "root", 1.0,
                            False, False, True)]
    _module, manager = _tui(monkeypatch, _tui_api(
        calls=calls, images=images, sessions=sessions,
    ))
    manager._refresh()
    manager._settle()
    questions = []
    monkeypatch.setattr(manager, "_confirm",
                        lambda question: questions.append(question) or True)

    manager._dispatch(ord("2"))
    manager._dispatch(ord("d"))
    manager._settle()
    manager._dispatch(ord("c"))
    manager._settle()
    assert manager.status == "Freed 4.0 KiB."
    manager._dispatch(ord("3"))
    manager._dispatch(ord("t"))
    manager._settle()
    manager._dispatch(ord("x"))
    manager._settle()

    assert calls == [
        ("remove_image", "old:1", "x86_64"),
        ("clear_cache", True),
        ("kill_session", 77, "TERM"),
        ("kill_session", 77, "KILL"),
    ]
    assert questions[0] == "Remove the cached image old:1 (x86_64)?"
    assert questions[2] == "Send SIGTERM to session 77 (box)?"


def test_tui_reports_failed_operations_without_stopping(monkeypatch):
    _module, manager = _tui(monkeypatch, _tui_api())
    manager._reload_containers()
    monkeypatch.setattr(manager, "_confirm", lambda question: True)

    def refuse(*_args, **_kwargs):
        raise NotFoundError("no such container", operation="reset_container")

    def crash(*_args, **_kwargs):
        raise TypeError("a bug")

    monkeypatch.setattr(manager.api._fake, "reset_container", refuse)
    manager._dispatch(ord("R"))
    manager._settle()
    assert manager.status == "reset_container failed: no such container"
    assert manager.status_is_error

    monkeypatch.setattr(manager.api._fake, "reset_container", crash)
    manager._dispatch(ord("R"))
    manager._settle()
    assert manager.status == "Resetting box failed: TypeError: a bug"
    assert manager.operation is None


def test_tui_draws_progress_while_busy(monkeypatch):
    gate = _Gate()
    screen = _Screen()
    _module, manager = _tui(monkeypatch, _tui_api(gate), screen)
    manager._refresh()
    assert gate.entered.wait(10)
    manager._handle_event(OperationEvent(
        "install", EventKind.PROGRESS, "layer", 5, 10, "B", "download",
    ))

    tabs = screen.rows()[1]
    assert " 1:Containers " in tabs
    assert "Loading [#####-----] 50%  Esc: cancel" in tabs
    assert screen.rows()[21].startswith("Status: download 5/10 B: layer")
    gate.opened.set()
    manager._settle()


def test_tui_will_not_open_a_shell_while_busy(monkeypatch):
    gate = _Gate()
    _module, manager = _tui(monkeypatch, _tui_api(gate))
    manager._reload_containers()
    manager._refresh()
    assert gate.entered.wait(10)

    manager._launch_shell()

    assert manager.status.startswith("Wait for the running operation")
    gate.opened.set()
    manager._settle()


def test_tui_survives_a_result_it_cannot_show(monkeypatch):
    _module, manager = _tui(monkeypatch, _tui_api())
    manager._reload_containers()
    monkeypatch.setattr(manager, "_prompt", lambda label: "renamed")
    # A result without the fields the display needs.
    monkeypatch.setattr(manager.api._fake, "rename_container",
                        lambda old, new, *, cancel_event: None)

    manager._dispatch(ord("n"))
    manager._settle()

    assert manager.status.startswith(
        "Renaming box: cannot show the result: AttributeError:"
    )
    assert manager.operation is None
