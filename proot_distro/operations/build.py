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

# Architecture: Shared orchestration for Dockerfile builds.
# Steps: load the Dockerfile (file or stdin), parse it, decide whether
# proot is required for this particular Dockerfile (only RUN family
# instructions need it), run the build engine, then write the
# requested output variants (manifest cache always; OCI tarball per
# --output; container install per --install-as).

import os
import re
from collections.abc import Mapping
from contextlib import ExitStack

from proot_distro import statedir
from proot_distro.build_scratch import (
    make_scratch_root, reclaim_scratch_roots,
)
from proot_distro.interrupts import finish_cleanup
from proot_distro.constants import PROGRAM_NAME
from proot_distro.container_staging import refuse_leftovers
from proot_distro.paths import container_is_installed
from proot_distro.progress import clear_bar
from proot_distro.message import quote_error, quote_path
from proot_distro.locking import CACHE_WRITER_WAIT, BuildLock, CacheLock
from proot_distro.arch import get_device_cpu_arch, normalize_arch
from proot_distro.helpers.dockerfile import (
    DockerfileSyntaxError,
    MAX_DOCKERFILE_BYTES,
    parse_dockerfile,
)
from proot_distro.helpers.build_engine import (
    BuildEngine,
    BuildError,
    needs_proot,
)
from proot_distro.helpers.oci_writer import (
    build_manifest_and_config,
    store_in_cache,
    write_oci_archive,
    write_oci_archive_fileobj,
)
from proot_distro.helpers.docker import (
    ARCH_TO_DOCKER, InvalidReference, parse_tag_reference, with_explicit_tag,
)
from proot_distro.names import is_valid_name
from proot_distro.names import NAME_RULE_HINT
from proot_distro.operation_errors import (
    AlreadyExistsFailure,
    NotFoundFailure,
    OperationFailure,
)
from proot_distro.operations import layer_gc
from proot_distro.operations.context import OperationContext
from proot_distro.operations.errors import (
    BuildValidationFailure,
    build_failure,
)
from proot_distro.operations.install import install_container
from proot_distro.operations.inventory import list_images
from proot_distro.operations.locks import operation_lock
from proot_distro.operations.models import ImageBuild


# ---------------------------------------------------------------------------
# Top-level service
# ---------------------------------------------------------------------------

def _read_dockerfile(dockerfile: str, fileobj=None, *, limit=None):
    """The Dockerfile's bytes, or None when there are more than the cap.

    "-" is stdin, read as bytes like the file so both decode the same
    way (the parser normalises line endings itself). One byte more than
    MAX_DOCKERFILE_BYTES is read and its presence is the refusal, so the
    bound is on what arrives rather than on a size the file declares.
    """
    limit = MAX_DOCKERFILE_BYTES if limit is None else limit
    if fileobj is not None:
        data = fileobj.read(limit + 1)
    else:
        with open(dockerfile, "rb") as fh:
            data = fh.read(limit + 1)
    if len(data) > limit:
        return None
    return data


