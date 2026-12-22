#
# Proot-Distro - manage proot containers.
#
# Created by Sylirre <sylirre@termux.dev> for Termux project.
# Development assisted by Claude Code (https://claude.ai/code).
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program. If not, see <http://www.gnu.org/licenses/>.
#

# Architecture: The RUN handler — the only Dockerfile instruction that
# actually executes user code. The flow is:
#
#   1. Build the (shell-form or exec-form) command list, and refuse one
#      whose first word proot would read as its own option
#      (proot_distro.execenv.guest_command_problem).
#   2. Compute the recipe hash and consult the build cache. A hit
#      replays the cached layer; no proot exec.
#   3. Snapshot the rootfs, run the command under proot, snapshot
#      again, diff, and pack the delta into a gzipped layer that's
#      stored under its content digest in LAYER_CACHE_DIR.
#
# A step ends when nothing of it is still running, not when its root
# process exits. Docker gets that from the pid namespace it tears down;
# on Termux proot's --kill-on-exit extension kills its tracees; off
# Termux there was nothing, so `RUN service x start` -- or a plain
# `cmd &` -- left a process writing into the stage rootfs while the
# "after" snapshot was being taken, which makes a layer that differs
# from run to run, and left a daemon running long after the build.
# _stop_step() closes both halves of that: the process group proot
# leads, and the descendants that daemonise out of it, which land back
# on this process because it makes itself a child subreaper first.
#
# proot itself is never what is killed first. It ignores SIGTERM, SIGINT
# and SIGHUP, and it sets no PTRACE_O_EXITKILL, so a SIGKILLed proot does
# not take its tracees with it: they are detached and go on as plain host
# processes with no path translation, where a step's `rm -rf /x` reaches
# the host's /x. Its SIGQUIT handler is the safe way out: it SIGKILLs
# every tracee it has, wherever it sits, and then exits (the same lever
# operations/session_signals.py uses on sessions). So the sweep leaves
# proot alone, _end_proot() ends it with SIGQUIT if it does not exit by
# itself, and the kernel sends it that same SIGQUIT if this process dies
# first (PR_SET_PDEATHSIG): a build killed outright, or an API worker
# force-killed on a second Ctrl-C, no longer leaves its RUN step running.

import ctypes
import os
import signal
import subprocess
import tempfile
import time

from proot_distro.constants import (
    DEFAULT_PATH_ENV,
    DEFAULT_FAKE_KERNEL_RELEASE,
    DEFAULT_FAKE_KERNEL_VERSION,
    IS_TERMUX,
    TERMUX_PREFIX,
    PROGRAM_NAME,
)
from proot_distro import dirfd
from proot_distro.atomic import publish_file
from proot_distro.execenv import (
    CONTAINER_MARKER, guest_command_problem, is_exportable,
    is_host_exec_var,
)
from proot_distro.message import log_info, warn
from proot_distro.arch import (
    ARCH_UNAME_M, get_device_cpu_arch, get_emulator_args, get_proot_bin,
)
from proot_distro.shm import make_guest_tmp, make_shm_dir
from proot_distro.sysdata import setup_fake_sysdata, fake_sysdata_bindings
from proot_distro.helpers.build_cache import (
    compute_recipe_hash, lookup as cache_lookup, record as cache_record,
)
from proot_distro.helpers.build_engine.constants import PREDEFINED_ARGS
from proot_distro.helpers.build_engine.errors import BuildError
from proot_distro.helpers.build_engine.users import resolve_user_for_proot
from proot_distro.helpers.docker import (
    apply_layer, layer_cache_path, open_verified_layer,
)
from proot_distro.helpers.layer_diff import (
    diff_snapshots, has_stray_whiteout, snapshot, write_layer_tar,
)


