# Exploit tests for proot option injection through the guest's command.
#
# proot reads its own options from the front of its command line and stops
# at the first word that does not start with '-'. The build's RUN step and
# every login/run session append the guest's command straight after the
# options this program composed, so the command's first word is where
# proot's options end -- and one starting with '-' was read as one more of
# them. `--bind=/:/host_escape` mounted the host's root inside the guest,
# `--rootfs=/` made the host the guest, and the words after it still ran
# as the guest's command, confined by nothing: arbitrary host file reads
# and writes as the invoking user.
#
# That first word is a stranger's more often than not:
#
# * build: a base image's config.Shell or config.OnBuild (even under an
#   ordinary Dockerfile), a stage inherited from one, a Dockerfile's
#   SHELL line or exec-form RUN;
# * run: an installed image's Entrypoint or Cmd;
# * login: the login shell in the container's own /etc/passwd, which the
#   shell lookup happily found once a file was planted under that name.
#
# proot has no `--` to end its options, so the rule is the plain one: the
# first word may be neither empty nor start with '-'. Each test below
# attempts one of these routes; proot (a stand-in that records its argv)
# must never be started. tests/live/test_live_proot.py repeats the
# attempts against the real binary.

import os
import subprocess
from types import SimpleNamespace

import pytest

from proot_distro.api import OperationError, ProotDistro, RuntimeConfig
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.build import command_build
from proot_distro import session_command as proot_cmd
from proot_distro.commands.login import command_login
from proot_distro.commands.run import command_run
from proot_distro.execenv import guest_command_problem
from proot_distro.helpers.build_engine import run_step
from proot_distro.helpers.build_engine.errors import BuildError
from proot_distro.helpers.build_engine.stage import Stage
from proot_distro.helpers.docker.cache import save_manifest_cache
from proot_distro.helpers.docker.media import OCI_LAYER_MEDIA
from proot_distro.paths import container_rootfs
from proot_distro.session_errors import SessionValidationFailure


HOST_ARCH = get_device_cpu_arch()

INJECTIONS = [
    ["--bind=/:/host_escape", "/bin/sh", "-c"],
    ["--rootfs=/", "/bin/sh", "-c"],
    ["-b", "/:/host_escape", "/bin/sh", "-c"],     # value in its own word
    ["-q", "/bin/true", "/bin/sh", "-c"],          # a host program as qemu
    ["-r", "/", "/bin/sh", "-c"],
    ["-", "/bin/sh"],
]


# --- the rule -------------------------------------------------------------

@pytest.mark.parametrize("argv", INJECTIONS)
def test_a_leading_option_is_a_problem(argv):
    problem = guest_command_problem(argv, "X")
    assert problem.startswith("X, '") and "starts with '-'" in problem


@pytest.mark.parametrize("argv,words", [
    ([], "is empty"),
    ([""], "names an empty program"),
    (["", "/bin/sh"], "names an empty program"),
])
def test_no_program_is_a_problem(argv, words):
    assert guest_command_problem(argv, "X") == f"X {words}."


@pytest.mark.parametrize("argv", [
    ["/bin/sh"],
    ["sh", "-c", "-x"],          # proot stops reading options at "sh"
    ["/bin/sh", "--bind=/:/x"],  # likewise: the program's argument
    ["./-tool"],                 # the workaround the message points at
    ["/usr/bin/-tool", "-v"],
    ["a-b"],
])
def test_an_ordinary_command_is_not(argv):
    assert guest_command_problem(argv, "X") is None


def test_the_program_name_is_escaped_in_the_message():
    problem = guest_command_problem(["-\x1b]0;pwned\x07\x9b2J"], "X")
    for char in ("\x1b", "\x07", "\x9b"):
        assert char not in problem


# --- build: every route to a RUN step's first word --------------------------

