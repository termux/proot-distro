# `backup --type raw` and `--type oci`: what the archives hold, that they
# install back into the container they were made of, and how the command
# and the Python API take the options.

import gzip
import hashlib
import io
import json
import os
import sys
import tarfile
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro.api import InvalidArgumentError, ProotDistro
from proot_distro.arch import get_device_cpu_arch
from proot_distro.cli import main
from proot_distro.commands.backup import command_backup
from proot_distro.commands.install import command_install
from proot_distro.commands.restore import command_restore
from proot_distro.compress import ZSTD_AVAILABLE
from proot_distro.constants import RUNTIME_DIR
from proot_distro.operation_errors import OperationFailure, UnsupportedFailure
from proot_distro.operations import backup as backup_mod
from proot_distro.operations.backup import backup_container
from proot_distro.paths import container_manifest, container_rootfs

_CONFIG = {
    "Env": ["PATH=/usr/bin:/bin", "GREETING=hi"],
    "Entrypoint": ["/bin/sh"],
    "Cmd": ["-l"],
    "WorkingDir": "/srv",
}


@pytest.fixture
def box():
    manifest = builders.simple_image_manifest(
        "ubuntu:24.04", arch=get_device_cpu_arch(),
    )
    manifest["image_config"]["config"] = dict(_CONFIG)
    builders.make_container(
        "Box", arch=get_device_cpu_arch(), manifest=manifest,
        files={"etc/hostname": b"box\n", "var/data": b"payload" * 5000},
    )
    root = container_rootfs("Box")
    os.symlink("../etc/hostname", os.path.join(root, "var", "link"))
    os.chmod(os.path.join(root, "var", "data"), 0o4750)
    os.makedirs(os.path.join(root, "empty"))
    return root


def _backup(out, archive_type, *, code=None, **options):
    args = SimpleNamespace(
        container_name="Box", output=str(out), archive_type=archive_type,
        compression=options.pop("compression", None), verbose=False,
        tag=options.pop("tag", None),
    )
    if code is None:
        command_backup(args)
        return
    with pytest.raises(SystemExit) as exc:
        command_backup(args)
    assert exc.value.code == code


def _install(archive, name):
    command_install(SimpleNamespace(
        image_ref=str(archive), custom_container_name=name,
        override_arch=None,
    ))


def _image(archive):
    """(index, manifest, config, docker manifest, layer bytes) of a file.

    Every blob is held to the digest it is named by on the way.
    """
    with tarfile.open(str(archive)) as tf:
        assert tf.getnames()[0] == "oci-layout"
        blobs = {}
        for member in tf:
            data = tf.extractfile(member).read()
            blobs[member.name] = data
            if member.name.startswith("blobs/sha256/"):
                assert hashlib.sha256(data).hexdigest() == (
                    member.name.rpartition("/")[2])

    def blob(descriptor):
        data = blobs["blobs/" + descriptor["digest"].replace(":", "/")]
        assert len(data) == descriptor["size"]
        return data

    index = json.loads(blobs["index.json"])
    manifest = json.loads(blob(index["manifests"][0]))
    config = json.loads(blob(manifest["config"]))
    layer, = manifest["layers"]
    data = blob(layer)
    tar = (gzip.decompress(data)
           if layer["mediaType"].endswith("+gzip") else data)
    assert config["rootfs"]["diff_ids"] == [
        "sha256:" + hashlib.sha256(tar).hexdigest()
    ]
    return index, manifest, config, json.loads(blobs["manifest.json"]), tar


# --- raw -------------------------------------------------------------------

def test_a_raw_archive_is_the_content_of_the_rootfs(tmp_path, box):
    out = tmp_path / "box.tar"
    _backup(out, "raw")

    with tarfile.open(str(out)) as tf:
        members = {m.name: m for m in tf}
        assert tf.extractfile("var/data").read() == b"payload" * 5000
    # The entries themselves, without the container's name, a member for
    # the rootfs directory or the manifest.
    top = {name.partition("/")[0] for name in members}
    assert top == set(os.listdir(box))
    assert "manifest.json" not in members and "" not in members
    assert members["var/link"].linkname == "../etc/hostname"
    assert members["var/data"].mode & 0o7777 == 0o4750
    assert members["empty"].isdir()
    assert {(m.uid, m.gid, m.uname, m.gname) for m in members.values()} == {
        (0, 0, "", "")
    }


def test_a_raw_archive_installs_back(tmp_path, box):
    out = tmp_path / "box.tar.gz"
    _backup(out, "raw")
    with open(out, "rb") as fh:
        assert fh.read(2) == b"\x1f\x8b"
    _install(out, "copy")

    before = builders.tree_snapshot(box)
    after = builders.tree_snapshot(container_rootfs("copy"))
    # What install writes into every new container.
    for name in ("etc/passwd", "etc/group", "etc/shadow", "etc/hosts",
                 "etc/resolv.conf"):
        before.pop(name, None)
        after.pop(name, None)
    assert after == before
    assert not os.path.exists(container_manifest("copy"))


