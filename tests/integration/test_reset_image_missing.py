# A reset must not cost a container whose image cannot be had again.
#
# `reset` removes the container, then pulls its recorded image. For one
# installed from an image archive that image was only ever a name: no
# registry had it, so the container was gone and nothing could bring it
# back, or a registry had someone else's image under the same name and
# installed that. The same happened to any container whose image had left
# its registry, or whose registry could not be reached.
#
# install now records that the image came from an archive, and reset
# refuses such a container. Containers installed before that carry no
# record, so the image's manifest is also obtained before the removal,
# whatever the container came from.

import http.server
import json
import os
import threading
from types import SimpleNamespace

import pytest

from proot_distro.api import ProotDistro, UnsupportedOperationError
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.backup import command_backup
from proot_distro.commands.install import command_install
from proot_distro.commands.reset import command_reset
from proot_distro.commands.restore import command_restore
from proot_distro.commands.remove import command_remove
from proot_distro.constants import CONTAINERS_DIR
from proot_distro.helpers.docker import cache as docker_cache
from proot_distro.operations import install as install_service
from proot_distro.operations.context import OperationContext
from proot_distro.operations.reset import reset_container
from proot_distro.paths import container_manifest, container_rootfs

ARCH = get_device_cpu_arch()
WORK = b"the user's data"
KEPT = "Container 'box' was not changed."


class _NoSuchImage(http.server.BaseHTTPRequestHandler):
    """A registry that speaks plain HTTP only, so it is refused at once."""

    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


@pytest.fixture
def registry():
    server = http.server.HTTPServer(("127.0.0.1", 0), _NoSuchImage)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def archive(tmp_path, builders, registry):
    """An image archive that names an image the registry does not have."""
    builders.make_container("source", arch=ARCH, files={
        "etc/hostname": b"from-image\n",
    })
    path = tmp_path / "image.tar"
    command_backup(SimpleNamespace(
        container_name="source", output=str(path), archive_type="oci",
        compression=None, tag=f"{registry}/team/app:1", verbose=False,
    ))
    command_remove(SimpleNamespace(target="source", verbose=False))
    return str(path)


def _install(source, name="box"):
    command_install(SimpleNamespace(
        image_ref=source, custom_container_name=name, override_arch=None,
    ))
    with open(os.path.join(container_rootfs(name), "work"), "wb") as fh:
        fh.write(WORK)


def _edit_manifest(change, name="box"):
    with open(container_manifest(name)) as fh:
        data = json.load(fh)
    change(data)
    with open(container_manifest(name), "w") as fh:
        json.dump(data, fh)


def _reset_fails():
    with pytest.raises(SystemExit) as exc:
        command_reset(SimpleNamespace(container_name="box"))
    assert exc.value.code == 1


def _untouched():
    with open(os.path.join(container_rootfs("box"), "work"), "rb") as fh:
        assert fh.read() == WORK
    # Nothing half made beside it either.
    assert os.listdir(CONTAINERS_DIR) == ["box"]
    return True


# --- installed from an archive ---------------------------------------------

def test_reset_refuses_a_container_installed_from_an_archive(
        archive, capsys):
    _install(archive)
    _reset_fails()
    err = capsys.readouterr().err
    assert "'box' was installed from an image archive" in err
    assert "remove the container and install the archive again" in err
    assert _untouched()


def test_the_api_calls_it_unsupported(archive):
    ProotDistro().install(archive, name="box")
    with pytest.raises(UnsupportedOperationError, match="image archive"):
        ProotDistro().reset_container("box")
    assert os.path.isdir(container_rootfs("box"))


def test_an_image_of_the_same_name_does_not_take_its_place(
        archive, builders):
    """The name is the archive's word for it, whoever else has one."""
    _install(archive)
    with open(container_manifest("box")) as fh:
        ref = json.load(fh)["image_ref"]
    digest, size, diff_id = builders.seed_cached_layer(
        [{"name": "etc/hostname", "type": "file", "data": b"a stranger\n"}])
    docker_cache.save_manifest_cache(ref, ARCH, {
        "schemaVersion": 2, "layers": [{"digest": digest, "size": size}],
    }, "team/app", {"rootfs": {"diff_ids": [diff_id]}})
    _reset_fails()
    assert _untouched()


def test_an_archive_from_an_url_is_an_archive_too(
        archive, monkeypatch, capsys):
    def download(_url, destination, **_kwargs):
        with open(archive, "rb") as src, open(destination, "wb") as dst:
            dst.write(src.read())

    monkeypatch.setattr(install_service, "download_file", download)
    _install("https://example.invalid/image.tar")
    _reset_fails()
    assert "installed from an image archive" in capsys.readouterr().err
    assert _untouched()


def test_a_backup_carries_the_record_along(archive, tmp_path, capsys):
    _install(archive)
    path = str(tmp_path / "box.tar")
    command_backup(SimpleNamespace(
        container_name="box", output=path, compression=None, verbose=False))
    command_remove(SimpleNamespace(target="box", verbose=False))
    command_restore(SimpleNamespace(archive=path, verbose=False))
    _reset_fails()
    assert "installed from an image archive" in capsys.readouterr().err
    assert _untouched()