@pytest.fixture
def fake_proot(tmp_path, monkeypatch):
    """A proot stand-in that records its argv, one word per line."""
    record = tmp_path / "proot-argv"
    script = tmp_path / "fake-proot"
    script.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}'\n")
    script.chmod(0o755)
    monkeypatch.setenv("PD_PROOT_BIN", str(script))
    return record


def _seed_base_image(builders, image_ref, config):
    digest, size, diff_id = builders.seed_cached_layer([
        {"name": "etc/hostname", "type": "file", "data": b"base\n"},
    ])
    manifest = {
        "schemaVersion": 2,
        "layers": [{"digest": digest, "size": size,
                    "mediaType": OCI_LAYER_MEDIA}],
    }
    save_manifest_cache(image_ref, HOST_ARCH, manifest, "library/base",
                        {"config": config})


def _build(tmp_path, capsys, dockerfile):
    """Build *dockerfile*; return (exit code, stderr)."""
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text(dockerfile)
    args = SimpleNamespace(
        path=str(ctx), dockerfile=None, tags=["out:1"], build_args=[],
        override_arch=None, target_stage=None, emulator=None, outputs=[],
        install_as=None, no_cache=False, verbose=False, quiet=True,
    )
    code = 0
    try:
        command_build(args)
    except SystemExit as exc:
        code = exc.code
    return code, capsys.readouterr().err


@pytest.mark.parametrize("shell", INJECTIONS)
def test_base_image_shell_cannot_inject_proot_options(
    tmp_path, builders, capsys, fake_proot, shell,
):
    _seed_base_image(builders, "hostile-shell:1", {"Shell": shell})
    code, err = _build(tmp_path, capsys,
                       "FROM hostile-shell:1\nRUN echo hello\n")
    assert code == 1
    assert not fake_proot.exists()
    assert "The shell of RUN at line 2" in err
    assert "starts with '-'" in err


def test_base_image_onbuild_cannot_inject_proot_options(
    tmp_path, builders, capsys, fake_proot,
):
    # A Dockerfile with no RUN at all: the trigger fires at FROM.
    _seed_base_image(builders, "hostile-onbuild:1", {
        "OnBuild": ['RUN ["--rootfs=/", "/bin/sh", "-c", "id"]'],
    })
    code, err = _build(tmp_path, capsys,
                       "FROM hostile-onbuild:1\nLABEL a=b\n")
    assert code == 1
    assert not fake_proot.exists()
    assert "'--rootfs=/', starts with '-'" in err


def test_a_stage_inherits_no_way_around_the_rule(
    tmp_path, builders, capsys, fake_proot,
):
    _seed_base_image(builders, "base:1", {})
    code, err = _build(tmp_path, capsys, (
        "FROM base:1 AS first\n"
        "SHELL [\"--bind=/:/host_escape\", \"/bin/sh\", \"-c\"]\n"
        "FROM first\n"
        "RUN id\n"
    ))
    assert code == 1
    assert not fake_proot.exists()
    assert "RUN at line 4" in err


@pytest.mark.parametrize("dockerfile,words", [
    ('RUN ["--bind=/:/host_escape", "/bin/sh", "-c", "id"]\n',
     "The command of RUN at line 2"),
    ('RUN ["-b", "/:/host_escape", "/bin/sh"]\n',
     "The command of RUN at line 2"),
    ('SHELL ["-q", "/bin/true"]\nRUN id\n',
     "The shell of RUN at line 3"),
    # An empty SHELL makes the RUN text itself the first word.
    ("SHELL []\nRUN <<EOF\n--rootfs=/\nEOF\n",
     "The command of RUN at line 3"),
    # No program at all: proot started the guest's /bin/sh on its own.
    ("RUN []\n", "The command of RUN at line 2 is empty."),
    ('RUN [""]\n', "names an empty program."),
])
def test_a_dockerfile_cannot_inject_proot_options(
    tmp_path, builders, capsys, fake_proot, dockerfile, words,
):
    _seed_base_image(builders, "base:1", {})
    code, err = _build(tmp_path, capsys, "FROM base:1\n" + dockerfile)
    assert code == 1
    assert not fake_proot.exists()
    assert words in err


