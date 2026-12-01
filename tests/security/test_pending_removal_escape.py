# Containment tests for the records of pending layer removals.
#
# They live in BASE_CACHE_DIR/pending_removal, which on Termux sits under
# the $TERMUX_PREFIX bound read-write into every non-isolated container,
# so a guest chooses what stands there: a symlink for the directory, any
# name for a record, any type of entry under it. A record may only ever
# get a plain, unlisted blob in oci_layers deleted -- never a host file,
# never a file outside oci_layers, never a blob an image still lists --
# and nothing planted there may hang or crash a command.

import hashlib
import os
import shutil
from types import SimpleNamespace

import pytest

from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.remove import command_remove
from proot_distro.constants import (
    BASE_CACHE_DIR, LAYER_CACHE_DIR, PENDING_REMOVAL_DIR,
)
from proot_distro.helpers.docker.cache import (
    layer_cache_name, layer_cache_path, save_manifest_cache,
)
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA, canonical_json
from proot_distro.operations import layer_gc


HOST_ARCH = get_device_cpu_arch()


def _seed(builders, ref):
    digest, size, _diff = builders.seed_cached_layer(
        [{"name": f"etc/{ref}", "type": "file", "data": ref.encode()}]
    )
    config_bytes = canonical_json({"architecture": "amd64", "os": "linux"})
    manifest = {
        "schemaVersion": 2,
        "config": {
            "digest": "sha256:" + hashlib.sha256(config_bytes).hexdigest(),
            "size": len(config_bytes),
        },
        "layers": [{"digest": digest, "size": size,
                    "mediaType": OCI_LAYER_MEDIA}],
    }
    save_manifest_cache(ref, HOST_ARCH, manifest, ref.split(":")[0], {})
    return digest


def _unlisted_blob(builders, data=b"orphan"):
    digest, _size, _diff = builders.seed_cached_layer(
        [{"name": "x", "type": "file", "data": data}]
    )
    return digest


def _record(name):
    os.makedirs(PENDING_REMOVAL_DIR, exist_ok=True)
    open(os.path.join(PENDING_REMOVAL_DIR, name), "w").close()


def _remove_image(target):
    command_remove(SimpleNamespace(
        target=target, image=True, override_arch=None, verbose=False,
    ))


