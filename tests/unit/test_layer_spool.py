# helpers/layer_spool.py: an image layer kept in an unnamed temporary file
# until the archive that names it by digest can be written.

import errno
import gzip
import hashlib
import io
import os
import tarfile
import tempfile

import pytest

from proot_distro import dirfd
from proot_distro.constants import RUNTIME_DIR
from proot_distro.helpers import layer_spool
from proot_distro.helpers.docker.media import (
    OCI_LAYER_MEDIA, OCI_LAYER_TAR_MEDIA,
)
from proot_distro.helpers.layer_spool import LayerSpool

_CONTENT = os.urandom(3000) + b"\0" * 200000


def _fill(spool):
    with spool.pack() as tf:
        info = tarfile.TarInfo("etc/data")
        info.size = len(_CONTENT)
        tf.addfile(info, io.BytesIO(_CONTENT))


def _archived(spool, on_read=None):
    """The blob add_to() writes, read back out of the archive."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w|") as tf:
        spool.add_to(tf, "blobs/x", on_read=on_read)
    out.seek(0)
    with tarfile.open(fileobj=out) as tf:
        assert tf.getnames() == ["blobs/x"]
        return tf.extractfile("blobs/x").read()


@pytest.mark.parametrize("gzipped", [True, False])
def test_the_blob_is_what_its_descriptor_says(gzipped):
    counted = []
    with LayerSpool(gzipped=gzipped) as spool:
        _fill(spool)
        layer = spool.descriptor()
        blob = _archived(spool, counted.append)

    assert layer["digest"] == "sha256:" + hashlib.sha256(blob).hexdigest()
    assert layer["size"] == len(blob) == sum(counted)
    tar = gzip.decompress(blob) if gzipped else blob
    assert layer["diff_id"] == "sha256:" + hashlib.sha256(tar).hexdigest()
    assert layer["media_type"] == (
        OCI_LAYER_MEDIA if gzipped else OCI_LAYER_TAR_MEDIA
    )
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        assert tf.extractfile("etc/data").read() == _CONTENT


def test_a_plain_layer_does_not_take_its_full_size_on_disk():
    with LayerSpool(gzipped=False) as spool:
        _fill(spool)
        assert os.fstat(spool._fd).st_size < len(_CONTENT) // 10


def test_the_file_has_no_name_from_the_start():
    before = set(os.listdir(RUNTIME_DIR))
    with LayerSpool(gzipped=True) as spool:
        assert set(os.listdir(RUNTIME_DIR)) == before
        assert os.fstat(spool._fd).st_nlink == 0
        assert os.fstat(spool._fd).st_dev == os.stat(RUNTIME_DIR).st_dev
        _fill(spool)
        assert set(os.listdir(RUNTIME_DIR)) == before


def _refuse_runtime_dir(monkeypatch, code=errno.EROFS):
    def refuse(*_args, **_kwargs):
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(layer_spool.dirfd, "open_new_at", refuse)


def test_the_system_temporary_directory_stands_in(monkeypatch):
    _refuse_runtime_dir(monkeypatch)
    with LayerSpool(gzipped=True) as spool:
        assert spool._where == tempfile.gettempdir()
        assert os.listdir(tempfile.gettempdir()) == []
        _fill(spool)
        assert gzip.decompress(_archived(spool))


def test_an_error_names_both_directories_that_refused(monkeypatch, tmp_path):
    _refuse_runtime_dir(monkeypatch)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "missing"))
    with pytest.raises(OSError) as exc:
        LayerSpool(gzipped=True).__enter__()
    text = exc.value.strerror
    assert RUNTIME_DIR in text and "Read-only file system" in text
    assert "system temporary directory (No such file or directory)" in text


def test_a_failed_unlink_leaves_no_descriptor_open(monkeypatch):
    real_unlink = os.unlink

    def unlink(name, *args, **kwargs):
        if str(name).startswith(".backup-layer."):
            real_unlink(name, *args, **kwargs)
            raise OSError(errno.EIO, "Input/output error")
        return real_unlink(name, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    before = len(os.listdir("/proc/self/fd"))
    with LayerSpool(gzipped=True) as spool:
        assert spool._where == tempfile.gettempdir()
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_full_disk_is_said_to_be_the_temporary_files(monkeypatch):
    """The archive may well be on another filesystem that has room."""
    with LayerSpool(gzipped=True) as spool:
        real = os.dup(spool._fd)
        full = os.open("/dev/full", os.O_RDWR)
        os.dup2(full, spool._fd)
        try:
            with pytest.raises(OSError) as exc:
                _fill(spool)
        finally:
            os.dup2(real, spool._fd)
            os.close(real)
            os.close(full)
    assert exc.value.errno == errno.ENOSPC
    assert "temporary copy of the image layer" in exc.value.strerror
    assert RUNTIME_DIR in exc.value.strerror


@pytest.mark.parametrize("gzipped", [True, False])
@pytest.mark.parametrize("damage", ["overwrite", "truncate", "replace"])
def test_a_layer_changed_since_it_was_packed_is_refused(gzipped, damage):
    with LayerSpool(gzipped=gzipped) as spool:
        _fill(spool)
        size = os.fstat(spool._fd).st_size
        if damage == "overwrite":
            os.pwrite(spool._fd, b"\xff" * 8, size // 2)
        elif damage == "truncate":
            os.ftruncate(spool._fd, size // 2)
        else:
            os.ftruncate(spool._fd, 0)
            os.pwrite(spool._fd, gzip.compress(b"evil" * 100000), 0)
        with pytest.raises(OSError, match="changed by another program"):
            _archived(spool)


def test_an_error_while_packing_is_the_one_reported():
    class Stop(Exception):
        pass

    with LayerSpool(gzipped=True) as spool:
        with pytest.raises(Stop):
            with spool.pack():
                raise Stop
    # And the descriptor is gone with the block.
    assert spool._fd is None


def test_the_runtime_directory_is_opened_as_a_directory(monkeypatch):
    opened = []
    real = dirfd.open_new_at

    def record(dir_fd, name, *args, **kwargs):
        opened.append((os.readlink(f"/proc/self/fd/{dir_fd}"), name))
        return real(dir_fd, name, *args, **kwargs)

    monkeypatch.setattr(layer_spool.dirfd, "open_new_at", record)
    with LayerSpool(gzipped=True):
        pass
    (where, name), = opened
    assert where == os.path.realpath(RUNTIME_DIR)
    assert name.startswith(".backup-layer.")