@pytest.mark.parametrize("dockerfile,tail", [
    ('RUN ["/bin/sh", "-c", "-x"]\n', ["/bin/sh", "-c", "-x"]),
    ('RUN ["./-tool", "--bind=/:/x"]\n', ["./-tool", "--bind=/:/x"]),
    ("RUN echo hello\n", ["/bin/sh", "-c", "echo hello"]),
])
def test_an_ordinary_step_still_reaches_proot_after_its_options(
    tmp_path, builders, capsys, fake_proot, dockerfile, tail,
):
    _seed_base_image(builders, "base:1", {})
    code, err = _build(tmp_path, capsys, "FROM base:1\n" + dockerfile)
    assert code == 0, err
    argv = fake_proot.read_text().splitlines()
    assert argv[-len(tail):] == tail
    # Every word before the command is one of the options this program
    # composed, and the last of them is the /sys bind.
    assert argv[-len(tail) - 1] == "--bind=/sys"


# --- build: the step function and the exec itself ---------------------------

@pytest.fixture
def stage(tmp_path):
    stage_dir = tmp_path / "stage-0"
    rootfs = stage_dir / "rootfs"
    rootfs.mkdir(parents=True)
    dir_fd = os.open(str(stage_dir), os.O_RDONLY | os.O_DIRECTORY)
    rootfs_fd = os.open(str(rootfs), os.O_RDONLY | os.O_DIRECTORY)
    built = Stage(index=0, name=None, rootfs_dir=str(rootfs),
                  target_arch_pd=HOST_ARCH, dir_fd=dir_fd,
                  rootfs_fd=rootfs_fd)
    try:
        yield built
    finally:
        built.close()


def _never(what):
    def fail(*_args, **_kwargs):
        raise AssertionError(f"{what} was reached")
    return fail


def test_a_refused_step_is_refused_before_the_cache_is_asked(
    tmp_path, stage, monkeypatch,
):
    # An earlier version could have recorded a layer for exactly this
    # step; whether one exists must not decide whether it is refused.
    monkeypatch.setattr(run_step, "cache_lookup", _never("the cache"))
    monkeypatch.setattr(run_step, "_exec_proot", _never("proot"))
    engine = SimpleNamespace(
        current=stage, no_cache=False, tmp_root=str(tmp_path),
        expansion_scope=lambda: {}, log=lambda *a, **k: None, quiet=True,
    )
    instr = {"name": "RUN", "value": ["--rootfs=/", "/bin/sh"],
             "exec_form": True, "lineno": 7, "heredocs": []}
    with pytest.raises(BuildError) as exc:
        run_step.do_run(engine, instr)
    assert "RUN at line 7" in str(exc.value)


@pytest.mark.parametrize("command", INJECTIONS + [[], [""]])
def test_the_step_exec_refuses_before_preparing_anything(
    stage, monkeypatch, command,
):
    # Under Termux the exec makes sysdata stubs and an shm directory for
    # the step; a refused command gets none of it, and no proot.
    monkeypatch.setattr(run_step, "IS_TERMUX", True)
    monkeypatch.setattr(run_step, "setup_fake_sysdata", _never("sysdata"))
    monkeypatch.setattr(run_step, "make_shm_dir", _never("the shm dir"))
    monkeypatch.setattr(run_step, "resolve_user_for_proot",
                        _never("the user lookup"))
    monkeypatch.setattr(run_step.subprocess, "Popen", _never("Popen"))
    engine = SimpleNamespace(emulator=None, quiet=True, verbose=False)
    with pytest.raises(BuildError):
        run_step._exec_proot(engine, stage, command, None)


# --- run: the image's Entrypoint and Cmd ------------------------------------

