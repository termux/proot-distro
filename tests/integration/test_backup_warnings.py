# `backup` names every file it could not archive, or not archive exactly,
# goes on to the end, and exits non-zero.
#
# An entry that could not be opened, a directory that could not be listed
# and a hard-link stand-in whose content was gone were all left out without
# a word, and a file that grew while it was read was cut off at the size its
# header states without one either. "Finished backing up." and status 0
# came out the same as for a complete archive.
#
# What a live session does between two steps of the backup is done here
# deterministically, by hooking the step it would have raced.

import errno
import os
import socket
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro import dirfd, message
from proot_distro.api import ProotDistro
from proot_distro.commands.backup import command_backup
from proot_distro.operations import backup as backup_mod
from proot_distro.paths import container_manifest, container_rootfs

_ROOT = Path(__file__).resolve().parents[2]
_SUMMARY = "The backup finished with {} warning(s)."

# Runs the real CLI entry point with the arguments that follow.
_CLI = f"import sys; sys.path.insert(0, {str(_ROOT)!r}); " \
       "from proot_distro.cli import main; main()"

not_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root reads any file whatever its mode")


@pytest.fixture(autouse=True)
def box():
    builders.make_container("box", manifest=builders.simple_image_manifest(),
                            files={
        "data/a": b"first\n", "data/m": b"middle\n", "data/z": b"last\n",
    })


def _host(rel):
    return os.path.join(container_rootfs("box"), rel)


def _members(path):
    with tarfile.open(str(path)) as tf:
        return {
            m.name: (tf.extractfile(m).read() if m.isreg() else m.type)
            for m in tf
        }


def _backup(out, capsys, *, code=1, verbose=False):
    """Back up 'box' the way the CLI does. (members, stderr lines)."""
    args = SimpleNamespace(container_name="box", output=str(out),
                           compression=None, verbose=verbose)
    if code:
        with pytest.raises(SystemExit) as exc:
            command_backup(args)
        assert exc.value.code == code
    else:
        command_backup(args)
    return _members(out), capsys.readouterr().err.splitlines()


def _warnings(lines):
    """The warnings among *lines*, the closing one checked and left out."""
    found = [line[len("Warning: "):] for line in lines
             if line.startswith("Warning: ")]
    if found:
        assert found[-1].startswith(_SUMMARY.format(len(found) - 1))
        assert lines[-1] == "Warning: " + found[-1]
    return found[:-1]


def _fail_for(monkeypatch, function, name, code):
    """Make dirfd.*function* fail with *code* for the entry *name*."""
    real = getattr(dirfd, function)

    def failing(dir_fd, entry, *args, **kwargs):
        if entry == name:
            raise OSError(code, os.strerror(code), entry)
        return real(dir_fd, entry, *args, **kwargs)

    monkeypatch.setattr(dirfd, function, failing)


def _when_archiving(monkeypatch, rel, action):
    """Run *action* once, right after the member for *rel* is written."""
    real = backup_mod._add_path

    def add_path(tf, dir_fd, name, arcname, *args, **kwargs):
        added = real(tf, dir_fd, name, arcname, *args, **kwargs)
        if arcname == "box/rootfs/" + rel:
            action()
        return added

    monkeypatch.setattr(backup_mod, "_add_path", add_path)


def _while_reading(monkeypatch, rel, action):
    """Run *action* once the member for *rel* is written, its file still open.

    That is before the archiver looks at the file again, so whatever it
    does was done while the file was being read.
    """
    real = backup_mod.add_file_member

    def add_file_member(tf, info, *args, **kwargs):
        short = real(tf, info, *args, **kwargs)
        if info.name == "box/rootfs/" + rel:
            action()
        return short

    monkeypatch.setattr(backup_mod, "add_file_member", add_file_member)


# --- nothing to warn about -------------------------------------------------

def test_a_clean_backup_warns_of_nothing_and_succeeds(tmp_path, capsys):
    os.link(_host("data/a"), _host("data/a-again"))
    os.symlink("a", _host("data/link"))
    os.symlink("nowhere", _host("data/dangling"))

    members, lines = _backup(tmp_path / "box.tar", capsys, code=0)

    assert _warnings(lines) == []
    assert members["box/rootfs/data/a"] == b"first\n"
    assert members["box/rootfs/data/a-again"] == tarfile.LNKTYPE
    assert members["box/rootfs/data/dangling"] == tarfile.SYMTYPE


