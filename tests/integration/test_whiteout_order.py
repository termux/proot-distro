# A whiteout deletes what lower layers left, never what its own layer
# brings, wherever in the layer it is listed (OCI image spec, layer.md).
#
# Whiteouts used to be applied to whatever was on disk when the tar got to
# them. A layer listing `a/new` before `a/.wh..wh..opq` was installed
# without `a/new`, and nothing said so.

import gc
import os
from types import SimpleNamespace

import pytest

import _builders as builders
from _builders import extract_tar_into
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.install import command_install
from proot_distro.helpers import tar_extract
from proot_distro.paths import container_rootfs

_LOWER = ["a/", "a/old", "a/b/", "a/b/old", "a/x", "keep"]


def _members(names, text):
    """'d/' is a directory, 'l>t' a symlink, 'l=t' a hard link to t."""
    out = []
    for name in names:
        if name.endswith("/"):
            out.append({"name": name[:-1], "type": "dir"})
        elif ">" in name:
            name, target = name.split(">")
            out.append({"name": name, "type": "symlink", "linkname": target})
        elif "=" in name:
            name, target = name.split("=")
            out.append({"name": name, "type": "hardlink", "linkname": target})
        else:
            data = b"" if ".wh." in name else text
            out.append({"name": name, "type": "file", "data": data})
    return out


def _tree(root):
    """Every entry below *root*, files with the layer they came from."""
    found = {}
    for base, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(base, name)
            rel = os.path.relpath(path, root)
            if os.path.islink(path):
                found[rel] = ">" + os.readlink(path)
            elif os.path.isdir(path):
                found[rel + "/"] = ""
            else:
                with open(path) as fh:
                    found[rel] = fh.read()
    return found


def _apply(tmp_path, *layers):
    root = tmp_path / "root"
    root.mkdir()
    for i, names in enumerate(layers):
        text = ("lower", "upper", "third")[i].encode()
        path = tmp_path / f"{i}.tar"
        builders.make_tar(str(path), _members(names, text))
        extract_tar_into(str(path), str(root), handle_whiteouts=True)
    return _tree(root)


_UP, _LOW = "upper", "lower"


# What Docker 29 makes of the same layers, on overlay2 and on containerd.
@pytest.mark.parametrize("upper, a", [
    # Opaque marker first, last and in the middle.
    (["a/", "a/.wh..wh..opq", "a/new", "a/b/", "a/b/new"],
     {"a/new": _UP, "a/b/": "", "a/b/new": _UP}),
    (["a/", "a/new", "a/b/", "a/b/new", "a/.wh..wh..opq"],
     {"a/new": _UP, "a/b/": "", "a/b/new": _UP}),
    (["a/", "a/new", "a/.wh..wh..opq", "a/b/", "a/b/new"],
     {"a/new": _UP, "a/b/": "", "a/b/new": _UP}),
    # Directories the layer does not list itself.
    (["a/b/c/new", "a/.wh..wh..opq"],
     {"a/b/": "", "a/b/c/": "", "a/b/c/new": _UP}),
    # A directory of both layers, empty in this one.
    (["a/", "a/b/", "a/.wh..wh..opq"], {"a/b/": ""}),
    # Nothing of its own at all.
    (["a/.wh..wh..opq"], {}),
])
def test_an_opaque_marker_spares_its_own_layer(tmp_path, upper, a):
    assert _apply(tmp_path, _LOWER, upper) == {"a/": "", "keep": _LOW, **a}


# Docker refuses a layer that lists a file and then its whiteout. The spec
# has the file stay, and umoci does that.
@pytest.mark.parametrize("upper, gone, new", [
    (["a/.wh.x"], ["a/x"], {}),
    (["a/.wh.x", "a/x"], [], {"a/x": _UP}),
    (["a/x", "a/.wh.x"], [], {"a/x": _UP}),
    (["a/x>old", "a/.wh.x"], [], {"a/x": ">old"}),
    (["a/.wh.b", "a/b/", "a/b/new"], ["a/b/old"], {"a/b/new": _UP}),
    (["a/b/", "a/b/new", "a/.wh.b"], ["a/b/old"], {"a/b/new": _UP}),
    (["a/b/new", "a/.wh.b"], ["a/b/old"], {"a/b/new": _UP}),
])
def test_a_whiteout_spares_its_own_layer(tmp_path, upper, gone, new):
    expected = {"a/": "", "a/old": _LOW, "a/b/": "", "a/b/old": _LOW,
                "a/x": _LOW, "keep": _LOW, **new}
    for name in gone:
        del expected[name]
    assert _apply(tmp_path, _LOWER, upper) == expected


