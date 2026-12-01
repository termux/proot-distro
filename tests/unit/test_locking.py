# Tests for proot_distro.locking — focused on ContainerLock.disown(),
# the handover path used by detached (`--detach`) sessions.
#
# A detached session double-forks; the daemon inherits the foreground's
# (inheritable) lock fd, which refers to the SAME open file description.
# os.dup() reproduces that sharing in-process: a dup'd fd shares the
# flock exactly like a fork-inherited one, so we can assert the lock
# stays held after the original handle is released — provided release()
# skips LOCK_UN (disowned).

import fcntl
import os

import pytest

from proot_distro import locking
from proot_distro.locking import ContainerLock


def _exclusive_lock_free(path) -> bool:
    """True iff an independent fd can take LOCK_EX on *path* right now."""
    fd = os.open(path, os.O_RDONLY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    finally:
        os.close(fd)


def test_normal_release_frees_lock_even_with_duplicate_fd():
    # Without disown, release() issues LOCK_UN, which frees the lock for
    # ALL duplicates of the open file description (per flock(2)).
    lock = ContainerLock("box", exclusive=True, command="test")
    assert lock.acquire() is True
    path = locking.container_lock_path("box")
    keeper = os.dup(lock._fd.fileno())  # shares the OFD, like a fork
    try:
        assert _exclusive_lock_free(path) is False  # held
        lock.release()                              # normal LOCK_UN
        assert _exclusive_lock_free(path) is True   # freed despite keeper
    finally:
        os.close(keeper)


def test_disowned_release_keeps_lock_until_duplicate_closes():
    # With disown, release() closes our fd WITHOUT LOCK_UN, so a duplicate
    # (the would-be daemon) keeps the lock held until it too closes.
    lock = ContainerLock("box", exclusive=True, command="test")
    assert lock.acquire() is True
    path = locking.container_lock_path("box")
    keeper = os.dup(lock._fd.fileno())  # stand-in for the forked daemon
    try:
        lock.disown()
        lock.release()
        assert _exclusive_lock_free(path) is False  # still held by keeper
    finally:
        os.close(keeper)
    # Once the last duplicate closes, the lock is gone.
    assert _exclusive_lock_free(path) is True


def test_disown_clears_held_exclusive_registry():
    # release() must still drop the re-entrancy bookkeeping so a later
    # acquire on the same name performs a real flock.
    lock = ContainerLock("box", exclusive=True, command="test")
    assert lock.acquire() is True
    path = locking.container_lock_path("box")
    assert path in locking._held_exclusive
    lock.disown()
    lock.release()
    assert path not in locking._held_exclusive


def test_build_lock_key_accepts_a_lone_surrogate():
    # The reference comes off the command line (push, build -t via a
    # --build-arg), where a byte that is not UTF-8 is a lone surrogate;
    # the key is derived the same total way the manifest-cache key is.
    path = locking._build_lock_path("reg.example/\udcffimg:1", "x86_64")
    assert path.endswith(".lock")
    import hashlib
    ordinary = locking._build_lock_path("reg.example/img:1", "x86_64")
    assert os.path.basename(ordinary) == hashlib.sha256(
        b"reg.example/img:1_x86_64"
    ).hexdigest()[:16] + ".lock"


# ----- CacheLock: a writer's bounded wait ----------------------------------

def _hold_cache_exclusively():
    """flock the cache lock file through a handle of its own; return it."""
    probe = locking.CacheLock(exclusive=False)
    assert probe.acquire()          # creates the file and its directory
    probe.release()
    fd = os.open(probe.lock_path, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def test_a_cache_writer_waits_for_a_short_exclusive_hold():
    import threading
    import time

    fd = _hold_cache_exclusively()
    threading.Timer(0.3, os.close, (fd,)).start()
    writer = locking.CacheLock(exclusive=False, command="install", wait=5)
    started = time.monotonic()
    try:
        assert writer.acquire() is True
    finally:
        writer.release()
    assert 0.2 < time.monotonic() - started < 5


def test_a_cache_writer_gives_up_when_its_wait_is_over():
    import time

    fd = _hold_cache_exclusively()
    try:
        writer = locking.CacheLock(
            exclusive=False, command="install", wait=0.3,
        )
        started = time.monotonic()
        assert writer.acquire() is False
        assert time.monotonic() - started >= 0.3
        # And without a wait it does not wait at all.
        started = time.monotonic()
        assert locking.CacheLock(exclusive=False).acquire() is False
        assert time.monotonic() - started < 0.2
    finally:
        os.close(fd)


def test_a_wait_cut_short_by_ctrl_c_leaves_no_descriptor(monkeypatch):
    fd = _hold_cache_exclusively()
    before = set(os.listdir("/proc/self/fd"))

    def interrupted(_seconds):
        raise KeyboardInterrupt

    monkeypatch.setattr(locking.time, "sleep", interrupted)
    writer = locking.CacheLock(exclusive=False, wait=5)
    try:
        try:
            writer.acquire()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError("the wait swallowed the interrupt")
        assert set(os.listdir("/proc/self/fd")) <= before
    finally:
        os.close(fd)


# ----- busy_locks: this process's own locks --------------------------------

def test_busy_locks_can_leave_out_this_process_own_locks():
    with ContainerLock("box", exclusive=True, command="reset"):
        held = [path for path, _hint in locking.busy_locks()]
        assert locking.container_lock_path("box") in held
        assert locking.busy_locks(ignore_own=True) == []


# ----- who the lock file names ----------------------------------------------

def _line(path):
    with open(path) as fh:
        return fh.readline().split()


def test_a_shared_holder_keeps_a_live_holder_named():
    # The first writer's line must survive a second shared holder, or a
    # refusal reported meanwhile names the wrong command.
    first = locking.CacheLock(exclusive=False, command="build")
    assert first.acquire()
    try:
        second = locking.CacheLock(exclusive=False, command="remove")
        assert second.acquire()
        second.release()
        assert _line(first.lock_path) == [str(os.getpid()), "build"]
    finally:
        first.release()


@pytest.mark.parametrize("content", [
    "999999999 gone\n", "not-a-pid x\n", "-1 x\n", "", "\udcff\n",
])
def test_a_shared_holder_replaces_a_line_naming_nobody(content):
    path = locking.CacheLock(exclusive=False).lock_path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", errors="surrogateescape") as fh:
        fh.write(content)
    lock = locking.CacheLock(exclusive=False, command="install")
    assert lock.acquire()
    try:
        assert _line(path) == [str(os.getpid()), "install"]
    finally:
        lock.release()
