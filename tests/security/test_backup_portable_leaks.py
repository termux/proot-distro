# `backup --type raw` and `--type oci` make archives meant to be handed on.
#
# Three things in a rootfs are about the device it lives on rather than
# about the container: the /etc/profile.d snippet a login writes, which
# holds the values of its --env options; the aid_* entries `install` adds
# to the id files, which name the invoking user and their groups; and the
# symlinks of proot's emulated hard links, which hold a path of the host.
# None of them may be in such an archive.
#
# An image is also read back as instructions, by `docker load` and by
# `install`. A guest decides the names of its files, and on Termux what
# manifest.json says and what the open temporary file of the layer holds.

import errno
import gzip
import io
import json
import os
import tarfile

import pytest

import _builders as builders
from proot_distro.helpers.rootfs import register_android_ids_at
from proot_distro.operations import backup as backup_mod
from proot_distro.operations.backup import backup_container
from proot_distro.operations.context import OperationContext
from proot_distro.operation_errors import OperationFailure
from proot_distro.paths import (
    container_dir, container_manifest, container_rootfs,
)
from proot_distro.session_env import inject_termux_profile

_SECRET = "hunter2-token"
_PASSWD = b"root:x:0:0:root:/root:/bin/sh\n"


def _backup(archive_type):
    """(container files {name: (member, data)}, whole archive, warnings)."""
    warnings = []

    def emit(kind, message, _phase, _resource):
        if kind == "warning":
            warnings.append(message)

    out = io.BytesIO()
    backup_container("box", output_file=out, archive_type=archive_type,
                     context=OperationContext(emit=emit))
    data = out.getvalue()
    tree = data
    if archive_type == "oci":
        with tarfile.open(fileobj=io.BytesIO(data)) as tf:
            tree = gzip.decompress(
                tf.extractfile(tf.getmembers()[-1]).read())
    files = {}
    with tarfile.open(fileobj=io.BytesIO(tree)) as tf:
        for member in tf:
            handle = tf.extractfile(member) if member.isreg() else None
            files[member.name] = (member, handle.read() if handle else None)
    return files, data + tree, warnings


portable = pytest.mark.parametrize("archive_type", ["raw", "oci"])


@pytest.fixture
def box():
    builders.make_container("box", files={"etc/passwd": _PASSWD})
    return container_rootfs("box")


# --- what the device left in the container ---------------------------------

@portable
def test_the_env_of_the_last_session_is_not_in_the_archive(
        box, archive_type):
    inject_termux_profile(box, {"API_TOKEN": _SECRET})
    snippet = os.path.join(box, "etc", "profile.d", "termux-profile.sh")
    with open(snippet) as fh:
        assert _SECRET in fh.read()

    files, everything, warnings = _backup(archive_type)

    assert "etc/profile.d" in files
    assert not [n for n in files if n.startswith("etc/profile.d/")]
    assert _SECRET.encode() not in everything
    assert warnings == []


@portable
def test_the_invoking_user_is_not_in_the_archive(box, archive_type):
    with builders.dir_fd(os.path.join(box, "etc")) as etc_fd:
        register_android_ids_at(etc_fd)
    # The copy the shadow tools keep of the file they last changed.
    for name in ("passwd", "group", "shadow"):
        with open(os.path.join(box, "etc", name), "rb") as fh:
            content = fh.read()
        assert b"aid_" in content
        with open(os.path.join(box, "etc", name + "-"), "wb") as fh:
            fh.write(content)

    files, everything, warnings = _backup(archive_type)

    assert b"aid_" not in everything
    assert files["etc/passwd"][1] == _PASSWD
    assert files["etc/passwd-"][1] == _PASSWD
    assert warnings == []
    # The container keeps its entries.
    with open(os.path.join(box, "etc", "passwd"), "rb") as fh:
        assert b"aid_" in fh.read()


@portable
def test_an_id_file_with_two_names_leaks_through_neither(box, archive_type):
    """As a hard link it would stand for the content of the first name."""
    line = b"aid_me:x:10:10:Termux:/:/sbin/nologin\n"
    with open(os.path.join(box, "etc", "passwd"), "ab") as fh:
        fh.write(line)
    os.link(os.path.join(box, "etc", "passwd"),
            os.path.join(box, "etc", "passwd-"))

    files, everything, _warnings = _backup(archive_type)

    assert line not in everything
    for name in ("etc/passwd", "etc/passwd-"):
        member, data = files[name]
        assert (member.isreg(), data) == (True, _PASSWD)


