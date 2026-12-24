# What the progress bars say: how much of the work is done, out of all of
# it.
#
# A bar is only as good as its two numbers, and three were wrong:
#
#   - "Removing old rootfs", drawn by reset and by restore over an
#     existing container, passed the count so far as the total too. It
#     read 100% from the first file to the last.
#   - The bar of a build's layer counted the tar stream, headers and
#     padding included, against the size of the files. A layer of small
#     files was at 100%, "2.8 MiB / 878.9 KiB", with most of it to go.
#   - backup counted a file once for each of its names, and the archive
#     holds it once. With hard links in the container the bar ended far
#     short of its total.
#
# The numbers are taken where every bar gets them, from the structured
# progress events, except in the one test of what the terminal shows.

import io
import os
import re
import sys
from types import SimpleNamespace

import pytest

import _builders
from proot_distro import container_staging, statedir
from proot_distro.commands.reset import command_reset
from proot_distro.constants import CONTAINERS_DIR
from proot_distro.container_staging import Replacement, clear_container
from proot_distro.helpers import layer_diff
from proot_distro.helpers.docker.cache import save_manifest_cache
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA
from proot_distro.operations.backup import backup_container
from proot_distro.operations.context import OperationContext
from proot_distro.operations.reset import reset_container
from proot_distro.operations.restore import restore_container
from proot_distro.paths import container_entry_lstat, container_rootfs
from proot_distro.progress import capture_progress_events

ARCH = "x86_64"
FILES = {f"srv/d{i % 4}/f{i:02d}": b"x" * 100 for i in range(40)}


@pytest.fixture
def box(builders):
    """Container 'box' of cached image img:1, with FILES in it."""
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
    }, files=FILES)
    return "box"


def _context():
    return OperationContext(emit=lambda *_args: None)


def _bars(call, phase, message=None):
    """The (current, total) pairs the bar of *phase* was drawn with."""
    drawn = []

    def sink(label, current, total, _unit, of_phase, _resource):
        if of_phase == phase and message in (None, label):
            drawn.append((current, total))

    with capture_progress_events(sink):
        call()
    return drawn


def _entries(path):
    """How many entries *path* is, itself included."""
    return 1 + sum(len(dirs) + len(files)
                   for _top, dirs, files in os.walk(path))


def _assert_counts_up_to(drawn, total):
    assert drawn == [(n, total) for n in range(1, total + 1)]


# ----- removing the old container -------------------------------------------

def _by_reset(_archive):
    reset_container("box", context=_context())


def _by_restore(archive):
    restore_container(archive_path=archive, context=_context())


@pytest.mark.parametrize("replace,phase", [
    (_by_reset, "install"), (_by_restore, "extract"),
], ids=["reset", "restore"])
def test_the_old_containers_removal_is_measured_against_all_of_it(
        box, tmp_path, replace, phase):
    """Regression: every step was drawn as its own total, "7 / 7 files"."""
    archive = str(tmp_path / "box.tar")
    backup_container(box, output_path=archive, context=_context())
    total = _entries(os.path.join(CONTAINERS_DIR, box))

    drawn = _bars(lambda: replace(archive), phase, "Removing old rootfs")

    assert total > len(FILES)
    _assert_counts_up_to(drawn, total)


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def test_the_terminal_shows_the_removal_advancing(box, monkeypatch):
    # The symptom as reported: "[####################] 100%  X / X files".
    screen = _Terminal()
    monkeypatch.setattr(sys, "stderr", screen)

    command_reset(SimpleNamespace(container_name=box))

    drawn = re.findall(
        r"Removing old rootfs: \[(#*)(-*)\] +(\d+)%  (\d+) / (\d+) files",
        screen.getvalue(),
    )
    monkeypatch.undo()
    assert len(drawn) > len(FILES)
    for full, empty, percent, done, total in drawn:
        assert len(full) + len(empty) == 20
        assert int(percent) == int(done) * 100 // int(total)
        assert len(full) == int(percent) // 5
    assert int(drawn[0][2]) < 5
    assert [row[2] for row in drawn].count("100") == 1