def do_run(engine, instr):
    """RUN <cmd>: execute command under proot and snapshot the diff into a layer.

    Cache lookup happens first: a recipe-hash hit applies the cached
    layer and skips proot entirely. On a miss, snapshot the rootfs,
    exec under proot, snapshot again, pack the delta into a gzipped
    OCI layer, and record the (recipe-hash → layer) entry.

    A stage whose layers do not hold all of its rootfs does neither (see
    Stage.layers_exact): the parent digest in the recipe would vouch for
    files it knows nothing about. The step that brought it there is not
    recorded either, so the next build runs it, and warns, again.
    """
    stage = engine.current

    if instr["exec_form"]:
        command = list(instr["value"])
        stdin_input = None
    else:
        heredocs = instr.get("heredocs") or []
        if heredocs:
            body = "\n".join(hd["body"] for hd in heredocs)
            command = list(stage.shell) + [body]
        else:
            command = list(stage.shell) + [str(instr["value"])]
        stdin_input = None

    # The command's first word is where proot's own options end (see
    # proot_distro.execenv), and it is a stranger's whenever the shell
    # came from a base image's config or the step from its OnBuild. Asked
    # before the cache, so a step this refuses is refused alike whether
    # or not an earlier version of the program recorded a layer for it.
    if not instr["exec_form"] and stage.shell:
        what = (f"The shell of RUN at line {instr['lineno']} (set by SHELL "
                f"or by the base image)")
    else:
        what = f"The command of RUN at line {instr['lineno']}"
    problem = guest_command_problem(command, what)
    if problem:
        raise BuildError(problem)

    # Cache lookup.
    extra = _run_extra_inputs(engine)
    recipe = compute_recipe_hash(
        stage.parent_layer_digest, instr, extra_inputs=extra
    )
    if not engine.no_cache and stage.layers_exact:
        hit = cache_lookup(recipe)
        if hit is not None:
            cached_fd = _open_recorded_layer(recipe, hit)
            if cached_fd is not None:
                try:
                    rootfs_fd = _rootfs_fd(stage)
                    try:
                        apply_layer(cached_fd, rootfs_fd,
                                    digest=hit["layer_digest"])
                    finally:
                        os.close(rootfs_fd)
                finally:
                    os.close(cached_fd)
                stage.layers.append({
                    "digest": hit["layer_digest"],
                    "size": hit["size"],
                    "diff_id": hit["diff_id"],
                })
                stage.parent_layer_digest = hit["layer_digest"]
                return

    engine.log("Indexing rootfs state...")
    before = snapshot(stage.rootfs_dir, rootfs_fd=stage.rootfs_fd)
    exit_code = _exec_proot(engine, stage, command, stdin_input)
    if exit_code != 0:
        raise BuildError(
            f"RUN command failed at line {instr['lineno']} "
            f"with exit code {exit_code}."
        )

    engine.log("Capturing filesystem changes...")
    after = snapshot(stage.rootfs_dir, rootfs_fd=stage.rootfs_fd)
    added, modified, deleted = diff_snapshots(before, after)
    paths_to_pack = added + modified

    if not (paths_to_pack or deleted):
        engine.log("No filesystem changes; emitting an empty layer.")
    else:
        engine.log(
            f"Packing layer: {len(added)} added, "
            f"{len(modified)} modified, {len(deleted)} deleted..."
        )

    tmp_layer_path = os.path.join(
        engine.tmp_root, f"layer-{stage.index}-{len(stage.layers)}.tar.gz"
    )
    digest, size, diff_id = write_layer_tar(
        stage.rootfs_dir, paths_to_pack, deleted, tmp_layer_path,
        rootfs_fd=stage.rootfs_fd,
    )
    # Published through the same walk every other cache writer uses:
    # os.makedirs(dirname) plus os.replace(tmp, final) resolved the layer
    # cache by name, so a planted `oci_layers -> <host dir>` collected
    # what a build produced.
    publish_file(tmp_layer_path, layer_cache_path(digest))

    stage.layers.append(
        {"digest": digest, "size": size, "diff_id": diff_id}
    )
    stage.parent_layer_digest = digest
    engine.leave_out(instr, paths_to_pack)
    if stage.layers_exact:
        cache_record(recipe, digest, diff_id, size, {})


def _open_recorded_layer(recipe, hit):
    """A descriptor on the layer *hit* records, or None to run the step.

    A recorded layer whose blob no longer hashes to its digest is not a
    cache hit: the step is re-run instead, which publishes its layer and
    records the step again. Neither is one an earlier version packed a
    `.wh.*` file into. An entry that does not say it is free of those is
    read through once, and recorded anew when it is.
    """
    try:
        cached_fd = open_verified_layer(hit["layer_digest"])
    except RuntimeError:
        return None
    if cached_fd is None or hit.get("whiteouts_checked") is True:
        return cached_fd
    usable = False
    try:
        usable = not has_stray_whiteout(cached_fd)
    finally:
        if not usable:
            os.close(cached_fd)
    if not usable:
        return None
    try:
        cache_record(recipe, hit["layer_digest"], hit["diff_id"],
                     hit["size"], {})
    except OSError:
        pass    # Only means the layer is read through again next time.
    return cached_fd


