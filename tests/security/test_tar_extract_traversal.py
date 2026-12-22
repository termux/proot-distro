# Containment tests for proot_distro.helpers.tar_extract.extract_tar_to_rootfs.
#
# These feed deliberately hostile archives (the kind a malicious third-party
# tar / OCI layer could ship) and assert that nothing is ever written outside
# the destination rootfs and that the documented in-rootfs effect holds.

import os
import stat

import pytest

from _builders import extract_tar_into


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "secret"
    sentinel.write_text("SECRET")
    return tmp_path, str(root), sentinel


def _extract(tmp_path, root, members, **kw):
    arc = tmp_path / "evil.tar"
    from _builders import make_tar
    make_tar(str(arc), members)
    extract_tar_into(str(arc), root, **kw)


def _assert_no_escape(tmp_path, sentinel):
    # Sentinel untouched; nothing created outside the rootfs.
    assert sentinel.read_text() == "SECRET"
    # The only top-level entries are the rootfs, the sentinel dir, and the
    # archive we wrote — no escaped members landed here.
    assert set(os.listdir(tmp_path)) <= {"root", "outside", "evil.tar"}
    assert os.listdir(str(tmp_path / "outside")) == ["secret"]
    # Classic escape landing spots (one and two levels up) stay empty.
    parent = os.path.dirname(str(tmp_path))
    assert not os.path.exists(os.path.join(parent, "escape"))
    assert not os.path.exists(os.path.join(str(tmp_path), "escape"))
    assert not os.path.exists(os.path.join(str(tmp_path), "escape2"))


def test_dotdot_member_dropped(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "../../escape", "type": "file", "data": b"PWNED"},
        {"name": "../escape2", "type": "file", "data": b"PWNED"},
    ])
    _assert_no_escape(tmp_path, sentinel)
    assert os.listdir(root) == []


def test_nested_dotdot_dropped(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "a/../../b", "type": "file", "data": b"X"},
    ])
    _assert_no_escape(tmp_path, sentinel)
    assert not os.path.exists(os.path.join(root, "b"))


def test_empty_component_dropped(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "a//b", "type": "file", "data": b"X"},
    ])
    assert not os.path.exists(os.path.join(root, "a", "b"))


def test_leading_slash_lands_inside_rootfs(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "/etc/passwd", "type": "file", "data": b"INSIDE"},
    ])
    # The leading slash is stripped; the file lands inside the rootfs, never
    # at the host's /etc/passwd.
    assert open(os.path.join(root, "etc", "passwd"), "rb").read() == b"INSIDE"
    _assert_no_escape(tmp_path, sentinel)


def test_hardlink_linkname_traversal_not_copied(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "grab", "type": "hardlink", "linkname": "../../../etc/shadow"},
    ])
    # The hostile hard link is dropped entirely — no host file is copied in.
    assert not os.path.exists(os.path.join(root, "grab"))
    _assert_no_escape(tmp_path, sentinel)


def test_valid_hardlink_copied_after_regular_files(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "src", "type": "file", "data": b"CONTENT"},
        {"name": "hl", "type": "hardlink", "linkname": "src"},
    ])
    assert open(os.path.join(root, "hl"), "rb").read() == b"CONTENT"


def test_symlink_absolute_target_stays_inside(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "link", "type": "symlink", "linkname": "/etc/passwd"},
    ])
    # Extraction only creates the symlink *inside* the rootfs; it writes
    # nothing to the host. (Runtime confinement is proot's responsibility.)
    link = os.path.join(root, "link")
    assert os.path.islink(link)
    assert os.readlink(link) == "/etc/passwd"
    _assert_no_escape(tmp_path, sentinel)


def test_symlink_dotdot_target_stays_inside(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "link", "type": "symlink", "linkname": "../../../../etc/x"},
    ])
    assert os.path.islink(os.path.join(root, "link"))
    _assert_no_escape(tmp_path, sentinel)


# A hostile archive can point a symlink at an *absolute* path and then write
# "through" it. The extractor's safe_resolve_parts walks each parent component
# clamped inside the rootfs and re-roots an absolute symlink target at the
# rootfs (matching proot's runtime view where the guest '/' is the rootfs), so
# the write is contained instead of escaping to the host. These tests pin that
# protection down — they fail if the clamping regresses.

