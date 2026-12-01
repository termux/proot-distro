# `backup -o` says why the archive could not be written, wherever writing
# it failed.
#
# The output is written to a temporary next to the destination and
# renamed onto it once complete (atomic.atomic_replace). Only the
# archiving itself was under the net that turns an OSError into "Failed
# to create backup archive: ...": a temporary that could not be made --
# a directory the user may not write, a read-only filesystem, Android's
# shared storage before termux-setup-storage -- ended the command in a
# traceback, and so did a refused rename and the last buffered bytes
# failing to go out. A missing directory was made instead of reported.

import errno
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro.api import OperationError, ProotDistro
from proot_distro.commands.backup import command_backup

_ROOT = Path(__file__).resolve().parents[2]
FAILED = "Failed to create backup archive"
FINISHED = "Finished backing up."

# The CLI in a process whose files can grow to one byte: a disk that is
# full by the time the archive's bytes reach it.
_FULL_DISK = """
import resource, signal, sys
sys.path.insert(0, {root!r})
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
_soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
resource.setrlimit(resource.RLIMIT_FSIZE, (1, hard))
sys.argv = ["proot-distro", "backup", "box", "--output", {out!r}]
from proot_distro.cli import main
main()
"""


@pytest.fixture(autouse=True)
def box():
    builders.make_container("box", files={"root/work": b"backed up"})


def _cli_backup(out, capsys):
    with pytest.raises(SystemExit) as exc:
        command_backup(SimpleNamespace(
            container_name="box", output=str(out), compression=None,
            verbose=False,
        ))
    assert exc.value.code == 1
    return capsys.readouterr().err


def _api_backup(out):
    with pytest.raises(OperationError) as exc:
        ProotDistro().backup("box", out)
    assert type(exc.value) is OperationError
    return str(exc.value)


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="root writes a read-only directory anyway")
def test_a_directory_that_cannot_be_written_is_reported(tmp_path, capsys):
    """Regression: EACCES making the temporary was a traceback."""
    locked = tmp_path / "locked"
    locked.mkdir()
    os.chmod(locked, 0o555)
    try:
        err = _cli_backup(locked / "box.tar.gz", capsys)
        assert f"{FAILED}: Permission denied" in err
        assert err.count(FAILED) == 1

        assert (f"{FAILED}: Permission denied"
                in _api_backup(locked / "box.tar.gz"))
        assert os.listdir(locked) == []
    finally:
        os.chmod(locked, 0o755)


def test_a_missing_directory_is_reported_not_made(tmp_path, capsys):
    """Regression: the directory was made, where tar and docker refuse."""
    out = tmp_path / "missing" / "box.tar.gz"

    err = _cli_backup(out, capsys)
    assert f"{FAILED}: No such file or directory" in err
    assert err.count(FAILED) == 1

    assert f"{FAILED}: No such file or directory" in _api_backup(out)
    assert os.listdir(tmp_path) == []


def test_a_refused_rename_is_reported_and_leaves_nothing(
        tmp_path, capsys, monkeypatch):
    """Regression: the finished temporary not renamed was a traceback.

    After "Finished backing up.", which had been said before the file
    was in place.
    """
    out = tmp_path / "box.tar.gz"
    real_replace = os.replace

    def refuse(src, dst, *args, **kwargs):
        if os.fspath(dst) == str(out):
            raise PermissionError(errno.EACCES, "Permission denied", dst)
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", refuse)
    err = _cli_backup(out, capsys)
    assert "Archiving the container..." in err
    assert f"{FAILED}: Permission denied" in err
    assert err.count(FAILED) == 1
    assert FINISHED not in err
    assert os.listdir(tmp_path) == []


def test_a_disk_filling_up_on_the_last_bytes_is_reported_once(tmp_path):
    """Regression: the bytes still buffered were written outside the net.

    The close that writes them ran after the archiving's failure net: a
    disk that filled up on them ended the command in a traceback, after
    "Finished backing up." or after the failure was already reported.
    """
    out = tmp_path / "box.tar.gz"
    proc = subprocess.run(
        [sys.executable, "-B", "-c",
         _FULL_DISK.format(root=str(_ROOT), out=str(out))],
        capture_output=True, text=True, env=os.environ.copy(), timeout=120,
    )
    assert proc.returncode == 1, proc.stderr
    assert "Traceback" not in proc.stderr
    assert f"{FAILED}: File too large" in proc.stderr
    assert proc.stderr.count(FAILED) == 1
    assert FINISHED not in proc.stderr
    assert os.listdir(tmp_path) == []