def _rootfs_fd(stage):
    """A private descriptor on *stage*'s rootfs. Raises OSError.

    From the stage's own pinned one when it has it, so nothing here
    re-resolves `<scratch>/stage-N/rootfs` -- the name every step of this
    module used to hand back to open(), and the one a previous step's
    leftovers are free to re-point.
    """
    if stage.rootfs_fd is not None:
        return dirfd.reopen(stage.rootfs_fd)
    return dirfd.opendir(stage.rootfs_dir)


def _run_extra_inputs(engine):
    """Encode env + ARG state visible to RUN for the recipe hash.

    The identity variables are part of that state: a step can read
    $PD_IMAGE the way it reads any ENV, so two stages whose base is
    spelled differently (`debian:12`, `debian:bookworm`) do not share a
    layer that may have baked the spelling in. The marker is constant
    and adds nothing to the key, but it is what the step sees, and the
    rule is simpler stated whole.
    """
    scope = dict(engine.expansion_scope())
    scope.update(_identity_env(engine.current))
    items = sorted(scope.items())
    return "\n".join(f"{k}={v}" for k, v in items)


def _identity_env(stage) -> dict:
    """What a RUN step is told about where it is running.

    The container session's four, less PD_CONTAINER: a build has no
    container. `container=proot-distro` always; PD_IMAGE and
    PD_IMAGE_ID for the stage's base image when there is one (see
    Stage.base_ref for why it is the base and not a tag). These win
    over the stage's own ENV in the *process* environment -- Fedora's
    `ENV container=oci` is a statement about the image, kept in its
    config, and less true of the process than the marker -- which is
    the same precedence `login` gives an installed image's Env.
    """
    env = {"container": CONTAINER_MARKER}
    if stage.base_ref and is_exportable("PD_IMAGE", stage.base_ref):
        env["PD_IMAGE"] = stage.base_ref
    if stage.base_image_id:
        env["PD_IMAGE_ID"] = stage.base_image_id
    return env