def test_a_hard_link_in_a_raw_archive_leads_to_its_name_there(tmp_path, box):
    os.link(os.path.join(box, "etc", "hostname"),
            os.path.join(box, "var", "same"))
    out = tmp_path / "box.tar"
    _backup(out, "raw")
    with tarfile.open(str(out)) as tf:
        member = tf.getmember("var/same")
        assert (member.islnk(), member.linkname) == (True, "etc/hostname")
        assert tf.extractfile("var/same").read() == b"box\n"


# --- oci -------------------------------------------------------------------

def test_an_oci_archive_is_an_image_of_the_container(tmp_path, box):
    out = tmp_path / "box.tar"
    _backup(out, "oci")
    index, manifest, config, docker, tar = _image(out)

    ref = "localhost/box:latest"
    annotations = index["manifests"][0]["annotations"]
    assert annotations["org.opencontainers.image.ref.name"] == ref
    # What `docker load` goes by.
    assert docker[0]["RepoTags"] == [ref]
    assert docker[0]["Layers"] == [
        "blobs/" + manifest["layers"][0]["digest"].replace(":", "/")
    ]
    assert config["config"] == _CONFIG
    assert config["os"] == "linux"
    assert manifest["layers"][0]["mediaType"].endswith(".tar+gzip")
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        names = tf.getnames()
        assert tf.extractfile("var/data").read() == b"payload" * 5000
    assert {name.partition("/")[0] for name in names} == set(os.listdir(box))


def test_the_image_never_takes_the_base_images_name(tmp_path, box):
    out = tmp_path / "box.tar"
    _backup(out, "oci")
    with open(out, "rb") as fh:
        assert b"ubuntu" not in fh.read()


def test_an_oci_archive_installs_back(tmp_path, box):
    out = tmp_path / "box.tar"
    _backup(out, "oci", tag="team/app:3")
    _install(out, "copy")

    before = builders.tree_snapshot(box)
    after = builders.tree_snapshot(container_rootfs("copy"))
    for name in ("etc/passwd", "etc/group", "etc/shadow", "etc/hosts",
                 "etc/resolv.conf"):
        before.pop(name, None)
        after.pop(name, None)
    assert after == before
    with open(container_manifest("copy")) as fh:
        meta = json.load(fh)
    assert meta["image_ref"] == "team/app:3"
    assert meta["arch"] == get_device_cpu_arch()
    assert meta["image_config"]["config"] == _CONFIG


@pytest.mark.parametrize("name, compression, magic", [
    ("box.tar.gz", None, b"\x1f\x8b"),
    ("box.tar.bz2", None, b"BZh"),
    ("box.tar.xz", None, b"\xfd7zXZ"),
    ("box.img", "gzip", b"\x1f\x8b"),
    pytest.param("box.tar.zst", None, b"\x28\xb5\x2f\xfd",
                 marks=pytest.mark.skipif(not ZSTD_AVAILABLE,
                                          reason="needs zstd")),
])
def test_compression_is_the_archives_and_not_done_twice(
        tmp_path, box, name, compression, magic):
    out = tmp_path / name
    _backup(out, "oci", compression=compression)
    with open(out, "rb") as fh:
        assert fh.read(8).startswith(magic)
    _index, manifest, _config, _docker, _tar = _image(out)
    assert manifest["layers"][0]["mediaType"].endswith(".layer.v1.tar")
    _install(out, "copy")
    with open(os.path.join(container_rootfs("copy"), "var", "data"),
              "rb") as fh:
        assert fh.read() == b"payload" * 5000


def test_compress_none_overrides_the_extension(tmp_path, box):
    out = tmp_path / "box.tar.gz"
    _backup(out, "oci", compression="none")
    with tarfile.open(str(out), "r:") as tf:
        assert tf.getnames()[0] == "oci-layout"


def test_an_emulated_hard_link_becomes_a_file(tmp_path, box):
    """In both places proot may keep the content: .l2s/ and beside it."""
    store = os.path.join(box, ".l2s")
    os.makedirs(store)
    for where, name in ((store, "in-store"), (os.path.join(box, "var"),
                                              "beside")):
        first = os.path.join(where, f".proot.l2s.{name}0002")
        with open(first + ".0001", "wb") as fh:
            fh.write(name.encode())
        os.symlink(first + ".0001", first)
        for n in ("one", "two"):
            os.symlink(first, os.path.join(box, "var", f"{name}-{n}"))

    for archive_type in ("raw", "oci"):
        out = tmp_path / f"{archive_type}.tar"
        _backup(out, archive_type)
        fileobj = (io.BytesIO(_image(out)[-1]) if archive_type == "oci"
                   else open(out, "rb"))
        with fileobj, tarfile.open(fileobj=fileobj) as tf:
            for name in ("in-store", "beside"):
                for n in ("one", "two"):
                    member = tf.getmember(f"var/{name}-{n}")
                    assert member.isreg()
                    assert tf.extractfile(member).read() == name.encode()
            assert not [n for n in tf.getnames() if "l2s" in n]