def build_image(
    build_path,
    *,
    dockerfile_path=None,
    dockerfile_file=None,
    tags=(),
    build_args=None,
    architecture=None,
    target_stage=None,
    emulator=None,
    outputs=(),
    install_as=None,
    no_cache=False,
    verbose=False,
    quiet=False,
    build_output_fd=None,
    ensure_proot=None,
    on_built=None,
    dockerfile_limit=None,
    context=None,
) -> ImageBuild:
    """Build and cache an OCI image from a Dockerfile and context tree."""
    context = context if context is not None else OperationContext()
    build_args = {} if build_args is None else build_args
    try:
        build_path = os.fspath(build_path)
    except TypeError:
        build_path = None
    if not isinstance(build_path, str) or not build_path:
        raise BuildValidationFailure("build context path cannot be empty.")
    if dockerfile_path is not None:
        try:
            dockerfile_path = os.fspath(dockerfile_path)
        except TypeError:
            dockerfile_path = None
        if not isinstance(dockerfile_path, str) or not dockerfile_path:
            raise BuildValidationFailure("Dockerfile path cannot be empty.")
    if not isinstance(build_args, Mapping) or not all(
            isinstance(key, str) and key and isinstance(value, str)
            for key, value in build_args.items()):
        raise BuildValidationFailure(
            "build arguments must map non-empty strings to strings."
        )
    if not isinstance(no_cache, bool):
        raise BuildValidationFailure("no_cache must be a boolean.")
    if architecture is not None and not isinstance(architecture, str):
        raise BuildValidationFailure(
            "architecture must be a string or None."
        )
    if target_stage is not None and (
            not isinstance(target_stage, str) or not target_stage):
        raise BuildValidationFailure(
            "target stage must be a non-empty string or None."
        )
    if emulator is not None:
        try:
            emulator = os.fspath(emulator)
        except TypeError:
            emulator = None
        if not isinstance(emulator, str):
            raise BuildValidationFailure(
                "emulator must be a text path or None."
            )
    if ensure_proot is not None and not callable(ensure_proot):
        raise BuildValidationFailure("ensure_proot must be callable or None.")
    if on_built is not None and not callable(on_built):
        raise BuildValidationFailure("on_built must be callable or None.")
    if dockerfile_limit is not None and (
            isinstance(dockerfile_limit, bool)
            or not isinstance(dockerfile_limit, int)
            or dockerfile_limit < 1):
        raise BuildValidationFailure(
            "Dockerfile size limit must be a positive integer."
        )

    build_dir = os.path.abspath(os.path.expanduser(build_path))
    if dockerfile_path is None:
        dockerfile = os.path.join(build_dir, "Dockerfile")
    elif dockerfile_path == "-":
        dockerfile = "-"
    else:
        dockerfile = os.path.abspath(os.path.expanduser(dockerfile_path))
    if not os.path.isdir(build_dir):
        raise NotFoundFailure(
            f"build context '{quote_path(build_dir)}' is not a directory."
        )
    if dockerfile_file is None and not os.path.isfile(dockerfile):
        raise NotFoundFailure(
            f"required file '{quote_path(dockerfile)}' does not exist."
        )

    limit = MAX_DOCKERFILE_BYTES if dockerfile_limit is None else dockerfile_limit
    try:
        raw = _read_dockerfile(dockerfile, dockerfile_file, limit=limit)
    except OSError as exc:
        # Refused before the build starts, like a Dockerfile too large to
        # read: as a plain OperationFailure the command printed it as a
        # failed build ("[!] ...") instead of as the refusal it is.
        raise BuildValidationFailure(
            f"cannot read Dockerfile: {quote_error(exc)}"
        ) from exc
    if raw is None:
        raise BuildValidationFailure(
            f"Dockerfile is larger than {limit} bytes; refusing to read it."
        )
    if not isinstance(raw, bytes):
        raise BuildValidationFailure(
            "Dockerfile stream must return bytes."
        )
    try:
        _directives, instructions = parse_dockerfile(
            raw.decode("utf-8", errors="replace")
        )
    except DockerfileSyntaxError as exc:
        raise BuildValidationFailure(
            f"syntax error in Dockerfile: {quote_error(exc)}"
        ) from exc
    if not instructions:
        raise BuildValidationFailure("no instructions in Dockerfile.")
    if needs_proot(instructions) and ensure_proot is not None:
        ensure_proot()

    if architecture:
        target_arch = normalize_arch(architecture)
        if target_arch is None:
            raise BuildValidationFailure(
                f"unknown architecture '{quote_path(str(architecture))}'."
            )
    else:
        target_arch = get_device_cpu_arch()

    if install_as is not None:
        if not isinstance(install_as, str) or not install_as:
            raise BuildValidationFailure("--install-as value cannot be empty.")
        if not is_valid_name(install_as):
            raise BuildValidationFailure(
                f"--install-as value '{quote_path(install_as)}' is not "
                f"valid. {NAME_RULE_HINT}"
            )
        try:
            taken = container_is_installed(install_as, raise_errors=True)
        except OperationFailure as exc:
            # The name's entry is not a directory this program made: a
            # refusal of the option, printed as one, not as a failed
            # build.
            raise BuildValidationFailure(str(exc)) from exc
        if taken:
            shown = quote_path(install_as)
            raise AlreadyExistsFailure(
                f"container '{shown}' defined by --install-as already "
                f"exists. Use '{PROGRAM_NAME} remove {shown}' first or "
                f"'{PROGRAM_NAME} reset {shown}' to rebuild."
            )
        # Leftovers under the name would stop the install at the end,
        # after the whole build: refused now, with the same message.
        refuse_leftovers(install_as)

    if isinstance(tags, str):
        tags = [tags]
    else:
        try:
            tags = list(tags)
        except TypeError:
            raise BuildValidationFailure(
                "tags must be an iterable of strings."
            ) from None
    if not tags:
        derived = _derive_tag_from_path(build_dir, dockerfile)
        if not derived:
            raise BuildValidationFailure(
                "cannot derive a tag from the build path. Pass '--tag' "
                "explicitly (e.g. --tag myapp:latest)."
            )
        tags = [derived]
    for tag in tags:
        if not isinstance(tag, str):
            raise BuildValidationFailure("every build tag must be a string.")
        try:
            parse_tag_reference(tag)
        except InvalidReference as exc:
            raise BuildValidationFailure(
                f"tag '{quote_path(tag)}' is not valid: {quote_error(exc)}."
            ) from exc
    tags = [with_explicit_tag(tag) for tag in tags]

    if isinstance(outputs, (str, os.PathLike)) or callable(
            getattr(outputs, "write", None)):
        outputs = [outputs]
    else:
        try:
            outputs = list(outputs)
        except TypeError:
            raise BuildValidationFailure(
                "outputs must be an iterable of paths or binary streams."
            ) from None
    resolved_outputs = []
    for output in outputs:
        if isinstance(output, (str, os.PathLike)):
            try:
                output = os.fspath(output)
            except TypeError:
                output = None
        if isinstance(output, str):
            if not output:
                raise BuildValidationFailure("output file path cannot be empty.")
            output = os.path.abspath(os.path.expanduser(output))
            if os.path.lexists(output):
                raise AlreadyExistsFailure(
                    f"file '{quote_path(output)}' already exists. Please "
                    f"specify a different name."
                )
            resolved_outputs.append(output)
        elif callable(getattr(output, "write", None)):
            resolved_outputs.append(output)
        else:
            raise BuildValidationFailure(
                "every output must be a path or writable binary stream."
            )

    build_locks = sorted(
        [BuildLock(tag, target_arch, command="build") for tag in tags],
        key=lambda lock: lock.lock_path,
    )
    with ExitStack() as lock_stack:
        for lock in build_locks:
            lock_stack.enter_context(operation_lock(lock))
        # Shared, like every cache writer's: the layers a build writes,
        # and the base layers it reuses, are named by nothing until its
        # image is stored, and nothing may delete them meanwhile
        # (locking.py).
        lock_stack.enter_context(operation_lock(CacheLock(
            exclusive=False, command="build", wait=CACHE_WRITER_WAIT)))
        result = _run_build(
            build_dir=build_dir,
            instructions=instructions,
            tags=tags,
            build_args=build_args,
            target_arch=target_arch,
            target_stage=target_stage,
            emulator=emulator or "",
            outputs=resolved_outputs,
            install_as=install_as,
            no_cache=no_cache,
            verbose=verbose,
            quiet=quiet,
            build_output_fd=build_output_fd,
            on_built=on_built,
            context=context,
        )
    # Layers of images removed while this build kept the cache busy: the
    # image it has stored now names the ones it used (layer_gc).
    layer_gc.collect_pending(context, command="build")
    return result