def _exec_proot(engine, stage, command, stdin_input):
    """Invoke proot against *stage*'s rootfs to execute *command*."""
    # *command* is appended after proot's own options below, so its first
    # word is where they end. do_run has already refused a bad one and
    # named the line it came from; this holds the exec itself to the
    # rule for any caller, before anything is prepared for the step.
    problem = guest_command_problem(command, "The step's command")
    if problem:
        raise BuildError(problem)

    rootfs = stage.rootfs_dir
    # Absolute, from get_proot_bin(). subprocess resolves an executable
    # with no directory in it against os.get_exec_path(env) -- env being
    # child_env below, whose PATH is the image's and the stage's to set --
    # so a bare "proot" would let a Dockerfile's own `ENV PATH=...` pick
    # the binary this build execs outside any container.
    proot_bin = get_proot_bin()
    proot_args = [proot_bin]

    emu_args = get_emulator_args(
        stage.target_arch_pd, get_device_cpu_arch(), engine.emulator or "",
    )
    need_emu = bool(emu_args)
    proot_args += emu_args

    if IS_TERMUX:
        proot_args += ["--kill-on-exit", "--link2symlink", "--sysvipc"]
        uname_m = ARCH_UNAME_M.get(stage.target_arch_pd, os.uname().machine)
        proot_args.append(
            f"--kernel-release=\\Linux\\{PROGRAM_NAME}"
            f"\\{DEFAULT_FAKE_KERNEL_RELEASE}"
            f"\\{DEFAULT_FAKE_KERNEL_VERSION}\\{uname_m}\\localdomain\\-1\\"
        )
        proot_args.append("-L")

    # The uid and gid proot runs the step as come out of the stage's own
    # /etc/passwd, read through the pinned rootfs (guestfile's walk), not
    # through a name that could by now lead to the host's copy.
    uid, gid = resolve_user_for_proot(rootfs, stage.user,
                                      root_fd=stage.rootfs_fd)
    proot_args.append(f"--change-id={uid}:{gid}")
    # "." plus a chdir into the pinned descriptor, the way `login` hands
    # proot a container rootfs. proot resolves --rootfs by name, long
    # after everything here has finished checking it, so the path form
    # let a process a previous RUN step left running move
    # `<scratch>/stage-N/rootfs` aside and leave a symlink under it --
    # and the next step then ran with a directory of that process's
    # choosing as its root, writing into it as the invoking user. A
    # relative root makes proot canonicalise against getcwd(), which the
    # kernel answers from the directory's own parent chain, so it names
    # the inode this build created whatever now stands under the name.
    rootfs_arg = os.curdir if stage.rootfs_fd is not None else rootfs
    proot_args.append(f"--rootfs={rootfs_arg}")
    proot_args.append(f"--cwd={stage.workdir or '/'}")
    proot_args += ["--bind=/dev", "--bind=/proc", "--bind=/sys"]

    if IS_TERMUX:
        proot_args.append("--bind=/dev/urandom:/dev/random")
        if not os.path.lexists("/dev/fd"):
            proot_args.append("--bind=/proc/self/fd:/dev/fd")
        for i, name in ((0, "stdin"), (1, "stdout"), (2, "stderr")):
            if not os.path.lexists(f"/dev/{name}") and os.path.exists(f"/proc/self/fd/{i}"):
                proot_args.append(f"--bind=/proc/self/fd/{i}:/dev/{name}")
        setup_fake_sysdata(rootfs, container_fd=stage.dir_fd)
        proot_args += fake_sysdata_bindings(rootfs, container_fd=stage.dir_fd)
        # /dev/shm comes from the stage's own directory, next to the
        # rootfs rather than inside it: a bind source is a name proot
        # resolves when it mounts it, and a process an earlier RUN step
        # left running can re-point one inside the rootfs in between —
        # nothing kills such a process off Termux, --kill-on-exit being a
        # Termux-only extension. It also keeps what a step writes to
        # /dev/shm out of the layer the step produces, which is what
        # Docker does with its tmpfs. `login` gives a container the same
        # two directories the same way; see proot_distro.shm.
        make_guest_tmp(rootfs, rootfs_fd=stage.rootfs_fd)
        shm = make_shm_dir(rootfs, container_fd=stage.dir_fd)
        if shm is not None:
            proot_args.append(f"--bind={shm}:/dev/shm")
        else:
            warn("the stage's shm directory is not a plain directory; "
                 "running this step without the /dev/shm bind.")

    if need_emu and IS_TERMUX:
        for path in (
            "/apex", "/odm", "/product", "/system",
            "/system_ext", "/vendor",
            "/linkerconfig/ld.config.txt",
            "/plat_property_contexts", "/property_contexts",
        ):
            if os.path.exists(path):
                proot_args.append(f"--bind={path}")
        proot_args.append(f"--bind={TERMUX_PREFIX}")

    proot_args.extend(command)

    child_env = _build_child_env(engine, stage)

    if not engine.quiet and not engine.verbose:
        log_info(f"Running step (user={stage.user or 'root'}, "
                 f"cwd={stage.workdir or '/'})...")

    # Before anything is spawned, so a descendant that outlives its own
    # parent is reparented here rather than onto init.
    _become_subreaper()
    baseline = set(_adopted())

    try:
        stdin_file = _stdin_file(engine, stdin_input)
    except OSError as exc:
        raise BuildError(f"cannot stage the step's input: {exc}") from exc
    try:
        proc = subprocess.Popen(
            proot_args,
            env=child_env,
            stdin=stdin_file if stdin_file is not None else subprocess.DEVNULL,
            stdout=getattr(engine, "api_output_fd", None),
            stderr=(
                subprocess.STDOUT
                if getattr(engine, "api_output_fd", None) is not None
                else None
            ),
            start_new_session=True,
            preexec_fn=_step_child_setup(stage.rootfs_fd),
        )
    except FileNotFoundError as exc:
        raise BuildError(f"proot binary not available: {exc}") from exc
    except (OSError, ValueError) as exc:
        # E2BIG when the environment is too large in total (each string
        # is bounded, their number is the image's), ENOMEM -- and the
        # ValueError Python raises before the syscall for a NUL in the
        # argv, which is a Dockerfile's RUN line and was a traceback.
        raise BuildError(f"cannot start proot for the step: {exc}") from exc
    finally:
        if stdin_file is not None:
            stdin_file.close()

    try:
        _wait_for_step(proc, baseline)
    except KeyboardInterrupt:
        # The build is over either way: everything of the step goes, and
        # proot last. Pressed again, the waiting stops, but proot still
        # goes the one way that takes its tracees with it.
        try:
            _stop_step(proc, baseline, quiet=True)
            _end_proot(proc)
        except KeyboardInterrupt:
            _signal_proot(proc, signal.SIGQUIT)
            raise
        raise

    _stop_step(proc, baseline)
    return _end_proot(proc)


