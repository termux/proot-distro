# Tests for proot_distro.helpers.layer_diff — rootfs snapshot/diff and the
# streaming OCI layer writers (round-tripped through apply_layer).

import builtins
import errno
import gzip
import hashlib
import io
import os
import tarfile

import pytest

from _builders import apply_layer_file, file_map_entry
from proot_distro.helpers import layer_diff


def _write(path, data=b"x"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)


def test_snapshot_kinds(tmp_path):
    root = str(tmp_path / "r")
    _write(os.path.join(root, "dir", "f.txt"), b"hello")
    os.symlink("f.txt", os.path.join(root, "dir", "link"))
    snap = layer_diff.snapshot(root)
    assert snap["dir"][0] == "dir"
    assert snap["dir/f.txt"][0] == "file"
    assert snap["dir/f.txt"][1] == 5  # size
    assert snap["dir/link"] == ("symlink", "f.txt")


def test_snapshot_skips_l2s(tmp_path):
    root = str(tmp_path / "r")
    _write(os.path.join(root, ".l2s", "backing0001"), b"d")
    _write(os.path.join(root, "etc", "hostname"), b"h")
    snap = layer_diff.snapshot(root)
    assert "etc/hostname" in snap
    assert ".l2s" not in snap
    assert not any(k.startswith(".l2s") for k in snap)


def test_diff_snapshots():
    before = {"a": ("file", 1, 0, 0o644, 1), "b": ("file", 1, 0, 0o644, 1)}
    after = {"a": ("file", 2, 0, 0o644, 9), "c": ("file", 1, 0, 0o644, 1)}
    added, modified, deleted = layer_diff.diff_snapshots(before, after)
    assert added == ["c"]
    assert modified == ["a"]
    assert deleted == ["b"]


def test_whiteout_paths():
    arcnames = layer_diff._whiteout_paths(["a/b", "c"], ["d", ""])
    assert "a/.wh.b" in arcnames
    assert ".wh.c" in arcnames
    assert "d/.wh..wh..opq" in arcnames
    assert ".wh..wh..opq" in arcnames


def test_write_layer_tar_roundtrip(tmp_path):
    root = str(tmp_path / "src")
    _write(os.path.join(root, "etc", "hostname"), b"guest\n")
    _write(os.path.join(root, "usr", "bin", "tool"), b"BINARY")
    os.symlink("hostname", os.path.join(root, "etc", "alias"))
    paths = ["etc", "etc/hostname", "etc/alias", "usr", "usr/bin", "usr/bin/tool"]

    out = str(tmp_path / "layer.tar.gz")
    digest, size, diff_id = layer_diff.write_layer_tar(root, paths, [], out)
    assert digest.startswith("sha256:")
    assert diff_id.startswith("sha256:")
    assert size > 0

    dest = str(tmp_path / "dest")
    os.makedirs(dest)
    apply_layer_file(out, dest)
    assert open(os.path.join(dest, "etc", "hostname"), "rb").read() == b"guest\n"
    assert open(os.path.join(dest, "usr", "bin", "tool"), "rb").read() == b"BINARY"
    assert os.readlink(os.path.join(dest, "etc", "alias")) == "hostname"


def test_write_files_layer_honors_chown(tmp_path):
    # write_files_layer preserves the entry's uid/gid — that is how
    # COPY --chown lands ownership in the layer (contrast with _add_entry,
    # which zeroes ownership for disk-snapshot layers).
    src = str(tmp_path / "conf")
    _write(src, b"cfg")
    file_map = {
        "etc/conf": file_map_entry(src, mode=0o600, uid=1000, gid=1000),
        "etc/link": {"kind": "symlink", "target": "conf", "uid": 1000,
                     "gid": 1000, "mtime": 0},
    }
    out = str(tmp_path / "files.tar.gz")
    digest, size, diff_id = layer_diff.write_files_layer(file_map, out)
    assert digest.startswith("sha256:")

    with tarfile.open(out, "r:gz") as tf:
        members = {m.name: m for m in tf.getmembers()}
    assert members["etc/conf"].uid == 1000
    assert members["etc/conf"].gid == 1000
    assert members["etc/link"].issym()
    assert members["etc/link"].linkname == "conf"