@pytest.fixture
def host_dir(tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    (host / "keepme").write_text("host content\n")
    return host


def test_a_symlinked_records_directory_is_neither_read_nor_written(
        builders, host_dir):
    # Records the guest wrote into a host directory it linked in: none
    # may be taken for a request, and a removal must not write into it.
    victim = _unlisted_blob(builders)
    (host_dir / layer_cache_name(victim)).write_text("")
    os.symlink(str(host_dir), PENDING_REMOVAL_DIR)
    before = sorted(os.listdir(str(host_dir)))
    _seed(builders, "gone:1")

    _remove_image("gone:1")
    layer_gc.collect(command="test")

    assert sorted(os.listdir(str(host_dir))) == before
    assert os.path.isfile(layer_cache_path(victim))
    assert os.path.islink(PENDING_REMOVAL_DIR)


def test_a_symlinked_records_directory_does_not_trigger_the_hook(host_dir):
    (host_dir / ("sha256_" + "a" * 64)).write_text("")
    os.symlink(str(host_dir), PENDING_REMOVAL_DIR)
    assert layer_gc.anything_pending() is False


def test_a_blob_that_is_a_symlink_to_a_host_file_is_left_alone(
        builders, tmp_path):
    secret = tmp_path / "host-secret"
    secret.write_text("host content\n")
    name = "sha256_" + "b" * 64
    os.symlink(str(secret), os.path.join(LAYER_CACHE_DIR, name))
    _record(name)

    result = layer_gc.collect(command="test")

    assert result.ran and result.deleted == 0
    assert secret.read_text() == "host content\n"
    assert os.path.islink(os.path.join(LAYER_CACHE_DIR, name))
    assert not os.path.exists(PENDING_REMOVAL_DIR)


@pytest.mark.parametrize("name", [
    "keep.me", "sha256_notHex", "sha256_abc.tmp", "_" + "c" * 64,
    "sha256:" + "c" * 64,
])
def test_a_record_that_names_no_layer_deletes_nothing(name):
    # Only names a layer digest maps to are requests; anything else in
    # oci_layers under such a name stays.
    target = os.path.join(LAYER_CACHE_DIR, name)
    with open(target, "w") as fh:
        fh.write("not a layer\n")
    _record(name)

    result = layer_gc.collect(command="test")

    assert result.ran and result.deleted == 0
    assert os.path.isfile(target)
    assert not os.path.exists(PENDING_REMOVAL_DIR)


def test_a_record_cannot_reach_outside_the_layer_cache(builders):
    # The record names the index; only oci_layers is ever looked in.
    index = os.path.join(BASE_CACHE_DIR, "build_cache_index.json")
    with open(index, "w") as fh:
        fh.write("{}\n")
    _record("build_cache_index.json")

    # A caller's own names get the same check as the records.
    layer_gc.collect(command="test", names=[
        "..", "../build_cache_index.json", "build_cache_index.json",
    ])

    assert os.path.isfile(index)
    assert os.path.isdir(LAYER_CACHE_DIR)


def test_a_record_for_a_listed_blob_does_not_delete_it(builders):
    digest = _seed(builders, "still:1")
    _record(layer_cache_name(digest))

    layer_gc.collect(command="test")

    assert os.path.isfile(layer_cache_path(digest))


@pytest.mark.parametrize("kind", ["fifo", "dir", "symlink"])
def test_a_record_of_another_type_neither_hangs_nor_stays(
        builders, tmp_path, kind):
    digest = _unlisted_blob(builders)
    name = layer_cache_name(digest)
    os.makedirs(PENDING_REMOVAL_DIR, exist_ok=True)
    path = os.path.join(PENDING_REMOVAL_DIR, name)
    if kind == "fifo":
        os.mkfifo(path)
    elif kind == "dir":
        os.mkdir(path)
    else:
        target = tmp_path / "host-file"
        target.write_text("host content\n")
        os.symlink(str(target), path)

    assert layer_gc.anything_pending()
    result = layer_gc.collect(command="test")

    # The name is the request, whatever stands under it.
    assert result.deleted == 1
    assert not os.path.exists(layer_cache_path(digest))
    assert not os.path.lexists(path)
    if kind == "symlink":
        assert (tmp_path / "host-file").read_text() == "host content\n"


def test_scheduling_does_not_write_through_a_planted_record(builders,
                                                            tmp_path):
    # A record name the guest left as a symlink to a host file: creating
    # the record must not open, truncate or write that file.
    digest = _seed(builders, "gone:1")
    target = tmp_path / "host-file"
    target.write_text("host content\n")
    os.makedirs(PENDING_REMOVAL_DIR, exist_ok=True)
    os.symlink(str(target), os.path.join(PENDING_REMOVAL_DIR,
                                         layer_cache_name(digest)))

    assert layer_gc.schedule([digest]) is True

    assert target.read_text() == "host content\n"


def test_a_malformed_digest_is_never_made_a_record(tmp_path):
    assert layer_gc.schedule(["../../escape:00", "sha256:../x", 5]) is True
    assert not os.path.exists(PENDING_REMOVAL_DIR)


def test_a_symlinked_layer_cache_is_not_unlinked_through(builders, tmp_path):
    digest = _unlisted_blob(builders)
    name = layer_cache_name(digest)
    host_layers = tmp_path / "host-layers"
    shutil.move(LAYER_CACHE_DIR, str(host_layers))
    os.symlink(str(host_layers), LAYER_CACHE_DIR)
    _record(name)
    try:
        result = layer_gc.collect(command="test")
    finally:
        os.unlink(LAYER_CACHE_DIR)
        shutil.move(str(host_layers), LAYER_CACHE_DIR)

    assert result.failed
    assert os.path.isfile(layer_cache_path(digest))
    # Kept for when the cache can be read again.
    assert os.listdir(PENDING_REMOVAL_DIR) == [name]
