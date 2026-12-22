# Reset of a container made from an image that was built on this device.
#
# The name of such an image is the user's choice, and it belongs to the
# image only here. Once the image had left the cache (`clear-cache`,
# `remove --image`), reset asked the registry for that name, removed the
# container and installed whatever the registry had: for `myapp` that is
# someone else's repository on Docker Hub.
#
# Now a build in the cache will do, a later one included. A registry's
# image has to be the one the container was made from, as it is when the
# user has pushed it.

import json
import os

import pytest

from _registry import CA_FILE, FakeRegistry
from proot_distro.api import (
    ProotDistro, ProotDistroError, UnsupportedOperationError,
)
from proot_distro.arch import get_device_cpu_arch
from proot_distro.cli import main
from proot_distro.constants import CONTAINERS_DIR, PROGRAM_NAME
from proot_distro.helpers.docker import pull, transport
from proot_distro.helpers.docker.cache import (
    layer_cache_path, load_manifest_cache, save_manifest_cache,
)
from proot_distro.operation_errors import NetworkFailure
from proot_distro.operations.context import OperationContext
from proot_distro.operations.reset import reset_container
from proot_distro.paths import container_manifest, container_rootfs

ARCH = get_device_cpu_arch()
OTHER_ARCH = "aarch64" if ARCH != "aarch64" else "x86_64"
WORK = b"the user's data"
GONE = "was built locally and is no longer in the cache"
STRANGER = "the registry has a different image under that name"


@pytest.fixture
def cli(monkeypatch):
    """Run a command line; return its exit status."""
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/bin/true")

    def run(*arguments):
        monkeypatch.setattr("sys.argv", [PROGRAM_NAME, *arguments])
        try:
            main()
        except SystemExit as exc:
            return exc.code or 0
        return 0
    return run


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    # Made at import with the trust store of that time (Python 3.12+).
    monkeypatch.setattr(transport, "_verified_opener",
                        transport._build_opener(False))
    reg = FakeRegistry()
    reg.public.add("team/app")
    yield reg
    reg.close()


@pytest.fixture
def ref(registry):
    return f"{registry.host()}/team/app:1"


@pytest.fixture
def build(cli, tmp_path, ref):
    """Build the image for real, with *content* as its /etc/hostname."""
    def run(content, *options):
        context = tmp_path / "context"
        (context / "etc").mkdir(parents=True, exist_ok=True)
        (context / "etc" / "hostname").write_bytes(content)
        (context / "Dockerfile").write_text(
            'FROM scratch\nCOPY etc /etc\nCMD ["/bin/sh"]\n')
        assert cli("build", "-t", ref, *options, str(context)) == 0
    return run


@pytest.fixture
def box(build, cli):
    """A container made from the built image, with the user's work in it."""
    build(b"built here\n", "--install-as", "box")
    with open(os.path.join(container_rootfs("box"), "work"), "wb") as fh:
        fh.write(WORK)
    return "box"


def _publish_a_stranger(registry):
    registry.add_image("team/app", "1", [
        {"name": "etc", "type": "dir"},
        {"name": "etc/hostname", "type": "file", "data": b"a stranger\n"},
    ], {"os": "linux", "config": {}})


def _hostname():
    with open(os.path.join(container_rootfs("box"), "etc", "hostname"),
              "rb") as fh:
        return fh.read()


def _untouched():
    with open(os.path.join(container_rootfs("box"), "work"), "rb") as fh:
        assert fh.read() == WORK
    assert _hostname() == b"built here\n"
    assert os.listdir(CONTAINERS_DIR) == ["box"]
    return True


def _was_reset():
    assert not os.path.exists(os.path.join(container_rootfs("box"), "work"))
    return True


def _edit_manifest(change):
    with open(container_manifest("box")) as fh:
        data = json.load(fh)
    change(data)
    with open(container_manifest("box"), "w") as fh:
        json.dump(data, fh)


# --- the registry has another image -----------------------------------------

@pytest.mark.parametrize("lost_by", ["clear-cache", "remove --image"])
def test_a_registry_image_of_the_same_name_is_not_installed(
        box, cli, registry, ref, lost_by, capsys):
    """Regression: a stranger's image took the container's place."""
    _publish_a_stranger(registry)
    command = lost_by.split()
    assert cli(*command, *([ref] if len(command) > 1 else [])) == 0
    capsys.readouterr()

    assert cli("reset", box) == 1
    err = capsys.readouterr().err
    assert err.count(GONE) == 1 and STRANGER in err
    assert f"'{PROGRAM_NAME} build -t {ref} PATH'" in err
    assert _untouched()
    # Nor does it stay in the cache, where the name would stand for it.
    assert load_manifest_cache(ref, ARCH)[0] is None


def test_nor_is_one_that_is_in_the_cache(box, cli, registry, ref, capsys):
    _publish_a_stranger(registry)
    assert cli("clear-cache") == 0
    assert cli("install", "--name", "other", ref) == 0
    assert cli("remove", "other") == 0
    asked = len(registry.seen())
    capsys.readouterr()
    assert cli("reset", box) == 1
    assert STRANGER in capsys.readouterr().err
    assert len(registry.seen()) == asked
    assert _untouched()


def test_the_api_calls_it_unsupported(box, cli, registry):
    _publish_a_stranger(registry)
    assert cli("clear-cache") == 0
    with pytest.raises(UnsupportedOperationError, match=STRANGER):
        ProotDistro().reset_container(box)
    assert _untouched()


