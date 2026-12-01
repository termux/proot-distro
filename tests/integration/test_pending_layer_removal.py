"""A removed image's layers go only once nothing else uses the cache.

`remove --image` deleted every layer the image listed and no other
cached image did, while a build that had used the image as its FROM
base was still running: the build names its base layers only in the
image it stores last of all, so it stored an image whose layers were
gone -- one that `push`, `build --output` and an offline `install` could
not use. Layers are now unlinked only under the exclusive cache lock
(operations/layer_gc.py); a removal that finds the cache in use records
them as pending, and the first command to find the cache free deletes
the ones no cached image lists by then.
"""

import fcntl
import hashlib
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from proot_distro import locking
from proot_distro.api import BusyError, ProotDistro, RuntimeConfig
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.clear_cache import command_clear_cache
from proot_distro.commands.remove import command_remove
from proot_distro.constants import PENDING_REMOVAL_DIR
from proot_distro.helpers import build_cache
from proot_distro.helpers.docker.cache import (
    layer_cache_name, layer_cache_path, manifest_cache_path,
    save_manifest_cache,
)
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA, canonical_json
from proot_distro.locking import CacheLock, ContainerLock
from proot_distro.operations import layer_gc


HOST_ARCH = get_device_cpu_arch()


def _seed_image(builders, ref, *, layers=1, shared=()):
    """Cache an image; return the layer descriptors it alone introduced."""
    own = []
    for i in range(layers):
        digest, size, _diff = builders.seed_cached_layer(
            [{"name": f"etc/{ref}-{i}", "type": "file",
              "data": f"{ref}-{i}".encode()}]
        )
        own.append({"digest": digest, "size": size,
                    "mediaType": OCI_LAYER_MEDIA})
    config = {"architecture": "amd64", "os": "linux", "config": {}}
    config_bytes = canonical_json(config)
    manifest = {
        "schemaVersion": 2,
        "config": {
            "digest": "sha256:" + hashlib.sha256(config_bytes).hexdigest(),
            "size": len(config_bytes),
        },
        "layers": list(shared) + own,
    }
    save_manifest_cache(ref, HOST_ARCH, manifest, ref.split(":")[0], config)
    return own


def _remove_image(target, **kw):
    kw.setdefault("verbose", False)
    kw.setdefault("override_arch", None)
    command_remove(SimpleNamespace(target=target, image=True, **kw))


def _blob(layer):
    return layer_cache_path(layer["digest"])


def _pending():
    try:
        return sorted(os.listdir(PENDING_REMOVAL_DIR))
    except FileNotFoundError:
        return []


def _archive(tmp_path, builders, name="rootfs.tar"):
    archive = tmp_path / name
    builders.make_tar(str(archive), builders.rootfs_members())
    return archive


@pytest.fixture
def writer():
    """A cache writer in progress: the cache lock held shared.

    flock conflicts are per open file description, so this handle
    contends with the removal's own exclusive attempt exactly as another
    process's would.
    """
    lock = CacheLock(exclusive=False, command="build")
    assert lock.acquire()
    yield lock
    lock.release()


# ----- the build the removal used to break --------------------------------

def _waiting_proot(tmp_path):
    started, release = tmp_path / "started", tmp_path / "release"
    proot = tmp_path / "waiting-proot"
    proot.write_text(
        "#!/bin/sh\n"
        f": > '{started}'\n"
        f"while [ ! -e '{release}' ]; do sleep 0.05; done\n"
    )
    proot.chmod(0o755)
    return proot, started, release


def _wait_for(path):
    deadline = time.monotonic() + 60
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def test_removing_the_base_image_of_a_running_build_keeps_its_layers(
        tmp_path, builders):
    base_layers = _seed_image(builders, "base/image:1", layers=2)
    context = tmp_path / "ctx"
    (context / "rootfs" / "etc").mkdir(parents=True)
    (context / "rootfs" / "etc" / "added").write_text("added\n")
    (context / "Dockerfile").write_text(
        "FROM base/image:1\nCOPY rootfs/ /\nRUN wait-for-the-release\n"
    )
    proot, started, release = _waiting_proot(tmp_path)
    cache = ProotDistro().config.cache_dir
    building = ProotDistro(RuntimeConfig(tmp_path / "rt", cache, proot))
    pd = ProotDistro()

    with ThreadPoolExecutor(max_workers=1) as pool:
        build = pool.submit(building.build, context, tags=["built/on:1"])
        try:
            _wait_for(started)
            # The build has applied its base layers and names them in
            # nothing yet. The image goes; its layers do not.
            pd.remove_image("base/image:1")
            assert not os.path.exists(
                manifest_cache_path("base/image:1", HOST_ARCH))
            for layer in base_layers:
                assert os.path.isfile(_blob(layer))
            assert _pending() == sorted(
                layer_cache_name(layer["digest"]) for layer in base_layers)
        finally:
            release.touch()
        build.result(timeout=120)

    # The image the build stored is whole, and the build itself finished
    # the removal: what it lists stays, the records are gone.
    (image,) = pd.list_images()
    assert image.reference.endswith("built/on:1")
    assert image.complete
    for layer in base_layers:
        assert os.path.isfile(_blob(layer))
    assert _pending() == []
    # It is usable offline, which the half-deleted one was not.
    assert pd.install("built/on:1", name="from-built").name == "from-built"


