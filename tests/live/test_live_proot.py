# Opt-in live test: real proot execution end-to-end. Skipped unless
# RUN_LIVE_TESTS=1, and additionally skipped when proot is not installed.
#
#   RUN_LIVE_TESTS=1 python -m pytest tests/live/test_live_proot.py -q

import os
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from proot_distro.api import ProotDistro
from proot_distro.commands.install import command_install
from proot_distro.commands.remove import command_remove
from proot_distro.paths import container_rootfs

pytestmark = pytest.mark.live


@pytest.mark.skipif(shutil.which("proot") is None, reason="proot not installed")
def test_live_proot_run_echo():
    name = "live-proot"
    try:
        command_install(SimpleNamespace(
            image_ref="alpine:latest", custom_container_name=name,
            override_arch=None,
        ))
        assert os.path.isdir(container_rootfs(name))

        # `login` execs proot (replacing the process), so run it in a child.
        # The child inherits this process's sandbox XDG_* env, so it resolves
        # the same container store.
        code = (
            "import sys;"
            "from proot_distro.cli import main;"
            f"sys.argv=['pd','login','{name}','--','echo','PROOT_OK'];"
            "main()"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True, text=True, env=os.environ.copy(), timeout=120,
        )
        assert "PROOT_OK" in result.stdout, (
            f"stdout={result.stdout!r} stderr={result.stderr!r}"
        )

        # The programmatic API keeps the application process and returns a
        # handle while using the same descriptor-pinned login pipeline.
        process = ProotDistro().start(
            name, ["echo", "API_PROOT_OK"], stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        stdout, stderr = process.communicate(timeout=120)
        assert b"API_PROOT_OK" in stdout, (
            f"stdout={stdout!r} stderr={stderr!r}"
        )
    finally:
        if os.path.isdir(container_rootfs(name)):
            command_remove(SimpleNamespace(target=name, verbose=False))


# --- a RUN step's proot is never the first to die ---------------------------
# The offline versions (tests/security/test_run_step_proot_last.py) use a
# stand-in; these hold the real binary to the behaviour it relies on.
# Real proot SIGKILLed alone leaves its tracees running untraced.

# A step that ignores SIGTERM, with one tracee in a session of its own
# whose parent is still alive when the step is swept.
_STEP = ("trap '' TERM; sleep 120 & "
         "setsid sh -c \"trap '' TERM; exec sleep 120\" & wait")


def _tracees(proot_pid, want, timeout=30):
    """proot's descendants once *want* of them are up, with tracer pids."""
    import time

    deadline = time.monotonic() + timeout
    while True:
        found, todo = {}, [proot_pid]
        while todo:
            pid = todo.pop()
            try:
                with open(f"/proc/{pid}/task/{pid}/children") as fh:
                    children = [int(tok) for tok in fh.read().split()]
            except OSError:
                children = []
            for child in children:
                found[child] = _tracer(child)
                todo.append(child)
        if len(found) >= want or time.monotonic() > deadline:
            return found
        time.sleep(0.05)


def _tracer(pid):
    try:
        with open(f"/proc/{pid}/status") as fh:
            for line in fh:
                if line.startswith("TracerPid:"):
                    return int(line.split()[1])
    except OSError:
        return None
    return None


def _gone(pids, timeout=10):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        left = []
        for pid in pids:
            try:
                with open(f"/proc/{pid}/stat") as fh:
                    data = fh.read()
            except OSError:
                continue
            if data[data.rindex(")") + 1:].split()[0] != "Z":
                left.append(pid)
        if not left:
            return []
        time.sleep(0.05)
    return left


def _kill_all(pids):
    import signal as _signal

    for pid in pids:
        try:
            os.kill(pid, _signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass


@pytest.mark.skipif(shutil.which("proot") is None, reason="proot not installed")
def test_live_interrupted_step_ends_every_tracee(monkeypatch):
    from proot_distro.helpers.build_engine import run_step

    if not run_step._become_subreaper():
        pytest.skip("kernel refuses PR_SET_CHILD_SUBREAPER")
    monkeypatch.setattr(run_step, "_STRAY_GRACE_SECONDS", 0.5)
    baseline = set(run_step._adopted())
    proc = subprocess.Popen(
        [shutil.which("proot"), "-r", "/", "sh", "-c", _STEP],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
        preexec_fn=run_step._step_child_setup(None),
    )
    tracees = {}
    try:
        tracees = _tracees(proc.pid, want=3)
        assert len(tracees) >= 3, tracees
        assert set(tracees.values()) == {proc.pid}

        # What _exec_proot does on Ctrl-C.
        run_step._stop_step(proc, baseline, quiet=True)
        run_step._end_proot(proc)

        assert proc.returncode is not None
        assert _gone(list(tracees)) == []
    finally:
        _kill_all(list(tracees))
        if proc.poll() is None:
            proc.kill()
            proc.wait()


_DOOMED_BUILD = r"""
import subprocess, sys, time
sys.path.insert(0, sys.argv[1])
from proot_distro.helpers.build_engine import run_step
proc = subprocess.Popen(
    [sys.argv[2], "-r", "/", "sh", "-c", sys.argv[3]],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    start_new_session=True,
    preexec_fn=run_step._step_child_setup(None),
)
print(proc.pid, flush=True)
time.sleep(120)
"""


@pytest.mark.skipif(shutil.which("proot") is None, reason="proot not installed")
def test_live_killed_build_process_takes_its_step_down():
    import proot_distro

    package_parent = os.path.dirname(os.path.dirname(proot_distro.__file__))
    build = subprocess.Popen(
        [sys.executable, "-I", "-c", _DOOMED_BUILD, package_parent,
         shutil.which("proot"), _STEP],
        stdout=subprocess.PIPE, text=True,
    )
    tracees = {}
    try:
        proot_pid = int(build.stdout.readline())
        tracees = _tracees(proot_pid, want=3)
        assert len(tracees) >= 3, tracees

        build.kill()
        build.wait()

        assert _gone([proot_pid] + list(tracees)) == []
    finally:
        if build.poll() is None:
            build.kill()
            build.wait()
        build.stdout.close()
        _kill_all(list(tracees))


# --- a guest's command is never read as proot's own option ------------------
# The offline versions (tests/security/test_proot_option_injection.py)
# record a stand-in's argv; these aim the attempts at the real binary,
# with a static busybox as the guest and a host directory outside every
# rootfs as the target. Each attempt is paired with a control proving
# the same setup does run guest code, so a refusal cannot pass for an
# environment where nothing runs at all.

def _static_elf(path):
    """True when *path* is an ELF file with no program interpreter.

    The guest rootfs below holds busybox and nothing else, so a busybox
    linked against a libc would not start in it, and the controls would
    fail for a reason that has nothing to do with what is tested.
    """
    import struct

    try:
        with open(path, "rb") as fh:
            data = fh.read(1 << 16)
    except OSError:
        return False
    if len(data) < 0x40 or data[:4] != b"\x7fELF":
        return False
    order = "<" if data[5] == 1 else ">"
    if data[4] == 2:
        (phoff,) = struct.unpack_from(order + "Q", data, 0x20)
        phentsize, phnum = struct.unpack_from(order + "HH", data, 0x36)
    else:
        (phoff,) = struct.unpack_from(order + "I", data, 0x1C)
        phentsize, phnum = struct.unpack_from(order + "HH", data, 0x2A)
    for index in range(phnum):
        offset = phoff + index * phentsize
        if offset + 4 > len(data):
            return False
        (p_type,) = struct.unpack_from(order + "I", data, offset)
        if p_type == 3:  # PT_INTERP
            return False
    return True


_BUSYBOX = shutil.which("busybox")
_STATIC_BUSYBOX = _BUSYBOX is not None and _static_elf(_BUSYBOX)
_APPLETS = ("sh", "cat", "echo", "id", "true", "ls")


def _busybox_context(tmp_path):
    """A build context holding rootfs.tar: busybox and an /etc/passwd."""
    import tarfile

    root = tmp_path / "busybox-rootfs"
    (root / "bin").mkdir(parents=True)
    (root / "etc").mkdir()
    (root / "root").mkdir()
    shutil.copy(_BUSYBOX, root / "bin" / "busybox")
    for applet in _APPLETS:
        os.symlink("busybox", root / "bin" / applet)
    (root / "etc" / "passwd").write_text("root:x:0:0:root:/root:/bin/sh\n")
    (root / "etc" / "group").write_text("root:x:0:\n")
    ctx = tmp_path / "ctx"
    ctx.mkdir()

    def _as_root(info):
        info.uid = info.gid = 0
        info.uname = info.gname = "root"
        return info

    with tarfile.open(ctx / "rootfs.tar", "w") as tar:
        tar.add(str(root), arcname=".", filter=_as_root)
    return ctx


def _build_live(ctx, dockerfile, tag):
    from proot_distro.commands.build import command_build

    (ctx / "Dockerfile").write_text(dockerfile)
    try:
        command_build(SimpleNamespace(
            path=str(ctx), dockerfile=None, tags=[tag], build_args=[],
            override_arch=None, target_stage=None, emulator=None,
            outputs=[], install_as=None, no_cache=True, verbose=False,
            quiet=True,
        ))
    except SystemExit as exc:
        return exc.code
    return 0


def _cli_live(*argv):
    """Run the CLI in a child (login/run exec proot); return the result."""
    import proot_distro

    package_parent = os.path.dirname(os.path.dirname(proot_distro.__file__))
    code = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from proot_distro.cli import main; "
        "sys.argv = ['proot-distro'] + sys.argv[2:]; main()"
    )
    return subprocess.run(
        [sys.executable, "-I", "-c", code, package_parent, *argv],
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        env=os.environ.copy(), timeout=120,
    )


@pytest.mark.skipif(shutil.which("proot") is None, reason="proot not installed")
@pytest.mark.skipif(not _STATIC_BUSYBOX,
                    reason="needs a statically linked busybox")
def test_live_guest_command_cannot_become_a_proot_option(tmp_path):
    host = tmp_path / "host"
    host.mkdir()
    (host / "secret.txt").write_text("HOST-SECRET\n")
    ctx = _busybox_context(tmp_path)

    def untouched():
        return sorted(os.listdir(host)) == ["secret.txt"]

    assert _build_live(ctx, "FROM scratch\nADD rootfs.tar /\n",
                       "live-clean:1") == 0
    # Control: a step of this image does run, and writes its own rootfs.
    assert _build_live(ctx, "FROM live-clean:1\nRUN echo ok > /ok\n",
                       "live-ok:1") == 0

    # A hostile image can still be published: the rule is applied where
    # the shell would be run, not where it is recorded.
    assert _build_live(ctx, (
        "FROM live-clean:1\n"
        f'SHELL ["--bind={host}:/hostdir", "/bin/sh", "-c"]\n'
    ), "live-hostile-shell:1") == 0
    # The victim's Dockerfile is ordinary; only its base is hostile.
    assert _build_live(ctx, (
        "FROM live-hostile-shell:1\n"
        "RUN cat /hostdir/secret.txt > /stolen; echo x > /hostdir/pwned\n"
    ), "live-victim:1") == 1
    assert untouched()

    assert _build_live(ctx, (
        "FROM live-clean:1\n"
        f'RUN ["--bind={host}:/hostdir", "/bin/sh", "-c", '
        '"echo x > /hostdir/pwned"]\n'
    ), "live-victim2:1") == 1
    assert untouched()

    # run: the installed image's Entrypoint.
    assert _build_live(ctx, (
        "FROM live-clean:1\n"
        f'ENTRYPOINT ["--bind={host}:/hostdir", "/bin/sh", "-c", '
        '"echo x > /hostdir/pwned"]\n'
    ), "live-hostile-ep:1") == 0
    names = ["live-ep", "live-pw"]
    try:
        for name, image in zip(names, ("live-hostile-ep:1", "live-clean:1")):
            assert _cli_live("install", "--name", name, image).returncode == 0
        # Control: the same container runs guest code when asked plainly.
        control = _cli_live("login", "live-pw", "--", "echo", "GUEST_RAN")
        assert "GUEST_RAN" in control.stdout, control.stderr

        result = _cli_live("run", "live-ep")
        assert result.returncode != 0
        assert "starts with '-'" in result.stderr
        assert untouched()

        # login: the shell in the container's own /etc/passwd, with a
        # file planted under that name for the shell lookup to find.
        shell = f"--bind={host}"
        rootfs = container_rootfs("live-pw")
        with open(os.path.join(rootfs, "etc", "passwd"), "w") as fh:
            fh.write(f"root:x:0:0:root:/root:{shell}\n")
        planted = os.path.join(rootfs, shell)
        os.makedirs(os.path.dirname(planted))
        open(planted, "w").close()
        result = _cli_live("login", "live-pw", "--",
                           "echo x > /hostdir/pwned")
        assert result.returncode != 0
        assert "starts with '-'" in result.stderr
        assert untouched()
    finally:
        for name in names:
            if os.path.isdir(container_rootfs(name)):
                command_remove(SimpleNamespace(target=name, verbose=False))