def test_special_files_are_still_left_out_without_a_warning(
        tmp_path, capsys):
    os.mkfifo(_host("data/pipe"))
    # Bound by a relative name: a socket's path is limited to 108 bytes.
    here = os.getcwd()
    sock = socket.socket(socket.AF_UNIX)
    try:
        os.chdir(_host("data"))
        sock.bind("sock")
    finally:
        os.chdir(here)
        sock.close()

    members, lines = _backup(tmp_path / "box.tar", capsys, code=0,
                             verbose=True)

    assert _warnings(lines) == []
    for name in ("pipe", "sock"):
        assert f"box/rootfs/data/{name}" not in members
        # --verbose lists what is in the archive, and only that.
        assert not any(f"data/{name}'" in line for line in lines)
    assert any("Adding: 'box/rootfs/data/a'" in line for line in lines)


# --- what cannot be read ---------------------------------------------------

@pytest.mark.parametrize("code", [errno.EACCES, errno.EIO])
def test_a_file_that_cannot_be_opened_is_named(
        tmp_path, capsys, monkeypatch, code):
    """Regression: it was left out of the archive without a word."""
    _fail_for(monkeypatch, "open_regular_at", "m", code)

    members, lines = _backup(tmp_path / "box.tar", capsys, verbose=True)

    assert _warnings(lines) == [
        f"'box/rootfs/data/m' cannot be read ({os.strerror(code)}); it is "
        f"missing from the archive."
    ]
    assert "box/rootfs/data/m" not in members
    assert not any("Adding: 'box/rootfs/data/m'" in line for line in lines)
    # The backup went on to its end.
    assert members["box/rootfs/data/z"] == b"last\n"
    assert any("Finished backing up." in line for line in lines)


@not_root
@pytest.mark.skipif(not hasattr(os, "link"),
                    reason="host cannot create hard links")
def test_an_unreadable_file_with_two_links_is_explained(tmp_path, capsys):
    """No hooks: the permission pass leaves such a file as it is."""
    os.link(_host("data/m"), tmp_path / "elsewhere")
    os.chmod(_host("data/m"), 0o000)

    members, lines = _backup(tmp_path / "box.tar", capsys)

    why, outcome = _warnings(lines)
    # Both passes call the file by its name in the archive.
    assert why.startswith("'box/rootfs/data/m' is unreadable and has more "
                          "than one hard link")
    assert outcome == ("'box/rootfs/data/m' cannot be read (Permission "
                       "denied); it is missing from the archive.")
    assert "box/rootfs/data/m" not in members
    assert members["box/rootfs/data/z"] == b"last\n"
    assert stat.S_IMODE(os.stat(_host("data/m")).st_mode) == 0


@pytest.mark.parametrize("function", ["opendir_at", "listdir_at"])
def test_a_directory_that_cannot_be_read_is_named(
        tmp_path, capsys, monkeypatch, function):
    """Regression: everything in it was left out without a word."""
    os.mkdir(_host("closed"))
    with open(_host("closed/inside"), "wb") as fh:
        fh.write(b"unseen")
    inode = os.stat(_host("closed")).st_ino
    if function == "opendir_at":
        _fail_for(monkeypatch, "opendir_at", "closed", errno.EACCES)
    else:
        real = dirfd.listdir_at

        def listdir_at(dir_fd):
            if os.fstat(dir_fd).st_ino == inode:
                raise PermissionError(errno.EACCES, "Permission denied")
            return real(dir_fd)

        monkeypatch.setattr(dirfd, "listdir_at", listdir_at)
    before = len(os.listdir("/proc/self/fd"))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/closed' cannot be read (Permission denied); its "
        "contents are missing from the archive."
    ]
    # The directory itself is there; the walk went on past it.
    assert members["box/rootfs/closed"] == tarfile.DIRTYPE
    assert "box/rootfs/closed/inside" not in members
    assert members["box/rootfs/data/z"] == b"last\n"
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_file_removed_during_the_backup_is_named(
        tmp_path, capsys, monkeypatch):
    _when_archiving(monkeypatch, "data/a", lambda: os.remove(_host("data/m")))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/data/m' was removed during the backup; it is missing "
        "from the archive."
    ]
    assert members["box/rootfs/data/z"] == b"last\n"


