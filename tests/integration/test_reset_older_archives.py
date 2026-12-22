# A container that an older version installed from an image archive.
#
# Version 5.12.0 and older did not record that, and the name such a
# container has for its image is only what the archive called itself. If a
# registry had another image under that name, reset installed it.
#
# What those versions stored still tells: a pull adds the media type to
# the manifest (`_ct`), an archive's is stored as it was found. So is that
# of an image built on this device. The two look the same, and are reset
# only while the cache has the very image the container was made from.

import json
import os
from types import SimpleNamespace

import pytest

from _registry import CA_FILE, FakeRegistry
from proot_distro.api import ProotDistro, UnsupportedOperationError
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.install import command_install
from proot_distro.commands.reset import command_reset
from proot_distro.constants import CONTAINERS_DIR
from proot_distro.helpers.docker import transport
from proot_distro.helpers.docker.cache import (
    layer_cache_path, load_manifest_cache, manifest_cache_path,
    save_manifest_cache,
)
from proot_distro.helpers.docker.pull import is_registry_manifest
from proot_distro.helpers.oci_writer import (
    build_manifest_and_config, store_in_cache,
)
from proot_distro.operations import install as install_service
from proot_distro.operations import reset as reset_service
from proot_distro.operations.context import OperationContext
from proot_distro.paths import container_manifest, container_rootfs

ARCH = get_device_cpu_arch()
WORK = b"the user's data"
REFUSED = "container 'box' was not installed from an OCI registry"


@pytest.fixture
def registry(monkeypatch):
    """A registry with another image under the archive's name."""
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    # Made at import with the trust store of that time (Python 3.12+).
    monkeypatch.setattr(transport, "_verified_opener",
                        transport._build_opener(False))
    reg = FakeRegistry()
    reg.public.add("team/app")
    reg.add_image("team/app", "1", _hostname(b"a stranger\n"),
                  {"os": "linux", "config": {}})
    yield reg
    reg.close()


@pytest.fixture
def ref(registry):
    return f"{registry.host()}/team/app:1"


def _hostname(data):
    return [{"name": "etc", "type": "dir"},
            {"name": "etc/hostname", "type": "file", "data": data}]


def _install(source):
    command_install(SimpleNamespace(
        image_ref=source, custom_container_name="box", override_arch=None,
    ))
    with open(os.path.join(container_rootfs("box"), "work"), "wb") as fh:
        fh.write(WORK)


def _stored():
    with open(container_manifest("box")) as fh:
        return json.load(fh)


def _make_older(**changes):
    """Take out what version 5.12.0 did not write."""
    data = _stored()
    del data["installed_from"]
    data.update(changes)
    with open(container_manifest("box"), "w") as fh:
        json.dump(data, fh)


def _archive(tmp_path, builders, image_ref):
    path = str(tmp_path / "image.tar")
    builders.make_oci_archive(path, [_hostname(b"from the archive\n")],
                              arch=ARCH, image_ref=image_ref)
    return path


def _build(builders, image_ref, content=b"built here\n"):
    """Store an image the way `build` does."""
    digest, size, diff_id = builders.seed_cached_layer(_hostname(content))
    manifest, config = build_manifest_and_config(
        {"config": {}}, [{"digest": digest, "size": size,
                          "diff_id": diff_id}], ARCH)
    store_in_cache(image_ref, ARCH, manifest, config)


def _reset():
    command_reset(SimpleNamespace(container_name="box"))


def _refused(capsys, text=REFUSED):
    with pytest.raises(SystemExit) as exc:
        _reset()
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert err.count(text) == 1
    assert "unable to discover custom rootfs archives" in err
    assert "Reinstall the container manually" in err
    with open(os.path.join(container_rootfs("box"), "work"), "rb") as fh:
        assert fh.read() == WORK
    assert os.listdir(CONTAINERS_DIR) == ["box"]
    return True


def _hostname_in_box():
    with open(os.path.join(container_rootfs("box"), "etc", "hostname"),
              "rb") as fh:
        return fh.read()


# --- from an archive --------------------------------------------------------

def test_a_registry_image_of_the_same_name_is_not_installed(
        tmp_path, builders, registry, ref, capsys):
    """Regression: the registry's image took the container's place."""
    _install(_archive(tmp_path, builders, ref))
    _make_older()
    assert _refused(capsys)
    # It is not a matter of what the registry says: it is not asked.
    assert registry.seen() == []


def test_nor_is_one_that_is_in_the_cache(
        tmp_path, builders, registry, ref, capsys):
    _install(_archive(tmp_path, builders, ref))
    _make_older()
    ProotDistro().install(ref, name="other")
    ProotDistro().remove_container("other")
    assert load_manifest_cache(ref, ARCH)[0] is not None
    assert _refused(capsys)