def test_write_layer_tar_zeroes_ownership(tmp_path):
    # Disk-snapshot layers strip ownership for portability.
    root = str(tmp_path / "src")
    _write(os.path.join(root, "etc", "conf"), b"cfg")
    out = str(tmp_path / "layer.tar.gz")
    layer_diff.write_layer_tar(root, ["etc", "etc/conf"], [], out)
    with tarfile.open(out, "r:gz") as tf:
        member = tf.getmember("etc/conf")
    assert member.uid == 0
    assert member.gid == 0
    assert member.uname == ""
    assert member.gname == ""


def test_write_files_layer_roundtrip(tmp_path):
    src = str(tmp_path / "conf")
    _write(src, b"cfg")
    file_map = {
        "etc/conf": file_map_entry(src),
        "etc/link": {"kind": "symlink", "target": "conf"},
    }
    out = str(tmp_path / "files.tar.gz")
    layer_diff.write_files_layer(file_map, out)
    dest = str(tmp_path / "dest")
    os.makedirs(dest)
    apply_layer_file(out, dest)
    assert open(os.path.join(dest, "etc", "conf"), "rb").read() == b"cfg"
    assert os.readlink(os.path.join(dest, "etc", "link")) == "conf"


def test_l2s_symlink_inlined_as_regular_file(tmp_path):
    # A proot link2symlink symlink is packed as its backing file's content.
    root = str(tmp_path / "src")
    backing = os.path.join(root, ".l2s", ".proot.l2s.thing0001")
    _write(backing, b"L2SDATA")
    os.makedirs(os.path.join(root, "app"))
    os.symlink("../.l2s/.proot.l2s.thing0001",
               os.path.join(root, "app", "link"))

    out = str(tmp_path / "layer.tar.gz")
    layer_diff.write_layer_tar(root, ["app/link"], [], out)

    with tarfile.open(out, "r:gz") as tf:
        member = tf.getmember("app/link")
        assert member.isreg()
        assert tf.extractfile(member).read() == b"L2SDATA"


# --- a file that comes up short while it is packed -------------------------
#
# The size goes into the member's header before the content is read.
# tarfile raised "unexpected end of data" after writing that header and
# part of the data, and _add_entry() swallowed it, so every member after
# it was misread and the layer was cached and pushable anyway. A layer
# is refused instead: the build fails naming the file, and nothing is
# published.

def _shrinking_tree(tmp_path):
    root = str(tmp_path / "src")
    _write(os.path.join(root, "a", "shrinks"), b"S" * 8192)
    _write(os.path.join(root, "a", "zlast"), b"last")
    return root, str(tmp_path / "out" / "layer.tar.gz")


def _assert_nothing_published(out):
    assert os.listdir(os.path.dirname(out)) == []


def test_write_layer_tar_refuses_a_file_that_shrinks(tmp_path, monkeypatch):
    root, out = _shrinking_tree(tmp_path)
    os.makedirs(os.path.dirname(out))
    real = layer_diff.dirfd.open_regular_at

    def open_regular_at(dir_fd, name, flags, *args, **kwargs):
        opened = real(dir_fd, name, flags, *args, **kwargs)
        if name == "shrinks":
            os.truncate(os.path.join(root, "a", "shrinks"), 0)
        return opened

    monkeypatch.setattr(layer_diff.dirfd, "open_regular_at",
                        open_regular_at)

    with pytest.raises(OSError, match=r"^'a/shrinks' shrank by 8192 byte"):
        layer_diff.write_layer_tar(
            root, ["a", "a/shrinks", "a/zlast"], [], out)
    _assert_nothing_published(out)


