# reset, and restore over an existing container, remove the old container
# completely before they write the new one.
#
# d92cdad had reset build the new container beside the old one and swap
# them at the end, which needed room for both: on a phone, often more than
# there is. And restore over an existing container replaced its rootfs in
# place, so one that failed or was killed left a half-replaced container
# that looked installed. Both now rename the old container aside, remove
# it, and build the new one in a staging directory renamed onto the name
# at the end (container_staging.clear_container). Peak use is the larger
# of the two containers, not their sum, and at every moment the name holds
# the complete old container, nothing, or the complete new one. Once the
# old one is gone a failure loses it, so the user is told how to get it
# back: the install command for reset, the archive again for restore.

import gzip
import io
import os
import signal
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from proot_distro import container_staging, statedir
from proot_distro.constants import CONTAINERS_DIR, PROGRAM_NAME
from proot_distro.container_staging import Replacement
from proot_distro.helpers.docker.cache import save_manifest_cache
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA
from proot_distro.operation_errors import NotFoundFailure
from proot_distro.operations import install as install_service
from proot_distro.operations import restore as restore_service
from proot_distro.operations.backup import backup_container
from proot_distro.operations.context import OperationContext
from proot_distro.operations.install import install_container
from proot_distro.operations.reset import reset_container
from proot_distro.operations.restore import restore_container
from proot_distro.paths import (
    container_entry_lstat, container_rootfs, installed_container_names,
)

_ROOT = Path(__file__).resolve().parents[2]
ARCH = "x86_64"
OLD = b"the user's data"
HINT = (f"Container 'box' was removed, but its new copy was not installed. "
        f"Install it again with '{PROGRAM_NAME} install --name box "
        f"--architecture {ARCH} img:1'.")
RESTORE_AGAIN = ("Container 'box' was removed, but the restore did not "
                 "finish. Restore the archive again to bring it back.")


@pytest.fixture
def box(builders):
    """Container 'box' of cached image img:1, holding the user's data."""
    digest, size, diff_id = builders.seed_cached_layer(
        [{"name": "etc/hostname", "type": "file", "data": b"from-image\n"}]
    )
    manifest = {"schemaVersion": 2,
                "layers": [{"digest": digest, "size": size,
                            "mediaType": OCI_LAYER_MEDIA}]}
    save_manifest_cache("img:1", ARCH, manifest, "library/img",
                        {"config": {}, "rootfs": {"diff_ids": [diff_id]}})
    builders.make_container("box", manifest={
        "image_ref": "img:1", "arch": ARCH,
        "manifest": manifest, "image_config": {"config": {}},
    }, files={"root/work": OLD})
    return "box"


@pytest.fixture
def backup(tmp_path, box):
    """A backup of 'box' holding 'backed up', with 'box' then changed."""
    work = os.path.join(container_rootfs(box), "root", "work")
    with open(work, "wb") as fh:
        fh.write(b"backed up")
    path = tmp_path / "box.tar.gz"
    backup_container(box, output_path=str(path))
    with open(work, "wb") as fh:
        fh.write(OLD)
    return str(path)


def _old_data_anywhere():
    """Whether the old container's data is anywhere in CONTAINERS_DIR."""
    for top, _dirs, files in os.walk(CONTAINERS_DIR):
        for name in files:
            try:
                with open(os.path.join(top, name), "rb") as fh:
                    if fh.read(len(OLD) + 1) == OLD:
                        return True
            except OSError:
                pass
    return False


def _content(rel):
    with open(os.path.join(container_rootfs("box"), rel), "rb") as fh:
        return fh.read()


def _staged():
    return sorted(entry for entry in os.listdir(CONTAINERS_DIR)
                  if entry.startswith(".pd-staging-"))


def _context():
    messages = []
    return OperationContext(
        emit=lambda _kind, text, _phase, _res: messages.append(text)
    ), messages


def _killed_at(hook_module, hook_name, call):
    """Run *call* in a process stopped, then killed, in *hook_name*."""
    helper = subprocess.Popen([sys.executable, "-c", f"""
import sys, time
sys.path.insert(0, {str(_ROOT)!r})
import {hook_module} as target
real = getattr(target, {hook_name!r})
def hold(*args, **kwargs):
    print("ready", flush=True)
    time.sleep(300)
setattr(target, {hook_name!r}, hold)
{call}
"""], stdout=subprocess.PIPE, text=True, env=os.environ.copy())
    assert helper.stdout.readline().strip() == "ready"
    helper.send_signal(signal.SIGKILL)
    helper.wait(10)
    helper.stdout.close()