# ----- deferral and who finishes it ----------------------------------------

def test_an_idle_cache_loses_the_layers_at_once(builders, capsys):
    shared = _seed_image(builders, "keep:1")
    own = _seed_image(builders, "gone:1", shared=shared)

    _remove_image("gone:1")

    assert not os.path.exists(_blob(own[0]))
    assert os.path.isfile(_blob(shared[0]))
    assert _pending() == []
    assert not os.path.exists(PENDING_REMOVAL_DIR)
    err = capsys.readouterr().err
    assert "stay on disk" not in err
    assert "Reclaimed" in err


def test_a_busy_cache_keeps_the_layers_and_says_why(builders, writer,
                                                     capsys):
    own = _seed_image(builders, "gone:1", layers=2)

    _remove_image("gone:1")

    assert not os.path.exists(manifest_cache_path("gone:1", HOST_ARCH))
    for layer in own:
        assert os.path.isfile(_blob(layer))
    assert _pending() == sorted(
        layer_cache_name(layer["digest"]) for layer in own)
    err = capsys.readouterr().err
    assert "2 layer(s)" in err and "stay on disk for now" in err
    # The holder is named, as every busy message names it.
    assert f"(PID {os.getpid()}: build)" in err
    assert "first proot-distro command to find the cache free" in err


def test_the_next_install_finishes_the_removal(tmp_path, builders, writer):
    own = _seed_image(builders, "gone:1")
    _remove_image("gone:1")
    writer.release()
    assert os.path.isfile(_blob(own[0]))

    ProotDistro().install(_archive(tmp_path, builders), name="next")

    assert not os.path.exists(_blob(own[0]))
    assert _pending() == []


def test_the_next_push_finishes_the_removal(builders, writer, monkeypatch):
    from proot_distro.operations import push as push_service

    own = _seed_image(builders, "gone:1")
    _seed_image(builders, "reg.example/team/app:1")
    _remove_image("gone:1")
    writer.release()
    monkeypatch.setattr(push_service, "_push_registry_image", lambda *a, **k: {
        "registry": "reg.example", "repo": "team/app", "tag": "1",
        "manifest_digest": "sha256:" + "a" * 64, "bytes_uploaded": 0,
    })

    push_service.push_image("reg.example/team/app:1")

    assert not os.path.exists(_blob(own[0]))
    assert _pending() == []


def test_ctrl_c_in_the_cleanup_does_not_undo_a_finished_install(
        tmp_path, builders, monkeypatch):
    # The install has committed when it collects; an interrupt there ends
    # the collection, not the install, and the records wait.
    from proot_distro.operations.install import install_container

    own = _seed_image(builders, "gone:1")
    os.unlink(manifest_cache_path("gone:1", HOST_ARCH))
    layer_gc.schedule([own[0]["digest"]])

    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(layer_gc, "collect", interrupted)
    result = install_container(str(_archive(tmp_path, builders)),
                               name="done")

    assert result.name == "done"
    assert os.path.isfile(_blob(own[0]))
    assert _pending() == [layer_cache_name(own[0]["digest"])]


def test_a_layer_listed_again_by_then_is_kept(builders, writer):
    own = _seed_image(builders, "gone:1")
    _remove_image("gone:1")
    # Pulled again before anything collected it.
    _seed_image(builders, "back:1", shared=own)
    writer.release()

    result = layer_gc.collect(command="test")

    assert result.ran and result.deleted == 0
    assert os.path.isfile(_blob(own[0]))
    assert _pending() == []


