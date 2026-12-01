"""Run the samples against real API workers.

tests/unit/test_samples.py drives each sample with stand-in API objects,
which accept whatever they were written to accept. Here the real API runs
its real workers on the sandboxed default storage, which is what the
samples use, so a sample that drifted from the API fails. Only proot is
replaced: by a script that prints its arguments, or acts on a marker in
them.
"""

import fcntl
import hashlib
import importlib.util
import io
import json
import os
import re
import select
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

import pytest

from proot_distro.api import ProotDistro, RuntimeConfig
from proot_distro.paths import container_rootfs


SAMPLES = Path(__file__).parents[2] / "samples"

# Prints its arguments (the guest command among them) unless they hold a
# marker: then it keeps running like a service, listens on a TCP port like
# a server, or fails with status 7 after saying so.
FAKE_PROOT = """#!/bin/sh
case "$*" in
    *pd-sample-sleep*|*"sleep 1; done"*) exec sleep 60 ;;
    *pd-sample-exit-7*) echo 'service failed: boom'; exit 7 ;;
    *pd-sample-listen-*)
        port=$(printf '%s\\n' "$*" | sed -n 's/.*pd-sample-listen-\\([0-9]*\\).*/\\1/p')
        exec "{python}" "{listen}" "$port" ;;
esac
printf 'FAKE-PROOT %s\\n' "$*"
"""

# What the fake proot runs for pd-sample-listen-PORT: a server that waits.
LISTEN = (
    "import socket, sys, time\n"
    "server = socket.socket()\n"
    "server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
    "server.bind(('127.0.0.1', int(sys.argv[1])))\n"
    "server.listen()\n"
    "time.sleep(60)\n"
)


@pytest.fixture
def fake_proot(tmp_path, monkeypatch):
    """Make RuntimeConfig.default() -- the samples' storage -- use it.

    proot runs with the guest's environment, not this process's, so the
    script names everything it runs by absolute path.
    """
    listen = tmp_path / "listen.py"
    listen.write_text(LISTEN)
    path = tmp_path / "fake-proot"
    path.write_text(FAKE_PROOT.replace("{python}", sys.executable)
                    .replace("{listen}", str(listen)))
    path.chmod(0o755)
    monkeypatch.setenv("PD_PROOT_BIN", str(path))
    return path


def load(name):
    path = SAMPLES / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"e2e_{name}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def rootfs_archive(tmp_path, builders, name="rootfs.tar.gz"):
    archive = tmp_path / name
    builders.make_tar(str(archive), builders.rootfs_members([
        {"name": "etc/os-release", "type": "file", "data": b"ID=e2e\n"},
    ]), compression="gz")
    return archive


def build_context(tmp_path):
    """A context that builds without proot: no RUN step."""
    context = tmp_path / "context"
    (context / "rootfs" / "etc").mkdir(parents=True)
    (context / "rootfs" / "etc" / "hostname").write_text("e2e\n")
    (context / "Dockerfile").write_text(
        'FROM scratch\nCOPY rootfs/ /\nCMD ["/bin/sh"]\n'
    )
    return context


def container_names():
    return [container.name for container in ProotDistro().list_containers()]


def test_list_containers(builders, capfd):
    module = load("list_containers")
    assert module.main() == 0
    assert "No containers are installed." in capfd.readouterr().out

    builders.make_container("e2e-listed")

    assert module.main() == 0
    out = capfd.readouterr().out
    assert "- e2e-listed: local archive (unknown architecture)" in out


def test_install_container(tmp_path, builders, capfd):
    archive = rootfs_archive(tmp_path, builders)

    assert load("install_container").main([str(archive), "e2e-new"]) == 0

    assert f"Installed e2e-new from {archive}" in capfd.readouterr().out
    assert container_names() == ["e2e-new"]


def test_install_container_explains_a_taken_name(tmp_path, builders, capfd):
    archive = rootfs_archive(tmp_path, builders)
    module = load("install_container")
    assert module.main([str(archive), "e2e-taken"]) == 0
    capfd.readouterr()

    assert module.main([str(archive), "e2e-taken"]) == 1

    err = capfd.readouterr().err
    assert "install failed:" in err
    assert "Choose another name" in err