def test_an_image_without_a_manifest_has_no_settings(tmp_path, box):
    os.remove(container_manifest("Box"))
    out = tmp_path / "box.tar"
    _backup(out, "oci")
    assert _image(out)[2]["config"] == {}


def test_a_manifest_that_cannot_be_used_is_a_warning(tmp_path, box, capsys):
    with open(container_manifest("Box"), "w") as fh:
        fh.write("{not json")
    out = tmp_path / "box.tar"
    _backup(out, "oci", code=1)
    err = capsys.readouterr().err
    assert "Warning: manifest.json cannot be used" in err
    assert "finished with 1 warning(s)" in err
    assert _image(out)[2]["config"] == {}
    # The manifest is no part of a raw archive.
    _backup(tmp_path / "raw.tar", "raw")


def test_a_file_that_cannot_be_read_is_named_as_in_the_archive(
        tmp_path, box, capsys, monkeypatch):
    from proot_distro import dirfd
    real = dirfd.open_regular_at

    def failing(dir_fd, name, *args, **kwargs):
        if name == "data":
            raise PermissionError(13, "Permission denied", name)
        return real(dir_fd, name, *args, **kwargs)

    monkeypatch.setattr(dirfd, "open_regular_at", failing)
    for archive_type in ("raw", "oci"):
        out = tmp_path / f"{archive_type}.tar"
        _backup(out, archive_type, code=1)
        err = capsys.readouterr().err
        assert "Warning: 'var/data' cannot be read" in err
        assert out.exists()


@pytest.mark.parametrize("archive_type", ["raw", "oci"])
def test_a_rootfs_that_cannot_be_listed_is_named(
        tmp_path, box, capsys, monkeypatch, archive_type):
    from proot_distro import dirfd
    real = dirfd.opendir_at
    armed = []

    def failing(dir_fd, name, *args, **kwargs):
        if armed and name == "rootfs":
            raise PermissionError(13, "Permission denied", name)
        return real(dir_fd, name, *args, **kwargs)

    real_fix = backup_mod._fix_permissions

    def fix(*args, **kwargs):
        real_fix(*args, **kwargs)
        armed.append(True)

    monkeypatch.setattr(dirfd, "opendir_at", failing)
    monkeypatch.setattr(backup_mod, "_fix_permissions", fix)
    _backup(tmp_path / "box.tar", archive_type, code=1)
    assert ("Warning: '/' cannot be read (Permission denied); its contents "
            "are missing from the archive.") in capsys.readouterr().err


# --- failures --------------------------------------------------------------