def test_a_file_replaced_by_a_link_during_the_backup_is_named(
        tmp_path, capsys, monkeypatch):
    real = dirfd.open_regular_at
    secret = tmp_path / "secret"
    secret.write_bytes(b"SECRET")

    def swap_then_open(dir_fd, name, *args, **kwargs):
        if name == "m":
            os.remove(_host("data/m"))
            os.symlink(secret, _host("data/m"))
        return real(dir_fd, name, *args, **kwargs)

    monkeypatch.setattr(dirfd, "open_regular_at", swap_then_open)

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/data/m' was replaced by another kind of file during "
        "the backup; it is missing from the archive."
    ]
    assert "box/rootfs/data/m" not in members
    assert b"SECRET" not in (tmp_path / "box.tar").read_bytes()


def test_a_link_replaced_during_the_backup_is_named(
        tmp_path, capsys, monkeypatch):
    os.symlink("a", _host("data/link"))
    real = os.readlink

    def swap_then_read(path, *args, **kwargs):
        # The measuring pass leaves reporting to the archiving one.
        if path == "link" and not os.path.isdir(_host("data/link")):
            os.remove(_host("data/link"))
            os.mkdir(_host("data/link"))
        return real(path, *args, **kwargs)

    calls = []
    real_add = backup_mod._add_path

    def add_path(*args, **kwargs):
        if not calls:
            calls.append(monkeypatch.setattr(os, "readlink", swap_then_read))
        return real_add(*args, **kwargs)

    monkeypatch.setattr(backup_mod, "_add_path", add_path)

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/data/link' cannot be read (no longer a symbolic "
        "link); it is missing from the archive."
    ]
    assert members["box/rootfs/data/z"] == b"last\n"


def test_a_manifest_that_is_not_a_file_is_named(tmp_path, capsys):
    os.remove(container_manifest("box"))
    os.symlink("/etc/hostname", container_manifest("box"))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/manifest.json' cannot be read (not a regular file); it is "
        "missing from the archive."
    ]
    assert "box/manifest.json" not in members
    assert members["box/rootfs/data/a"] == b"first\n"


def test_a_container_without_a_manifest_is_not_warned_about(
        tmp_path, capsys):
    os.remove(container_manifest("box"))

    members, lines = _backup(tmp_path / "box.tar", capsys, code=0)

    assert _warnings(lines) == []
    assert "box/manifest.json" not in members


# --- proot's emulated hard links -------------------------------------------

@pytest.mark.parametrize("outside, reason", [
    (False, "content cannot be read (No such file or directory)"),
    (True, "content is outside the container"),
])
def test_a_hard_link_without_its_content_is_named(
        tmp_path, capsys, outside, reason):
    """Regression: a dangling symlink was archived in the file's place."""
    if outside:
        target = tmp_path / ".proot.l2s.data0001"
        target.write_bytes(b"SECRET")
    else:
        target = "../.l2s/.proot.l2s.data0001"
    os.symlink(target, _host("data/hard"))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        f"'box/rootfs/data/hard' is a hard link whose {reason}; only the "
        f"link itself is in the archive."
    ]
    assert members["box/rootfs/data/hard"] == tarfile.SYMTYPE
    assert b"SECRET" not in (tmp_path / "box.tar").read_bytes()


# --- files written to while they are read ----------------------------------

def _append(rel, data):
    with open(_host(rel), "ab") as fh:
        fh.write(data)


def test_a_file_that_grows_while_it_is_read_is_named(
        tmp_path, capsys, monkeypatch):
    """Regression: its copy was cut off at its old size without a word."""
    _while_reading(monkeypatch, "data/m",
                   lambda: _append("data/m", b"more\n"))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/data/m' was being written to: it grew from 7 to 12 "
        "byte(s) while it was being archived. Its copy is truncated to the "
        "first 7."
    ]
    assert members["box/rootfs/data/m"] == b"middle\n"
    assert members["box/rootfs/data/z"] == b"last\n"


def test_a_growing_backing_file_of_a_hard_link_is_named(
        tmp_path, capsys, monkeypatch):
    os.mkdir(_host(".l2s"))
    with open(_host(".l2s/.proot.l2s.m0001"), "wb") as fh:
        fh.write(b"linked\n")
    os.symlink("../.l2s/.proot.l2s.m0001", _host("data/hard"))
    _while_reading(monkeypatch, "data/hard",
                   lambda: _append(".l2s/.proot.l2s.m0001", b"more\n"))

    members, lines = _backup(tmp_path / "box.tar", capsys)

    (warning,) = _warnings(lines)
    assert warning.startswith(
        "'box/rootfs/data/hard' was being written to: it grew from 7 to 12")
    assert members["box/rootfs/data/hard"] == b"linked\n"