def _step_child_setup(rootfs_fd, parent=None):
    """The preexec hook proot is started with.

    Two things, in the forked child before it execs proot:

    PR_SET_PDEATHSIG, so the kernel sends proot SIGQUIT when *parent*
    (this process) dies -- see the note at the top of this module. The
    signal survives the exec. It is tied to the thread that forked, and
    the step is started and waited for by the same thread. Should the
    parent already be gone by the time it is set, nothing would ever
    send it, so the child then exits instead of starting the step.
    Where prctl cannot be reached the step runs without it, as before.

    One window is left, and it is proot's: it installs its SIGQUIT
    handler only after forking its first tracee, so a parent dying in
    those few microseconds kills proot by SIGQUIT's default action and
    leaves that tracee detached before it has exec'd anything. It then
    stops on its own SIGSTOP or dies of the SIGHUP the kernel sends an
    orphaned group with a stopped member; only with SIGHUP ignored and
    a later SIGCONT would it go on, untraced. Nothing of the build's
    guests is running at that point to arrange that: every process of
    the previous step was ended before this proot was started. Blocking
    SIGQUIT over the window is no way out -- proot never unblocks it.

    fchdir into *rootfs_fd*, the other half of `--rootfs=.`: the argv
    names a relative root, so the process proot starts in has to be the
    rootfs. In the *child* rather than here, because this process's own
    working directory is where a relative --output, a relative build
    context and every message that names one are resolved from, and a
    step must not move it. `login` does the same fchdir in the process
    that becomes proot, which is the same place -- it just has no parent
    left to protect.

    preexec_fn runs after the fork and before the exec; the caveat about
    it (unsafe with threads) does not apply, this program having none.
    prctl is looked up here, before the fork, so the child only calls it.
    """
    if parent is None:
        parent = os.getpid()
    prctl = _libc_prctl()

    def _hook():
        if prctl is not None:
            if prctl(_PR_SET_PDEATHSIG, int(signal.SIGQUIT), 0, 0, 0) == 0:
                if os.getppid() != parent:
                    os._exit(1)
        if rootfs_fd is not None:
            os.fchdir(rootfs_fd)

    return _hook


def _stdin_file(engine, stdin_input):
    """*stdin_input* as a file for the step to read from, or None.

    do_run passes none today: a here-doc's body travels as the shell's
    own command argument, so the step reads /dev/null. The plumbing is
    kept for a step that does have input.

    A file rather than a pipe. The step is watched rather than waited on
    (see _wait_for_step), so there is no communicate() left to feed a
    pipe while it runs, and a body larger than the pipe buffer would
    deadlock against a step that is not reading yet. TemporaryFile
    unlinks it as it creates it, inside the build's own scratch root.
    """
    if stdin_input is None:
        return None
    try:
        fh = tempfile.TemporaryFile(dir=engine.tmp_root)
    except OSError:
        fh = tempfile.TemporaryFile()
    try:
        fh.write(stdin_input.encode())
        fh.seek(0)
    except BaseException:
        fh.close()
        raise
    return fh


# ---------------------------------------------------------------------------
# When a step is over, and what it leaves behind
# ---------------------------------------------------------------------------

# How often the step is looked at, and how long its leftovers get to
# take a SIGTERM before the SIGKILL.
_STEP_POLL_INTERVAL = 0.05
_STRAY_GRACE_SECONDS = 2.0

# prctl(2) options: PDEATHSIG since Linux 2.1.57, CHILD_SUBREAPER since
# 3.4; Android included.
_PR_SET_PDEATHSIG = 1
_PR_SET_CHILD_SUBREAPER = 36

_libc = None
_subreaper_asked = None


