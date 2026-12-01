# A file that comes up short while `backup` archives it must not cost the
# archive anything but that file's own tail.
#
# backup holds only a shared container lock, on purpose, so a live session
# can truncate a file between the fstat that sizes its member and the read
# that fills it. tarfile.addfile() had already written the header when it
# raised "unexpected end of data", and _add_path() caught the OSError and
# went on. Every member after that started inside the space the header had
# claimed. Reading the archive back skipped over them with no error, and
# then parsed a header out of whatever sat at the offset it expected. That
# was the content of a later file, which the guest wrote. "Finished backing
# up." was printed either way.
#
# The truncation is done deterministically, right after the member's size
# is taken, which is exactly the state the race leaves.

import builtins
import errno
import io
import os
import tarfile

import pytest

import _builders as builders
from proot_distro.operation_errors import OperationFailure
from proot_distro.operations import backup as backup_mod
from proot_distro.operations.context import OperationContext
from proot_distro.paths import container_rootfs

_SHRINKS = "zz/a-shrinks"
_SIZE = 8192
_FORGED = "box/rootfs/forged"


def _forged_spray():
    """A file whose every 512-byte block is a valid tar header.

    Wherever a misaligned reader lands inside it, it reads a member named
    _FORGED. Spraying the content means the exploit does not depend on how
    many header blocks the members before it take.
    """
    info = tarfile.TarInfo(_FORGED)
    info.size = 0
    return info.tobuf(tarfile.USTAR_FORMAT) * 64


@pytest.fixture
def box():
    carrier = _forged_spray()
    builders.make_container("box", files={
        _SHRINKS: b"S" * _SIZE,
        "zz/b-carrier": carrier,
        "zz/c-last": b"last\n",
    })
    return carrier


def _host(rel):
    return os.path.join(container_rootfs("box"), rel)


def _members(path):
    with tarfile.open(str(path)) as tf:
        return {
            m.name: (tf.extractfile(m).read() if m.isreg() else None)
            for m in tf
        }


def _truncate_once_sized(monkeypatch, rel):
    """Truncate *rel* to nothing right after the archiver sizes it."""
    real = tarfile.TarFile.gettarinfo

    def gettarinfo(self, *args, **kwargs):
        info = real(self, *args, **kwargs)
        if info.name.endswith("/" + rel):
            os.truncate(_host(rel), 0)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", gettarinfo)


def test_a_shrinking_file_cannot_plant_or_hide_members(
        box, tmp_path, monkeypatch, capsys):
    carrier = box
    _truncate_once_sized(monkeypatch, _SHRINKS)
    out = tmp_path / "box.tar"

    backup_mod.backup_container("box", output_path=str(out))

    members = _members(out)
    # Nothing was parsed out of the guest's bytes...
    assert _FORGED not in members
    # ...and nothing after the short file went missing.
    assert members["box/rootfs/zz/b-carrier"] == carrier
    assert members["box/rootfs/zz/c-last"] == b"last\n"
    # The short file keeps its stated size, padded with zeros.
    assert members["box/rootfs/" + _SHRINKS] == bytes(_SIZE)
    err = capsys.readouterr().err
    assert f"box/rootfs/{_SHRINKS}' shrank" in err
    assert "Finished backing up." in err


