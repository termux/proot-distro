# The one rule for file names that delete in an image layer.

import pytest

from proot_distro.helpers.whiteouts import (
    cannot_be_stored, is_whiteout, outermost_unstorable,
)


@pytest.mark.parametrize("name", [
    ".wh.passwd", ".wh..wh..opq", ".wh..opq", ".wh.", ".wh..", ".wh...",
])
def test_a_name_with_the_prefix_deletes(name):
    assert is_whiteout(name)
    assert cannot_be_stored(name)
    assert cannot_be_stored(f"etc/{name}")
    assert cannot_be_stored(f"etc/{name}/below")


@pytest.mark.parametrize("name", [
    "foo.wh.bar", "a.wh.", ".wh", ".whatever", "wh.x", ".WH.x", ".w.h.x",
])
def test_the_prefix_elsewhere_in_a_name_means_nothing(name):
    assert not is_whiteout(name)
    assert not cannot_be_stored(name)
    assert not cannot_be_stored(f"etc/{name}/below")


def test_one_entry_stands_for_everything_below_it():
    assert outermost_unstorable([
        "srv/.wh.dir/b", "srv/.wh.dir", "srv/.wh.dir/.wh.c", "srv",
        "etc/.wh.x", "etc/passwd",
    ]) == ["etc/.wh.x", "srv/.wh.dir"]
    assert outermost_unstorable(["etc", "etc/passwd"]) == []