def test_run_command_explains_a_missing_container(fake_proot, capfd):
    assert load("run_command").main(["e2e-missing"]) == 1

    err = capfd.readouterr().err
    assert "start failed:" in err
    assert "list_containers.py shows the installed containers" in err


def test_run_command(builders, fake_proot, capfd):
    builders.make_container("e2e-run")
    module = load("run_command")

    assert module.main(["e2e-run", "--", "echo", "e2e-hello"]) == 0
    out = capfd.readouterr().out
    assert "FAKE-PROOT" in out and "e2e-hello" in out

    assert module.main(["e2e-run", "pd-sample-exit-7"]) == 7
    assert "status 7" in capfd.readouterr().err


def test_list_resources(tmp_path, builders, fake_proot, capfd):
    builders.make_container("e2e-box")
    pd = ProotDistro()
    pd.build(build_context(tmp_path), tags=["e2e/listed:1"])
    session = pd.start_detached("e2e-box", ["pd-sample-sleep"])
    try:
        assert load("list_resources").main([]) == 0
    finally:
        pd.kill_session(session.pid, signal_name="KILL")

    out = capfd.readouterr().out
    assert "e2e-box: local archive [unknown architecture]" in out
    assert re.search(r"e2e/listed:1: [0-9.]+ \w*B, 1 layer, complete", out)
    assert f"pid {session.pid}: e2e-box [login, detached]" in out


def test_list_resources_as_json(tmp_path, builders, fake_proot, capfd):
    builders.make_container("e2e-json")
    pd = ProotDistro()
    pd.build(build_context(tmp_path), tags=["e2e/json:1"])
    session = pd.start_detached("e2e-json", ["pd-sample-sleep"])
    try:
        assert load("list_resources").main(["--json"]) == 0
    finally:
        pd.kill_session(session.pid, signal_name="KILL")

    document = json.loads(capfd.readouterr().out)
    assert [item["name"] for item in document["containers"]] == ["e2e-json"]
    assert document["images"][0]["reference"] == "e2e/json:1"
    assert document["images"][0]["complete"] is True
    assert [item["pid"] for item in document["sessions"]] == [session.pid]
    assert document["sessions"][0]["detached"] is True
    assert "search" not in document


def test_install_and_run(tmp_path, builders, fake_proot, capfd):
    archive = rootfs_archive(tmp_path, builders)

    status = load("install_and_run").main([
        str(archive), "e2e-iar", "--remove", "--", "echo", "e2e-hello",
    ])

    assert status == 0
    out = capfd.readouterr().out
    assert "Installed e2e-iar" in out
    assert re.search(r"Prepared guest command: .*e2e-hello", out)
    assert "stdout:\nFAKE-PROOT" in out
    assert "Removed e2e-iar." in out
    assert container_names() == []


def test_stream_archives_round_trip(tmp_path, builders, capfd):
    builders.make_container("e2e-stream", files={"/etc/e2e-note": b"kept\n"})
    module = load("stream_archives")
    archive = tmp_path / "e2e-stream.tar.gz"

    assert module.main(["backup", "e2e-stream", str(archive)]) == 0
    backup_out = capfd.readouterr().out
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert f"SHA-256: {digest}" in backup_out
    assert "using gzip" in backup_out

    ProotDistro().remove_container("e2e-stream")
    assert module.main(["restore", str(archive)]) == 0

    restore_out = capfd.readouterr().out
    assert "Restored e2e-stream" in restore_out
    assert f"SHA-256: {digest}" in restore_out
    note = Path(container_rootfs("e2e-stream")) / "etc" / "e2e-note"
    assert note.read_bytes() == b"kept\n"


def _sample_process(name, *arguments, **options):
    """Run a sample as its own process, as a shell pipeline would."""
    return subprocess.run(
        [sys.executable, "-s", str(SAMPLES / f"{name}.py"), *arguments],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120,
        **options,
    )


