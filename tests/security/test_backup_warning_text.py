# What a `backup` warning says is about names the guest chose.
#
# Every entry the archive misses is now named in a warning, so a guest picks
# the text of as many of them as it likes: one that drives the terminal, and
# one too long for the API's event frames. A frame its path alone overflows
# is refused, which ended the whole backup: an unreadable file far enough
# down a tree was enough to keep a container from ever being backed up
# through the API.

import errno
import io
import os
import tarfile
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro import dirfd
from proot_distro._api_worker import _MAX_EVENT_BYTES
from proot_distro.api import ProotDistro
from proot_distro.commands.backup import command_backup
from proot_distro.operations.backup import _PATH_SHOWN_MAX
from proot_distro.paths import container_rootfs

_LEVEL = "d" * 250
_LEVELS = 300


@pytest.mark.parametrize("closed", ["file", "directory"])
def test_a_missed_entry_cannot_drive_the_terminal(
        tmp_path, capsys, monkeypatch, closed):
    evil = "a\x1b[2J\x1b[31mPWNED\nWarning: forged"
    builders.make_container("box")
    path = os.path.join(container_rootfs("box"), evil)
    if closed == "file":
        with open(path, "wb"):
            pass
        function = "open_regular_at"
    else:
        os.mkdir(path)
        function = "opendir_at"
    real = getattr(dirfd, function)

    def failing(dir_fd, name, *args, **kwargs):
        if name == evil:
            raise PermissionError(errno.EACCES, "Permission denied", name)
        return real(dir_fd, name, *args, **kwargs)

    monkeypatch.setattr(dirfd, function, failing)

    with pytest.raises(SystemExit):
        command_backup(SimpleNamespace(
            container_name="box", output=str(tmp_path / "box.tar"),
            compression=None, verbose=False,
        ))

    err = capsys.readouterr().err
    assert "\x1b" not in err
    assert "a\\e[2J\\e[31mPWNED\\nWarning: forged' cannot be read" in err
    assert not any(line.startswith("Warning: forged")
                   for line in err.splitlines())


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="root reads any file whatever its mode")
def test_a_path_too_long_for_an_event_does_not_end_the_backup(tmp_path):
    """Exploit: the warning about the file at the bottom was fatal."""
    assert _LEVELS * len(_LEVEL) > _MAX_EVENT_BYTES
    builders.make_container("box", files={"zz-last": b"last\n"})
    fd = dirfd.opendir(container_rootfs("box"))
    for _ in range(_LEVELS):
        os.mkdir(_LEVEL, dir_fd=fd)
        below = dirfd.opendir_at(fd, _LEVEL)
        os.close(fd)
        fd = below
    try:
        os.close(os.open("sealed", os.O_CREAT | os.O_WRONLY, 0o000,
                         dir_fd=fd))
        # Two links, so the permission pass leaves it unreadable.
        os.link("sealed", "sealed-too", src_dir_fd=fd, dst_dir_fd=fd)
    finally:
        os.close(fd)
    events = []
    archive = io.BytesIO()

    ProotDistro(event_handler=events.append).backup("box", archive)

    archive.seek(0)
    with tarfile.open(fileobj=archive) as tf:
        assert tf.extractfile("box/rootfs/zz-last").read() == b"last\n"
    warnings = [e for e in events if e.kind == "warning"][:-1]
    assert len(warnings) == 4
    for event in warnings:
        # About the container, and still naming both ends of the path.
        assert event.resource == "box"
        assert len(event.message) < _PATH_SHOWN_MAX
        assert event.message.startswith("'box/rootfs/ddd")
        assert "ddd/sealed" in event.message
    assert "cannot be read (Permission denied)" in warnings[-1].message