# ----- reset ----------------------------------------------------------------

def test_reset_removes_the_old_container_before_writing_the_new(
        box, monkeypatch):
    """Regression: the new container was built beside the old one."""
    real = install_service.pull_image
    seen = []

    def pull(*args, **kwargs):
        seen.append((container_entry_lstat(box), _old_data_anywhere()))
        return real(*args, **kwargs)

    monkeypatch.setattr(install_service, "pull_image", pull)
    context, messages = _context()

    reset_container(box, context=context)

    assert seen == [(None, False)]
    assert _content("etc/hostname") == b"from-image\n"
    assert not os.path.exists(os.path.join(container_rootfs(box), "root",
                                           "work"))
    assert _staged() == []
    assert "Removing the old container 'box'..." in messages


def test_a_failed_reset_says_how_to_install_it_again(box, monkeypatch):
    def unreachable(*_args, **_kwargs):
        raise RuntimeError("the registry cannot be reached")

    monkeypatch.setattr(install_service, "pull_image", unreachable)
    context, messages = _context()

    with pytest.raises(RuntimeError):
        reset_container(box, context=context)

    assert container_entry_lstat(box) is None
    assert installed_container_names() == []
    assert _staged() == []
    assert HINT in messages

    # And the command it gives does bring it back.
    monkeypatch.undo()
    install_container("img:1", name="box", architecture=ARCH)
    assert _content("etc/hostname") == b"from-image\n"


def test_a_reset_refused_before_the_removal_keeps_the_container(
        builders):
    # The recorded architecture is the container's to rewrite; one the
    # install refuses stops the reset before anything is removed, and
    # then there is nothing to tell the user to reinstall.
    from proot_distro.operations.errors import InstallValidationFailure

    builders.make_container("box", manifest={
        "image_ref": "img:1", "arch": "nonsense",
        "manifest": {"schemaVersion": 2, "layers": []},
        "image_config": {"config": {}},
    }, files={"root/work": OLD})
    context, messages = _context()

    with pytest.raises(InstallValidationFailure):
        reset_container("box", context=context)

    assert installed_container_names() == ["box"]
    assert _content("root/work") == OLD
    assert not any("was removed" in message for message in messages)


def test_ctrl_c_during_the_removal_lets_it_finish(box, monkeypatch):
    real = statedir.remove_state_tree
    calls = []

    def remove(path, **kwargs):
        calls.append(path)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(path, **kwargs)

    monkeypatch.setattr(statedir, "remove_state_tree", remove)
    context, messages = _context()

    with pytest.raises(KeyboardInterrupt):
        reset_container(box, context=context)

    assert len(calls) == 2
    assert container_entry_lstat(box) is None
    assert not _old_data_anywhere()
    assert HINT in messages


def _ctrl_c_after(monkeypatch, which):
    """Press Ctrl-C as one of the two renames of a replacement returns.

    *which* is "aside", the old container moved aside, or "in", the new
    one renamed onto the name: the instants the record of what is lost
    must not be cut off from the rename (container_staging.Replacement).
    """
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler
    real = os.rename
    fired = []

    def rename(src, dst, **kwargs):
        real(src, dst, **kwargs)
        name, staged = (src, dst) if which == "aside" else (dst, src)
        if not fired and name == "box" and staged.startswith(".pd-staging-"):
            fired.append(True)
            signal.raise_signal(signal.SIGINT)

    monkeypatch.setattr(container_staging.os, "rename", rename)
    return fired


def _by_reset(context, _backup):
    reset_container("box", context=context)


def _by_restore(context, backup):
    restore_container(archive_path=backup, context=context)


_REPLACEMENTS = pytest.mark.parametrize(
    "replace,note,rel,data",
    [(_by_reset, HINT, "etc/hostname", b"from-image\n"),
     (_by_restore, RESTORE_AGAIN, "root/work", b"backed up")],
    ids=["reset", "restore"],
)


@_REPLACEMENTS
def test_ctrl_c_as_the_old_container_is_moved_aside(
        box, backup, monkeypatch, replace, note, rel, data):
    # From the rename aside on, the old container is gone: the user is
    # told so, and the Ctrl-C lets its removal finish, as one pressed
    # during the removal does.
    fired = _ctrl_c_after(monkeypatch, "aside")
    context, messages = _context()

    with pytest.raises(KeyboardInterrupt):
        replace(context, backup)

    assert fired
    assert container_entry_lstat(box) is None
    assert note in messages
    assert _staged() == []
    assert not _old_data_anywhere()


