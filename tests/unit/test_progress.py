# Tests for proot_distro.progress — size formatting, the stream byte
# counter and the byte bar that keeps its own count (what the commands
# draw is in tests/integration/test_progress_bars.py).

import io

import pytest

from proot_distro import progress


@pytest.mark.parametrize("n,expected", [
    (0, "0 B"),
    (1, "1 B"),
    (1023, "1023 B"),
    (1024, "1.0 KiB"),
    (1536, "1.5 KiB"),
    (1 << 20, "1.0 MiB"),
    (3 * (1 << 20), "3.0 MiB"),
    (1 << 30, "1.0 GiB"),
    (5 * (1 << 30) + (1 << 29), "5.5 GiB"),
])
def test_fmt_size(n, expected):
    assert progress.fmt_size(n) == expected


def test_byte_counter_read_tally():
    src = io.BytesIO(b"abcdefghij")
    bc = progress.ByteCounter(src)
    assert bc.read(4) == b"abcd"
    assert bc.count == 4
    assert bc.read() == b"efghij"
    assert bc.count == 10


def test_byte_counter_readinto_tally():
    src = io.BytesIO(b"0123456789")
    bc = progress.ByteCounter(src)
    buf = bytearray(5)
    n = bc.readinto(buf)
    assert n == 5
    assert bytes(buf) == b"01234"
    assert bc.count == 5


def test_byte_counter_attr_passthrough():
    src = io.BytesIO(b"data")
    bc = progress.ByteCounter(src)
    # seek/tell are delegated to the wrapped object.
    bc.seek(0)
    assert bc.tell() == 0


def test_progress_active_false_without_tty():
    # Under pytest capture stderr is not a TTY.
    assert progress.progress_active() is False


def test_structured_progress_capture_works_without_tty(capsys):
    events = []
    with progress.capture_progress_events(
        lambda message, current, total, unit, phase, resource: events.append(
            (message, current, total, unit, phase, resource)
        )
    ):
        assert progress.progress_active() is True
        progress.draw_bytes_bar(
            25, 100, label="Downloading", phase="download",
            resource="sha256:abc",
        )
        progress.draw_count_bar(
            3, 10, label="Copying", unit="files", phase="copy",
            resource="box:/tmp",
        )
        progress.clear_bar()

    assert events == [
        ("Downloading", 25, 100, "bytes", "download", "sha256:abc"),
        ("Copying", 3, 10, "files", "copy", "box:/tmp"),
    ]
    assert capsys.readouterr() == ("", "")


def test_bytes_progress_counts_and_redraws_every_so_often():
    step = progress.REDRAW_THRESHOLD_BYTES
    drawn = []
    with progress.capture_progress_events(lambda *event: drawn.append(event)):
        bar = progress.BytesProgress(
            3 * step, noun="packed", phase="layer-pack", resource="box",
        )
        bar.draw()
        for _ in range(3):
            bar.add(step - 1)       # just short of a redraw
            bar.add(1)

    assert drawn == [
        ("packed", done * step, 3 * step, "bytes", "layer-pack", "box")
        for done in range(4)
    ]
