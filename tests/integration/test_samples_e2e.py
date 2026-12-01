"""Run the samples against real API workers.

tests/unit/test_samples.py drives each sample with stand-in API objects,
which accept whatever they were written to accept. Here the real API runs
its real workers on the sandboxed default storage, which is what the
samples use, so a sample that drifted from the API fails. Only proot is
replaced: by a script that prints its arguments, or acts on a marker in
them.
"""

import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from proot_distro.api import ProotDistro
from proot_distro.paths import container_rootfs


SAMPLES = Path(__file__).parents[2] / "samples"

# Prints its arguments (the guest command among them) unless they hold a
# marker: then it keeps running, like a service, or fails with status 7.
FAKE_PROOT = """#!/bin/sh
case "$*" in
    *pd-sample-sleep*) exec sleep 60 ;;
    *pd-sample-exit-7*) exit 7 ;;
esac
printf 'FAKE-PROOT %s\\n' "$*"
"""


@pytest.fixture
def fake_proot(tmp_path, monkeypatch):
    """Make RuntimeConfig.default() -- the samples' storage -- use it."""
    path = tmp_path / "fake-proot"
    path.write_text(FAKE_PROOT)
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