def test_stream_archives_through_a_pipe(builders):
    builders.make_container("e2e-pipe", files={"/etc/e2e-note": b"piped\n"})

    backup = _sample_process("stream_archives", "backup", "e2e-pipe", "-",
                             stdin=subprocess.DEVNULL)
    assert backup.returncode == 0, backup.stderr
    digest = hashlib.sha256(backup.stdout).hexdigest()
    assert f"SHA-256: {digest}".encode() in backup.stderr

    # Back over the same pipe while the container still exists: replaced.
    restore = _sample_process("stream_archives", "restore", "-",
                              input=backup.stdout)
    assert restore.returncode == 0, restore.stderr
    assert b"Replaced the existing container e2e-pipe" in restore.stdout

    ProotDistro().remove_container("e2e-pipe")
    restore = _sample_process("stream_archives", "restore", "-",
                              input=backup.stdout)
    assert restore.returncode == 0, restore.stderr
    assert b"Restored e2e-pipe" in restore.stdout
    note = Path(container_rootfs("e2e-pipe")) / "etc" / "e2e-note"
    assert note.read_bytes() == b"piped\n"


def test_build_image(tmp_path, capfd):
    output = tmp_path / "e2e.oci.tar"

    status = load("build_image").main([
        str(build_context(tmp_path)), "--tag", "e2e/app:1",
        "--output", str(output), "--install-as", "e2e-built",
    ])

    assert status == 0
    out = capfd.readouterr().out
    assert "Built e2e/app:1" in out
    assert f"Exported {output}." in out
    assert "Installed e2e-built." in out
    assert output.is_file()
    assert container_names() == ["e2e-built"]
    assert [image.reference for image in ProotDistro().list_images()] == [
        "e2e/app:1",
    ]


def test_build_image_in_a_pipeline(tmp_path):
    context = build_context(tmp_path)

    built = _sample_process(
        "build_image", str(context), "--tag", "e2e/piped:1",
        "--dockerfile", "-", "--output", "-",
        input=b"FROM scratch\nCOPY rootfs/ /\n",
    )

    assert built.returncode == 0, built.stderr
    with tarfile.open(fileobj=io.BytesIO(built.stdout)) as archive:
        names = archive.getnames()
    assert "oci-layout" in names and "index.json" in names
    assert b"Built e2e/piped:1" in built.stderr
    assert b"Streamed an OCI archive to standard output." in built.stderr


def test_build_image_into_separate_storage(tmp_path, capfd):
    runtime, cache = tmp_path / "runtime", tmp_path / "cache"

    status = load("build_image").main([
        str(build_context(tmp_path)), "--tag", "e2e/isolated:1",
        "--runtime-dir", str(runtime), "--cache-dir", str(cache),
    ])

    assert status == 0
    assert "Built e2e/isolated:1" in capfd.readouterr().out
    # The default storage, shared with the CLI, saw nothing of it.
    assert ProotDistro().list_images() == ()
    assert cache.is_dir()


def free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def stop_sessions():
    """Kill whatever sessions a test leaves in the sandbox's storage."""
    yield
    ProotDistro().kill_all_sessions(signal_name="KILL")


def started_pid(out, container, kind="login"):
    found = re.search(
        rf"Started PID (\d+) in {container} \({kind} session\)", out,
    )
    assert found, out
    return int(found.group(1))


def test_background_service_lifecycle(
        tmp_path, builders, fake_proot, stop_sessions, capfd):
    builders.make_container("e2e-svc")
    module = load("background_service")
    log = tmp_path / "svc.log"
    port = free_port()

    assert module.main([
        "start", "e2e-svc", "--log", str(log), "--port", str(port),
        "--", f"pd-sample-listen-{port}",
    ]) == 0
    out = capfd.readouterr().out
    pid = started_pid(out, "e2e-svc")
    assert f"Log: {log}" in out
    assert f"Port {port} answers." in out
    assert f"background_service.py stop {pid}" in out

    assert module.main(["status"]) == 0
    status = capfd.readouterr().out
    assert re.search(
        rf"^\s*{pid}\s+\d+:\d\d:\d\d\s+e2e-svc\s+.*pd-sample-listen", status,
        re.M,
    ), status

    assert module.main(["stop", str(pid)]) == 0
    assert f"Stopped with SIGTERM: {pid}." in capfd.readouterr().out
    assert ProotDistro().list_sessions() == ()
    assert module.main(["status"]) == 0
    assert "No detached sessions are running." in capfd.readouterr().out