def test_what_the_refusal_says_to_do_works(box, build, cli, registry, capsys):
    _publish_a_stranger(registry)
    assert cli("clear-cache") == 0
    assert cli("reset", box) == 1
    build(b"built again\n")
    assert cli("reset", box) == 0
    assert _was_reset() and _hostname() == b"built again\n"


# --- the registry has the same image ----------------------------------------

@pytest.mark.parametrize("cached", [False, True])
def test_the_image_the_user_pushed_is_installed_again(
        box, cli, registry, ref, monkeypatch, cached):
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    assert cli("push", ref) == 0
    assert cli("clear-cache") == 0
    if cached:
        assert cli("install", "--name", "other", ref) == 0
        assert cli("remove", "other") == 0
    assert cli("reset", box) == 0
    assert _was_reset() and _hostname() == b"built here\n"
    # From now on it is an image from a registry, and is reset like one.
    _publish_a_stranger(registry)
    assert cli("clear-cache") == 0
    assert cli("reset", box) == 0
    assert _hostname() == b"a stranger\n"


# --- the registry has nothing, or does not answer ---------------------------

def test_an_image_the_registry_does_not_have(box, cli, ref, capsys):
    assert cli("clear-cache") == 0
    capsys.readouterr()
    assert cli("reset", box) == 1
    err = capsys.readouterr().err
    assert "The image of container 'box' cannot be obtained: " in err
    assert "Container 'box' was not changed." in err
    assert err.count(GONE) == 1
    assert f"'{PROGRAM_NAME} build -t {ref} PATH'" in err
    assert _untouched()


def test_an_unreachable_registry_keeps_the_kind_of_the_error(
        box, cli, monkeypatch):
    def unreachable(*_args, **_kwargs):
        raise TimeoutError("timed out")

    assert cli("clear-cache") == 0
    monkeypatch.setattr(pull, "get_auth_token", unreachable)
    with pytest.raises(NetworkFailure) as exc:
        reset_container(box, context=OperationContext())
    assert GONE in exc.value.recovery
    assert _untouched()


def test_an_api_caller_is_told_to_build_it_again(box, cli, ref):
    assert cli("clear-cache") == 0
    with pytest.raises(ProotDistroError, match=GONE) as exc:
        ProotDistro().reset_container(box)
    assert f"'{PROGRAM_NAME} build -t {ref} PATH'" in str(exc.value)
    assert _untouched()


def test_the_command_names_the_architecture_of_another_device(
        build, cli, ref, capsys):
    build(b"built here\n", "--architecture", OTHER_ARCH,
          "--install-as", "box")
    assert cli("clear-cache") == 0
    capsys.readouterr()
    assert cli("reset", "box") == 1
    assert (f"'{PROGRAM_NAME} build --architecture {OTHER_ARCH} -t {ref} "
            f"PATH'") in capsys.readouterr().err


# --- the cache --------------------------------------------------------------

def test_a_later_build_is_installed_without_the_registry(
        box, build, cli, registry):
    build(b"built again\n")
    assert cli("reset", box) == 0
    assert _was_reset() and _hostname() == b"built again\n"
    assert registry.seen() == []


def test_a_build_whose_layer_is_missing_keeps_the_container(
        box, cli, registry, ref, capsys):
    """No registry could supply it once the container is gone."""
    manifest = load_manifest_cache(ref, ARCH)[0]
    os.unlink(layer_cache_path(manifest["layers"][0]["digest"]))
    capsys.readouterr()
    assert cli("reset", box) == 1
    assert GONE in capsys.readouterr().err
    assert registry.seen() == []
    assert _untouched()


@pytest.mark.parametrize("broken", [
    5, "_ct", [], {}, {"layers": 5}, {"layers": [5]}, {"_ct": ""},
    {"_ct": "", "layers": [{"digest": 5}]},
])
def test_a_broken_cache_entry_keeps_the_container(
        box, cli, ref, broken, capsys):
    save_manifest_cache(ref, ARCH, broken, "team/app", {})
    capsys.readouterr()
    assert cli("reset", box) == 1
    assert GONE in capsys.readouterr().err
    assert _untouched()


@pytest.mark.parametrize("change", [
    lambda data: data["manifest"].update(config=5),
    lambda data: data["manifest"].update(config={"digest": "nonsense"}),
    lambda data: data["manifest"].update(layers=[5]),
    lambda data: data["manifest"].update(layers="nonsense"),
])
def test_a_broken_record_matches_no_registry_image(
        box, cli, registry, change, capsys):
    """The guest can rewrite manifest.json; it cannot make them equal."""
    _publish_a_stranger(registry)
    assert cli("clear-cache") == 0
    _edit_manifest(change)
    capsys.readouterr()
    assert cli("reset", box) == 1
    assert STRANGER in capsys.readouterr().err
    assert _untouched()


def test_a_pinned_name_is_still_held_to_its_digest(
        box, cli, registry, ref, capsys):
    """A build cannot make one, so the cache is not taken at its word."""
    manifest, _repo, config = load_manifest_cache(ref, ARCH)
    pinned = f"{ref}@sha256:{'5' * 64}"
    save_manifest_cache(pinned, ARCH, manifest, "team/app", config)
    _edit_manifest(lambda data: data.update(image_ref=pinned))
    capsys.readouterr()
    assert cli("reset", box) == 1
    assert "cannot be obtained" in capsys.readouterr().err
    assert _untouched()