@_REPLACEMENTS
def test_a_second_ctrl_c_after_the_move_aside_stops_the_removal(
        box, backup, monkeypatch, replace, note, rel, data):
    # The Ctrl-C pressed as the old container was moved aside was the
    # first: one more during the removal stops it where it stands, and
    # what is left goes to the sweep.
    fired = _ctrl_c_after(monkeypatch, "aside")
    calls = []

    def remove(path, **_kwargs):
        calls.append(path)
        raise KeyboardInterrupt

    monkeypatch.setattr(statedir, "remove_state_tree", remove)
    context, messages = _context()

    with pytest.raises(KeyboardInterrupt):
        replace(context, backup)

    assert fired
    assert len(calls) == 1
    assert container_entry_lstat(box) is None
    assert note in messages
    assert len(_staged()) == 1
    assert any("was not fully removed" in message for message in messages)


@_REPLACEMENTS
def test_ctrl_c_as_the_new_container_is_renamed_in(
        box, backup, monkeypatch, replace, note, rel, data):
    # Once renamed onto the name, the new container is installed: a
    # Ctrl-C that comes as the rename returns loses nothing, and the
    # user is not told to bring back what is there.
    fired = _ctrl_c_after(monkeypatch, "in")
    context, messages = _context()

    with pytest.raises(KeyboardInterrupt):
        replace(context, backup)

    assert fired
    assert installed_container_names() == [box]
    assert _content(rel) == data
    assert not any("was removed" in message for message in messages)
    assert _staged() == []


def test_a_reset_killed_while_removing_leaves_the_name_free(box):
    _killed_at("proot_distro.statedir", "remove_state_tree",
               "from proot_distro.operations.reset import reset_container\n"
               "reset_container('box')")

    assert container_entry_lstat(box) is None
    assert installed_container_names() == []
    assert len(_staged()) == 1
    assert _old_data_anywhere()

    # The next install sweeps what the dead reset left.
    install_container("img:1", name="box", architecture=ARCH)
    assert _staged() == []
    assert not _old_data_anywhere()


def test_a_reset_killed_while_installing_leaves_no_half_container(box):
    _killed_at("proot_distro.operations.install", "setup_fake_sysdata",
               "from proot_distro.operations.reset import reset_container\n"
               "reset_container('box')")

    assert container_entry_lstat(box) is None
    assert installed_container_names() == []
    assert not _old_data_anywhere()
    assert len(_staged()) == 1


def test_a_replacement_of_a_container_removed_meanwhile_is_refused(
        tmp_path, builders):
    # reset asks whether the container is installed before it takes the
    # lock, and a `remove` can finish in between: what it then asks for
    # is a replacement of nothing, which must not install a new one.
    archive = tmp_path / "rootfs.tar"
    builders.make_tar(str(archive), builders.rootfs_members())
    with pytest.raises(NotFoundFailure):
        install_container(str(archive), name="gone",
                          replace=Replacement())
    assert installed_container_names() == []
    assert _staged() == []


# ----- restore over an existing container -----------------------------------

def test_restore_removes_the_old_container_before_writing_the_new(
        box, backup, monkeypatch):
    """Regression: the old rootfs was cleared in place, and a failure
    left a half-replaced container listed as installed."""
    real = restore_service._write_regular
    seen = []

    def write(*args, **kwargs):
        if not seen:
            seen.append((container_entry_lstat(box), _old_data_anywhere()))
        return real(*args, **kwargs)

    monkeypatch.setattr(restore_service, "_write_regular", write)

    restore_container(archive_path=backup)

    assert seen == [(None, False)]
    assert _content("root/work") == b"backed up"
    assert _staged() == []


def test_a_failed_restore_over_a_container_leaves_nothing_listed(
        box, backup, tmp_path):
    """Regression: a half-replaced container stayed, listed."""
    # The backup with its compressed stream cut short after the rootfs
    # has begun: the restore fails part-way.
    raw = gzip.decompress(Path(backup).read_bytes())
    padded = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(raw)) as src, \
            tarfile.open(fileobj=padded, mode="w") as dst:
        for member in src:
            dst.addfile(member, src.extractfile(member)
                        if member.isreg() else None)
        tail = tarfile.TarInfo("box/rootfs/zz-tail")
        payload = os.urandom(1 << 20)
        tail.size = len(payload)
        dst.addfile(tail, io.BytesIO(payload))
    data = gzip.compress(padded.getvalue(), compresslevel=1)
    cut = tmp_path / "cut.tar.gz"
    cut.write_bytes(data[:len(data) - (1 << 19)])
    context, messages = _context()

    with pytest.raises(Exception):
        restore_container(archive_path=str(cut), context=context)

    assert container_entry_lstat(box) is None
    assert installed_container_names() == []
    assert _staged() == []
    assert RESTORE_AGAIN in messages

    # Restoring a good archive again brings it back.
    restore_container(archive_path=backup)
    assert _content("root/work") == b"backed up"