def _libc_prctl():
    """libc's prctl(2) through ctypes, or None where it cannot be had."""
    global _libc
    try:
        if _libc is None:
            _libc = ctypes.CDLL(None, use_errno=True)
        return _libc.prctl
    except (OSError, AttributeError):
        return None


def _become_subreaper() -> bool:
    """Ask the kernel to reparent orphaned descendants onto this process.

    This is what makes a step's leftovers findable at all. A backgrounded
    command outlives the shell that started it and a daemon goes further
    -- fork, setsid, fork, which leaves the step's process group as well
    -- and either way the process is then no relation of ours that any
    interface will name. As a subreaper it is reparented here instead of
    onto init, so /proc/self/task/<pid>/children lists it.

    Asked once, best effort: a kernel (or a seccomp filter) that refuses
    leaves _wait_for_step nothing to notice and the step is waited on the
    way it always was.
    """
    global _subreaper_asked
    if _subreaper_asked is None:
        prctl = _libc_prctl()
        try:
            _subreaper_asked = prctl is not None and prctl(
                _PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0
            ) == 0
        except (OSError, ValueError):
            _subreaper_asked = False
    return _subreaper_asked


def _children_of(pid: int) -> list:
    """The PIDs the kernel currently calls children of *pid*."""
    try:
        with open(f"/proc/{pid}/task/{pid}/children") as fh:
            data = fh.read()
    except OSError:
        return []
    return [int(tok) for tok in data.split() if tok.isdigit()]


def _adopted(baseline=(), skip_pid=None) -> list:
    """The step's descendants the kernel has reparented onto this process.

    *baseline* is what was already there when the step started, which
    should be nothing -- the previous step is stopped before the next one
    begins -- but a straggler that would not die must not be counted
    against every step that follows it.
    """
    mine = os.getpid()
    return [
        pid for pid in _children_of(mine)
        if pid != skip_pid and pid not in baseline
    ]


def _group_members(pgid: int, skip=()) -> list:
    """The PIDs in process group *pgid*, minus *skip*.

    Read out of /proc rather than signalled as a group, because proot
    leads that group and must be left alone until it has reported the
    step's exit status. The parse takes the fields after the last ')',
    since a comm can hold anything at all, including one.
    """
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    members = []
    for name in names:
        if not name.isdigit():
            continue
        pid = int(name)
        if pid in skip:
            continue
        try:
            with open(f"/proc/{pid}/stat") as fh:
                data = fh.read()
        except OSError:
            continue
        try:
            fields = data[data.rindex(")") + 1:].split()
            if int(fields[2]) == pgid:
                members.append(pid)
        except (ValueError, IndexError):
            continue
    return members


def _wait_for_step(proc, baseline) -> None:
    """Wait for the step's command, not for the last thing it started.

    proot's event loop ends when its last *tracee* does, so a step that
    leaves anything running kept proot alive and the build waited on it
    for as long as that process ran -- `RUN service x start` never
    returned at all. Termux's proot has --kill-on-exit for exactly this;
    upstream proot has no equivalent, so the step is watched instead.

    proot's only child is the root tracee, so an empty children list
    means the step's command has finished. Everything still running is
    then something it left behind, and everything it left behind has by
    then been orphaned onto this process (see _become_subreaper), which
    is the cheap thing to look at -- one small read per poll rather than
    a scan of /proc. With no adopted process there is nothing to stop
    and proot is about to exit on its own, so the wait simply continues.
    """
    while True:
        try:
            proc.wait(timeout=_STEP_POLL_INTERVAL)
            return
        except subprocess.TimeoutExpired:
            pass
        if _children_of(proc.pid):
            continue
        if _adopted(baseline, skip_pid=proc.pid):
            return


def _signal_leftovers(targets, sig) -> None:
    """Deliver *sig* to each leftover, and to any group it leads.

    A daemonised leftover called setsid, so it leads a group of its own
    and that group goes too -- otherwise its children outlive it by a
    generation. killpg(pid) can only ever reach a group led by that very
    process, a group id being the pid of its leader, so this cannot
    reach anything the step did not start.
    """
    for pid in targets:
        try:
            os.kill(pid, sig)
        except OSError:
            pass
        try:
            os.killpg(pid, sig)
        except OSError:
            pass