def test_writethrough_absolute_symlink_to_existing_dir_contained(env):
    # Single archive: 'evil' -> /abs/existing-host-dir, then 'evil/pwned'.
    tmp_path, root, sentinel = env
    outside = str(tmp_path / "outside")
    _extract(tmp_path, root, [
        {"name": "evil", "type": "symlink", "linkname": outside},  # abs target
        {"name": "evil/pwned", "type": "file", "data": b"ESCAPED"},
    ])
    # Nothing was written through the symlink onto the host directory.
    assert not os.path.exists(os.path.join(outside, "pwned"))
    assert sentinel.read_text() == "SECRET"
    assert sorted(os.listdir(outside)) == ["secret"]


def test_writethrough_absolute_symlink_across_layers_contained(env):
    # The realistic OCI vector: one layer plants 'evil' -> /abs/host-dir and a
    # *later* layer writes 'evil/pwned' through the now-existing symlink. The
    # pre-existing absolute symlink must not be followed out of the rootfs.
    from _builders import apply_layer_file, make_tar

    tmp_path, root, sentinel = env
    outside = str(tmp_path / "outside")
    l1 = tmp_path / "layer1.tar.gz"
    l2 = tmp_path / "layer2.tar.gz"
    make_tar(str(l1),
             [{"name": "evil", "type": "symlink", "linkname": outside}],
             compression="gz")
    make_tar(str(l2),
             [{"name": "evil/pwned", "type": "file", "data": b"ESCAPED"}],
             compression="gz")
    apply_layer_file(str(l1), root)
    apply_layer_file(str(l2), root)

    assert not os.path.exists(os.path.join(outside, "pwned"))
    assert sorted(os.listdir(outside)) == ["secret"]
    # The planted symlink itself is preserved inside the rootfs.
    assert os.path.islink(os.path.join(root, "evil"))


def test_writethrough_absolute_symlink_to_missing_dir_no_escape(env):
    # Even when the absolute target does not exist, no file is created outside
    # the rootfs.
    tmp_path, root, sentinel = env
    missing = str(tmp_path / "nonexistent_target")
    _extract(tmp_path, root, [
        {"name": "evil", "type": "symlink", "linkname": missing},
        {"name": "evil/pwned", "type": "file", "data": b"ESCAPED"},
    ])
    assert not os.path.exists(os.path.join(missing, "pwned"))


def test_device_and_fifo_members_skipped(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "dev/null", "type": "chr", "devmajor": 1, "devminor": 3},
        {"name": "dev/sda", "type": "blk", "devmajor": 8, "devminor": 0},
        {"name": "dev/fifo", "type": "fifo"},
    ])
    assert not os.path.exists(os.path.join(root, "dev", "null"))
    assert not os.path.exists(os.path.join(root, "dev", "sda"))
    assert not os.path.exists(os.path.join(root, "dev", "fifo"))


def test_dot_prefixed_paths_collapse_safely(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "./etc/hostname", "type": "file", "data": b"guest"},
        {"name": ".", "type": "dir"},
    ])
    assert open(os.path.join(root, "etc", "hostname"), "rb").read() == b"guest"
    _assert_no_escape(tmp_path, sentinel)


def test_strip_count_drops_wrapper_dir(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "wrapper/etc/hostname", "type": "file", "data": b"g"},
    ], strip=1)
    assert open(os.path.join(root, "etc", "hostname"), "rb").read() == b"g"


def test_directory_mode_hardened(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "locked", "type": "dir", "mode": 0o000},
    ])
    mode = stat.S_IMODE(os.stat(os.path.join(root, "locked")).st_mode)
    assert (mode & stat.S_IRWXU) == stat.S_IRWXU


def test_whiteout_removes_sibling(env):
    tmp_path, root, sentinel = env
    # Two layers: a whiteout never applies to the one it is in.
    _extract(tmp_path, root, [
        {"name": "keep", "type": "file", "data": b"k"},
        {"name": "gone", "type": "file", "data": b"g"},
    ], handle_whiteouts=True)
    _extract(tmp_path, root, [
        {"name": ".wh.gone", "type": "file"},
    ], handle_whiteouts=True)
    assert os.path.exists(os.path.join(root, "keep"))
    assert not os.path.exists(os.path.join(root, "gone"))