def test_the_next_layer_deletes_what_this_one_wrote(tmp_path):
    assert _apply(tmp_path, _LOWER,
                  ["a/new", "a/.wh..wh..opq"],
                  ["a/third", "a/.wh..wh..opq", ".wh.keep"]) == {
        "a/": "", "a/third": "third"}


def test_a_marker_at_the_top_of_the_layer(tmp_path):
    assert _apply(tmp_path, _LOWER, ["new", "a/new", ".wh..wh..opq"]) == {
        "new": _UP, "a/": "", "a/new": _UP}


def test_entries_written_through_a_symlink_are_known(tmp_path):
    """`var/run/x` lands in `run/`, where the marker is."""
    assert _apply(tmp_path, ["run/", "run/old", "var/", "var/run>../run"],
                  ["var/run/new", "run/.wh..wh..opq"]) == {
        "run/": "", "run/new": _UP, "var/": "", "var/run": ">../run"}


def test_hard_links_are_made_whatever_the_order(tmp_path):
    """They are written last. Until then the name is the lower layer's."""
    assert _apply(tmp_path, _LOWER,
                  ["a/new", "a/x=a/new", "a/b/link=a/new",
                   "a/.wh..wh..opq"]) == {
        "a/": "", "a/new": _UP, "a/x": _UP, "a/b/": "", "a/b/link": _UP,
        "keep": _LOW}


def test_a_replaced_directory_leaves_nothing_behind(tmp_path):
    assert _apply(tmp_path, _LOWER,
                  ["a/b/new", "a/b>x", "a/.wh..wh..opq"]) == {
        "a/": "", "a/b": ">x", "keep": _LOW}


# --- crafted layers --------------------------------------------------------

def test_a_marker_does_not_follow_a_symlink_out(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_text("SECRET")
    tree = _apply(tmp_path, ["a/", "a/old"],
                  [f"a/out>{outside}", "a/new", "a/.wh.out",
                   "a/.wh..wh..opq", "a/out/.wh..wh..opq"])
    assert tree == {"a/": "", "a/out": f">{outside}", "a/new": _UP}
    assert (outside / "secret").read_text() == "SECRET"


def test_a_deep_layer_is_gone_through_to_the_end(tmp_path):
    """Deeper than the interpreter's stack, with old files on the way."""
    depth = 1100
    root = tmp_path / "root"
    os.makedirs(root / "d" / "d")
    (root / "d" / "d" / "old").write_text("lower")
    path = tmp_path / "1.tar"
    builders.make_tar(str(path), _members(
        ["d/" * depth + "new", "d/.wh..wh..opq"], b"upper"))
    # Descriptors that earlier tests left to the garbage collector go now,
    # not at some point during the extraction.
    gc.collect()
    before = set(os.listdir("/proc/self/fd"))

    try:
        extract_tar_into(str(path), str(root), handle_whiteouts=True)

        assert os.listdir(root / "d" / "d") == ["d"]
        assert (root / ("d/" * depth + "new")).read_text() == "upper"
        assert set(os.listdir("/proc/self/fd")) == before
    finally:
        # Too deep for the removal of tmp_path.
        with builders.dir_fd(root) as fd:
            tar_extract.dirfd.rmtree_at(fd, "d")


def test_a_directory_is_gone_through_once(tmp_path, monkeypatch):
    """However many markers name it: a tar repeats them for next to
    nothing."""
    listed = []
    real = tar_extract.dirfd.listdir_at
    monkeypatch.setattr(tar_extract.dirfd, "listdir_at",
                        lambda fd: listed.append(fd) or real(fd))
    _apply(tmp_path, _LOWER,
           ["a/new", "a/b/new"] + ["a/.wh..wh..opq", "a/b/.wh..wh..opq",
                                   "a/.wh.b"] * 50)
    assert len(listed) == 2


# --- through the commands --------------------------------------------------

def test_install_keeps_what_the_last_layer_brings(tmp_path):
    arch = get_device_cpu_arch()
    path = tmp_path / "image.oci.tar"
    builders.make_oci_archive(str(path), [
        builders.rootfs_members([
            {"name": "opt", "type": "dir"},
            {"name": "opt/old", "type": "file", "data": b"lower"},
        ]),
        _members(["opt/", "opt/new", "opt/.wh..wh..opq"], b"upper"),
    ], arch=arch)
    command_install(SimpleNamespace(
        image_ref=str(path), custom_container_name="ordered",
        override_arch=arch,
    ))
    assert os.listdir(os.path.join(container_rootfs("ordered"), "opt")) == [
        "new"]