def test_write_layer_tar_refuses_a_shrinking_l2s_backing_file(
        tmp_path, monkeypatch):
    root, out = _shrinking_tree(tmp_path)
    os.makedirs(os.path.dirname(out))
    backing = os.path.join(root, ".l2s", ".proot.l2s.thing0001")
    _write(backing, b"L" * 4096)
    os.symlink("../.l2s/.proot.l2s.thing0001",
               os.path.join(root, "a", "link"))
    real = layer_diff.open_l2s_backing

    def open_backing(*args, **kwargs):
        opened = real(*args, **kwargs)
        os.truncate(backing, 0)
        return opened

    monkeypatch.setattr(layer_diff, "open_l2s_backing", open_backing)

    with pytest.raises(OSError, match=r"^'a/link' shrank by 4096 byte"):
        layer_diff.write_layer_tar(
            root, ["a", "a/link", "a/zlast"], [], out)
    _assert_nothing_published(out)


def test_write_files_layer_refuses_a_file_that_shrinks(tmp_path, monkeypatch):
    root, out = _shrinking_tree(tmp_path)
    os.makedirs(os.path.dirname(out))
    shrinks = os.path.join(root, "a", "shrinks")
    real = layer_diff.dirfd.open_regular_at

    def open_regular_at(*args, **kwargs):
        opened = real(*args, **kwargs)
        os.truncate(shrinks, 0)
        return opened

    monkeypatch.setattr(layer_diff.dirfd, "open_regular_at",
                        open_regular_at)

    with pytest.raises(OSError, match=r"^'opt/f' shrank by 8192 byte"):
        layer_diff.write_files_layer({"opt/f": file_map_entry(shrinks)}, out)
    _assert_nothing_published(out)


def test_write_layer_tar_refuses_a_file_it_cannot_read(
        tmp_path, monkeypatch):
    root, out = _shrinking_tree(tmp_path)
    os.makedirs(os.path.dirname(out))
    target = os.stat(os.path.join(root, "a", "shrinks")).st_ino

    class _Unreadable:
        def __init__(self, fh):
            self._fh = fh

        def read(self, n=-1):
            raise OSError(errno.EIO, "Input/output error")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()

    def failing_open(file, mode="r", *args, **kwargs):
        fh = builtins.open(file, mode, *args, **kwargs)
        if (mode == "rb" and isinstance(file, int)
                and os.fstat(file).st_ino == target):
            return _Unreadable(fh)
        return fh

    monkeypatch.setattr(layer_diff, "open", failing_open, raising=False)

    with pytest.raises(
            OSError,
            match=r"^'a/shrinks' could not be read: Input/output error$"):
        layer_diff.write_layer_tar(
            root, ["a", "a/shrinks", "a/zlast"], [], out)
    _assert_nothing_published(out)


def test_an_interrupted_pack_raises_the_interrupt(tmp_path):
    """Regression: cleanup closed the gzip stream after its file was gone.

    That close raised "write to closed file", and the ValueError replaced
    whatever had stopped the pack, so the build showed a traceback, not
    its own failure. A Ctrl-C was reported the same way.
    """
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = str(out_dir / "layer.tar.gz")

    def populate(tf, _on_read):
        info = tarfile.TarInfo("f")
        info.size = 4
        tf.addfile(info, io.BytesIO(b"data"))
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        layer_diff._pack_stream(out, 4, populate)
    assert os.listdir(str(out_dir)) == []


@pytest.mark.parametrize("level", [1, 9])
def test_layer_stream_describes_both_the_gzip_data_and_the_tar(level):
    out = io.BytesIO()
    with layer_diff.layer_stream(out, level=level) as (tf, layer):
        info = tarfile.TarInfo("f")
        info.size = 5000
        tf.addfile(info, io.BytesIO(b"x" * 5000))
    data = out.getvalue()
    tar = gzip.decompress(data)
    assert (layer.size, layer.tar_size) == (len(data), len(tar))
    assert layer.digest == "sha256:" + hashlib.sha256(data).hexdigest()
    assert layer.diff_id == "sha256:" + hashlib.sha256(tar).hexdigest()


def test_layer_stream_leaves_the_callers_file_open_on_an_error():
    out = io.BytesIO()
    with pytest.raises(KeyError):
        with layer_diff.layer_stream(out) as (_tf, layer):
            raise KeyError
    assert not out.closed
    assert layer.digest == ""