def test_background_service_reports_a_service_that_died(
        tmp_path, builders, fake_proot, stop_sessions, capfd):
    builders.make_container("e2e-dies")
    log = tmp_path / "dies.log"
    port = free_port()

    status = load("background_service").main([
        "start", "e2e-dies", "--log", str(log), "--port", str(port),
        "--", "pd-sample-exit-7",
    ])

    assert status == 1
    err = capfd.readouterr().err
    assert f"exited before port {port} answered" in err
    assert "| service failed: boom" in err


def test_background_service_runs_the_image_entrypoint(
        builders, fake_proot, stop_sessions, capfd):
    builders.make_container("e2e-entry", manifest={
        "image_config": {"config": {"Entrypoint": ["pd-sample-sleep"]}},
    })
    module = load("background_service")

    assert module.main(["start", "e2e-entry", "--entrypoint"]) == 0
    pid = started_pid(capfd.readouterr().out, "e2e-entry", "run")
    assert [(session.pid, session.kind)
            for session in ProotDistro().list_sessions()] == [(pid, "run")]

    assert module.main(["stop", "--container", "e2e-entry"]) == 0
    assert f": {pid}." in capfd.readouterr().out
    assert ProotDistro().list_sessions() == ()


def test_background_service_dry_run_starts_nothing(
        builders, fake_proot, capfd):
    builders.make_container("e2e-dry")

    assert load("background_service").main([
        "start", "e2e-dry", "--dry-run", "--", "pd-sample-sleep",
    ]) == 0

    out = capfd.readouterr().out
    assert "--rootfs=" in out and "pd-sample-sleep" in out
    assert ProotDistro().list_sessions() == ()


def test_background_service_refuses_a_port_already_in_use(
        builders, fake_proot, capfd):
    builders.make_container("e2e-taken-port")
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()
        port = server.getsockname()[1]

        status = load("background_service").main([
            "start", "e2e-taken-port", "--port", str(port),
            "--", "pd-sample-sleep",
        ])

    assert status == 1
    assert f"Port {port} already answers" in capfd.readouterr().err
    assert ProotDistro().list_sessions() == ()


def test_background_service_reports_what_it_cannot_find(fake_proot, capfd):
    module = load("background_service")

    assert module.main(["stop", "999999"]) == 1
    assert "No running session matches 999999." in capfd.readouterr().err

    assert module.main(["start", "e2e-none", "--", "pd-sample-sleep"]) == 1
    err = capfd.readouterr().err
    assert "start_detached failed:" in err
    assert "list_containers.py shows the installed containers" in err


def two_images(tmp_path):
    """e2e/used:1, installed as a container, and e2e/unused:1, not."""
    pd = ProotDistro()
    for name, install_as in (("used", "e2e-user"), ("unused", None)):
        context = tmp_path / name
        (context / "rootfs" / "etc").mkdir(parents=True)
        # Different content, so the images share no layer.
        (context / "rootfs" / "etc" / "hostname").write_text(f"{name}\n")
        (context / "Dockerfile").write_text("FROM scratch\nCOPY rootfs/ /\n")
        pd.build(context, tags=[f"e2e/{name}:1"], install_as=install_as)


def image_references():
    return sorted(image.reference for image in ProotDistro().list_images())


def test_storage_janitor_reports_without_removing(tmp_path, capfd):
    two_images(tmp_path)

    assert load("storage_janitor").main([]) == 0

    out = capfd.readouterr().out
    assert re.search(r"e2e/used:1 \[\w+\] .*: used by e2e-user", out)
    assert re.search(r"e2e/unused:1 \[\w+\] .*: unused, would be removed",
                     out)
    assert "Unused: 1 image(s)" in out
    assert "Nothing was removed." in out
    assert image_references() == ["e2e/unused:1", "e2e/used:1"]


def cache_bytes():
    total = 0
    for folder, _dirs, files in os.walk(ProotDistro().config.cache_dir):
        total += sum(os.lstat(os.path.join(folder, name)).st_size
                     for name in files)
    return total


def test_storage_janitor_removes_unused_images_and_their_layers(
        tmp_path, capfd):
    two_images(tmp_path)
    before = cache_bytes()

    assert load("storage_janitor").main(["--apply", "--yes"]) == 0

    out = capfd.readouterr().out
    assert "Removed 1 image(s)." in out
    # remove_image took the unshared layers with it; nothing was orphaned.
    assert "Freed 0 B of orphan layers." in out
    assert cache_bytes() < before
    assert image_references() == ["e2e/used:1"]
    assert [c.name for c in ProotDistro().list_containers()] == ["e2e-user"]