def test_opaque_whiteout_clears_parent_only(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "top", "type": "file", "data": b"t"},
        {"name": "d", "type": "dir"},
        {"name": "d/a", "type": "file", "data": b"a"},
        {"name": "d/b", "type": "file", "data": b"b"},
    ], handle_whiteouts=True)
    _extract(tmp_path, root, [
        {"name": "d/.wh..wh..opq", "type": "file"},
    ], handle_whiteouts=True)
    assert os.path.isdir(os.path.join(root, "d"))
    assert not os.path.exists(os.path.join(root, "d", "a"))
    assert not os.path.exists(os.path.join(root, "d", "b"))
    # Siblings of the opaque dir are untouched.
    assert os.path.exists(os.path.join(root, "top"))


def test_whiteout_dotdot_name_does_not_escape(env):
    # ".wh..." strips to "..", which named the parent's parent — for a
    # top-level whiteout that is one level above the extraction root, i.e.
    # containers/<name>/ during an install. The member must delete nothing.
    tmp_path, root, sentinel = env
    # A sibling of the rootfs, standing in for containers/<name>/manifest.json.
    sibling = tmp_path / "outside" / "manifest.json"
    sibling.write_text("KEEP")
    _extract(tmp_path, root, [
        {"name": "keep", "type": "file", "data": b"k"},
        {"name": ".wh...", "type": "file"},
    ], handle_whiteouts=True)
    assert sibling.read_text() == "KEEP"
    assert sentinel.read_text() == "SECRET"
    assert set(os.listdir(tmp_path)) <= {"root", "outside", "evil.tar"}
    assert os.path.isdir(root)
    assert os.path.exists(os.path.join(root, "keep"))
    # The whiteout member is consumed, not written into the rootfs.
    assert not os.path.exists(os.path.join(root, ".wh..."))


def test_nested_whiteout_dotdot_name_spares_parent(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "d", "type": "dir"},
        {"name": "d/sub", "type": "dir"},
        {"name": "d/keep", "type": "file", "data": b"k"},
        {"name": "d/sub/.wh...", "type": "file"},
    ], handle_whiteouts=True)
    _assert_no_escape(tmp_path, sentinel)
    assert os.path.exists(os.path.join(root, "d", "keep"))
    assert os.path.isdir(os.path.join(root, "d", "sub"))


@pytest.mark.parametrize("name", [".wh.", ".wh.."])
def test_whiteout_naming_own_parent_deletes_nothing(env, name):
    # ".wh." and ".wh.." strip to "" and ".", both of which name the
    # directory the whiteout sits in rather than a sibling. Neither is a
    # sibling to remove, so the contents stay.
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "keep", "type": "file", "data": b"k"},
        {"name": name, "type": "file"},
    ], handle_whiteouts=True)
    _assert_no_escape(tmp_path, sentinel)
    assert os.path.isdir(root)
    assert os.path.exists(os.path.join(root, "keep"))
    assert not os.path.exists(os.path.join(root, name))


@pytest.mark.parametrize("kind,extra", [
    ("symlink", {"linkname": "/etc/passwd"}),
    ("file", {"data": b"X"}),
    ("dir", {}),
])
def test_trailing_dot_member_dropped(env, kind, extra):
    # "d/." names the directory the member sits in, and os.path.join keeps
    # the "." in the path: a symlink member rmtree'd the directory's whole
    # contents before failing on EEXIST, and a regular one ended the
    # extraction on EISDIR.
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "d", "type": "dir"},
        {"name": "d/keep", "type": "file", "data": b"k"},
        {"name": "d/.", "type": kind, **extra},
        {"name": "after", "type": "file", "data": b"a"},
    ], handle_whiteouts=True)
    _assert_no_escape(tmp_path, sentinel)
    assert os.path.isdir(os.path.join(root, "d"))
    assert os.listdir(os.path.join(root, "d")) == ["keep"]
    # Extraction carried on past the bad member.
    assert os.path.exists(os.path.join(root, "after"))


def test_whiteouts_ignored_when_disabled(env):
    tmp_path, root, sentinel = env
    # With handle_whiteouts=False (plain rootfs tar), .wh. files are files
    # like any other: written, not interpreted, and the target survives.
    _extract(tmp_path, root, [
        {"name": "gone", "type": "file", "data": b"g"},
        {"name": ".wh.gone", "type": "file"},
    ], handle_whiteouts=False)
    assert sorted(os.listdir(root)) == [".wh.gone", "gone"]