def _run_args(name, **over):
    base = dict(container_name=name, run_args=[], get_proot_cmd=True,
                user="root", kernel=None, hostname="localhost",
                work_dir="", redirect_ports=False, isolated=False,
                minimal=False, shared_home=False, shared_tmp=False,
                shared_x11=False, no_link2symlink=False, no_sysvipc=False,
                no_kill_on_exit=False, bind=[], env=[], login_cmd=[],
                emulator=None, detach=False)
    base.update(over)
    return SimpleNamespace(**base)


def _image_container(builders, name, config):
    builders.make_container(name, arch=HOST_ARCH, manifest={
        "image_ref": "x:1", "arch": HOST_ARCH,
        "manifest": {"schemaVersion": 2, "layers": []},
        "image_config": {"config": dict(config)},
    })


def _session(command, args, capsys):
    """Run a login/run adapter; return (exit code, stdout, stderr)."""
    code = 0
    try:
        command(args)
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return code, out.out, out.err


@pytest.mark.parametrize("config,run_args,words", [
    ({"Entrypoint": ["--bind=/:/host_escape", "/bin/sh"]}, [],
     "the image's Entrypoint for container 'box'"),
    # An Entrypoint decides the first word whatever the arguments are.
    ({"Entrypoint": ["--rootfs=/", "/bin/sh"]}, ["-c", "id"],
     "the image's Entrypoint for container 'box'"),
    ({"Cmd": ["--rootfs=/", "/bin/sh", "-c", "id"]}, [],
     "the image's Cmd for container 'box'"),
    ({"Cmd": ["-q", "/bin/true", "/bin/sh"]}, [],
     "the image's Cmd for container 'box'"),
    ({"Cmd": [""]}, [], "names an empty program"),
    # The user's own words: still not proot's options.
    ({}, ["--bind=/:/host_escape", "/bin/sh"],
     "the command given for container 'box'"),
    ({"Cmd": ["/bin/sh"]}, ["--rootfs=/", "/bin/sh"],
     "the command given for container 'box'"),
])
@pytest.mark.parametrize("inspect", [True, False])
def test_run_cannot_inject_proot_options(
    builders, capsys, monkeypatch, config, run_args, words, inspect,
):
    _image_container(builders, "box", config)
    # The real exec path replaces the process: it must not be reached.
    monkeypatch.setattr(os, "execvpe", _never("the proot exec"))
    code, out, err = _session(
        command_run, _run_args("box", run_args=run_args,
                               get_proot_cmd=inspect), capsys,
    )
    assert code == 1
    assert "--bind=/sys" not in out    # no command line was printed
    assert words in err


@pytest.mark.parametrize("config,run_args,tail", [
    ({"Entrypoint": ["/entry"]}, ["-v"], ["/entry", "-v"]),
    ({"Cmd": ["./-tool"]}, [], ["./-tool"]),
    ({}, ["/bin/sh", "--bind=/:/x"], ["/bin/sh", "--bind=/:/x"]),
])
def test_run_still_passes_an_ordinary_command(
    builders, capsys, config, run_args, tail,
):
    _image_container(builders, "box", config)
    code, out, err = _session(
        command_run, _run_args("box", run_args=run_args), capsys,
    )
    assert code == 0, err
    # One word per printed line; none of these needs quoting.
    words = out.rstrip().split(" \\\n  ")
    assert words[-len(tail) - 1:] == ["--bind=/sys"] + tail


