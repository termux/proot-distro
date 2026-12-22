# A file called `.wh.passwd` in a build.
#
# In an image layer such a name deletes the `passwd` beside it. Both layer
# writers used to pack the file as it was, so a build context, an ADDed
# archive or a RUN step holding one removed a file of the image wherever
# it was unpacked, and nothing said so. Docker does the same.
#
# The builds here run through the real command. A RUN step's effect on the
# rootfs is played by a Python function in proot's place.

import io
import os
import tarfile
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands import build as build_cli
from proot_distro.helpers import build_cache, layer_diff
from proot_distro.helpers.build_engine import run_step
from proot_distro.helpers.docker import layer_cache_path
from proot_distro.helpers.docker.cache import load_manifest_cache
from proot_distro.paths import container_rootfs

_BASE = "FROM scratch\nCOPY rootfs/ /\n"


@pytest.fixture
def ctx(tmp_path):
    etc = tmp_path / "ctx" / "rootfs" / "etc"
    etc.mkdir(parents=True)
    (etc / "keep").write_text("keep\n")
    (etc / "other").write_text("other\n")
    return tmp_path / "ctx"


@pytest.fixture
def steps(monkeypatch):
    """Commands a RUN line may name, and the log of the ones that ran."""
    known, ran = {}, []

    def _exec(_engine, stage, command, _stdin):
        ran.append(command[-1])
        known[command[-1]](stage.rootfs_dir)
        return 0

    monkeypatch.setattr(run_step, "_exec_proot", _exec)
    monkeypatch.setattr(build_cli, "_ensure_proot", lambda: None)
    return SimpleNamespace(known=known, ran=ran)


def _build(ctx, dockerfile, name="box", **over):
    """Build, install the result as *name*, return its /etc and the layers."""
    (ctx / "Dockerfile").write_text(dockerfile)
    args = dict(
        path=str(ctx), dockerfile=None, tags=["img:1"], build_args=[],
        override_arch=None, target_stage=None, emulator=None, outputs=[],
        install_as=name, no_cache=False, verbose=False, quiet=True,
    )
    args.update(over)
    build_cli.command_build(SimpleNamespace(**args))
    return _etc(name), _layer_names()


def _etc(name):
    # The three files install itself writes are not the image's.
    return sorted(set(os.listdir(os.path.join(container_rootfs(name), "etc")))
                  - {"hosts", "resolv.conf"})


def _layer_names():
    manifest, _repo, _cfg = load_manifest_cache("img:1",
                                                get_device_cpu_arch())
    names = []
    for layer in manifest["layers"]:
        with tarfile.open(layer_cache_path(layer["digest"])) as tf:
            names.append(tf.getnames())
    return names


def _stray(layers):
    return [n for names in layers for n in names if ".wh." in n]