def _clear(box):
    clear_container(box, Replacement(), _context(), phase="reset",
                    resource=box)


def test_a_sealed_directory_is_in_the_total(box):
    # The removal makes its way into a directory nobody can read, so
    # what is in there is part of the work.
    sealed = os.path.join(container_rootfs(box), "srv", "d1")
    total = _entries(os.path.join(CONTAINERS_DIR, box))
    os.chmod(sealed, 0)

    drawn = _bars(lambda: _clear(box), "reset")

    _assert_counts_up_to(drawn, total)
    assert os.listdir(CONTAINERS_DIR) == []


def test_nothing_is_counted_when_no_bar_is_drawn(box, monkeypatch):
    # Counting is a walk of the whole container; only a bar needs it.
    monkeypatch.setattr(statedir, "count_state_tree",
                        lambda path: pytest.fail("counted for nothing"))
    _clear(box)
    assert container_entry_lstat(box) is None


def test_a_tree_that_cannot_be_counted_is_removed_without_a_bar(
        box, monkeypatch):
    # No total, no bar: there is nothing to measure the removal against.
    monkeypatch.setattr(statedir, "count_state_tree", lambda path: 0)

    assert _bars(lambda: _clear(box), "reset") == []
    assert os.listdir(CONTAINERS_DIR) == []


def test_ctrl_c_during_the_count_lets_the_removal_finish(box, monkeypatch):
    # The old container is no longer under its name by then. A Ctrl-C
    # that ended the command here would leave all of it to the sweep.
    total = _entries(os.path.join(CONTAINERS_DIR, box))
    real = statedir.count_state_tree
    calls = []

    def count(path):
        calls.append(path)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(path)

    monkeypatch.setattr(statedir, "count_state_tree", count)

    def clear():
        with pytest.raises(KeyboardInterrupt):
            _clear(box)

    drawn = _bars(clear, "reset")

    assert len(calls) == 2
    assert os.listdir(CONTAINERS_DIR) == []
    _assert_counts_up_to(drawn, total)


def test_a_second_ctrl_c_during_the_count_stops_it(box, monkeypatch):
    def count(_path):
        raise KeyboardInterrupt

    monkeypatch.setattr(statedir, "count_state_tree", count)

    with capture_progress_events(lambda *_args: None):
        with pytest.raises(KeyboardInterrupt):
            _clear(box)

    left = os.listdir(CONTAINERS_DIR)
    assert len(left) == 1 and left[0].startswith(".pd-staging-")


def _ctrl_c_at_the_tenth(monkeypatch):
    """Press Ctrl-C as the bar is drawn for the tenth entry removed."""
    real = container_staging.draw_count_bar
    pressed = []

    def draw(done, *args, **kwargs):
        real(done, *args, **kwargs)
        if done == 10 and not pressed:
            pressed.append(True)
            raise KeyboardInterrupt

    monkeypatch.setattr(container_staging, "draw_count_bar", draw)
    return pressed


def test_a_removal_that_starts_over_goes_on_from_where_it_was(
        box, monkeypatch):
    # What is left is counted again, and added to what went before it.
    total = _entries(os.path.join(CONTAINERS_DIR, box))
    pressed = _ctrl_c_at_the_tenth(monkeypatch)

    def clear():
        with pytest.raises(KeyboardInterrupt):
            _clear(box)

    _assert_counts_up_to(_bars(clear, "reset"), total)
    assert pressed
    assert os.listdir(CONTAINERS_DIR) == []


def test_a_removal_that_starts_over_uncounted_draws_no_bar(
        box, monkeypatch):
    # The second count fails: what went so far is not a total either.
    total = _entries(os.path.join(CONTAINERS_DIR, box))
    pressed = _ctrl_c_at_the_tenth(monkeypatch)
    real = statedir.count_state_tree
    monkeypatch.setattr(statedir, "count_state_tree",
                        lambda path: 0 if pressed else real(path))

    def clear():
        with pytest.raises(KeyboardInterrupt):
            _clear(box)

    assert _bars(clear, "reset") == [(n, total) for n in range(1, 11)]
    assert os.listdir(CONTAINERS_DIR) == []


# ----- backup ---------------------------------------------------------------

