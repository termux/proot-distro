"""Locks that protect the download cache hold across every storage using it.

One cache folder can serve several runtime folders: two XDG_DATA_HOME
values with one XDG_CACHE_HOME, or two API RuntimeConfigs naming the same
cache. The locks that kept `clear-cache --orphan/--build-cache` away from
a build or an install, and builds of one tag away from each other, lived
in the runtime folder, so a command using another runtime folder never
saw them: its sweep deleted the layers a build had written but not yet
referenced, and a second build of the tag ran alongside the first. The
cache's own locks now live in the cache (locking.py).
"""

import fcntl
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from proot_distro import locking
from proot_distro.api import BusyError, ProotDistro, RuntimeConfig
from proot_distro.locking import BuildLock, CacheLock


def _context(tmp_path, name, content):
    context = tmp_path / name
    (context / "rootfs" / "etc").mkdir(parents=True)
    (context / "rootfs" / "etc" / "marker").write_text(content)
    (context / "Dockerfile").write_text(
        "FROM scratch\nCOPY rootfs/ /\nRUN wait-for-the-release\n"
    )
    return context


def _waiting_proot(tmp_path):
    """A stand-in proot for RUN steps: says it started, waits for release.

    The build is then inside its locks, with its COPY layer on disk and
    referenced by nothing yet -- the state a sweep must not act on.
    """
    started, release = tmp_path / "started", tmp_path / "release"
    proot = tmp_path / "waiting-proot"
    proot.write_text(
        "#!/bin/sh\n"
        f": > '{started}'\n"
        f"while [ ! -e '{release}' ]; do sleep 0.05; done\n"
    )
    proot.chmod(0o755)
    return proot, started, release


def _storage(tmp_path, runtime, cache, proot=None):
    return ProotDistro(RuntimeConfig(tmp_path / runtime, cache, proot))


def _wait_for(path):
    deadline = time.monotonic() + 60
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        time.sleep(0.02)


def test_a_build_in_one_runtime_holds_off_another_runtime(tmp_path):
    cache = tmp_path / "shared-cache"
    proot, started, release = _waiting_proot(tmp_path)
    building = _storage(tmp_path, "runtime-b", cache, proot)
    other = _storage(tmp_path, "runtime-a", cache, proot)

    with ThreadPoolExecutor(max_workers=1) as pool:
        build = pool.submit(building.build, _context(tmp_path, "b", "b\n"),
                            tags=["shared/built:1"])
        try:
            _wait_for(started)

            # The sweeps would take the COPY layer for an orphan.
            with pytest.raises(BusyError) as orphan:
                other.clear_cache(orphan=True)
            with pytest.raises(BusyError):
                other.clear_cache(build_cache=True)
            assert "using the download cache" in str(orphan.value)
            # And the tag is the building runtime's until it is done.
            with pytest.raises(BusyError) as rebuild:
                other.build(_context(tmp_path, "a", "a\n"),
                            tags=["shared/built:1"])
            assert "shared/built:1" in str(rebuild.value)
        finally:
            release.touch()
        result = build.result(timeout=120)

    assert [image.reference for image in result.images] == ["shared/built:1"]
    # Every layer of the image the build stored survived, seen from
    # either runtime folder.
    for storage in (building, other):
        (image,) = storage.list_images()
        assert image.complete
    # With nothing running, the other runtime's sweep goes ahead.
    other.clear_cache(orphan=True)
    (image,) = other.list_images()
    assert image.complete


def test_a_sweep_keeps_every_cache_writer_out_until_it_is_done(
        tmp_path, builders):
    # Stand in for a sweep running in the default storage: it holds the
    # cache lock exclusively for as long as it works. A worker for
    # another runtime folder sharing that cache must not start meanwhile.
    archive = tmp_path / "rootfs.tar"
    builders.make_tar(str(archive), builders.rootfs_members())
    cache = ProotDistro().config.cache_dir
    other = _storage(tmp_path, "other-runtime", cache)
    sweep = CacheLock(exclusive=True, command="clear-cache")
    assert sweep.acquire()
    try:
        with pytest.raises(BusyError) as exc:
            other.install(archive, name="kept-out")
    finally:
        sweep.release()

    assert "is busy" in str(exc.value) and "clear-cache" in str(exc.value)
    assert other.list_containers() == ()
    assert other.install(archive, name="let-in").name == "let-in"


def test_cache_writers_share_the_cache_with_each_other(tmp_path, builders):
    # Shared, not exclusive: an install proceeds while a build (or any
    # other writer) holds the cache lock.
    archive = tmp_path / "rootfs.tar"
    builders.make_tar(str(archive), builders.rootfs_members())
    writer = CacheLock(exclusive=False, command="build")
    assert writer.acquire()
    try:
        assert ProotDistro().install(archive, name="alongside").name == (
            "alongside"
        )
    finally:
        writer.release()