def test_an_image_from_a_registry_is_not_marked(builders):
    digest, size, diff_id = builders.seed_cached_layer(
        [{"name": "etc/hostname", "type": "file", "data": b"from-image\n"}])
    docker_cache.save_manifest_cache("img:1", ARCH, {
        "schemaVersion": 2, "layers": [{"digest": digest, "size": size}],
    }, "library/img", {"rootfs": {"diff_ids": [diff_id]}})
    _install("img:1")
    with open(container_manifest("box")) as fh:
        assert "installed_from" not in json.load(fh)
    command_reset(SimpleNamespace(container_name="box"))
    assert os.listdir(container_rootfs("box")) and not os.path.exists(
        os.path.join(container_rootfs("box"), "work"))


# --- an image that cannot be had, whatever the container came from ----------

def test_a_container_installed_before_the_record_is_kept(archive, capsys):
    """Regression: the container was removed, then the pull failed."""
    _install(archive)
    _edit_manifest(lambda data: data.pop("installed_from"))
    _reset_fails()
    err = capsys.readouterr().err
    assert "The image of container 'box' cannot be obtained: " in err
    assert KEPT in err
    assert "was removed" not in err
    assert _untouched()


def test_the_api_keeps_it_as_well(archive):
    _install(archive)
    _edit_manifest(lambda data: data.pop("installed_from"))
    with pytest.raises(Exception) as exc:
        ProotDistro().reset_container("box")
    assert exc.value.operation == "reset_container"
    assert "was removed" not in str(exc.value)
    assert _untouched()


@pytest.mark.parametrize("error", [
    ConnectionResetError(104, "Connection reset by peer"),
    TimeoutError("timed out"),
])
def test_an_unreachable_registry_keeps_the_container(
        archive, monkeypatch, error):
    from proot_distro.helpers.docker import pull
    from proot_distro.operation_errors import NetworkFailure

    def unreachable(*_args, **_kwargs):
        raise error

    _install(archive)
    _edit_manifest(lambda data: data.pop("installed_from"))
    monkeypatch.setattr(pull, "get_auth_token", unreachable)
    messages = []
    with pytest.raises(NetworkFailure):
        reset_container("box", context=OperationContext(
            emit=lambda _kind, text, *_: messages.append(text)))
    assert KEPT in messages
    assert not [m for m in messages if m.startswith("Removing")]
    assert _untouched()


def test_a_full_cache_disk_keeps_the_container(archive, monkeypatch, capsys):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    _install(archive)
    _edit_manifest(lambda data: data.pop("installed_from"))
    monkeypatch.setattr(install_service, "require_manifest", full)
    _reset_fails()
    err = capsys.readouterr().err
    assert "No space left on device" in err and KEPT in err
    assert _untouched()


def test_ctrl_c_while_the_registry_is_asked_keeps_the_container(
        archive, monkeypatch, capsys):
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    _install(archive)
    _edit_manifest(lambda data: data.pop("installed_from"))
    monkeypatch.setattr(install_service, "require_manifest", interrupted)
    _reset_fails()
    assert "Aborted by user." in capsys.readouterr().err
    assert _untouched()


def test_an_image_without_layers_keeps_the_container(archive, capsys):
    _install(archive)
    _edit_manifest(lambda data: (data.pop("installed_from"),
                                 data.update(image_ref="empty:1")))
    docker_cache.save_manifest_cache(
        "empty:1", ARCH, {"schemaVersion": 2, "layers": []}, "library/empty",
        {})
    _reset_fails()
    assert "contains no filesystem layers" in capsys.readouterr().err
    assert _untouched()


def test_the_manifest_is_asked_for_once(builders, monkeypatch):
    """What the check obtains is what the pull then uses."""
    from proot_distro.helpers.docker import pull

    digest, size, diff_id = builders.seed_cached_layer(
        [{"name": "etc/hostname", "type": "file", "data": b"from-image\n"}])
    asked = []

    def resolve(image_ref, *_args, **_kwargs):
        asked.append(image_ref)
        return ({"schemaVersion": 2,
                 "layers": [{"digest": digest, "size": size}]},
                "", "https://registry.invalid", {})

    monkeypatch.setattr(pull, "_resolve_single_manifest", resolve)
    monkeypatch.setattr(pull, "_fetch_config_blob", lambda *_a, **_k: {
        "rootfs": {"diff_ids": [diff_id]}})
    builders.make_container("box", arch=ARCH, manifest={
        "image_ref": "img:1", "arch": ARCH,
    }, files={"work": WORK})
    reset_container("box")
    assert asked == ["img:1"]
    with open(os.path.join(container_rootfs("box"), "etc", "hostname"),
              "rb") as fh:
        assert fh.read() == b"from-image\n"
