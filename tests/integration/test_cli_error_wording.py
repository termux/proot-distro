# The commands refuse in the words, and in the form, they always have.
#
# A refusal of the request -- a path that escapes the container, an
# archive path that is a directory, an empty output path, a cache that
# cannot be read -- is printed as "Error: ...", and what went wrong partway
# through the work as "[!] ...". The services raise both as
# OperationFailure, and the command adapters of copy, sync, restore, backup
# and `remove --image` printed every failure the service had not reported
# as "[!]", while `clear-cache` printed its "Finished with errors" as
# "Error:". `push` and `build --install-as` lost the hint that names the
# next command, and `remove` and `rename` the full stop of their messages.

import errno
import hashlib
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

import _builders as builders
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.backup import command_backup
from proot_distro.commands.build import command_build
from proot_distro.commands.clear_cache import command_clear_cache
from proot_distro.commands.copy import command_copy
from proot_distro.commands.push import command_push
from proot_distro.commands.remove import command_remove
from proot_distro.commands.rename import command_rename
from proot_distro.commands.restore import command_restore
from proot_distro.commands.sync import command_sync
from proot_distro.constants import CONTAINERS_DIR, PROGRAM_NAME
from proot_distro.helpers.docker import cache
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA, canonical_json
from proot_distro.operation_errors import OperationFailure
from proot_distro.operations import build as build_service
from proot_distro.operations import cache as cache_service
from proot_distro.operations import containers as containers_service
from proot_distro.operations import images as images_service
from proot_distro.operations import install as install_service
from proot_distro.operations.context import OperationContext
from proot_distro.paths import installed_container_names

FINISHED_WITH_ERRORS = (
    "Finished with errors. Some files probably were not deleted."
)


def _exits(command, capsys, **args):
    """Run *command*, which must exit 1, and return what it printed."""
    with pytest.raises(SystemExit) as exc:
        command(SimpleNamespace(**args))
    assert exc.value.code == 1
    return capsys.readouterr().err


def _refused(err, text):
    """*text* was printed once, as a refusal."""
    assert f"Error: {text}" in err
    assert err.count(text) == 1
    assert "[!]" not in err


def _seed_image(ref):
    """Cache one image with a single layer."""
    digest, size, _diff = builders.seed_cached_layer(
        [{"name": "etc/x", "type": "file", "data": b"payload"}]
    )
    config = {"architecture": "amd64", "os": "linux", "config": {}}
    config_bytes = canonical_json(config)
    manifest = {
        "schemaVersion": 2,
        "config": {
            "digest": "sha256:" + hashlib.sha256(config_bytes).hexdigest(),
            "size": len(config_bytes),
        },
        "layers": [{"digest": digest, "size": size,
                    "mediaType": OCI_LAYER_MEDIA}],
    }
    cache.save_manifest_cache(ref, "x86_64", manifest, ref.split(":")[0],
                              config)


def _build_args(tmp_path, **over):
    ctx = tmp_path / "ctx"
    ctx.mkdir(exist_ok=True)
    (ctx / "data").write_text("data")
    (ctx / "Dockerfile").write_text("FROM scratch\nCOPY data /data\n")
    args = dict(
        path=str(ctx), dockerfile=None, tags=["wording:1"], build_args=[],
        override_arch=None, target_stage=None, emulator=None, outputs=[],
        install_as=None, no_cache=False, verbose=False, quiet=True,
    )
    args.update(over)
    return args


def _denied(*_args, **_kwargs):
    raise PermissionError(errno.EACCES, "Permission denied")


# --- hints and full stops --------------------------------------------------

def test_push_of_an_image_not_in_the_cache_says_to_build_it(capsys):
    """Regression: the hint naming `build -t` was lost."""
    err = _exits(command_push, capsys, image_ref="wording/uncached:1",
                 override_arch=None, quiet=False, allow_insecure=False,
                 verbose=False)
    _refused(err, (
        f"No image found in local cache for 'wording/uncached:1' "
        f"({get_device_cpu_arch()}). Build it first with: "
        f"{PROGRAM_NAME} build -t wording/uncached:1"
    ))


def test_build_install_as_a_taken_name_says_how_to_free_it(
        tmp_path, capsys):
    """Regression: the hint naming `remove` and `reset` was lost."""
    builders.make_container("taken")
    err = _exits(command_build, capsys,
                 **_build_args(tmp_path, install_as="taken"))
    _refused(err, (
        f"container 'taken' defined by --install-as already exists. Use "
        f"'{PROGRAM_NAME} remove taken' first or '{PROGRAM_NAME} reset "
        f"taken' to rebuild."
    ))
    # Refused before the build, by the build: its message says it all.
    assert "Start shell:" not in err