def test_a_build_lock_of_an_older_version_still_stops_the_sweep(builders):
    # Versions before the move kept build locks under RUNTIME_DIR. A build
    # one of them started before an upgrade still holds that file.
    digest, _size, _diff = builders.seed_cached_layer(
        [{"name": "x", "type": "file", "data": b"1"}]
    )
    os.makedirs(locking._LEGACY_BUILD_LOCKS_DIR, exist_ok=True)
    legacy = os.path.join(locking._LEGACY_BUILD_LOCKS_DIR, "0123abcd.lock")
    with open(legacy, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with pytest.raises(BusyError):
            ProotDistro().clear_cache(orphan=True)

    from proot_distro.helpers.docker.cache import layer_cache_path
    assert os.path.isfile(layer_cache_path(digest))


def test_build_locks_live_in_the_cache():
    lock = BuildLock("repo/image:1", "x86_64")
    cache_locks = os.path.join(ProotDistro().config.cache_dir, "locks")
    assert os.path.dirname(os.path.dirname(lock.lock_path)) == cache_locks
    assert CacheLock(exclusive=False).lock_path == os.path.join(
        cache_locks, "cache.lock"
    )


def test_clearing_the_whole_cache_waits_for_builds_and_keeps_the_locks(
        tmp_path):
    # A full clear deletes every layer a running build uses, so it
    # refuses while one holds its lock, as the sweeps do. When it runs,
    # the lock files stay: it holds cache.lock itself, and deleting a lock
    # file someone holds lets the next taker make a new one beside it --
    # two commands would then both think they hold it.
    context = tmp_path / "ctx"
    (context / "rootfs").mkdir(parents=True)
    (context / "rootfs" / "f").write_text("f\n")
    (context / "Dockerfile").write_text("FROM scratch\nCOPY rootfs/ /\n")
    pd = ProotDistro()
    pd.build(context, tags=["held/lock:1"])
    holder = BuildLock("held/lock:1", "x86_64", command="build")
    assert holder.acquire()
    try:
        with pytest.raises(BusyError) as exc:
            pd.clear_cache()
    finally:
        holder.release()
    assert "build" in str(exc.value)
    (image,) = pd.list_images()
    assert image.complete

    build_inode = os.stat(holder.lock_path).st_ino
    cache_lock = CacheLock(exclusive=False).lock_path
    cache_inode = os.stat(cache_lock).st_ino

    result = pd.clear_cache()

    assert os.stat(holder.lock_path).st_ino == build_inode
    assert os.stat(cache_lock).st_ino == cache_inode
    # Lock files are not cache content: none is counted as left.
    assert result.bytes_after == 0
    assert pd.list_images() == ()


def test_the_sweep_holds_the_cache_while_it_works(monkeypatch, builders):
    # The exclusive lock is taken before the first look at what is
    # referenced and released after the last blob is gone.
    from proot_distro.operations import cache as cache_service

    builders.seed_cached_layer([{"name": "x", "type": "file", "data": b"1"}])
    seen = []
    real = cache_service._remove_orphans

    def probing(*args, **kwargs):
        # flock conflicts are per open file description, so a fresh
        # handle contends for real -- once this process's re-entrancy
        # record, which would wave it through, is set aside.
        path = CacheLock(exclusive=False).lock_path
        held = path in locking._held_exclusive
        locking._held_exclusive.discard(path)
        try:
            probe = CacheLock(exclusive=False, command="install")
            seen.append((held, probe.acquire()))
            probe.release()
        finally:
            if held:
                locking._held_exclusive.add(path)
        return real(*args, **kwargs)

    monkeypatch.setattr(cache_service, "_remove_orphans", probing)
    cache_service.clear_cache(orphan=True)

    assert seen == [(True, False)]
    probe = CacheLock(exclusive=False, command="install")
    assert probe.acquire()
    probe.release()


def test_concurrent_sweeps_refuse_each_other(builders):
    lock = CacheLock(exclusive=True, command="clear-cache")
    assert lock.acquire()
    try:
        locking._held_exclusive.discard(lock.lock_path)
        with pytest.raises(BusyError) as exc:
            ProotDistro().clear_cache(build_cache=True)
    finally:
        locking._held_exclusive.add(lock.lock_path)
        lock.release()
    assert "using the download cache" in str(exc.value)
    assert "clear-cache" in str(exc.value)


def test_holder_threads_do_not_matter(tmp_path, builders):
    # Two API calls for two runtime folders sharing a cache, made from two
    # threads at once, both writers: neither refuses the other.
    archives = []
    for name in ("one", "two"):
        archive = tmp_path / f"{name}.tar"
        builders.make_tar(str(archive), builders.rootfs_members())
        archives.append(archive)
    cache = tmp_path / "cache"
    barrier = threading.Barrier(2)

    def install(index):
        storage = _storage(tmp_path, f"runtime-{index}", cache)
        barrier.wait(timeout=10)
        return storage.install(archives[index], name="same-name").name

    with ThreadPoolExecutor(max_workers=2) as pool:
        names = list(pool.map(install, range(2), timeout=120))

    assert names == ["same-name", "same-name"]