def test_a_file_overwritten_while_it_is_read_is_named(
        tmp_path, capsys, monkeypatch):
    def overwrite():
        before = os.stat(_host("data/m"))
        with open(_host("data/m"), "r+b") as fh:
            fh.write(b"MIDDLE\n")
        # Past the tick of the kernel's clock the fixture wrote it in.
        os.utime(_host("data/m"),
                 ns=(before.st_atime_ns, before.st_mtime_ns + 10**9))

    _while_reading(monkeypatch, "data/m", overwrite)

    _, lines = _backup(tmp_path / "box.tar", capsys)

    assert _warnings(lines) == [
        "'box/rootfs/data/m' was being written to while it was being "
        "archived; its copy may mix old and new content."
    ]


def test_a_file_written_to_once_it_is_archived_is_not_named(
        tmp_path, capsys, monkeypatch):
    """Its copy is what the file held when it was read."""
    _when_archiving(monkeypatch, "data/m",
                    lambda: _append("data/m", b"more\n"))

    members, lines = _backup(tmp_path / "box.tar", capsys, code=0)

    assert _warnings(lines) == []
    assert members["box/rootfs/data/m"] == b"middle\n"


def test_a_shrinking_file_makes_the_command_fail(
        tmp_path, capsys, monkeypatch):
    """Regression: it was warned about, with status 0."""
    real = tarfile.TarFile.gettarinfo

    def gettarinfo(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        if info.name.endswith("/data/m"):
            os.truncate(_host("data/m"), 0)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", gettarinfo)

    _, lines = _backup(tmp_path / "box.tar", capsys)

    (warning,) = _warnings(lines)
    assert "'box/rootfs/data/m' shrank" in warning


# --- where the warnings go -------------------------------------------------

def _run_cli(*args):
    return subprocess.run(
        [sys.executable, "-B", "-c", _CLI, *args],
        capture_output=True, env=os.environ.copy(), timeout=120,
    )


@not_root
def test_quiet_keeps_the_warnings_and_the_status(tmp_path):
    os.link(_host("data/m"), tmp_path / "elsewhere")
    os.chmod(_host("data/m"), 0o000)

    proc = _run_cli("backup", "box", "--quiet")

    assert proc.returncode == 1
    lines = proc.stderr.decode().splitlines()
    assert all(line.startswith("Warning: ") for line in lines)
    assert len(_warnings(lines)) == 2
    # The archive on stdout is whole all the same.
    piped = tmp_path / "piped.tar"
    piped.write_bytes(proc.stdout)
    assert _members(piped)["box/rootfs/data/z"] == b"last\n"


def test_quiet_says_nothing_of_a_clean_backup():
    proc = _run_cli("backup", "box", "--quiet")

    assert (proc.returncode, proc.stderr) == (0, b"")


def test_warnings_wait_for_a_terminal_another_program_holds(
        tmp_path, capsys, monkeypatch):
    """`backup box | gpg -c`: msg() drops what is said during the prompt."""
    prompt = [True]
    for module in (backup_mod, message):
        monkeypatch.setattr(module, "tty_safe_for_writes",
                            lambda: not prompt[0])
    for name in ("a", "m"):
        _fail_for(monkeypatch, "open_regular_at", name, errno.EACCES)
    # Answered by the time the last file is archived.
    _when_archiving(monkeypatch, "data/z", lambda: prompt.clear() or
                    prompt.append(False))

    _, lines = _backup(tmp_path / "box.tar", capsys)

    assert [w.split("'")[1] for w in _warnings(lines)] == [
        "box/rootfs/data/a", "box/rootfs/data/m",
    ]


@not_root
def test_the_api_reports_the_warnings_and_succeeds(tmp_path):
    os.link(_host("data/m"), tmp_path / "elsewhere")
    os.chmod(_host("data/m"), 0o000)
    events = []

    result = ProotDistro(event_handler=events.append).backup(
        "box", tmp_path / "box.tar")

    assert result.size_bytes == (tmp_path / "box.tar").stat().st_size
    warnings = [e for e in events if e.kind == "warning"]
    assert [e.resource for e in warnings] == [
        "box/rootfs/data/m", "box/rootfs/data/m", "box",
    ]
    assert {e.phase for e in warnings} == {"archive"}
    assert "Permission denied" in warnings[1].message
    assert warnings[2].message.startswith(_SUMMARY.format(2))
