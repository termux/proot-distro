# Python API samples

These scripts demonstrate the stable `proot_distro.api` interface. They use
only Python's standard library and the `proot-distro` package.

Run the examples from the project root in a source checkout. You can also copy
them into another project after installing `proot-distro`. Python 3.9 or newer
is required. Starting a container also requires a working `proot` executable.

## Start here

The first three scripts intentionally do one thing each. Their comments explain
the API objects and error handling as they appear.

1. List local containers. This operation is read-only:

   ```sh
   python samples/list_containers.py
   ```

2. Install a small image as a new container. This may download image data:

   ```sh
   python samples/install_container.py alpine:latest beginner-alpine
   ```

3. Run a command in that container. Its input and output use your terminal:

   ```sh
   python samples/run_command.py beginner-alpine uname -a
   ```

The API uses the same containers and cache as the `proot-distro` command-line
utility unless a script supplies a `RuntimeConfig`. The installed container is
therefore visible to both interfaces. Remove the tutorial container when you
no longer need it:

```sh
proot-distro remove beginner-alpine
```

## Beginner examples

| Script | Demonstrates |
|---|---|
| `list_containers.py` | Creating `ProotDistro`, reading `ContainerInfo` fields, empty results, and basic error handling. |
| `install_container.py` | Installing one public OCI image, showing progress events, using the returned container metadata, and catching specific error classes. |
| `run_command.py` | Starting one foreground command, inheriting terminal streams, using `SessionProcess` as a context manager, checking its exit status, and advising on a missing or busy container. |

## More complete examples

These scripts combine several API features. Read their module docstrings and
inline comments before adapting them for an application.

| Script | Demonstrates |
|---|---|
| `list_resources.py` | Container, image, and session inventories; optional Docker Hub search; immutable result records; JSON output with `--json`; typed errors. |
| `install_and_run.py` | Image installation, command inspection, foreground sessions, captured output, timeouts, and optional cleanup. |
| `stream_archives.py` | Caller-owned binary streams, streamed backup and restore (also through pipes with `-`), checksums, and partial-output cleanup. |
| `build_image.py` | Builds, structured events, cancellation, build arguments, isolated storage, two credential providers (one asks on demand), a Dockerfile from standard input and an archive to standard output, and optional pushes. |
| `background_service.py` | Detached sessions: a server or daemon started with an append-only log, a wait until its port answers, a status list, and a stop that the API escalates by itself. |
| `storage_janitor.py` | Joining image and container records by `image_id`, a dry run by default, removing unused cached images and orphan layers, and carrying on past a busy image. |
| `snapshots.py` | Dated backups to paths with checksums and rotation, verified rollback with confirmation, and a guard that snapshots, runs a risky command, and rolls back when it fails. |
| `throwaway_container.py` | A `docker run --rm` equivalent: separate storage with `RuntimeConfig` (temporary, or kept with `--store`), `run` or `start`, copying files in and out, and cleanup that holds after failures, Ctrl-C and killed runs. |
| `tour.py` | A guided, step-by-step walk through most of the API in storage of its own: each step prints its code, waits for Enter, then runs it. `--yes` runs it unattended. |
| `container_manager_tui.py` | A complete interactive terminal interface: views of containers, images, and sessions; installing, renaming, backing up, resetting, and removing containers; opening shells; removing images; stopping sessions. Operations run in a background thread with progress and cancellation. |

The TUI sample uses Python's standard-library `curses` module and has no extra
package dependencies. It needs a real interactive terminal (a TTY); it will
not work with piped input or output. Start it in a Linux or Termux terminal:

```sh
python samples/container_manager_tui.py
```

Press `?` inside the interface to see its controls, and Tab or 1, 2, 3 to
switch views. Everything destructive asks for confirmation first. Operations
run in the background, so the screen stays responsive and shows progress;
Esc or Ctrl-C cancels the running one. The interface restores normal terminal
settings while a guest shell is running and redraws itself when that shell
exits.

Every script that accepts arguments has built-in help. For example:

```sh
python samples/install_container.py --help
python samples/run_command.py --help
python samples/list_resources.py --help
python samples/install_and_run.py --help
python samples/stream_archives.py --help
python samples/build_image.py --help
```

## Safety and errors

`list_containers.py` is fully read-only. `list_resources.py` reads local state,
but its optional `--search` request accesses Docker Hub. The remaining scripts
can create or change containers, cached images, or archive files.

All documented API failures inherit from `ProotDistroError`. The examples catch
that base class at their application boundary, and handle Ctrl-C, so users
receive a short message on standard error instead of a traceback. Exit
statuses follow shell conventions: `130` after Ctrl-C, and `run_command.py`
and `install_and_run.py` pass on the guest command's own status.

Catch specific subclasses when what to do next depends on the failure.
`install_container.py` and `run_command.py` show how: they catch
`AlreadyExistsError`, `NotFoundError`, `NetworkError` and others one by one
and print a hint. Choose handlers by class, never by message text.

`build_image.py` never takes a registry secret as a command-line argument,
which would show it in process listings and shell history. With
`--login REGISTRY=USER` it asks for the password on the terminal, and only
when that registry asks for it. It can also read a token from environment
variables; see the script's module docstring for their names.

Do not pass secrets with `--build-arg`: build arguments are visible to `RUN`
steps and may end up in image history.

Some text comes from third parties: Docker Hub descriptions, image
metadata that a container can change, build output, registry replies, and
error messages that quote any of these. Every sample replaces control
characters in such text before printing it. The output of a guest command
you run is the exception: it reaches your terminal as it would if you ran
the command there.

See the full API guide in [`API.md`](../API.md).