def test_storage_janitor_deletes_orphan_layers(builders, capfd):
    _digest, size, _diff = builders.seed_cached_layer([
        {"name": "orphan", "type": "file", "data": b"left behind" * 100},
    ])

    assert load("storage_janitor").main(["--apply", "--yes"]) == 0

    out = capfd.readouterr().out
    assert "Removed 0 image(s)." in out
    freed = re.search(r"Freed (\d+) B of orphan layers\.", out)
    assert freed and int(freed.group(1)) >= size, out


@pytest.mark.parametrize("argv", [
    ["--keep", "e2e/unused:*"],
    ["--older-than", "1"],
])
def test_storage_janitor_keeps_what_it_is_told_to(tmp_path, capfd, argv):
    two_images(tmp_path)

    assert load("storage_janitor").main(["--apply", "--yes", *argv]) == 0

    assert "Removed 0 image(s)." in capfd.readouterr().out
    assert image_references() == ["e2e/unused:1", "e2e/used:1"]


def test_storage_janitor_will_not_apply_unasked_without_a_terminal(
        tmp_path, capfd):
    two_images(tmp_path)

    # pytest's standard input is not a terminal: no one could answer.
    assert load("storage_janitor").main(["--apply"]) == 2

    assert "add --yes" in capfd.readouterr().err
    assert image_references() == ["e2e/unused:1", "e2e/used:1"]


def rootfs_file(container, path):
    return Path(container_rootfs(container)) / path.lstrip("/")


def snapshot_files(store, container):
    return sorted(path.name for path in (store / container).iterdir())


def test_snapshots_create_list_and_roll_back(tmp_path, builders, capfd):
    builders.make_container("e2e-snap", files={"/etc/state": b"v1\n"})
    module = load("snapshots")
    store = tmp_path / "store"

    assert module.main(["create", "e2e-snap", "--store", str(store)]) == 0
    archive, checksum = snapshot_files(store, "e2e-snap")
    assert re.fullmatch(r"e2e-snap-\d{8}T\d{6}\.\d{6}Z\.tar\.gz", archive)
    assert checksum == archive + ".sha256"
    digest = hashlib.sha256((store / "e2e-snap" / archive).read_bytes())
    assert (store / "e2e-snap" / checksum).read_text() == (
        f"{digest.hexdigest()}  {archive}\n"
    )
    assert (store / "e2e-snap").stat().st_mode & 0o077 == 0
    assert f"Saved {archive}" in capfd.readouterr().out

    assert module.main(["list", "e2e-snap", "--store", str(store)]) == 0
    assert f"{archive}  " in capfd.readouterr().out

    rootfs_file("e2e-snap", "/etc/state").write_bytes(b"v2\n")
    rootfs_file("e2e-snap", "/etc/new").write_bytes(b"later\n")

    assert module.main(["rollback", "e2e-snap", "--store", str(store),
                        "--yes"]) == 0
    out = capfd.readouterr().out
    assert "Checksum verified." in out
    assert "Rolled e2e-snap back to" in out
    assert rootfs_file("e2e-snap", "/etc/state").read_bytes() == b"v1\n"
    assert not rootfs_file("e2e-snap", "/etc/new").exists()


def test_snapshots_rotate_only_their_own_files(tmp_path, builders, capfd):
    builders.make_container("e2e-rot")
    module = load("snapshots")
    store = tmp_path / "store"
    folder = store / "e2e-rot"
    folder.mkdir(parents=True)
    # A link named like the oldest snapshot, to a file outside the store,
    # and a file of the user's own: rotation must leave both alone.
    outside = tmp_path / "precious.tar.gz"
    outside.write_bytes(b"not a snapshot")
    decoy = folder / "e2e-rot-20000101T000000.000000Z.tar.gz"
    decoy.symlink_to(outside)
    (folder / "notes.txt").write_text("mine\n")

    for _ in range(3):
        assert module.main(["create", "e2e-rot", "--store", str(store),
                            "--keep", "2"]) == 0

    archives = [name for name in snapshot_files(store, "e2e-rot")
                if name.endswith(".tar.gz") and name != decoy.name]
    assert len(archives) == 2
    assert "Removed the old snapshot" in capfd.readouterr().out
    for name in archives:
        assert (folder / (name + ".sha256")).is_file()
    assert decoy.is_symlink() and outside.read_bytes() == b"not a snapshot"
    assert (folder / "notes.txt").read_text() == "mine\n"