@pytest.mark.parametrize("archive_type", ["normal", "raw", "oci"])
def test_a_file_with_several_names_is_counted_once(
        box, tmp_path, archive_type):
    """Regression: the total had the file once for every name."""
    root = container_rootfs(box)
    tool = os.path.join(root, "bin", "tool")
    with open(tool, "wb") as fh:
        fh.write(b"t" * 50000)
    for i in range(9):
        os.link(tool, os.path.join(root, "bin", f"tool-{i}"))

    drawn = _bars(lambda: backup_container(
        box, output_path=str(tmp_path / "box.tar"),
        archive_type=archive_type, context=_context(),
    ), "archive")

    assert 50000 < drawn[-1][1] < 100000
    assert drawn[-1][0] == drawn[-1][1]
    assert not [bar for bar in drawn if bar[0] > bar[1]]


def test_what_an_image_cannot_hold_is_not_in_the_total(box, tmp_path):
    # Left out of an oci archive with a warning, so never packed.
    with open(os.path.join(container_rootfs(box), ".wh.big"), "wb") as fh:
        fh.write(b"w" * 50000)

    drawn = _bars(lambda: backup_container(
        box, output_path=str(tmp_path / "box.tar"), archive_type="oci",
        context=_context(),
    ), "archive")

    assert drawn[-1][0] == drawn[-1][1] < 50000


# ----- build ----------------------------------------------------------------

SMALL = {f"lib/d{i % 10}/f{i:04d}": b"s" * 400 for i in range(2000)}


@pytest.fixture
def stage(tmp_path):
    """A rootfs holding SMALL, whose tar is over three times its size."""
    root = tmp_path / "stage"
    for name, data in SMALL.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return str(root)


def _run_layer(stage, out):
    layer_diff.write_layer_tar(stage, list(SMALL), [], out)


def _copy_layer(stage, out):
    layer_diff.write_files_layer({
        name: _builders.file_map_entry(os.path.join(stage, name))
        for name in SMALL
    }, out)


@pytest.mark.parametrize("pack", [_run_layer, _copy_layer],
                         ids=["RUN", "COPY"])
def test_a_layer_of_small_files_is_not_done_before_it_is(
        stage, tmp_path, pack):
    """Regression: the tar's own overhead was counted as progress."""
    content = sum(len(data) for data in SMALL.values())

    drawn = _bars(lambda: pack(stage, str(tmp_path / "layer.tar.gz")),
                  "layer-pack")

    # One for each 256 KiB of the 800 kB in the files, and none for the
    # 2 MB of headers and padding.
    assert len(drawn) == 3
    assert {total for _done, total in drawn} == {content}
    assert [done for done, _total in drawn] == [262400, 524800, 787200]


def test_an_emulated_hard_link_is_in_the_layers_total(tmp_path):
    # proot's stand-in for a hard link is packed as the file behind it.
    root = tmp_path / "stage"
    (root / ".l2s").mkdir(parents=True)
    (root / ".l2s" / ".proot.l2s.tool0001.0002").write_bytes(b"t" * 600000)
    os.symlink(".proot.l2s.tool0001.0002",
               str(root / ".l2s" / ".proot.l2s.tool0001"))
    os.symlink(str(root / ".l2s" / ".proot.l2s.tool0001"),
               str(root / "tool"))
    os.symlink("tool", str(root / "plain"))
    (root / "file").write_bytes(b"f" * 100000)

    drawn = _bars(lambda: layer_diff.write_layer_tar(
        str(root), ["file", "plain", "tool"], [],
        str(tmp_path / "layer.tar.gz"),
    ), "layer-pack")

    assert drawn
    assert {total for _done, total in drawn} == {700000}
    assert not [bar for bar in drawn if bar[0] > bar[1]]


def test_a_layer_is_not_measured_when_no_bar_is_drawn(
        stage, tmp_path, monkeypatch):
    monkeypatch.setattr(layer_diff, "_content_size",
                        lambda *_args: pytest.fail("measured for nothing"))
    out = tmp_path / "layer.tar.gz"
    _run_layer(stage, str(out))
    assert out.exists()