def _run_build(
    *, build_dir, instructions, tags, build_args, target_arch, target_stage,
    emulator, outputs, install_as, no_cache, verbose, quiet,
    build_output_fd, on_built, context,
):
    """Execute a validated build while its tag locks are held."""
    reclaim_scratch_roots(lambda count: context.info(
        f"Removing scratch left by {count} interrupted build(s)...",
        phase="build",
    ))
    try:
        tmp_root, tmp_root_fd = make_scratch_root()
    except OSError as exc:
        raise _reported(OperationFailure(
            f"Build failed: {_no_scratch_message(exc)}"
        ), context, phase="build", resource=tags[0]) from exc
    engine = None
    interrupted = False
    try:
        try:
            engine = BuildEngine(
                build_dir=build_dir,
                tmp_root=tmp_root,
                tmp_root_fd=tmp_root_fd,
                target_arch_pd=target_arch,
                user_build_args=dict(build_args),
                target_stage=target_stage,
                verbose=verbose,
                quiet=quiet,
                no_cache=no_cache,
                emulator=emulator,
            )
        except (BuildError, OSError) as exc:
            raise _reported(
                build_failure(exc, f"Build failed: {quote_error(exc)}"),
                context, phase="build", resource=tags[0],
            ) from exc
        engine.api_output_fd = build_output_fd
        try:
            final_stage = engine.run(instructions)
        except (BuildError, OSError) as exc:
            raise _reported(
                build_failure(exc, f"Build failed: {quote_error(exc)}"),
                context, phase="build", resource=tags[0],
            ) from exc

        arch_docker = ARCH_TO_DOCKER.get(target_arch, (target_arch, ""))[0]
        manifest, image_config = build_manifest_and_config(
            final_stage.image_config, final_stage.layers, arch_docker,
        )
        for tag in tags:
            try:
                store_in_cache(tag, target_arch, manifest, image_config)
            except OSError as exc:
                raise _reported(OperationFailure(
                    f"Cannot write manifest cache for "
                    f"'{quote_path(tag)}': {quote_error(exc)}"
                ), context, phase="build", resource=tag) from exc

        primary_tag = tags[0]
        output_results = []
        for output in outputs:
            if isinstance(output, str):
                context.info(
                    f"Writing OCI archive to '{quote_path(output)}'...",
                    phase="build-output", resource=output,
                )
                try:
                    write_oci_archive(
                        output, manifest, image_config, primary_tag
                    )
                except (OSError, RuntimeError) as exc:
                    raise _reported(OperationFailure(
                        f"Cannot write '{quote_path(output)}': "
                        f"{quote_error(exc)}"
                    ), context, phase="build-output", resource=output) from exc
                output_results.append(output)
            else:
                try:
                    write_oci_archive_fileobj(
                        output, manifest, image_config, primary_tag
                    )
                except (OSError, RuntimeError) as exc:
                    raise _reported(OperationFailure(
                        f"Cannot write OCI archive stream: {quote_error(exc)}"
                    ), context, phase="build-output",
                        resource=primary_tag) from exc
                output_results.append(None)

        total_size = sum(layer["size"] for layer in final_stage.layers)
        context.info(
            "Build complete.", phase="build", resource=primary_tag
        )
        if on_built is not None:
            on_built(tuple(tags), len(final_stage.layers), total_size)

        installed = None
        if install_as:
            context.info(
                f"Installing built image as '{install_as}'...",
                phase="build-install", resource=install_as,
            )
            try:
                installed = install_container(
                    primary_tag,
                    name=install_as,
                    architecture=target_arch,
                    context=context,
                )
            except AlreadyExistsFailure as exc:
                if getattr(exc, "name", None) != install_as:
                    raise
                # Installed under the name while the image was built, after
                # the check above. The install step refuses it as `install`
                # does, in words that name install's option; these name the
                # one the name came from. `name` is kept: the command prints
                # what can be done with the container that is there.
                failure = AlreadyExistsFailure(
                    f"container '{quote_path(install_as)}' already exists. "
                    f"Specify a different name with '--install-as NAME'."
                )
                failure.name = install_as
                raise failure from exc

        inventory = list_images()
        images = []
        for tag in tags:
            image = next((
                item for item in inventory
                if item.reference == tag
                and item.architecture == target_arch
            ), None)
            if image is None:
                raise _reported(OperationFailure(
                    f"build completed without publishing tag '{tag}'"
                ), context, phase="build", resource=tag)
            images.append(image)
        return ImageBuild(
            images=tuple(images),
            outputs=tuple(output_results),
            installed_container=installed,
            layer_count=len(final_stage.layers),
            size_bytes=total_size,
        )
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        _discard_build_tmp(
            engine, tmp_root, tmp_root_fd, interrupted=interrupted
        )


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _no_scratch_message(exc: OSError) -> str:
    """Say where no scratch root could be made, and why (NoScratchRoot).

    Each directory is named, with its reason; one reason is given once
    when both refused with it, as a full disk makes them.
    """
    attempts = getattr(exc, "attempts", None) or ((None, exc),)

    def place(directory):
        if directory is None:
            return "the system temporary directory"
        return f"'{quote_path(directory)}'"

    reasons = [quote_error(error) for _directory, error in attempts]
    if len(set(reasons)) == 1:
        places = " or ".join(place(directory) for directory, _ in attempts)
        return (
            f"no scratch directory can be made in {places}: {reasons[0]}"
        )
    return "no scratch directory can be made in " + " or ".join(
        f"{place(directory)} ({reason})"
        for (directory, _error), reason in zip(attempts, reasons)
    )