def test_snapshots_refuse_a_damaged_archive(tmp_path, builders, capfd):
    builders.make_container("e2e-rot2", files={"/etc/state": b"v1\n"})
    module = load("snapshots")
    store = tmp_path / "store"
    assert module.main(["create", "e2e-rot2", "--store", str(store)]) == 0
    archive = next((store / "e2e-rot2").glob("*.tar.gz"))
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    archive.write_bytes(bytes(data))
    rootfs_file("e2e-rot2", "/etc/state").write_bytes(b"v2\n")
    capfd.readouterr()

    assert module.main(["rollback", "e2e-rot2", "--store", str(store),
                        "--yes"]) == 1

    assert "does not match its checksum" in capfd.readouterr().err
    assert rootfs_file("e2e-rot2", "/etc/state").read_bytes() == b"v2\n"


def _changing_after_snapshot(monkeypatch, module, container):
    """Make the guarded command 'change' the container: right after the
    snapshot, as the command would. A fake proot cannot write into it."""
    create = module._create

    def create_then_change(*args, **kwargs):
        snapshot = create(*args, **kwargs)
        rootfs_file(container, "/etc/state").write_bytes(b"broken\n")
        return snapshot

    monkeypatch.setattr(module, "_create", create_then_change)


def test_snapshots_guard_rolls_back_a_failed_command(
        tmp_path, builders, fake_proot, monkeypatch, capfd):
    builders.make_container("e2e-guard", files={"/etc/state": b"good\n"})
    module = load("snapshots")
    _changing_after_snapshot(monkeypatch, module, "e2e-guard")

    status = module.main([
        "guard", "e2e-guard", "--store", str(tmp_path / "store"), "--auto",
        "--", "pd-sample-exit-7",
    ])

    assert status == 7
    captured = capfd.readouterr()
    assert "The command failed (exit status 7)." in captured.err
    assert "Rolled e2e-guard back to" in captured.out
    assert rootfs_file("e2e-guard", "/etc/state").read_bytes() == b"good\n"


def test_snapshots_guard_keeps_a_successful_command_and_asks_otherwise(
        tmp_path, builders, fake_proot, monkeypatch, capfd):
    builders.make_container("e2e-guard2", files={"/etc/state": b"good\n"})
    module = load("snapshots")
    store = tmp_path / "store"
    _changing_after_snapshot(monkeypatch, module, "e2e-guard2")

    assert module.main(["guard", "e2e-guard2", "--store", str(store),
                        "--", "true"]) == 0
    assert "stays as a restore point" in capfd.readouterr().out
    assert rootfs_file("e2e-guard2", "/etc/state").read_bytes() == (
        b"broken\n"
    )

    # Failing without --auto and without a terminal to ask on: nothing is
    # rolled back, and the way to do it is printed.
    assert module.main(["guard", "e2e-guard2", "--store", str(store),
                        "--", "pd-sample-exit-7"]) == 7
    err = capfd.readouterr().err
    assert "To undo its changes: snapshots.py rollback e2e-guard2 " in err
    assert rootfs_file("e2e-guard2", "/etc/state").read_bytes() == (
        b"broken\n"
    )


def oci_archive(tmp_path, builders, config=None):
    archive = tmp_path / "image.oci.tar"
    builders.make_oci_archive(
        str(archive), [builders.rootfs_members()],
        image_ref="e2e/throwaway:1", image_config=config,
    )
    return archive


def temporary_roots():
    return sorted(Path(tempfile.gettempdir()).glob("pd-throwaway-*"))


def test_throwaway_runs_the_entrypoint_and_leaves_nothing(
        tmp_path, builders, fake_proot, capfd):
    archive = oci_archive(tmp_path, builders, {
        "Entrypoint": ["/bin/echo"], "Cmd": ["default"],
    })

    assert load("throwaway_container").main([str(archive), "--",
                                             "e2e-hello"]) == 0

    out = capfd.readouterr().out
    assert re.search(r"FAKE-PROOT .*/bin/echo e2e-hello", out), out
    assert temporary_roots() == []
    # The default storage, shared with the CLI, was never touched.
    assert container_names() == []
    assert ProotDistro().list_images() == ()