def test_remove_of_a_container_not_installed_ends_its_sentence(capsys):
    """Regression: the message lost its full stop."""
    err = _exits(command_remove, capsys, target="ghost", verbose=False)
    _refused(err, "container 'ghost' is not installed.\n")


def test_rename_refusals_end_their_sentences(capsys):
    """Regression: both messages lost their full stop."""
    builders.make_container("first")
    builders.make_container("second")
    err = _exits(command_rename, capsys, orig_name="ghost",
                 new_name="ghost2")
    _refused(err, "container 'ghost' is not installed.\n")
    err = _exits(command_rename, capsys, orig_name="first",
                 new_name="second")
    _refused(err, "container 'second' already exists.\n")


def _refuse_the_rename(monkeypatch):
    """Have rename(2) of containers/first refuse, as EACCES does."""
    real_rename = os.rename

    def rename(src, dst, *args, **kwargs):
        if (src, dst) == ("first", "moved"):
            raise PermissionError(errno.EACCES, "Permission denied")
        return real_rename(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "rename", rename)


def test_rename_that_failed_under_way_is_reported_by_the_service(
        monkeypatch):
    """Regression: the command chose the form by the message's wording.

    It printed a failure as "[!]" when the message began with "Failed"
    and as a refusal otherwise. The service now says a rename that was
    under way and failed itself, and marks it, as the other services
    do with what fails partway through their work.
    """
    builders.make_container("first")
    _refuse_the_rename(monkeypatch)
    events = []
    context = OperationContext(
        emit=lambda kind, message, _phase, _resource: events.append(
            (kind, message)
        ),
    )
    with pytest.raises(OperationFailure) as exc:
        containers_service.rename_container("first", "moved",
                                            context=context)
    message = "Failed to rename container: [Errno 13] Permission denied"
    assert str(exc.value) == message
    assert getattr(exc.value, "reported", False)
    assert events[-1] == ("error", message)


def test_rename_that_failed_under_way_says_so_once_as_before(
        capsys, monkeypatch):
    builders.make_container("first")
    _refuse_the_rename(monkeypatch)
    err = _exits(command_rename, capsys, orig_name="first", new_name="moved")
    assert "[!] Failed to rename container: [Errno 13] Permission denied" in err
    assert err.count("Failed to rename container") == 1
    assert "Error:" not in err


def test_rename_onto_an_unusable_entry_is_refused_as_an_error(
        tmp_path, capsys):
    """The entry under the new name is a link the walk will not follow."""
    builders.make_container("first")
    os.symlink(str(tmp_path), os.path.join(CONTAINERS_DIR, "planted"))
    err = _exits(command_rename, capsys, orig_name="first",
                 new_name="planted")
    assert "Error: the storage of container 'planted' is not usable" in err
    assert "[!]" not in err


# --- refusals are "Error: ..." ---------------------------------------------

@pytest.mark.parametrize("source,destination,recursive,text", [
    ("box:/../outside", "box:/data", False,
     "destination path escapes the container directory."),
    ("box:/data/a", "box:/data/a", False,
     "'box:/data/a' and 'box:/data/a' are the same file."),
    ("box:/data", "box:/data/inner", True,
     "cannot copy 'box:/data' into itself: 'box:/data/inner' is inside it."),
])
def test_copy_refusals_are_errors(capsys, source, destination, recursive,
                                  text):
    """Regression: a refused path was printed as a failed copy ("[!]")."""
    builders.make_container("box", files={"data/a": b"a"})
    err = _exits(command_copy, capsys, source=source,
                 destination=destination, recursive=recursive, move=False,
                 verbose=False)
    _refused(err, text)


@pytest.mark.parametrize("source,destination,delete,text", [
    ("box:/../outside", "box:/data", False,
     "destination path escapes the container directory."),
    ("box:/data/inner", "box:/data", True,
     "cannot sync 'box:/data/inner' into 'box:/data' with '--delete': the "
     "source is inside the destination and would be deleted as an "
     "orphan."),
])
def test_sync_refusals_are_errors(capsys, source, destination, delete, text):
    """Regression: a refused path was printed as a failed sync ("[!]")."""
    builders.make_container("box", files={"data/inner/a": b"a"})
    err = _exits(command_sync, capsys, source=source,
                 destination=destination, checksum=False, delete=delete,
                 verbose=False)
    _refused(err, text)