def _reported(failure, context, *, phase, resource):
    """Say *failure* as an error event and return it marked `reported`.

    For what fails once the build is under way, which every service says
    itself: the command then prints a failure nobody reported as the
    refusal it is. It used to print every failure that reached it as a
    failed build ("[!] ..."), the --install-as step's refusals among them
    -- a container entry replaced after the build checked the name, a
    staging directory replaced before the final rename -- which `install`
    prints as "Error: ...".
    """
    clear_bar()
    context.error(str(failure), phase=phase, resource=resource)
    failure.reported = True
    return failure


def _discard_build_tmp(engine, tmp_root, tmp_root_fd, *, interrupted):
    """Close the engine and remove the scratch root, interrupted or not.

    The build's last step, and the one an interrupt that comes late
    lands in: removing a large root takes a while, and the work it
    follows is already done. finish_cleanup() lets the first interrupt
    there wait for the removal; a second stops it, and
    reclaim_scratch_roots() takes the rest when the next build starts.
    *interrupted* says the build is already unwinding from the first.

    The root's descriptor, which holds its lock, is closed last, once
    the tree is gone.
    """
    def cleanup():
        if engine is not None:
            engine.close()
        statedir.remove_state_tree(tmp_root)

    try:
        finish_cleanup(cleanup, interrupted=interrupted)
    finally:
        try:
            os.close(tmp_root_fd)
        except OSError:
            pass


def _derive_tag_from_path(build_dir, dockerfile):
    """Pick a default tag based on the build context basename.

    Made to fit the reference grammar rather than merely checked against
    it: lowercase, anything outside [a-z0-9._-] turned into '-', a run of
    separators Docker does not allow ('._', '_-', '___') collapsed into one
    '-' as runs of '-' always were, and none left at either end. A
    directory called `app_` or `my._app` used to produce a tag no registry
    would take.
    """
    base = os.path.basename(os.path.abspath(build_dir).rstrip("/"))
    if not base or base in (".", ".."):
        if dockerfile and dockerfile != "-":
            base = os.path.basename(os.path.dirname(os.path.abspath(dockerfile)))
    base = re.sub(r"[^a-z0-9_.\-]", "-", base.lower())
    base = re.sub(
        r"[._-]+",
        lambda m: (m.group() if re.fullmatch(r"[._]|__|-+", m.group())
                   else "-"),
        base,
    )
    base = re.sub(r"-+", "-", base).strip("._-")
    tag = f"{base}:latest"
    try:
        parse_tag_reference(tag)
    except InvalidReference:
        return ""
    return tag if is_valid_name(base) else ""


__all__ = (
    "_derive_tag_from_path",
    "build_image",
)