def _reap(pids) -> None:
    """Collect the leftovers that have exited, so none linger as zombies.

    Named one at a time rather than with waitpid(-1), which could take
    proot's own status out from under Popen.wait() -- that call then
    reports ECHILD as a clean exit, and a step that failed would pass.
    A leftover reaped a moment too early to be a zombie is collected on
    the next round of the sweep, or left to the next step, which knows
    what was already there and does not count it again.
    """
    for pid in pids:
        try:
            os.waitpid(pid, os.WNOHANG)
        except OSError:
            pass


def _leftovers(pgid, baseline, skip_pid) -> list:
    """Every process the step still has running, most-derived first.

    This process and the group it is in are never among them. A step
    runs in a session of its own, so its group id can only be proot's;
    one that is this program's own group would mean the caller got the
    pgid wrong, and the answer to that must not be a SIGTERM to
    everything sharing a terminal with the build. With *pgid* None only
    the adopted processes are looked at.
    """
    found = list(_adopted(baseline, skip_pid=skip_pid))
    skip = set(found)
    skip.add(os.getpid())
    if skip_pid is not None:
        skip.add(skip_pid)
    if pgid is not None and pgid != os.getpgrp():
        for pid in _group_members(pgid, skip=skip):
            found.append(pid)
    return found


def _stop_step(proc, baseline=(), *, quiet: bool = False) -> int:
    """Stop whatever the step still has running. Returns how many it found.

    *proc* is proot's Popen, or None to look at adopted processes only.
    proot itself is never among the targets: it is still tracing what is
    being stopped, and it is ended afterwards, by _end_proot(), the one
    way that cannot leave a tracee untraced. Its group is searched only
    while proot is unreaped, since until then its pid -- the group's id
    -- cannot have been handed to anyone else; nothing here reaps it.

    Costs one small /proc read when the step ended cleanly, which is the
    usual case and the only one on Termux, where proot's --kill-on-exit
    has already done this.
    """
    pgid = skip_pid = None
    if proc is not None:
        skip_pid = proc.pid
        if proc.returncode is None:
            pgid = proc.pid
    targets = _leftovers(pgid, baseline, skip_pid)
    if not targets:
        return 0

    found = len(targets)
    _signal_leftovers(targets, signal.SIGTERM)
    deadline = time.monotonic() + _STRAY_GRACE_SECONDS
    while time.monotonic() < deadline:
        _reap(targets)
        targets = _leftovers(pgid, baseline, skip_pid)
        if not targets:
            break
        time.sleep(_STEP_POLL_INTERVAL)

    targets = _leftovers(pgid, baseline, skip_pid)
    if targets:
        _signal_leftovers(targets, signal.SIGKILL)
        _reap(targets)

    if not quiet:
        warn(f"the step left {found} process(es) running after its command "
             f"finished; they were stopped, so the layer captures a "
             f"settled rootfs.")
    return found


def _signal_proot(proc, sig) -> None:
    """Send *sig* to proot unless it has been reaped already."""
    try:
        proc.send_signal(sig)
    except OSError:
        pass