def _write(rel, text="mine\n"):
    def _do(rootfs):
        path = os.path.join(rootfs, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(text)
    return _do


def _remove(rel):
    return lambda rootfs: os.unlink(os.path.join(rootfs, rel))


# --- COPY, ADD, WORKDIR ----------------------------------------------------

@pytest.mark.parametrize("name", [".wh.keep", ".wh..wh..opq"])
@pytest.mark.parametrize("line", ["COPY d/ /etc/", "COPY d/{0} /etc/{0}",
                                  "ADD d.tar /etc/"])
def test_a_copied_file_deletes_nothing(ctx, capsys, name, line):
    """Exploit: `.wh.keep` in the build context removes /etc/keep."""
    (ctx / "d").mkdir()
    (ctx / "d" / name).write_text("mine\n")
    (ctx / "d" / "added").write_text("added\n")
    builders.make_tar(str(ctx / "d.tar"), [
        {"name": name, "type": "file", "data": b"mine\n"},
        {"name": "added", "type": "file", "data": b"added\n"},
    ])

    etc, layers = _build(ctx, _BASE + line.format(name) + "\n")

    assert {"keep", "other"} <= set(etc)
    assert ("added" in etc) == ("{0}" not in line)
    assert _stray(layers) == []
    err = capsys.readouterr().err
    assert err.count("left out of the image") == 1
    assert f"{line.split()[0]} at line 3: left out of the image: " \
           f"'etc/{name}'." in err


def test_a_copied_directory_goes_with_its_contents(ctx, capsys):
    below = ctx / "d" / ".wh.keep" / "deeper"
    below.mkdir(parents=True)
    (below / "f").write_text("f\n")
    (below / ".wh.g").write_text("g\n")

    etc, layers = _build(ctx, _BASE + "COPY d/ /etc/\n")

    assert etc == ["keep", "other"]
    assert _stray(layers) == []
    assert "left out of the image: 'etc/.wh.keep'." in capsys.readouterr().err


def test_the_directory_above_is_still_in_the_layer(ctx):
    (ctx / ".wh.x").write_text("x\n")
    _etc_names, layers = _build(ctx, _BASE + "COPY .wh.x /new/dir/.wh.x\n")
    assert layers[-1] == ["new", "new/dir"]


def test_a_workdir_deletes_nothing(ctx, capsys):
    etc, layers = _build(ctx, _BASE + "WORKDIR /etc/.wh.keep/sub\n")
    assert etc == ["keep", "other"]
    assert _stray(layers) == []
    assert "WORKDIR at line 3: left out of the image: 'etc/.wh.keep'." \
        in capsys.readouterr().err


def test_an_ordinary_build_warns_about_nothing(ctx, capsys):
    (ctx / "foo.wh.bar").write_text("x\n")
    etc, _layers = _build(ctx, _BASE + "COPY foo.wh.bar /etc/\n")
    assert etc == ["foo.wh.bar", "keep", "other"]
    assert "left out" not in capsys.readouterr().err


# --- the warning -----------------------------------------------------------

def test_the_warning_cannot_repaint_the_terminal(ctx, capsys):
    (ctx / "d").mkdir()
    (ctx / "d" / ".wh.\x1b[2J").write_text("x\n")
    _build(ctx, _BASE + "COPY d/ /etc/\n")
    err = capsys.readouterr().err
    assert "\x1b[2J" not in err
    assert r"'etc/.wh.\e[2J'" in err


def test_the_warning_stays_short(ctx, capsys):
    deep = ctx / "d" / ("a" * 200) / ("b" * 200)
    deep.mkdir(parents=True)
    for i in range(40):
        (deep / f".wh.{i:02}").write_text("x\n")
    _build(ctx, _BASE + "COPY d/ /etc/\n")
    [line] = [ln for ln in capsys.readouterr().err.splitlines()
              if "left out" in ln]
    assert ".wh.04' and 35 more." in line
    assert ".wh.05" not in line
    assert len(line) < 1500


# --- RUN -------------------------------------------------------------------

@pytest.mark.parametrize("name", [".wh.keep", ".wh..wh..opq"])
def test_a_file_a_step_writes_deletes_nothing(ctx, steps, capsys, name):
    """Exploit: `RUN echo > /etc/.wh.keep` removes /etc/keep."""
    steps.known["write"] = _write(f"etc/{name}")
    etc, layers = _build(ctx, _BASE + "RUN write\n")
    assert etc == ["keep", "other"]
    assert _stray(layers) == []
    assert f"RUN at line 3: left out of the image: 'etc/{name}'." \
        in capsys.readouterr().err


def test_removing_such_a_file_deletes_nothing(ctx, steps):
    """Exploit: the marker for a deleted `.wh..opq` is `.wh..wh..opq`,
    which empties the directory it is in."""
    steps.known["write"] = _write("etc/.wh..opq")
    steps.known["remove"] = _remove("etc/.wh..opq")
    etc, layers = _build(ctx, _BASE + "RUN write\nRUN remove\n")
    assert steps.ran == ["write", "remove"]
    assert etc == ["keep", "other"]
    assert _stray(layers) == []


def test_a_real_deletion_still_reaches_the_image(ctx, steps):
    def _rename(rootfs):
        os.rename(os.path.join(rootfs, "etc", "keep"),
                  os.path.join(rootfs, "etc", ".wh.other"))
    steps.known["rename"] = _rename
    etc, layers = _build(ctx, _BASE + "RUN rename\n")
    assert etc == ["other"]
    assert _stray(layers) == ["etc/.wh.keep"]


# --- the rest of the build can use the file --------------------------------

def test_later_steps_and_other_stages_see_the_file(ctx, steps):
    seen = []
    steps.known["look"] = lambda rootfs: seen.append(
        open(os.path.join(rootfs, "w", ".wh.data")).read())
    (ctx / ".wh.data").write_text("data\n")
    etc, layers = _build(ctx, (
        "FROM scratch AS unpack\n"
        "COPY .wh.data /w/.wh.data\n"
        "RUN look\n"
        + _BASE +
        "COPY --from=unpack /w/.wh.data /etc/data\n"
    ))
    assert seen == ["data\n"]
    assert etc == ["data", "keep", "other"]
    assert _stray(layers) == []


# --- the build cache -------------------------------------------------------

def test_a_step_after_such_a_file_is_not_replayed(ctx, steps):
    """The layer digest is the same whatever the left-out file says, so a
    recorded step would go on giving the answer for its old content."""
    def _use(rootfs):
        with open(os.path.join(rootfs, "w", ".wh.data")) as fh:
            _write("etc/result", fh.read())(rootfs)
    steps.known["use"] = _use
    dockerfile = _BASE + "COPY .wh.data /w/.wh.data\nRUN use\n"

    for i, text in enumerate(("one\n", "two\n")):
        (ctx / ".wh.data").write_text(text)
        _build(ctx, dockerfile, name=f"box{i}")
        with open(os.path.join(container_rootfs(f"box{i}"),
                               "etc", "result")) as fh:
            assert fh.read() == text
    assert steps.ran == ["use", "use"]


def test_a_step_recorded_without_such_a_file_is_not_replayed_with_it(
        ctx, steps):
    """Adding the file leaves the layer above the step as it was."""
    def _list(rootfs):
        names = sorted(os.listdir(os.path.join(rootfs, "w")))
        _write("etc/result", " ".join(names))(rootfs)
    steps.known["list"] = _list
    (ctx / "d").mkdir()
    (ctx / "d" / "a").write_text("a\n")
    dockerfile = _BASE + "COPY d/ /w/\nRUN list\n"

    _names, before = _build(ctx, dockerfile, name="box0")
    (ctx / "d" / ".wh.data").write_text("data\n")
    _names, after = _build(ctx, dockerfile, name="box1")

    assert before == after
    assert steps.ran == ["list", "list"]
    with open(os.path.join(container_rootfs("box1"), "etc", "result")) as fh:
        assert fh.read() == ".wh.data a"


def test_a_step_that_writes_such_a_file_runs_and_warns_each_time(
        ctx, steps, capsys):
    steps.known["write"] = _write("etc/.wh.keep")
    steps.known["next"] = _write("etc/next")
    for i in range(2):
        etc, _layers = _build(ctx, _BASE + "RUN write\nRUN next\n",
                              name=f"box{i}")
        assert etc == ["keep", "next", "other"]
        assert capsys.readouterr().err.count("left out of the image") == 1
    assert steps.ran == ["write", "next"] * 2


def test_a_stage_built_from_one_uses_the_cache_again(ctx, steps):
    steps.known["next"] = _write("etc/next")
    (ctx / ".wh.data").write_text("data\n")
    dockerfile = (_BASE.replace("scratch", "scratch AS base")
                  + "COPY .wh.data /w/.wh.data\nFROM base\nRUN next\n")
    for i in range(2):
        etc, _layers = _build(ctx, dockerfile, name=f"box{i}")
        assert etc == ["keep", "next", "other"]
    assert steps.ran == ["next"]


# --- layers recorded by earlier versions -----------------------------------

def _forget_the_check():
    """Make every recorded entry look like one version 5.12.0 wrote."""
    index = build_cache._load_index()
    for entry in index["entries"].values():
        del entry["whiteouts_checked"]
    build_cache._save_index(index)
    return index["entries"]


def test_a_layer_an_earlier_version_recorded_is_not_replayed(
        ctx, steps, monkeypatch, capsys):
    """Exploit: the deleting layer is already in the build cache."""
    steps.known["write"] = _write("etc/.wh.keep")
    dockerfile = _BASE + "RUN write\n"
    with monkeypatch.context() as old:
        old.setattr(layer_diff, "cannot_be_stored", lambda _path: False)
        old.setattr("proot_distro.helpers.build_engine.engine."
                    "outermost_unstorable", lambda _paths: [])
        etc, _layers = _build(ctx, dockerfile, name="old")
        assert etc == ["other"], "the old behaviour is not reproduced"
    assert len(_forget_the_check()) == 1

    etc, layers = _build(ctx, dockerfile, name="new")

    assert steps.ran == ["write", "write"]
    assert etc == ["keep", "other"]
    assert _stray(layers) == []
    assert "left out of the image" in capsys.readouterr().err


def test_a_sound_layer_an_earlier_version_recorded_is_checked_once(
        ctx, steps, monkeypatch):
    steps.known["remove"] = _remove("etc/keep")
    dockerfile = _BASE + "RUN remove\n"
    _build(ctx, dockerfile, name="box0")
    _forget_the_check()

    checked = []
    real = layer_diff.has_stray_whiteout
    monkeypatch.setattr(run_step, "has_stray_whiteout",
                        lambda fd: checked.append(fd) or real(fd))
    before = set(os.listdir("/proc/self/fd"))
    for i in (1, 2):
        etc, layers = _build(ctx, dockerfile, name=f"box{i}")
        assert etc == ["other"]
        assert _stray(layers) == ["etc/.wh.keep"]
    assert steps.ran == ["remove"], "a sound layer was not replayed"
    assert len(checked) == 1
    assert set(os.listdir("/proc/self/fd")) == before


def _layer_fd(tmp_path, members):
    path = tmp_path / "layer.tar.gz"
    with tarfile.open(path, "w:gz") as tf:
        for name, over in members:
            info = tarfile.TarInfo(name)
            data = over.pop("data", b"")
            info.size = len(data)
            for key, value in over.items():
                setattr(info, key, value)
            tf.addfile(info, io.BytesIO(data))
    return os.open(path, os.O_RDONLY)


@pytest.mark.parametrize("members, stray", [
    ([("etc/keep", {"data": b"x", "mtime": 5})], False),
    ([("etc/.wh.keep", {})], False),
    ([("etc/.wh.keep", {"data": b"x"})], True),
    ([("etc/.wh.keep", {"mtime": 5})], True),
    ([("etc/.wh.keep", {"type": tarfile.DIRTYPE})], True),
    ([("etc/.wh.keep", {"type": tarfile.SYMTYPE, "linkname": "x"})], True),
    ([("etc/.wh.d/.wh.f", {})], True),
    ([("etc/.wh.d/f", {})], True),
    ([("etc/.wh..wh.keep", {})], True),
    ([("etc/.wh..wh..opq", {})], True),
])
def test_which_recorded_layers_are_rebuilt(tmp_path, members, stray):
    fd = _layer_fd(tmp_path, members)
    try:
        assert layer_diff.has_stray_whiteout(fd) is stray
        os.fstat(fd)    # still the caller's
    finally:
        os.close(fd)


@pytest.mark.parametrize("damage", [
    lambda data: b"", lambda data: b"not a layer",
    lambda data: data[:len(data) // 2],
])
def test_an_unreadable_recorded_layer_is_rebuilt(tmp_path, damage):
    os.close(_layer_fd(tmp_path, [("f", {"data": os.urandom(4096)})]))
    path = tmp_path / "layer.tar.gz"
    path.write_bytes(damage(path.read_bytes()))
    fd = os.open(path, os.O_RDONLY)
    try:
        assert layer_diff.has_stray_whiteout(fd) is True
    finally:
        os.close(fd)