def test_a_shrinking_l2s_backing_file_keeps_the_archive_aligned(
        box, tmp_path, monkeypatch, capsys):
    # proot's emulated hard links are packed with their backing file's
    # content, sized off that file's own fstat: the same race.
    carrier = box
    backing = ".l2s/.proot.l2s.data0001"
    os.makedirs(_host(".l2s"))
    with open(_host(backing), "wb") as fh:
        fh.write(b"L" * _SIZE)
    os.remove(_host(_SHRINKS))
    os.symlink("../" + backing, _host(_SHRINKS))

    real = backup_mod.open_l2s_backing
    calls = []

    def open_backing(*args, **kwargs):
        opened = real(*args, **kwargs)
        calls.append(opened)
        # The measuring pass opens it first; the archiving pass second.
        if len(calls) == 2:
            os.truncate(_host(backing), 0)
        return opened

    monkeypatch.setattr(backup_mod, "open_l2s_backing", open_backing)
    out = tmp_path / "box.tar"

    backup_mod.backup_container("box", output_path=str(out))

    assert len(calls) == 2
    members = _members(out)
    assert _FORGED not in members
    assert members["box/rootfs/" + _SHRINKS] == bytes(_SIZE)
    assert members["box/rootfs/zz/b-carrier"] == carrier
    assert members["box/rootfs/zz/c-last"] == b"last\n"
    assert f"box/rootfs/{_SHRINKS}' shrank" in capsys.readouterr().err


class _FailsAfter:
    """A read-only file whose bytes past *good* cannot be read (EIO).

    Like io.BufferedReader over such a file: a read that reaches the bad
    spot raises, and whatever part of that read had been fetched is lost.
    It does not come back short.
    """

    def __init__(self, fh, good):
        self._fh = fh
        self._good = good

    def read(self, n=-1):
        if n is None or n < 0 or n > self._good:
            raise OSError(errno.EIO, "Input/output error")
        data = self._fh.read(n)
        self._good -= len(data)
        return data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._fh.close()

    def __getattr__(self, name):
        return getattr(self._fh, name)


def test_a_read_error_mid_file_keeps_the_archive_aligned(
        box, tmp_path, monkeypatch, capsys):
    carrier = box
    # Bigger than tarfile's 16 KiB copy slice, so the first slice reads
    # and the second hits the error.
    good = 16 * 1024
    size = 3 * good
    with open(_host(_SHRINKS), "wb") as fh:
        fh.write(b"S" * size)
    target = os.stat(_host(_SHRINKS)).st_ino

    def failing_open(file, mode="r", *args, **kwargs):
        fh = builtins.open(file, mode, *args, **kwargs)
        if (mode == "rb" and isinstance(file, int)
                and os.fstat(file).st_ino == target):
            return _FailsAfter(fh, good)
        return fh

    # _add_path opens the descriptor it pinned with the builtin open();
    # a module global of that name shadows it for this module only.
    monkeypatch.setattr(backup_mod, "open", failing_open, raising=False)
    out = tmp_path / "box.tar"

    backup_mod.backup_container("box", output_path=str(out))

    members = _members(out)
    assert _FORGED not in members
    assert members["box/rootfs/" + _SHRINKS] == (
        b"S" * good + bytes(size - good)
    )
    assert members["box/rootfs/zz/b-carrier"] == carrier
    assert members["box/rootfs/zz/c-last"] == b"last\n"
    err = capsys.readouterr().err
    assert (f"box/rootfs/{_SHRINKS}' could not be read to the end "
            f"(Input/output error)") in err


class _FullOnce(io.BytesIO):
    """An output stream whose disk is full for one write, then frees up."""

    def __init__(self, after):
        super().__init__()
        self._after = after
        self.failed = False

    def write(self, data):
        if not self.failed and self.tell() + len(data) > self._after:
            self.failed = True
            raise OSError(errno.ENOSPC, "No space left on device")
        return super().write(data)


def test_an_error_writing_the_archive_fails_the_backup(box):
    """Regression: a write that failed mid-member was swallowed.

    The writes after it succeeded, so the archive came out misaligned and
    the backup reported success.
    """
    with open(_host("zz/big"), "wb") as fh:
        fh.write(os.urandom(1024 * 1024))
    sink = _FullOnce(after=256 * 1024)

    with pytest.raises(OperationFailure) as exc:
        backup_mod.backup_container(
            "box", output_file=sink, context=OperationContext(),
        )

    assert sink.failed
    assert "No space left on device" in str(exc.value)
    assert exc.value.reported
