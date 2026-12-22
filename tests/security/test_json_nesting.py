# JSON nested too deeply, in every document this program did not write or
# cannot be sure it did.
#
# json.loads() answers `[[[[...` with a RecursionError. That is not the
# ValueError every reader catches for a document that is not JSON, so it
# went through as a traceback. On Termux a guest can write a container's
# manifest.json, the session records, the image cache and the build index,
# and one such file ended `list`, `login`, `run`, `ps` or `build` for every
# container. A registry or an image archive can send one as well.
#
# Python 3.12 and later parse some thousands of levels, but the pure Python
# encoder behind json.dump(indent=2) still stops near a thousand. So a
# document could be read and then fail where it was written back. Each test
# runs with both: one too deep for the encoder only, and one too deep for
# any parser.

import fcntl
import io
import os
import sys
import tarfile
from types import SimpleNamespace

import pytest

from proot_distro import paths, session
from proot_distro.arch import get_device_cpu_arch
from proot_distro.cli import main
from proot_distro.constants import SESSIONS_DIR
from proot_distro.helpers import build_cache
from proot_distro.helpers.build_engine import handlers
from proot_distro.helpers.docker import cache as docker_cache
from proot_distro.helpers.docker import transport
from proot_distro.helpers.dockerfile import parse_dockerfile
from proot_distro.operation_errors import IntegrityFailure
from proot_distro.operations import install_local
from proot_distro.paths import container_manifest, container_rootfs

HOST_ARCH = get_device_cpu_arch()

nested = pytest.mark.parametrize("depth", [3000, 300000])


def _deep(depth):
    return "[" * depth + "]" * depth


def _object(depth):
    """An object with an ordinary member next to the nested one."""
    return '{"image_ref": "img:1", "deep": %s}' % _deep(depth)


def _cli(monkeypatch, *arguments):
    """Exit status of the command, which must not end in a traceback."""
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: "/bin/true")
    monkeypatch.setattr(sys, "argv", ["proot-distro", *arguments])
    try:
        main()
    except SystemExit as exc:
        return exc.code
    return 0


@pytest.fixture
def box(builders):
    builders.make_container("box", arch=HOST_ARCH)
    builders.make_container("other", arch=HOST_ARCH, manifest={
        "image_ref": "fine:1", "arch": HOST_ARCH,
    })
    return "box"


# --- a container's manifest.json -------------------------------------------

@nested
def test_a_nested_container_manifest_is_no_manifest(box, depth):
    with open(container_manifest(box), "w") as fh:
        fh.write(_object(depth))
    with pytest.raises(ValueError, match="nested"):
        paths.read_container_manifest(box)
    assert paths.container_image_config(box) == {}
    assert paths.container_image_origin(box) == ("", "")


@nested
def test_list_still_names_every_container(box, depth, monkeypatch, capsys):
    with open(container_manifest(box), "w") as fh:
        fh.write(_object(depth))
    assert _cli(monkeypatch, "list") == 0
    out = capsys.readouterr()
    assert "box" in out.out + out.err and "other" in out.out + out.err


@nested
def test_login_works_without_the_image_settings(
        box, depth, monkeypatch, capsys):
    with open(container_manifest(box), "w") as fh:
        fh.write(_object(depth))
    assert _cli(monkeypatch, "login", "--get-proot-cmd", box) == 0
    assert container_rootfs(box) in capsys.readouterr().out


@nested
def test_run_says_that_the_manifest_cannot_be_read(
        box, depth, monkeypatch, capsys):
    with open(container_manifest(box), "w") as fh:
        fh.write(_object(depth))
    assert _cli(monkeypatch, "run", "--get-proot-cmd", box) == 1
    assert "manifest" in capsys.readouterr().err


@nested
def test_reset_and_remove_image_get_past_it(box, depth, monkeypatch, capsys):
    with open(container_manifest(box), "w") as fh:
        fh.write(_object(depth))
    # A RecursionError is a RuntimeError, so `reset` used to exit without
    # a word.
    assert _cli(monkeypatch, "reset", box) == 1
    assert "has no OCI manifest" in capsys.readouterr().err
    assert _cli(monkeypatch, "remove", "--image", "ghost:1") == 1
    assert "ghost:1" in capsys.readouterr().err
    assert os.path.isdir(container_rootfs(box))