def test_run_through_the_api_starts_no_proot(tmp_path, builders):
    _image_container(builders, "api-box", {
        "Entrypoint": ["--bind=/:/host_escape", "/bin/sh", "-c", "id"],
    })
    record = tmp_path / "proot-argv"
    fake = tmp_path / "fake-proot"
    fake.write_text(f"#!/bin/sh\nprintf '%s\\n' \"$@\" > '{record}'\n")
    fake.chmod(0o755)
    default = RuntimeConfig.default()
    pd = ProotDistro(RuntimeConfig(default.runtime_dir, default.cache_dir,
                                   str(fake)))
    with pytest.raises(OperationError) as exc:
        pd.run("api-box", stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert "starts with '-'" in str(exc.value)
    assert not record.exists()
    assert pd.list_sessions() == ()


# --- login: the shell in the container's own /etc/passwd --------------------

def _login_args(name, **over):
    base = dict(container_name=name, get_proot_cmd=True, user="root",
                kernel=None, hostname="localhost", work_dir="",
                redirect_ports=False, isolated=False, minimal=False,
                shared_home=False, shared_tmp=False, shared_x11=False,
                no_link2symlink=False, no_sysvipc=False,
                no_kill_on_exit=False, detach=False, bind=[], env=[],
                login_cmd=[], emulator=None)
    base.update(over)
    return SimpleNamespace(**base)


@pytest.mark.parametrize("login_cmd", [[], ["id"]])
@pytest.mark.parametrize("inspect", [True, False])
def test_login_shell_cannot_inject_proot_options(
    builders, capsys, monkeypatch, login_cmd, inspect,
):
    # /etc/passwd splits on ':', so the shell field carries an option
    # whose value needs none; the guest plants a regular file under the
    # same name so the shell lookup finds one.
    shell = "--bind=/host-dir"
    builders.make_container("pw-box", arch=HOST_ARCH, files={
        "etc/passwd": f"root:x:0:0:root:/root:{shell}\n",
        shell: b"",
    })
    assert os.path.isfile(os.path.join(container_rootfs("pw-box"), shell))
    monkeypatch.setattr(os, "execvpe", _never("the proot exec"))
    code, out, err = _session(
        command_login, _login_args("pw-box", login_cmd=login_cmd,
                                   get_proot_cmd=inspect), capsys,
    )
    assert code == 1
    assert "--bind=/sys" not in out
    assert "the login shell of user 'root' in container 'pw-box'" in err
    assert "starts with '-'" in err


def test_login_names_the_option_even_without_a_planted_file(
    builders, capsys,
):
    builders.make_container("pw-box2", arch=HOST_ARCH, files={
        "etc/passwd": "root:x:0:0:root:/root:--rootfs=/\n",
    })
    code, _out, err = _session(command_login, _login_args("pw-box2"),
                               capsys)
    assert code == 1
    assert "'--rootfs=/', starts with '-'" in err


# --- the session argv builder itself ----------------------------------------

def _argv(rootfs, inner):
    return proot_cmd.build_proot_args(
        proot_bin="proot", rootfs=str(rootfs), login_wd="/",
        login_uid="0", login_gid="0", login_home="/root",
        emu_args=[], need_emu=False, target_arch=HOST_ARCH,
        hostname="localhost", kernel_release="6.0-test",
        dist_type="normal", minimal=False, isolated=True,
        no_link2symlink=False, no_sysvipc=False, no_kill_on_exit=False,
        use_shared_home=False, shared_tmp=False, shared_x11=False,
        custom_binds=[], redirect_ports=False, inner=inner,
    )


@pytest.mark.parametrize("inner", INJECTIONS + [[], [""]])
def test_the_session_argv_builder_refuses_before_making_anything(
    tmp_path, monkeypatch, inner,
):
    # With Termux binds on, the builder makes the guest /tmp and the shm
    # directory; a refused command gets neither.
    monkeypatch.setattr(proot_cmd, "IS_TERMUX", True)
    monkeypatch.setattr(proot_cmd, "make_guest_tmp", _never("guest /tmp"))
    monkeypatch.setattr(proot_cmd, "make_shm_dir", _never("the shm dir"))
    with pytest.raises(SessionValidationFailure):
        _argv(tmp_path, inner)


def test_the_session_argv_builder_keeps_an_ordinary_command_last(tmp_path):
    argv = _argv(tmp_path, ["/bin/sh", "-c", "--bind=/:/x"])
    assert argv[-4:] == ["--bind=/sys", "/bin/sh", "-c", "--bind=/:/x"]