def test_restore_of_a_directory_is_refused_as_an_error(tmp_path, capsys):
    """Regression: printed as a failed restore ("[!]")."""
    err = _exits(command_restore, capsys, archive=str(tmp_path))
    _refused(err, f"path '{tmp_path}' is a directory.")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_restore_of_an_unreadable_file_is_refused_as_an_error(
        tmp_path, capsys):
    """Regression: printed as a failed restore ("[!]")."""
    archive = tmp_path / "box.tar.gz"
    archive.write_bytes(b"x")
    archive.chmod(0)
    try:
        err = _exits(command_restore, capsys, archive=str(archive))
    finally:
        archive.chmod(0o600)
    _refused(err, f"file '{archive}' is not readable.")


@pytest.mark.parametrize("name,output,text", [
    ("box", "", "output file path cannot be empty."),
    ("bad name", "out.tar", "container name 'bad name' is not valid."),
])
def test_backup_refusals_are_errors(tmp_path, capsys, name, output, text):
    """Regression: printed as a failed backup ("[!]")."""
    builders.make_container("box")
    err = _exits(command_backup, capsys, container_name=name,
                 output=str(tmp_path / output) if output else output,
                 compression=None, verbose=False)
    _refused(err, text)


def test_remove_image_with_an_unreadable_cache_is_refused_as_an_error(
        capsys, monkeypatch):
    """Regression: printed as a failed removal ("[!]")."""
    _seed_image("victim:latest")
    monkeypatch.setattr(images_service, "open_manifest_cache_dir", _denied)
    err = _exits(command_remove, capsys, target="victim:latest", image=True,
                 override_arch=None, verbose=False)
    _refused(err, "cannot read the manifest cache: Permission denied")


def test_build_with_an_unreadable_dockerfile_is_refused_as_an_error(
        tmp_path, capsys, monkeypatch):
    """Regression: printed as a failed build ("[!]")."""
    monkeypatch.setattr(build_service, "_read_dockerfile", _denied)
    err = _exits(command_build, capsys, **_build_args(tmp_path))
    _refused(err, "cannot read Dockerfile: Permission denied")


def test_build_install_as_an_unusable_entry_is_refused_as_an_error(
        tmp_path, capsys):
    """Regression: printed as a failed build ("[!]").

    The entry under the name is a link to a host directory, which the
    walk to it refuses to follow.
    """
    os.symlink(str(tmp_path), os.path.join(CONTAINERS_DIR, "planted"))
    err = _exits(command_build, capsys,
                 **_build_args(tmp_path, install_as="planted"))
    assert "Error: the storage of container 'planted' is not usable" in err
    assert "[!]" not in err


# --- build: its failures are "[!] ...", the install step's refusals not ----

def _before_the_install_step(monkeypatch, change):
    """Run *change(name)* once the image is built, before it is installed."""
    real_install = build_service.install_container

    def install(image_ref, *, name, **kwargs):
        change(name)
        return real_install(image_ref, name=name, **kwargs)

    monkeypatch.setattr(build_service, "install_container", install)


def test_build_install_as_an_entry_replaced_after_the_check_is_an_error(
        tmp_path, capsys, monkeypatch):
    """Regression: the install step's refusal was printed as a failed
    build ("[!]").

    The build checks the --install-as name before it starts. The entry
    is replaced by a link to a host directory before the install step,
    which refuses to follow it, as `install` does.
    """
    _before_the_install_step(monkeypatch, lambda name: os.symlink(
        str(tmp_path), os.path.join(CONTAINERS_DIR, name),
    ))
    err = _exits(command_build, capsys,
                 **_build_args(tmp_path, install_as="raced"))
    assert "Error: the storage of container 'raced' is not usable" in err
    assert err.count("is not usable") == 1
    assert "[!]" not in err


def test_build_install_as_a_name_taken_during_the_build_is_refused_as_install(
        tmp_path, capsys, monkeypatch):
    """Regression: printed without the hints `install` gives with it.

    A container is installed under the --install-as name after the
    build checked the name and before its install step, which refuses
    it as `install` does. Master printed install's refusal and hints;
    its message named install's `--name NAME`, which `build` does not
    have, and it now names `--install-as NAME`.
    """
    _before_the_install_step(monkeypatch, builders.make_container)
    err = _exits(command_build, capsys,
                 **_build_args(tmp_path, install_as="raced"))
    _refused(err, (
        "container 'raced' already exists. Specify a different name with "
        "'--install-as NAME'."
    ))
    for hint in (
        f"Start shell: {PROGRAM_NAME} login raced\n",
        f"Reinstall:   {PROGRAM_NAME} reset raced\n",
        f"Uninstall:   {PROGRAM_NAME} remove raced\n",
    ):
        assert hint in err
    assert "--name" not in err
    # The container that took the name is left as it is.
    assert installed_container_names() == ["raced"]