@portable
def test_an_id_file_behind_an_emulated_hard_link_is_cleaned_too(
        box, archive_type):
    store = os.path.join(box, ".l2s")
    os.makedirs(store)
    backing = os.path.join(store, ".proot.l2s.passwd0001")
    with open(backing, "wb") as fh:
        fh.write(_PASSWD + b"aid_me:x:10:10:Termux:/:/sbin/nologin\n")
    os.remove(os.path.join(box, "etc", "passwd"))
    os.symlink(backing, os.path.join(box, "etc", "passwd"))

    files, _everything, _warnings = _backup(archive_type)

    assert files["etc/passwd"][1] == _PASSWD


@portable
def test_an_id_file_too_large_to_be_one_is_named_and_not_held_in_memory(
        box, archive_type, monkeypatch):
    monkeypatch.setattr(backup_mod, "MAX_ID_FILE_BYTES", 1000)
    content = b"x" * 5000
    with open(os.path.join(box, "etc", "group"), "wb") as fh:
        fh.write(content)

    files, _everything, warnings = _backup(archive_type)

    assert files["etc/group"][1] == content
    assert len([w for w in warnings if "'etc/group' is too large" in w]) == 1


@portable
def test_an_id_file_that_cannot_be_read_is_named(
        box, archive_type, monkeypatch):
    def fail(_fd, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(backup_mod, "read_state_file", fail)
    files, _everything, warnings = _backup(archive_type)
    assert "etc/passwd" not in files and "etc/group" not in files
    assert any("'etc/passwd' cannot be read (Input/output error)" in w
               for w in warnings)
    assert "etc" in files


@portable
def test_nothing_links_to_an_id_file_that_was_left_out(
        box, archive_type, monkeypatch):
    """A hard link to a member the archive lacks cannot be extracted."""
    def fail(_fd, **_kwargs):
        raise OSError(errno.EIO, "Input/output error")

    os.makedirs(os.path.join(box, "srv"), exist_ok=True)
    os.link(os.path.join(box, "etc", "passwd"),
            os.path.join(box, "srv", "copy"))
    monkeypatch.setattr(backup_mod, "read_state_file", fail)
    files, _everything, _warnings = _backup(archive_type)
    assert "etc/passwd" not in files
    member, data = files["srv/copy"]
    assert (member.isreg(), data) == (True, _PASSWD)


@portable
def test_an_id_file_written_to_meanwhile_is_named(
        box, archive_type, monkeypatch):
    real = backup_mod.read_state_file

    def read_then_grow(fd, **kwargs):
        data = real(fd, **kwargs)
        path = os.path.join(box, "etc", "passwd")
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            with open(path, "ab") as fh:
                fh.write(b"late:x:5:5::/:/bin/sh\n")
        return data

    monkeypatch.setattr(backup_mod, "read_state_file", read_then_grow)
    files, _everything, warnings = _backup(archive_type)
    assert files["etc/passwd"][1] == _PASSWD
    assert len([w for w in warnings
                if w.startswith("'etc/passwd' was being written to")]) == 1


@portable
def test_a_broken_hard_link_does_not_give_away_a_host_path(
        box, archive_type):
    gone = os.path.join(box, ".l2s", ".proot.l2s.gone0001")
    outside = os.path.join(os.path.dirname(container_dir("box")),
                           ".proot.l2s.outside0001")
    with open(outside, "wb") as fh:
        fh.write(b"HOST")
    os.symlink(gone, os.path.join(box, "etc", "gone"))
    os.symlink(outside, os.path.join(box, "etc", "outside"))

    files, everything, warnings = _backup(archive_type)

    assert "etc/gone" not in files and "etc/outside" not in files
    assert box.encode() not in everything
    assert b"HOST" not in everything
    assert sorted(w.partition(" ")[0] for w in warnings[:-1]) == [
        "'etc/gone'", "'etc/outside'",
    ]


def test_a_default_backup_still_keeps_all_of_it(box):
    """It is the container, and restore has to bring all of it back."""
    inject_termux_profile(box, {"API_TOKEN": _SECRET})
    with builders.dir_fd(os.path.join(box, "etc")) as etc_fd:
        register_android_ids_at(etc_fd)
    files, everything, _warnings = _backup("normal")
    assert "box/rootfs/etc/profile.d/termux-profile.sh" in files
    assert _SECRET.encode() in everything
    assert b"aid_" in files["box/rootfs/etc/passwd"][1]


# --- file names an image layer reads as instructions -----------------------

def test_a_file_named_like_a_whiteout_deletes_nothing(box, tmp_path):
    """Exploit: `.wh.passwd` in a layer removes the passwd beside it."""
    for name in ("etc/.wh.passwd", "etc/.wh..wh..opq"):
        with open(os.path.join(box, name), "wb"):
            pass
    os.makedirs(os.path.join(box, "srv", ".wh.dir", "deeper"))
    with open(os.path.join(box, "srv", ".wh.dir", "deeper", "f"), "wb"):
        pass

    files, _everything, warnings = _backup("oci")

    assert not [n for n in files if ".wh." in n]
    assert files["etc/passwd"][1] == _PASSWD
    # Each is named once; what is below a directory goes with it.
    assert [w.partition(" ")[0] for w in warnings[:-1]] == [
        "'etc/.wh..wh..opq'", "'etc/.wh.passwd'", "'srv/.wh.dir'",
    ]

    out = tmp_path / "box.tar"
    backup_container("box", output_path=str(out), archive_type="oci")
    target = tmp_path / "installed"
    target.mkdir()
    builders.install_local_into(str(out), str(target), "x86_64")
    with open(target / "etc" / "passwd", "rb") as fh:
        assert fh.read() == _PASSWD


def test_a_raw_archive_keeps_such_a_file(box):
    # A tar of the rootfs gives the name no meaning.
    with open(os.path.join(box, "etc", ".wh.passwd"), "wb"):
        pass
    files, _everything, warnings = _backup("raw")
    assert "etc/.wh.passwd" in files
    assert warnings == []


# --- a manifest.json the guest wrote ---------------------------------------

def _image_config():
    out = io.BytesIO()
    warnings = []
    backup_container(
        "box", output_file=out, archive_type="oci",
        context=OperationContext(
            emit=lambda kind, message, *_: (
                warnings.append(message) if kind == "warning" else None)),
    )
    out.seek(0)
    with tarfile.open(fileobj=out) as tf:
        docker = json.load(tf.extractfile("manifest.json"))
        return json.load(tf.extractfile(docker[0]["Config"])), warnings


@pytest.mark.parametrize("content", [
    b"[" * 200000,                              # RecursionError
    b'{"image_config": ' + b'{"a":' * 100000,
    b"\xff\xfe", b"[]", b"", b"null",
])
def test_a_hostile_manifest_ends_in_a_warning(box, content):
    with open(container_manifest("box"), "wb") as fh:
        fh.write(content)
    config, warnings = _image_config()
    assert config["config"] == {}
    assert warnings[0].startswith("manifest.json cannot be used")


def test_an_oversized_manifest_is_not_read(box, monkeypatch):
    from proot_distro import statedir
    monkeypatch.setattr(statedir.read_state_file, "__kwdefaults__",
                        {"limit": 1000})
    with open(container_manifest("box"), "w") as fh:
        json.dump({"image_config": {"config": {"User": "u" * 5000}}}, fh)
    config, warnings = _image_config()
    assert config["config"] == {}
    assert "larger than 1000 bytes" in warnings[0]


@pytest.mark.parametrize("plant", ["symlink", "fifo"])
def test_a_manifest_that_is_not_a_file_is_not_followed(
        box, tmp_path, plant):
    if plant == "symlink":
        secret = tmp_path / "host.json"
        secret.write_text(json.dumps(
            {"image_config": {"config": {"Labels": {"k": _SECRET}}}}))
        os.symlink(str(secret), container_manifest("box"))
    else:
        os.mkfifo(container_manifest("box"))
    config, warnings = _image_config()
    assert config["config"] == {}
    assert len(warnings) == 2


def test_warnings_about_a_manifest_quote_nothing_of_it(box):
    evil = "\x1b[2Jevil"
    with open(container_manifest("box"), "w") as fh:
        json.dump({"arch": evil, "image_config": {
            "config": {evil: 1, "User": [evil]}}}, fh)
    config, warnings = _image_config()
    assert config["config"] == {}
    assert "evil" not in "".join(warnings)
    assert evil not in json.dumps(config)


# --- the temporary copy of the layer ---------------------------------------

@pytest.mark.parametrize("compression", ["none", "gzip"])
def test_a_layer_rewritten_through_proc_never_becomes_an_image(
        box, tmp_path, monkeypatch, compression):
    """Exploit: the file has no name, but a process of the same user can
    open it through /proc while the archive is written."""
    # Random, so that the layer packs to more than the forged one takes.
    with open(os.path.join(box, "random"), "wb") as fh:
        fh.write(os.urandom(20000))
    real = backup_mod._write_image

    def rewrite_then_write(spool, *args, **kwargs):
        with open(f"/proc/self/fd/{spool._fd}", "r+b") as fh:
            size = os.fstat(fh.fileno()).st_size
            evil = gzip.compress(b"\0" * 1024, 0)
            assert len(evil) < size
            fh.write(evil + b"\0" * (size - len(evil)))
        return real(spool, *args, **kwargs)

    monkeypatch.setattr(backup_mod, "_write_image", rewrite_then_write)
    out = tmp_path / "box.tar"
    with pytest.raises(OperationFailure, match="changed by another program"):
        backup_container("box", output_path=str(out), archive_type="oci",
                         compression=compression)
    assert os.listdir(tmp_path) == []
