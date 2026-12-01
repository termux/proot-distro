"""API calls made from threads other than the main one.

API.md's "Threads" section promises what these tests check: a call
works from any thread and runs its callbacks in that thread, one
ProotDistro object can serve several threads at once, Ctrl-C reaches
only the main thread, and cancel_event is what stops a call running
elsewhere. The interactive sample (container_manager_tui.py) relies on
all of it: its operations run in a background thread while the main
thread keeps the screen alive.
"""

import signal
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from proot_distro.api import EventKind, OperationCancelledError, ProotDistro


def _archive(tmp_path, builders, name, files=20):
    archive = tmp_path / f"{name}.tar"
    members = [{"name": "usr/share/threads/", "type": "dir"}]
    members.extend(
        {"name": f"usr/share/threads/item-{index:04d}", "type": "file",
         "data": b"t" * 4096}
        for index in range(files)
    )
    builders.make_tar(str(archive), builders.rootfs_members(members))
    return archive


def test_a_call_in_another_thread_runs_its_callbacks_there(
        tmp_path, builders):
    archive = _archive(tmp_path, builders, "elsewhere")
    seen = []
    pd = ProotDistro(
        event_handler=lambda event: seen.append(threading.current_thread())
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(pd.install, archive, name="elsewhere")
        worker = pool.submit(threading.current_thread).result(timeout=10)
        installed = future.result(timeout=60)

    assert installed.name == "elsewhere"
    assert seen and set(seen) == {worker}
    assert worker is not threading.main_thread()


def test_one_object_serves_several_threads_at_once(tmp_path, builders):
    archives = [_archive(tmp_path, builders, f"shared-{n}") for n in range(3)]
    lock = threading.Lock()
    threads_seen = set()

    def record(event):
        # Called from every thread that uses the object at the same time.
        with lock:
            threads_seen.add(threading.get_ident())

    pd = ProotDistro(event_handler=record)
    barrier = threading.Barrier(len(archives))

    def install(index):
        barrier.wait(timeout=10)
        return pd.install(archives[index], name=f"shared-{index}").name

    with ThreadPoolExecutor(max_workers=len(archives)) as pool:
        names = sorted(pool.map(install, range(len(archives)), timeout=120))

    assert names == ["shared-0", "shared-1", "shared-2"]
    assert len(threads_seen) == len(archives)
    assert [c.name for c in pd.list_containers()] == names


def test_cancel_event_stops_a_call_running_in_another_thread(
        tmp_path, builders):
    archive = _archive(tmp_path, builders, "cancelled", files=1500)
    cancel = threading.Event()
    started = threading.Event()

    def note_progress(event):
        if event.kind is EventKind.PROGRESS and not started.is_set():
            started.set()
            # Hold the install until the main thread has cancelled, so
            # it cannot finish first.
            cancel.wait(timeout=30)

    pd = ProotDistro(event_handler=note_progress)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(pd.install, archive, name="cancelled",
                             cancel_event=cancel)
        assert started.wait(timeout=60)
        cancel.set()
        with pytest.raises(OperationCancelledError) as exc:
            future.result(timeout=60)

    assert exc.value.operation == "install"
    assert ProotDistro().list_containers() == ()


def test_ctrl_c_leaves_a_call_in_another_thread_alone(tmp_path, builders):
    archive = _archive(tmp_path, builders, "unbothered")
    reached = threading.Event()
    release = threading.Event()

    def pause(event):
        if not reached.is_set():
            reached.set()
            release.wait(timeout=30)

    pd = ProotDistro(event_handler=pause)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(pd.install, archive, name="unbothered")
        assert reached.wait(timeout=60)
        # SIGINT is handled in the main thread: KeyboardInterrupt is
        # raised here, and the install in the other thread never sees it.
        # Its worker process has a session of its own, so a terminal's
        # Ctrl-C does not reach it either.
        with pytest.raises(KeyboardInterrupt):
            signal.raise_signal(signal.SIGINT)
        release.set()
        installed = future.result(timeout=60)

    assert installed.name == "unbothered"