def test_a_running_command_of_an_older_version_puts_it_off(builders,
                                                          capsys):
    # Versions before the cache lock took only their build lock, under
    # RUNTIME_DIR, and still do while running alongside this one.
    own = _seed_image(builders, "gone:1")
    os.makedirs(locking._LEGACY_BUILD_LOCKS_DIR, exist_ok=True)
    legacy = os.path.join(locking._LEGACY_BUILD_LOCKS_DIR, "0123abcd.lock")
    with open(legacy, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _remove_image("gone:1")

    assert os.path.isfile(_blob(own[0]))
    assert "is running" in capsys.readouterr().err
    assert layer_gc.collect(command="test").deleted == 1
    assert not os.path.exists(_blob(own[0]))


def test_this_process_own_container_lock_does_not_put_it_off(builders):
    # `reset` installs under its own exclusive container lock, and the
    # install's collection runs inside it.
    own = _seed_image(builders, "gone:1")
    os.unlink(manifest_cache_path("gone:1", HOST_ARCH))
    layer_gc.schedule([own[0]["digest"]])
    with ContainerLock("box", exclusive=True, command="reset"):
        assert locking.busy_locks()          # it does answer the probe
        result = layer_gc.collect(command="install")
    assert result.ran and result.deleted == 1
    assert not os.path.exists(_blob(own[0]))


def test_layers_that_cannot_be_recorded_are_still_deleted_when_idle(
        builders):
    own = _seed_image(builders, "gone:1")
    with open(PENDING_REMOVAL_DIR, "w") as fh:  # no directory possible
        fh.write("in the way\n")

    _remove_image("gone:1")

    assert not os.path.exists(_blob(own[0]))


def test_layers_that_cannot_be_recorded_on_a_busy_cache_are_named(
        builders, writer, capsys):
    own = _seed_image(builders, "gone:1")
    with open(PENDING_REMOVAL_DIR, "w") as fh:
        fh.write("in the way\n")

    _remove_image("gone:1")

    assert os.path.isfile(_blob(own[0]))
    err = capsys.readouterr().err
    assert "could not be marked" in err
    assert "clear-cache --orphan" in err


def test_an_unreadable_manifest_directory_puts_it_off(builders):
    from proot_distro.constants import MANIFEST_CACHE_DIR

    own = _seed_image(builders, "other:1")
    layer_gc.schedule([own[0]["digest"]])
    os.chmod(MANIFEST_CACHE_DIR, 0o000)
    try:
        result = layer_gc.collect(command="test")
    finally:
        os.chmod(MANIFEST_CACHE_DIR, 0o700)
    # Every entry is hidden, so "nothing lists it" cannot be told.
    assert not result.ran
    assert os.path.isfile(_blob(own[0]))
    assert _pending() == [layer_cache_name(own[0]["digest"])]


# ----- clear-cache ----------------------------------------------------------

def _orphan():
    return SimpleNamespace(verbose=False, orphan=True, build_cache=False)


def test_the_sweep_finishes_pending_removals(builders, writer, capsys):
    own = _seed_image(builders, "gone:1")
    # A build step recorded the layer too. --orphan keeps what the index
    # pins; the removal asked for this one, and gets it.
    build_cache.record("hash", own[0]["digest"], "sha256:" + "d" * 64,
                       own[0]["size"])
    _remove_image("gone:1")
    writer.release()

    command_clear_cache(_orphan())

    assert not os.path.exists(_blob(own[0]))
    assert _pending() == []
    assert "Deleted 1 layer(s) of removed images" in capsys.readouterr().err


def test_clearing_everything_refuses_while_the_cache_is_in_use(
        builders, writer, capsys):
    own = _seed_image(builders, "kept:1")

    with pytest.raises(SystemExit) as exc:
        command_clear_cache(SimpleNamespace(
            verbose=False, orphan=False, build_cache=False))

    assert exc.value.code == 1
    assert os.path.isfile(_blob(own[0]))
    assert os.path.exists(manifest_cache_path("kept:1", HOST_ARCH))
    err = capsys.readouterr().err
    assert "using the download cache" in err and "build" in err


def test_clearing_everything_refuses_through_the_api_too(builders, writer):
    _seed_image(builders, "kept:1")
    with pytest.raises(BusyError):
        ProotDistro().clear_cache()
    assert len(ProotDistro().list_images()) == 1


# ----- writers wait out a collection ----------------------------------------

def test_a_writer_waits_for_a_collection_to_end(tmp_path, builders):
    # A collection holds the cache exclusively for a few unlinks; an
    # install starting then must not be refused for it.
    archive = _archive(tmp_path, builders)
    collection = CacheLock(exclusive=True, command="remove")
    assert collection.acquire()
    threading.Timer(0.5, collection.release).start()

    assert ProotDistro().install(archive, name="waited").name == "waited"