def test_throwaway_uses_a_shell_for_a_plain_archive(
        tmp_path, builders, fake_proot, capfd):
    archive = rootfs_archive(tmp_path, builders)

    assert load("throwaway_container").main([str(archive), "--",
                                             "pd-sample-exit-7"]) == 7

    assert "no image configuration; using a login shell" in (
        capfd.readouterr().err
    )
    assert temporary_roots() == []


def test_throwaway_copies_files_in_and_out(
        tmp_path, builders, fake_proot, capfd):
    archive = rootfs_archive(tmp_path, builders)
    source = tmp_path / "data.csv"
    source.write_text("b\na\n")
    result = tmp_path / "out" / "data.csv"
    result.parent.mkdir()

    # The command fails, and the file is still copied out afterwards.
    status = load("throwaway_container").main([
        str(archive), "--copy-in", str(source), "/tmp/data.csv",
        "--copy-out", "/tmp/data.csv", str(result),
        "--", "pd-sample-exit-7",
    ])

    assert status == 7
    assert result.read_text() == "b\na\n"
    assert temporary_roots() == []


def test_throwaway_store_keeps_its_cache_and_sweeps_killed_runs(
        tmp_path, builders, fake_proot, capfd):
    archive = oci_archive(tmp_path, builders, {"Cmd": ["/bin/true"]})
    store = tmp_path / "store"
    module = load("throwaway_container")

    assert module.main([str(archive), "--store", str(store)]) == 0
    private = ProotDistro(RuntimeConfig(store / "runtime", store / "cache"))
    assert private.list_containers() == ()
    # The layers stay cached for the next run.
    assert any(path.is_file() for path in (store / "cache").rglob("*"))
    assert "Removing container" not in capfd.readouterr().err

    # A killed run left one container without a live lease; a live run
    # holds the lease on another.
    private.install(archive, name="throwaway-000000dead000")
    private.install(archive, name="throwaway-00000000a11e")
    live = store / "leases" / "throwaway-00000000a11e.lock"
    with open(live, "w") as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        assert module.main([str(archive), "--store", str(store)]) == 0

    assert "Removed throwaway-000000dead000, which a killed run left." in (
        capfd.readouterr().err
    )
    assert [c.name for c in private.list_containers()] == [
        "throwaway-00000000a11e",
    ]
    # The default storage, shared with the CLI, was never touched.
    assert container_names() == []


def test_throwaway_context_stops_sessions_before_removing(
        tmp_path, builders, fake_proot):
    archive = rootfs_archive(tmp_path, builders)
    module = load("throwaway_container")

    with module.temporary_container(str(archive)) as (pd, info):
        session = pd.start_detached(info.name, ["pd-sample-sleep"])
        assert [s.pid for s in pd.list_sessions()] == [session.pid]
        root = Path(pd.config.runtime_dir).parent

    assert not root.exists()
    assert temporary_roots() == []


# Runs the TUI sample's real main() and logs every frame it draws, read
# back from curses (not from the bytes written: curses redraws only what
# changed, so text on the wire comes in pieces).
_TUI_HARNESS = r"""
import importlib.util
import json
import sys

sample, log_path = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("tui_sample", sample)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
log = open(log_path, "a")
draw = module.ContainerManager._draw


def recording_draw(self):
    draw(self)
    height, width = self.screen.getmaxyx()
    log.write(json.dumps([
        self.screen.instr(y, 0, width).decode("utf-8", "replace").rstrip()
        for y in range(height)
    ]) + "\n")
    log.flush()


module.ContainerManager._draw = recording_draw
status = module.main()
log.write(json.dumps({"exit": status}) + "\n")
log.flush()
raise SystemExit(status)
"""