# --- the rest of the state tree --------------------------------------------

@nested
def test_a_nested_session_record_is_not_a_session(depth, monkeypatch):
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    with open(os.path.join(SESSIONS_DIR, "4321.json"), "w+") as fh:
        fh.write(_object(depth))
        fh.flush()
        # Held, as a guest would hold it: an unheld one is pruned unread.
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert session.active_sessions() == []
        assert _cli(monkeypatch, "ps") == 0


@nested
def test_a_nested_build_index_is_a_read_failure(depth):
    os.makedirs(os.path.dirname(build_cache.index_path()), exist_ok=True)
    with open(build_cache.index_path(), "w") as fh:
        fh.write('{"entries": {"x": %s}}' % _deep(depth))
    assert build_cache.lookup("x") is None
    # Not "the index pins nothing": the layer sweep would delete them all.
    assert build_cache.recorded_layer_digests() == (set(), False)


@nested
def test_a_nested_image_cache_entry_is_skipped(depth, monkeypatch):
    docker_cache.save_manifest_cache(
        "img:1", HOST_ARCH, {"schemaVersion": 2, "layers": []}, "library/img",
        {},
    )
    path = docker_cache.manifest_cache_path("img:1", HOST_ARCH)
    with open(path, "w") as fh:
        fh.write(_object(depth))
    assert docker_cache.load_manifest_cache("img:1", HOST_ARCH)[0] is None
    assert _cli(monkeypatch, "list", "--image") == 0


# --- documents from a registry or an archive -------------------------------

@nested
def test_a_nested_registry_answer_is_a_malformed_one(depth):
    with pytest.raises(RuntimeError, match="not valid JSON"):
        transport.decode_json_object(_object(depth).encode(), "manifest")


@nested
def test_a_nested_image_config_is_no_config(depth):
    from proot_distro.helpers.docker.pull import _parse_config
    assert _parse_config(_object(depth).encode()) == {}


@nested
def test_a_nested_archive_document_is_a_damaged_archive(depth):
    with pytest.raises(IntegrityFailure, match="not valid JSON"):
        install_local._oci_json_object(_object(depth).encode(), "index.json")


@nested
def test_installing_such_an_archive_leaves_nothing(
        tmp_path, depth, monkeypatch, capsys):
    path = tmp_path / "evil.tar"
    with tarfile.open(str(path), "w") as tf:
        for name, data in (
                ("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'),
                ("index.json", _object(depth).encode())):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    assert _cli(monkeypatch, "install", str(path), "--name", "evil") == 1
    assert "is not valid JSON" in capsys.readouterr().err
    assert paths.installed_container_names() == []


@nested
def test_a_nested_search_answer_is_a_malformed_one(depth, monkeypatch):
    from proot_distro.helpers.docker import search

    monkeypatch.setattr(search, "retry_http",
                        lambda *_a, **_k: _object(depth).encode())
    with pytest.raises(RuntimeError, match="malformed search response"):
        search.search_images("ubuntu")


# --- a Dockerfile ----------------------------------------------------------

@nested
def test_a_nested_exec_form_is_a_shell_command(depth):
    # What Docker makes of a CMD that is not an array of strings.
    command = _deep(depth)
    _directives, instructions = parse_dockerfile(
        f"FROM scratch\nCMD {command}\n")
    assert instructions[-1]["value"] == command
    assert not instructions[-1]["exec_form"]


@nested
def test_a_nested_healthcheck_is_a_shell_command(depth):
    command = _deep(depth)
    stage = SimpleNamespace(image_config={})
    handlers.do_healthcheck(SimpleNamespace(current=stage),
                            {"value": f"CMD {command}", "lineno": 2})
    assert stage.image_config["config"]["Healthcheck"] == {
        "Test": ["CMD-SHELL", command],
    }
