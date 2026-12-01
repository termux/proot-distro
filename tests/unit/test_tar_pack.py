# tar_pack.add_file_member() writes exactly the number of content bytes a
# member's header states, whatever the file does while it is read.
#
# tarfile.addfile() writes the header first and raises "unexpected end of
# data" when the file runs short. Callers that caught that and moved on
# left a header with only part of its data. Every later member was read
# back as part of that data, which lost those members without an error.

import errno
import io
import tarfile

import pytest

from proot_distro.helpers.tar_pack import ShortMember, add_file_member


def _info(name, size):
    info = tarfile.TarInfo(name)
    info.size = size
    return info


def _read_back(data):
    with tarfile.open(fileobj=io.BytesIO(data)) as tf:
        return {m.name: tf.extractfile(m).read() for m in tf if m.isreg()}


class _Failing(io.RawIOBase):
    """A file that supplies *good* bytes and then fails with EIO."""

    def __init__(self, good):
        self._good = good
        self.reads_after_failure = 0
        self._failed = False

    def readable(self):
        return True

    def readinto(self, buf):
        if self._failed:
            self.reads_after_failure += 1
        if self._good:
            n = min(len(buf), len(self._good))
            buf[:n] = self._good[:n]
            self._good = self._good[n:]
            return n
        self._failed = True
        raise OSError(errno.EIO, "Input/output error")


class _Regrowing:
    """Short once, then content again: a file truncated and rewritten."""

    def __init__(self):
        self._calls = 0

    def read(self, n):
        self._calls += 1
        return b"A" * min(n, 10) if self._calls == 1 else b"B" * n


def test_a_whole_file_is_packed_as_it_is():
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        assert add_file_member(tf, _info("f", 5), io.BytesIO(b"hello")) \
            is None
    assert _read_back(bio.getvalue()) == {"f": b"hello"}


def test_a_shrunk_file_is_padded_and_later_members_survive():
    """Regression: the members after a short one were lost silently."""
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        short = add_file_member(tf, _info("shrunk", 5000),
                                io.BytesIO(b"x" * 100))
        add_file_member(tf, _info("next", 3), io.BytesIO(b"abc"))

    assert short == ShortMember(4900, None)
    members = _read_back(bio.getvalue())
    assert members["shrunk"] == b"x" * 100 + bytes(4900)
    assert members["next"] == b"abc"


def test_a_short_file_over_several_copy_slices_stays_aligned():
    # tarfile copies in 16 KiB slices; the shortfall lands mid-way.
    size = 3 * 16 * 1024 + 7
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        short = add_file_member(tf, _info("big", size),
                                io.BytesIO(b"y" * 20000))
        add_file_member(tf, _info("next", 3), io.BytesIO(b"abc"))

    assert short.missing == size - 20000
    members = _read_back(bio.getvalue())
    assert members["big"] == b"y" * 20000 + bytes(size - 20000)
    assert members["next"] == b"abc"


def test_a_read_error_is_padded_and_reported():
    source = _Failing(b"z" * 100)
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        short = add_file_member(tf, _info("bad", 40000),
                                io.BufferedReader(source))
        add_file_member(tf, _info("next", 3), io.BytesIO(b"abc"))

    assert short.missing > 0
    assert short.error is not None and short.error.errno == errno.EIO
    members = _read_back(bio.getvalue())
    assert len(members["bad"]) == 40000
    assert members["bad"].endswith(bytes(short.missing))
    assert members["next"] == b"abc"
    # One failure is enough: the file is not read again.
    assert source.reads_after_failure == 0


def test_a_file_that_stops_short_is_not_read_again():
    # Truncated and rewritten while it is read: what follows the early
    # end is zeros, not the new content spliced into the old.
    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        short = add_file_member(tf, _info("f", 40000), _Regrowing())

    assert short.missing == 40000 - 10
    data = _read_back(bio.getvalue())["f"]
    assert data == b"A" * 10 + bytes(40000 - 10)


def test_progress_counts_the_stated_size_padding_included():
    seen = []
    with tarfile.open(fileobj=io.BytesIO(), mode="w") as tf:
        add_file_member(tf, _info("f", 50000), io.BytesIO(b"q" * 10),
                        on_read=seen.append)
    assert sum(seen) == 50000


def test_an_empty_member_reads_nothing():
    class _Untouchable:
        def read(self, n):
            raise AssertionError("an empty member must not be read")

    bio = io.BytesIO()
    with tarfile.open(fileobj=bio, mode="w") as tf:
        assert add_file_member(tf, _info("empty", 0), _Untouchable()) \
            is None
    assert _read_back(bio.getvalue()) == {"empty": b""}


def test_an_error_writing_the_archive_is_not_swallowed():
    class _Full(io.BytesIO):
        def write(self, data):
            raise OSError(errno.ENOSPC, "No space left on device")

    tf = tarfile.open(fileobj=_Full(), mode="w")
    try:
        with pytest.raises(OSError) as exc:
            add_file_member(tf, _info("f", 64 * 1024),
                            io.BytesIO(b"w" * 64 * 1024))
        assert exc.value.errno == errno.ENOSPC
    finally:
        # The end-of-archive blocks fail the same way; the sink is ours,
        # so tarfile leaves it open.
        with pytest.raises(OSError):
            tf.close()