def test_the_api_calls_it_unsupported(tmp_path, builders, ref):
    _install(_archive(tmp_path, builders, ref))
    _make_older()
    with pytest.raises(UnsupportedOperationError, match="Reinstall the"):
        ProotDistro().reset_container("box")
    assert _hostname_in_box() == b"from the archive\n"


@pytest.mark.parametrize("recorded", [
    "",                                     # the archive had no name
    "https://example.invalid/image.tar",    # nor had one from an URL
])
def test_without_a_name_it_can_only_be_an_archive(
        tmp_path, builders, recorded, capsys):
    """Regression: "has no OCI manifest", though it has one."""
    _install(_archive(tmp_path, builders, ""))
    _make_older(image_ref=recorded)
    assert _refused(capsys, "container 'box' was installed from an archive")


# --- from a registry --------------------------------------------------------

@pytest.mark.parametrize("pinned", [False, True])
def test_a_pull_leaves_the_trace_reset_goes_by(
        registry, ref, pinned, capsys):
    if pinned:
        digest = next(name for repo, name in registry.manifests
                      if name.startswith("sha256:"))
        ref = f"{ref}@{digest}"
    _install(ref)
    assert is_registry_manifest(_stored()["manifest"])
    _make_older()
    # A newer image under the tag is what a reset is expected to install.
    if not pinned:
        registry.add_image("team/app", "1", _hostname(b"newer\n"),
                           {"os": "linux", "config": {}})
        os.unlink(manifest_cache_path(ref, ARCH))
    _reset()
    assert _hostname_in_box() == (b"a stranger\n" if pinned else b"newer\n")
    assert not os.path.exists(os.path.join(container_rootfs("box"), "work"))
    assert _stored()["installed_from"] == "image"


# --- from an image built on this device -------------------------------------

def test_a_built_image_still_in_the_cache_is_installed_again(
        builders, registry, ref):
    _build(builders, ref)
    _install(ref)
    assert not is_registry_manifest(_stored()["manifest"])
    _make_older()
    _reset()
    assert _hostname_in_box() == b"built here\n"
    assert not os.path.exists(os.path.join(container_rootfs("box"), "work"))
    assert registry.seen() == []


@pytest.mark.parametrize("removed", [True, False])
def test_a_built_image_that_is_gone_or_another_one_is_not(
        builders, registry, ref, removed, capsys):
    _build(builders, ref)
    _install(ref)
    _make_older()
    if removed:
        os.unlink(manifest_cache_path(ref, ARCH))
    else:
        _build(builders, ref, b"built again\n")
    assert _refused(capsys)
    assert registry.seen() == []


def test_an_image_with_a_missing_layer_is_gone_as_well(
        builders, registry, ref, capsys):
    """Regression: the container was lost, no registry had the layer."""
    _build(builders, ref)
    _install(ref)
    _make_older()
    os.unlink(layer_cache_path(_stored()["manifest"]["layers"][0]["digest"]))
    assert _refused(capsys)
    assert registry.seen() == []


def test_what_install_recorded_lets_a_new_build_in(builders, ref):
    """Only a container without the record is held to the same image."""
    _build(builders, ref)
    _install(ref)
    _build(builders, ref, b"built again\n")
    _reset()
    assert _hostname_in_box() == b"built again\n"


# --- while the cache changes ------------------------------------------------

def test_an_image_removed_after_the_check_is_missed_in_time(
        builders, registry, ref, monkeypatch, capsys):
    """`remove --image` can come between reset's check and the lock."""
    _build(builders, ref)
    _install(ref)
    _make_older()
    real = reset_service.install_container

    def install(*args, **kwargs):
        os.unlink(manifest_cache_path(ref, ARCH))
        return real(*args, **kwargs)

    monkeypatch.setattr(reset_service, "install_container", install)
    assert _refused(capsys)
    assert registry.seen() == []


@pytest.mark.parametrize("older", [True, False])
def test_the_image_checked_is_the_image_installed(
        builders, registry, ref, older, monkeypatch):
    """Whatever the cache has under the name once the old one is gone."""
    _build(builders, ref)
    _install(ref)
    if older:
        _make_older()
    real = install_service.clear_container

    def clear(*args, **kwargs):
        real(*args, **kwargs)
        save_manifest_cache(ref, ARCH, {
            "schemaVersion": 2, "_ct": "", "layers": [
                {"digest": "sha256:" + "5" * 64, "size": 1}],
        }, "team/app", {})

    monkeypatch.setattr(install_service, "clear_container", clear)
    reset_service.reset_container("box", context=OperationContext())
    assert _hostname_in_box() == b"built here\n"
    assert registry.seen() == []