def test_a_failed_image_leaves_nothing_behind(tmp_path, box, monkeypatch):
    def fail(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(backup_mod, "write_image_layout", fail)
    before = set(os.listdir(RUNTIME_DIR))
    fds = len(os.listdir("/proc/self/fd"))
    with pytest.raises(OperationFailure, match="No space left on device"):
        backup_container("Box", output_path=str(tmp_path / "box.tar"),
                         archive_type="oci")
    assert os.listdir(tmp_path) == []
    # The lock directory is made by the first command that locks.
    assert set(os.listdir(RUNTIME_DIR)) - before <= {"locks"}
    assert len(os.listdir("/proc/self/fd")) == fds


@pytest.mark.parametrize("step", ["_each_entry", "write_image_layout"])
def test_an_interrupted_image_leaves_nothing_behind(
        tmp_path, box, monkeypatch, step):
    real = getattr(backup_mod, step)
    calls = []

    def interrupt(*args, **kwargs):
        calls.append(None)
        # The archiving pass is the second to walk the container.
        if step == "_each_entry" and len(calls) == 1:
            return real(*args, **kwargs)
        raise KeyboardInterrupt

    monkeypatch.setattr(backup_mod, step, interrupt)
    fds = len(os.listdir("/proc/self/fd"))
    with pytest.raises(KeyboardInterrupt):
        backup_container("Box", output_path=str(tmp_path / "box.tar"),
                         archive_type="oci")
    assert os.listdir(tmp_path) == []
    assert not [n for n in os.listdir(RUNTIME_DIR) if "layer" in n]
    assert len(os.listdir("/proc/self/fd")) == fds


@pytest.mark.parametrize("options, failure, text", [
    ({"archive_type": "zip"}, UnsupportedFailure, "archive type must be"),
    ({"tag": "x"}, OperationFailure, "type 'oci'"),
    ({"archive_type": "raw", "tag": "x"}, OperationFailure, "type 'oci'"),
    ({"archive_type": "oci", "tag": "X y"}, OperationFailure, "not valid"),
])
def test_the_service_refuses_what_makes_no_sense(
        tmp_path, box, options, failure, text):
    with pytest.raises(failure, match=text):
        backup_container("Box", output_path=str(tmp_path / "x"), **options)
    assert os.listdir(tmp_path) == []


# --- restore ---------------------------------------------------------------

@pytest.mark.parametrize("archive_type", ["raw", "oci"])
def test_restore_points_to_install(tmp_path, box, capsys, archive_type):
    out = tmp_path / "box.tar"
    _backup(out, archive_type)
    before = builders.tree_snapshot(box)
    with pytest.raises(SystemExit) as exc:
        command_restore(SimpleNamespace(archive=str(out), verbose=False))
    assert exc.value.code == 1
    assert "is installed with 'proot-distro install'" in (
        capsys.readouterr().err)
    assert builders.tree_snapshot(box) == before
    assert os.listdir(os.path.dirname(os.path.dirname(box))) == ["Box"]


# --- the command line ------------------------------------------------------

def _cli(monkeypatch, *arguments):
    monkeypatch.setattr("shutil.which", lambda name, *a, **k: "/bin/true")
    monkeypatch.setattr(sys, "argv", ["proot-distro", *arguments])
    main()


def test_the_options_reach_the_archive(tmp_path, box, monkeypatch):
    out = tmp_path / "box.tar"
    _cli(monkeypatch, "backup", "Box", "--type", "oci", "-t", "me/app",
         "-o", str(out))
    assert _image(out)[3][0]["RepoTags"] == ["me/app:latest"]


def test_the_default_is_still_a_backup_for_restore(
        tmp_path, box, monkeypatch):
    for extra in ([], ["--type", "normal"]):
        out = tmp_path / f"box{len(extra)}.tar"
        _cli(monkeypatch, "backup", "Box", "-o", str(out), *extra)
        with tarfile.open(str(out)) as tf:
            assert tf.getnames()[:2] == ["Box/manifest.json", "Box/rootfs"]


def test_an_image_goes_to_a_pipe(box, monkeypatch, tmp_path):
    class Pipe(io.RawIOBase):
        """Sequential, as a pipe is: no seek() and no tell()."""

        def __init__(self):
            super().__init__()
            self.data = bytearray()

        def writable(self):
            return True

        def write(self, data):
            self.data += data
            return len(data)

    pipe = Pipe()
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(
        isatty=lambda: False, buffer=pipe, write=lambda _s: None,
        flush=lambda: None,
    ))
    command_backup(SimpleNamespace(
        container_name="Box", output=None, archive_type="oci",
        compression=None, tag=None, verbose=False,
    ))
    out = tmp_path / "piped.tar"
    out.write_bytes(bytes(pipe.data))
    assert _image(out)[2]["config"] == _CONFIG


# --- the Python API --------------------------------------------------------

def test_the_api_writes_every_type(tmp_path, box):
    pd = ProotDistro()
    stream = io.BytesIO()
    result = pd.backup("Box", stream, archive_type="oci", tag="me/app:1")
    assert (result.container, result.compression) == ("Box", "none")
    assert result.size_bytes == len(stream.getvalue())
    out = tmp_path / "streamed.tar"
    out.write_bytes(stream.getvalue())
    assert _image(out)[3][0]["RepoTags"] == ["me/app:1"]

    raw = pd.backup("Box", tmp_path / "raw.tar.gz", archive_type="raw")
    assert raw.compression == "gzip"
    with tarfile.open(raw.output) as tf:
        assert "var/data" in tf.getnames()

    pd.install(out, name="again")
    assert pd.list_containers()[-1].image_reference == "me/app:1"


@pytest.mark.parametrize("options", [
    {"archive_type": "zip"}, {"archive_type": None}, {"archive_type": ["oci"]},
    {"tag": "x"}, {"archive_type": "raw", "tag": "x"},
    {"archive_type": "oci", "tag": 5}, {"archive_type": "oci", "tag": "X"},
])
def test_the_api_refuses_a_bad_type_or_tag(tmp_path, box, options):
    with pytest.raises(InvalidArgumentError) as exc:
        ProotDistro().backup("Box", tmp_path / "x.tar", **options)
    assert exc.value.operation == "backup"
    assert os.listdir(tmp_path) == []