def test_a_restore_over_a_container_killed_leaves_no_half_container(
        box, backup):
    _killed_at("proot_distro.operations.restore", "_rootfs_is_a_directory",
               "from proot_distro.operations.restore import "
               "restore_container\n"
               f"restore_container(archive_path={backup!r})")

    assert container_entry_lstat(box) is None
    assert installed_container_names() == []
    assert len(_staged()) == 1


# ----- a rename aside the system refuses ------------------------------------
#
# The old container is moved aside before it is removed, which writes
# CONTAINERS_DIR itself; the in-place clear it replaced only wrote inside
# the container. A refusal of that rename escaped as the bare OSError,
# and `proot-distro reset` printed it as a traceback. Nothing was moved
# by then, so the container must be intact and nobody told to bring it
# back.

def _refuse_rename_aside(monkeypatch, err):
    real = os.rename

    def rename(src, dst, **kwargs):
        if src == "box" and dst.startswith(".pd-staging-"):
            raise OSError(err, os.strerror(err))
        return real(src, dst, **kwargs)

    monkeypatch.setattr(container_staging.os, "rename", rename)


def _refuse_containers_dir(monkeypatch):
    real = statedir.open_state_dir

    def open_state_dir(path, *args, **kwargs):
        if path == CONTAINERS_DIR:
            raise PermissionError(13, os.strerror(13))
        return real(path, *args, **kwargs)

    monkeypatch.setattr(statedir, "open_state_dir", open_state_dir)


def _reset_cli(_backup):
    from proot_distro.commands.reset import command_reset
    from types import SimpleNamespace
    command_reset(SimpleNamespace(container_name="box"))


def _restore_cli(backup):
    from proot_distro.commands.restore import command_restore
    from types import SimpleNamespace
    command_restore(SimpleNamespace(archive=backup))


_CLI_REPLACEMENTS = pytest.mark.parametrize(
    "command", [_reset_cli, _restore_cli], ids=["reset", "restore"],
)


def _assert_kept_and_told(capsys, reason):
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert f"cannot remove the old container 'box': {reason}" in err
    assert "It was left as it was." in err
    assert "was removed" not in err
    assert installed_container_names() == ["box"]
    assert _content("root/work") == OLD
    assert _staged() == []


@_CLI_REPLACEMENTS
@pytest.mark.parametrize("err", [13, 16, 30], ids=["EACCES", "EBUSY", "EROFS"])
def test_a_refused_rename_aside_keeps_the_container(
        box, backup, monkeypatch, capsys, command, err):
    _refuse_rename_aside(monkeypatch, err)
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        command(backup)

    assert exc.value.code == 1
    _assert_kept_and_told(capsys, os.strerror(err))


@_CLI_REPLACEMENTS
def test_a_mount_point_is_named_as_the_reason(
        box, backup, monkeypatch, capsys, command):
    # rename(2) answers EBUSY for a directory a filesystem is mounted on.
    _refuse_rename_aside(monkeypatch, 16)
    capsys.readouterr()

    with pytest.raises(SystemExit):
        command(backup)

    assert "mounted on" in capsys.readouterr().err


@_CLI_REPLACEMENTS
def test_an_unreadable_containers_dir_keeps_the_container(
        box, backup, monkeypatch, capsys, command):
    _refuse_containers_dir(monkeypatch)
    capsys.readouterr()

    with pytest.raises(SystemExit) as exc:
        command(backup)

    monkeypatch.undo()
    assert exc.value.code == 1
    _assert_kept_and_told(capsys, os.strerror(13))


@pytest.mark.skipif(os.geteuid() == 0,
                    reason="root writes a directory whatever its mode")
def test_reset_with_a_read_only_containers_dir_ends_in_a_message(
        box, capsys):
    # The case as found: no stand-in, the kernel itself refuses.
    os.chmod(CONTAINERS_DIR, 0o555)
    try:
        with pytest.raises(SystemExit) as exc:
            _reset_cli(None)
    finally:
        os.chmod(CONTAINERS_DIR, 0o755)

    assert exc.value.code == 1
    _assert_kept_and_told(capsys, os.strerror(13))