def _end_proot(proc) -> int:
    """Wait for proot to exit, ending it safely if it does not.

    Runs after _stop_step(), so proot normally exits on its own within
    moments and reports the step's status. If it does not, something of
    the step is still running unseen -- forked after the last sweep, or
    in a session of its own whose parent was alive at the time -- and
    proot is sent SIGQUIT, whose handler SIGKILLs every tracee it has
    before exiting. SIGKILL comes only after that, for a proot that does
    not answer it either; on its own it would leave the tracees running
    untraced. Popen.send_signal() never signals a reaped proot.
    """
    for sig in (signal.SIGQUIT, signal.SIGKILL):
        try:
            return proc.wait(timeout=_STRAY_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            _signal_proot(proc, sig)
    return proc.wait()


def _refuse_host_exec(engine, key):
    """True when *key* is the host side's, so the Dockerfile may not set it.

    proot has no way to set the guest's environment on its own: the dict
    handed to Popen is proot's own, and proot passes it on to the tracee.
    So one dict serves two masters, and LD_*/PROOT_* mean "a setting for
    the process that has not confined anything yet" to the loader and to
    proot -- read before the step exists, in the process this build
    becomes.

    proot_distro.execenv states the rule as one about provenance, and
    that is what this applies: a `--env` flag or a variable in the user's
    own shell is a choice about *this invocation*, while an ENV line is a
    statement about the *image*, carried in a file that is as often
    copied from upstream as written. It is the second kind here -- both
    of the sources filtered are the Dockerfile's, `stage.env` (its ENV
    lines) and the ARG values keyed by names it declared -- and the
    build's own two knobs are read from os.environ afterwards, which is
    the user's own environment and stays sovereign.

    What made this more than a tidiness rule is where the exec starts
    from. The argv says `--rootfs=.` and the child fchdir's into the
    stage rootfs between the fork and the exec, so a *relative*
    LD_LIBRARY_PATH or LD_AUDIT entry is resolved by the loader against
    that rootfs -- a directory an earlier RUN step had the run of. `RUN`
    dropping a libtalloc.so.2 under `lib/`, then `ENV LD_LIBRARY_PATH=lib`
    on any later step, was the invoking user running the guest's code
    outside any container, on a native build where nothing of the host is
    bound in at all.

    The value still goes into the image config: what the Dockerfile says
    about the image it produces is its author's business, and only the
    host-side exec is refused it. That is also what `login` does with the
    same names when it starts a container from that image.
    """
    if not is_host_exec_var(key):
        return False
    warned = engine.warned_host_exec
    if key not in warned:
        warned.add(key)
        warn(f"ignoring '{key}' for RUN steps: it is read by proot itself "
             f"on the host side, not by the container. It stays in the "
             f"image config.")
    return True


def _build_child_env(engine, stage):
    env = {}
    env["PATH"] = stage.env.get("PATH") or DEFAULT_PATH_ENV
    env["HOME"] = stage.env.get("HOME", "/root")
    env["TERM"] = os.environ.get("TERM", "") or "xterm-256color"
    host_colorterm = os.environ.get("COLORTERM", "")
    if host_colorterm:
        env["COLORTERM"] = host_colorterm

    # Predefined ARGs from the host environment (proxies etc.) are
    # passed through even if the Dockerfile didn't declare them.
    for k in PREDEFINED_ARGS:
        v = os.environ.get(k, "")
        if v:
            env[k] = v

    # Declared ARGs in this stage. An entry that cannot be an
    # environment string (a NUL byte in the Dockerfile, a value past
    # what execve(2) takes) is left out rather than handed to Popen,
    # which raised ValueError past every net in the build.
    for k in stage.declared_args:
        if k in stage.args and not _refuse_host_exec(engine, k):
            if is_exportable(k, stage.args[k]):
                env[k] = stage.args[k]

    # ENVs always win.
    for k, v in stage.env.items():
        if _refuse_host_exec(engine, k) or not is_exportable(k, v):
            continue
        env[k] = v

    # Over the ENVs, under the user's own toggles below: what the step
    # is told about where it runs is this program's to say.
    env.update(_identity_env(stage))

    # proot toggles inherited from host.
    for var in ("PROOT_NO_SECCOMP", "PROOT_VERBOSE"):
        v = os.environ.get(var, "")
        if v:
            env[var] = v
    if IS_TERMUX:
        # Where proot puts the backing files --link2symlink stands in for.
        # Through a descriptor for the same reason /tmp is: an image (or an
        # earlier step) can leave `.l2s` behind as a symlink, and proot
        # would then write every hard-link backing file into whatever host
        # directory it named. Unset rather than pointed somewhere
        # unvalidated -- proot then places each intermediate next to its
        # original, which is what it did before the pin existed.
        l2s_dir = (
            dirfd.makedirs_at(stage.rootfs_fd, stage.rootfs_dir, (".l2s",))
            if stage.rootfs_fd is not None
            else dirfd.makedirs_under(stage.rootfs_dir, (".l2s",))
        )
        if l2s_dir is not None:
            env["PROOT_L2S_DIR"] = l2s_dir
        else:
            # As in login: "unset" has to actually unset, or a value
            # from somewhere else stands in the fallback's place.
            env.pop("PROOT_L2S_DIR", None)
            warn("rootfs .l2s is not a plain directory; leaving "
                 "PROOT_L2S_DIR unset for this step.")
    # LD_PRELOAD used to be popped here, alone among the LD_* names,
    # because it is the one that breaks proot outright. The refusal above
    # covers it and the rest of both namespaces, from every source this
    # dict is built out of -- everything set after that refusal is either
    # a name this module chose or one of the two toggles read from the
    # user's own environment.
    return env