class _Pty:
    """The TUI sample under a pseudo-terminal, typed at and watched."""

    def __init__(self, tmp_path):
        self.log = tmp_path / "frames.jsonl"
        self.log.touch()
        self.master, slave = os.openpty()
        env = dict(os.environ, TERM="xterm", LINES="24", COLUMNS="100")
        try:
            self.child = subprocess.Popen(
                [sys.executable, "-c", _TUI_HARNESS,
                 str(SAMPLES / "container_manager_tui.py"), str(self.log)],
                stdin=slave, stdout=slave, stderr=slave, env=env,
                cwd=str(tmp_path),
            )
        finally:
            os.close(slave)
        self.written = bytearray()

    def _read_terminal(self):
        while select.select([self.master], [], [], 0)[0]:
            try:
                chunk = os.read(self.master, 65536)
            except OSError:
                return
            if not chunk:
                return
            self.written += chunk

    def records(self):
        return [json.loads(line) for line in
                self.log.read_text().splitlines() if line]

    def wait_for(self, test, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self._read_terminal()
            for record in reversed(self.records()):
                if isinstance(record, dict):
                    if test(record):
                        return record
                    break
                if test(record):
                    return record
            time.sleep(0.05)
        tail = self.records()[-1:] or [bytes(self.written[-2000:])]
        pytest.fail(f"the TUI never got there; last frame: {tail}")

    def type(self, keys):
        os.write(self.master, keys)

    def close(self):
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait()
        self._read_terminal()
        os.close(self.master)


def test_container_manager_tui_shows_its_views_and_quits(tmp_path, builders):
    builders.make_container("e2e-pty")
    tui = _Pty(tmp_path)
    try:
        first = tui.wait_for(lambda frame: isinstance(frame, dict) or any(
            row.startswith("Status: Loaded 1 container(s)")
            for row in frame))
        if isinstance(first, dict):
            pytest.skip(f"no usable terminal: {bytes(tui.written)[-300:]!r}")
        assert any(row.startswith("> e2e-pty ") for row in first)

        tui.type(b"3")
        tui.wait_for(lambda frame: isinstance(frame, list)
                     and frame[3] == "  No sessions are running.")
        tui.type(b"2")
        tui.wait_for(lambda frame: isinstance(frame, list)
                     and frame[3] == "  No cached images.")
        tui.type(b"q")
        assert tui.wait_for(lambda record: isinstance(record, dict)) == {
            "exit": 0,
        }
        assert tui.child.wait(timeout=30) == 0
    finally:
        tui.close()
    assert b"Traceback" not in tui.written


def test_tour_runs_every_step_and_leaves_nothing(
        tmp_path, builders, fake_proot, capfd):
    archive = rootfs_archive(tmp_path, builders)

    status = load("tour").main(["--yes", "--offline", "--image",
                                str(archive)])

    out = capfd.readouterr().out
    assert status == 0, out
    assert "== 1/13 Storage of its own ==" in out
    assert out.rstrip().endswith("show each part at work.")
    # The code shown is the code run: a line of each step's body.
    assert "    t.pd = ProotDistro(config, event_handler=show_event)" in out
    assert "    t.pd.sync(site, f\"{t.name}:/srv/site\", checksum=True, " \
        "delete=True)" in out
    assert out.count("(skipped here)") == 2   # search, run()
    assert "Installed: ContainerInfo(name='tour'" in out
    assert "Moved back: <h1>hello</h1>" in out
    assert "Synced: ['css', 'css/style.css', 'index.html']" in out
    assert re.search(r"Running: \[\d+\]", out)
    assert re.search(r"Restored tour beside \['tour', 'tour-before'\]", out)
    assert "Not for this container:" in out
    assert "Cancelled. Installed: ['tour']" in out
    assert "That was the tour." in out
    assert sorted(Path(tempfile.gettempdir()).glob("pd-tour-*")) == []
    # The default storage, shared with the CLI, was never touched.
    assert container_names() == []


def test_tour_stops_when_asked_and_still_cleans_up(
        tmp_path, builders, fake_proot, monkeypatch, capfd):
    archive = rootfs_archive(tmp_path, builders)
    module = load("tour")
    monkeypatch.setattr(sys, "stdin", type("Tty", (), {
        "isatty": staticmethod(lambda: True),
    })())
    answers = iter(["", "", "q"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert module.main(["--offline", "--image", str(archive)]) == 0

    out = capfd.readouterr().out
    assert "Installed: ContainerInfo(name='tour'" in out
    assert "Stopped." in out
    assert sorted(Path(tempfile.gettempdir()).glob("pd-tour-*")) == []