def test_build_install_as_with_its_staging_replaced_is_an_error(
        tmp_path, capsys, monkeypatch):
    """Regression: printed as a failed build ("[!]").

    The directory the container is built in is replaced before the
    final rename, which the install step refuses, as `install` does.
    """
    real_setup = install_service.setup_fake_sysdata
    moved = []

    def replace_the_staging(rootfs_path, *args, **kwargs):
        result = real_setup(rootfs_path, *args, **kwargs)
        staging = os.path.dirname(rootfs_path)
        os.rename(staging, staging + ".moved")
        moved.append(staging + ".moved")
        os.mkdir(staging)
        return result

    monkeypatch.setattr(install_service, "setup_fake_sysdata",
                        replace_the_staging)
    try:
        err = _exits(command_build, capsys,
                     **_build_args(tmp_path, install_as="raced"))
    finally:
        for path in moved:
            shutil.rmtree(path)
    assert moved, "the staging directory was never replaced"
    _refused(err, (
        "the directory container 'raced' was being built in was "
        "replaced; nothing was installed."
    ))


def _breaking_copy(tmp_path):
    args = _build_args(tmp_path)
    Path(args["path"], "Dockerfile").write_text(
        "FROM scratch\nCOPY missing /missing\n"
    )
    return args


def test_a_failed_build_is_reported_by_the_service(tmp_path):
    """Regression: the service left its failures to the command.

    Which printed every failure that reached it as a failed build, the
    install step's refusals with them. The service now says what fails
    once the build is under way itself, and marks it.
    """
    events = []
    context = OperationContext(
        emit=lambda kind, message, _phase, _resource: events.append(
            (kind, message)
        ),
    )
    with pytest.raises(OperationFailure) as exc:
        build_service.build_image(
            _breaking_copy(tmp_path)["path"], tags=["wording:1"],
            context=context,
        )
    assert str(exc.value).startswith("Build failed: ")
    assert getattr(exc.value, "reported", False)
    assert ("error", str(exc.value)) in events


def test_a_failed_build_is_said_once_as_before(tmp_path, capsys):
    err = _exits(command_build, capsys, **_breaking_copy(tmp_path))
    assert "[!] Build failed: " in err
    assert err.count("Build failed") == 1
    assert "Error:" not in err


def test_an_output_that_cannot_be_written_is_said_once_as_before(
        tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(build_service, "write_oci_archive", _denied)
    out = tmp_path / "image.oci.tar"
    err = _exits(command_build, capsys,
                 **_build_args(tmp_path, outputs=[str(out)]))
    assert f"[!] Cannot write '{out}': Permission denied" in err
    assert err.count("Cannot write") == 1
    assert "Error:" not in err


# --- what fails during the work is "[!] ..." -------------------------------

def _failed_partway(err):
    """The removal ran, and said once that some of it did not go."""
    assert f"[!] {FINISHED_WITH_ERRORS}" in err
    assert err.count(FINISHED_WITH_ERRORS) == 1
    assert "Error:" not in err


def test_clear_cache_that_could_not_remove_everything_says_so_as_before(
        capsys, monkeypatch):
    """Regression: printed as a refusal ("Error: Finished with errors")."""
    _seed_image("kept:latest")
    monkeypatch.setattr(cache_service, "_collect_orphans",
                        lambda _fd, _keep: ([("gone-already", 1)], 1))
    err = _exits(command_clear_cache, capsys, verbose=False, orphan=True,
                 build_cache=False)
    assert "Cannot remove '" in err
    _failed_partway(err)


def test_remove_image_that_could_not_remove_everything_says_so(
        capsys, monkeypatch):
    _seed_image("victim:latest")
    monkeypatch.setattr(images_service, "_unlink_targets",
                        lambda *_args: (True, 0))
    err = _exits(command_remove, capsys, target="victim:latest", image=True,
                 override_arch=None, verbose=False)
    _failed_partway(err)


def test_remove_container_that_could_not_remove_everything_says_so(
        capsys, monkeypatch):
    builders.make_container("box")
    monkeypatch.setattr(containers_service, "remove_path",
                        lambda *_args: False)
    err = _exits(command_remove, capsys, target="box", verbose=False)
    _failed_partway(err)