def test_kitchen_sink_hostile_archive_contained(env):
    tmp_path, root, sentinel = env
    _extract(tmp_path, root, [
        {"name": "../../escape", "type": "file", "data": b"P"},
        {"name": "/abs/evil", "type": "file", "data": b"P"},
        {"name": "ok/file", "type": "file", "data": b"OK"},
        {"name": "bad", "type": "hardlink", "linkname": "../../etc/shadow"},
        {"name": "sl", "type": "symlink", "linkname": "/etc/passwd"},
        {"name": "dev/x", "type": "chr"},
    ])
    _assert_no_escape(tmp_path, sentinel)
    assert open(os.path.join(root, "ok", "file"), "rb").read() == b"OK"
    # The absolute path was re-rooted inside, not written to the host.
    assert os.path.exists(os.path.join(root, "abs", "evil"))


# ---------------------------------------------------------------------------
# The live-writer race: resolving is not the same as writing.
# ---------------------------------------------------------------------------
#
# The resolve clamps a member inside the rootfs, but everything that acted
# on its answer named it again — os.makedirs, os.remove, open(dest, "wb"),
# os.chmod, os.utime each resolved the path afresh. A process writing into
# the tree between the two steps could therefore point a resolved parent
# somewhere else and have the member land there. On Termux that process is
# ordinary: a container being installed sits under CONTAINERS_DIR, which is
# inside the $TERMUX_PREFIX bound read-write into every non-isolated guest.
#
# The swap is staged deterministically here — the resolve is wrapped and the
# directory replaced the instant it answers — which is the state the loser of
# the race is in.

def _swap_after_resolve(monkeypatch, root, at_parts, target):
    """Replace root/*at_parts* with a link to *target* once it resolves."""
    from proot_distro.helpers import tar_extract as mod

    real = mod.safe_resolve_parts
    swapped = []

    def resolve_then_swap(rootv, parts, **kw):
        answer = real(rootv, parts, **kw)
        if answer == list(at_parts) and not swapped:
            victim = os.path.join(root, *at_parts)
            os.rename(victim, victim + ".moved")
            os.symlink(str(target), victim)
            swapped.append(True)
        return answer

    monkeypatch.setattr(mod, "safe_resolve_parts", resolve_then_swap)
    return swapped


def test_write_does_not_follow_a_parent_swapped_after_the_resolve(
        env, monkeypatch):
    tmp_path, root, sentinel = env
    os.makedirs(os.path.join(root, "a", "b"))
    outside = os.path.dirname(str(sentinel))
    swapped = _swap_after_resolve(monkeypatch, root, ("a", "b"), outside)

    with pytest.raises(OSError):
        _extract(tmp_path, root, [
            {"name": "a/b/planted", "type": "file", "data": b"pwned"},
        ])

    assert swapped, "the staged swap never ran; the test proves nothing"
    assert not os.path.exists(os.path.join(outside, "planted"))
    _assert_no_escape(tmp_path, sentinel)


def test_hardlink_does_not_follow_a_parent_swapped_after_the_resolve(
        env, monkeypatch):
    tmp_path, root, sentinel = env
    os.makedirs(os.path.join(root, "a", "b"))
    outside = os.path.dirname(str(sentinel))
    # The deferred pass resolves both endpoints again; stage the swap on
    # the destination's parent, which is what it writes through.
    swapped = _swap_after_resolve(monkeypatch, root, ("a", "b"), outside)

    with pytest.raises(OSError):
        _extract(tmp_path, root, [
            {"name": "src", "type": "file", "data": b"content"},
            {"name": "a/b/planted", "type": "hardlink", "linkname": "src"},
        ])

    assert swapped
    assert not os.path.exists(os.path.join(outside, "planted"))
    _assert_no_escape(tmp_path, sentinel)


@pytest.mark.skipif(
    not hasattr(os, "link"), reason="host cannot create hard links"
)
def test_a_hardlinked_member_name_is_not_written_through(env):
    """A file member replaces the name; it never writes into a linked inode."""
    tmp_path, root, sentinel = env
    # What a guest can prepare: a second name, inside the rootfs, for a
    # host file. openat(2) cannot tell it from an ordinary entry.
    os.link(str(sentinel), os.path.join(root, "planted"))

    _extract(tmp_path, root, [
        {"name": "planted", "type": "file", "data": b"layer content"},
    ])

    assert sentinel.read_text() == "SECRET"
    with open(os.path.join(root, "planted"), "rb") as fh:
        assert fh.read() == b"layer content"
