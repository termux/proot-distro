# A build that finds nowhere to make its scratch root says so.
#
# The root is made in RUNTIME_DIR/build-tmp, or in the system temporary
# directory when that refuses (build_scratch.make_scratch_root). When the
# fallback refused as well -- a full disk, a temporary directory that is
# missing or read-only -- its OSError went through `build` as a traceback.

import errno
import os
import tempfile
from types import SimpleNamespace

import pytest

from proot_distro import build_scratch
from proot_distro.build_scratch import BUILD_TMP, NoScratchRoot
from proot_distro.commands.build import command_build


def _build(tmp_path, capsys):
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "data").write_text("data")
    (ctx / "Dockerfile").write_text("FROM scratch\nCOPY data /data\n")
    with pytest.raises(SystemExit) as exc:
        command_build(SimpleNamespace(
            path=str(ctx), dockerfile=None, tags=["noroom:1"],
            build_args=[], override_arch=None, target_stage=None,
            emulator=None, outputs=[], install_as=None, no_cache=False,
            verbose=False, quiet=True,
        ))
    assert exc.value.code == 1
    return capsys.readouterr().err


def _said_once(err, text):
    assert f"[!] Build failed: {text}" in err
    assert err.count("Build failed") == 1
    assert "Error:" not in err


@pytest.fixture
def no_build_tmp():
    """RUNTIME_DIR/build-tmp is a file: the runtime tree takes no root."""
    os.makedirs(os.path.dirname(BUILD_TMP), exist_ok=True)
    with open(BUILD_TMP, "w"):
        pass


def test_no_room_anywhere_is_reported_not_a_traceback(
        tmp_path, capsys, monkeypatch, no_build_tmp):
    """Regression: the fallback's OSError was a traceback."""
    missing = tmp_path / "no-such-tmp"
    monkeypatch.setattr(tempfile, "tempdir", str(missing))
    err = _build(tmp_path, capsys)
    _said_once(err, f"no scratch directory can be made in '{BUILD_TMP}' (")
    assert f"or '{missing}' (No such file or directory)" in err


def test_a_full_disk_gives_its_reason_once(tmp_path, capsys, monkeypatch):
    """Both refuse with ENOSPC: the reason is said once, after both."""
    def full(_dir_fd, *_args, **_kwargs):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(build_scratch, "make_root_in", full)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    err = _build(tmp_path, capsys)
    _said_once(err, (
        f"no scratch directory can be made in '{BUILD_TMP}' or "
        f"'{tmp_path}': {os.strerror(errno.ENOSPC)}"
    ))


def test_no_usable_temporary_directory_is_reported(
        tmp_path, capsys, monkeypatch, no_build_tmp):
    """tempfile.gettempdir() found none: there is no directory to name."""
    def none_usable():
        raise FileNotFoundError(
            errno.ENOENT, "No usable temporary directory found"
        )

    monkeypatch.setattr(tempfile, "gettempdir", none_usable)
    err = _build(tmp_path, capsys)
    assert ("or the system temporary directory (No usable temporary "
            "directory found)") in err
    assert err.count("Build failed") == 1


def test_make_scratch_root_says_what_each_directory_refused_with(
        tmp_path, monkeypatch, no_build_tmp):
    missing = tmp_path / "no-such-tmp"
    monkeypatch.setattr(tempfile, "tempdir", str(missing))
    with pytest.raises(NoScratchRoot) as exc:
        build_scratch.make_scratch_root()
    (runtime, runtime_error), (fallback, fallback_error) = exc.value.attempts
    assert runtime == BUILD_TMP
    assert isinstance(runtime_error, OSError)
    assert fallback == str(missing)
    assert isinstance(fallback_error, FileNotFoundError)
    assert exc.value.errno == errno.ENOENT
    assert os.path.isfile(BUILD_TMP)
