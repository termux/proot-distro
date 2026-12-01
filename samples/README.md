# Python API samples

Ready-to-run scripts for the `proot_distro.api` interface. They use only
Python's standard library and the `proot-distro` package. Python 3.9 or
newer is required. Starting a container also requires a working `proot`.

Run the scripts from the project root in a source checkout. You can also
copy one into another project after installing `proot-distro`: each script
is a single file. Every script has built-in help:

```sh
python samples/list_resources.py --help
```

Unless a script says otherwise, it works on the same containers, image cache
and sessions as the `proot-distro` command. What it changes is in the
"Changes" column below.

## Start here

1. Take the guided tour. It shows most of the API step by step, printing
   each step's code before it runs it. It works in storage of its own, so
   your containers are never touched:

   ```sh
   python samples/tour.py
   ```

2. List your containers. This only reads:

   ```sh
   python samples/list_containers.py
   ```

3. Install a small image as a new container. This may download image data:

   ```sh
   python samples/install_container.py alpine:latest beginner-alpine
   ```

4. Run a command in that container. Its input and output use your terminal:

   ```sh
   python samples/run_command.py beginner-alpine uname -a
   ```

Remove the tutorial container when you no longer need it:

```sh
proot-distro remove beginner-alpine
```

## I want to...

| I want to... | Run |
|---|---|
| Learn the API step by step | `tour.py` |
| See what is installed, cached and running | `list_resources.py` (`--json` for other programs) |
| Install a container and watch its progress | `install_container.py` |
| Run a command, feed it input, capture its output | `install_and_run.py` |
| Run a server in the background and stop it later | `background_service.py` |
| Free the space of images no container uses | `storage_janitor.py` |
| Keep restore points and undo a failed upgrade | `snapshots.py` |
| Send a backup through a pipe or over ssh | `stream_archives.py` |
| Use a container once and throw it away | `throwaway_container.py` |
| Build an image in a pipeline, and push it | `build_image.py` |
| Manage everything from one terminal screen | `container_manager_tui.py` |

## The samples

| Script | Demonstrates | Changes |
|---|---|---|
| `list_containers.py` | Creating `ProotDistro`, reading `ContainerInfo` fields, empty results, and basic error handling. | Nothing. |
| `install_container.py` | Installing one image, showing progress events, using the returned container record, and catching specific error classes. | Installs one container. |
| `run_command.py` | Starting one foreground command, inheriting terminal streams, using `SessionProcess` as a context manager, checking its exit status, and advising on a missing or busy container. | What the command does in the container. |
| `list_resources.py` | Container, image, and session inventories; optional Docker Hub search; immutable result records; JSON output with `--json`; typed errors. | Nothing. `--search` contacts Docker Hub. |
| `install_and_run.py` | Installing an image, URL or archive, inspecting the prepared command, captured output, timeouts, and optional cleanup. | Installs a container; `--remove` removes it again. |
| `stream_archives.py` | Caller-owned binary streams, streamed backup and restore (also through pipes with `-`), checksums, and partial-output cleanup. | `restore` replaces a container of the same name. |
| `build_image.py` | Builds, structured events, cancellation, build arguments, separate storage, two credential providers (one asks on demand), a Dockerfile from standard input and an archive to standard output, and optional pushes. | Adds images to the cache; `--install-as` installs one, `--push` publishes it. |
| `background_service.py` | Detached sessions: a server or daemon started with an append-only log, a wait until its port answers, a status list, and a stop that the API escalates by itself. | Starts and stops sessions. |
| `storage_janitor.py` | Joining image and container records by `image_id`, a dry run by default, removing unused cached images and orphan layers, and carrying on past a busy image. | Nothing without `--apply`; then removes cached images. |
| `snapshots.py` | Dated backups to paths with checksums and rotation, verified rollback with confirmation, and a guard that snapshots, runs a risky command, and rolls back when it fails. | Writes archives to its own folder; `rollback` replaces the container. |
| `throwaway_container.py` | A `docker run --rm` equivalent: separate storage with `RuntimeConfig` (temporary, or kept with `--store`), `run` or `start`, copying files in and out, and cleanup that holds after failures, Ctrl-C and killed runs. | Nothing outside its own storage. |
| `tour.py` | Most of the API, one step at a time, in storage of its own: each step prints its code, waits for Enter, then runs it. `--yes` runs it unattended. | Nothing outside its own storage. |
| `container_manager_tui.py` | A complete interactive terminal interface: views of containers, images, and sessions; installing, renaming, backing up, resetting, and removing containers; opening shells; removing images; stopping sessions. Operations run in a background thread with progress and cancellation. | What you choose; everything destructive asks first. |

The terminal interface uses Python's standard-library `curses` module. It
needs a real interactive terminal (a TTY); it will not work with piped input
or output. Start it in a Linux or Termux terminal:

```sh
python samples/container_manager_tui.py
```

Press `?` inside the interface to see its controls, and Tab or 1, 2, 3 to
switch views. Everything destructive asks for confirmation first. Operations
run in the background, so the screen stays responsive and shows progress;
Esc or Ctrl-C cancels the running one. The interface restores normal terminal
settings while a guest shell is running and redraws itself when that shell
exits.

## API coverage

Every public method of `ProotDistro` is used by at least one sample. A test
(`tests/unit/test_sample_coverage.py`) reads the samples' code and keeps
this table true.

| Method | Used in |
|---|---|
| `backup` | `container_manager_tui.py`, `snapshots.py`, `stream_archives.py`, `tour.py` |
| `build` | `build_image.py` |
| `clear_cache` | `container_manager_tui.py`, `storage_janitor.py`, `tour.py` |
| `config` | `tour.py` |
| `copy` | `throwaway_container.py`, `tour.py` |
| `inspect_run` | `background_service.py` |
| `inspect_start` | `background_service.py`, `install_and_run.py`, `tour.py` |
| `install` | `container_manager_tui.py`, `install_and_run.py`, `install_container.py`, `throwaway_container.py`, `tour.py` |
| `kill_all_sessions` | `throwaway_container.py`, `tour.py` |
| `kill_session` | `background_service.py`, `container_manager_tui.py`, `throwaway_container.py`, `tour.py` |
| `list_containers` | `container_manager_tui.py`, `list_containers.py`, `list_resources.py`, `storage_janitor.py`, `stream_archives.py`, `throwaway_container.py`, `tour.py` |
| `list_images` | `container_manager_tui.py`, `list_resources.py`, `storage_janitor.py`, `tour.py` |
| `list_sessions` | `background_service.py`, `container_manager_tui.py`, `list_resources.py`, `tour.py` |
| `move` | `tour.py` |
| `push` | `build_image.py` |
| `remove_container` | `container_manager_tui.py`, `install_and_run.py`, `throwaway_container.py`, `tour.py` |
| `remove_image` | `container_manager_tui.py`, `storage_janitor.py`, `tour.py` |
| `rename_container` | `container_manager_tui.py`, `tour.py` |
| `reset_container` | `container_manager_tui.py`, `tour.py` |
| `restore` | `snapshots.py`, `stream_archives.py`, `tour.py` |
| `run` | `throwaway_container.py`, `tour.py` |
| `run_detached` | `background_service.py` |
| `search` | `list_resources.py`, `tour.py` |
| `start` | `container_manager_tui.py`, `install_and_run.py`, `run_command.py`, `snapshots.py`, `throwaway_container.py`, `tour.py` |
| `start_detached` | `background_service.py`, `tour.py` |
| `sync` | `tour.py` |

## How the samples are written

**One file each.** Every script opens with the same preamble: it imports the
package from the source checkout it sits in (and from nowhere else), and it
stops with a clear message when the package is missing or its API is not
version 1.x. Tests keep these copies identical.

**Errors.** All documented API failures inherit from `ProotDistroError`. The
scripts catch that base class at their boundary, and handle Ctrl-C, so you
get a short message on standard error instead of a traceback. Exit statuses
follow shell conventions: `130` after Ctrl-C, and scripts that run a guest
command pass on its own status.

Catch specific subclasses when what to do next depends on the failure.
`install_container.py` and `run_command.py` show how: they catch
`AlreadyExistsError`, `NotFoundError`, `NetworkError` and others one by one
and print a hint. Choose handlers by class, never by message text.

**Secrets.** No script takes a registry secret as a command-line argument,
which would show it in process listings and shell history. With
`--login REGISTRY=USER`, `build_image.py` asks for the password on the
terminal, and only when that registry asks for it. It can also read a token
from environment variables; see the script's module docstring for their
names. Do not pass secrets with `--build-arg`: build arguments are visible
to `RUN` steps and may end up in image history.

**Text from third parties.** Docker Hub descriptions, image metadata that a
container can change, build output, registry replies, other sessions'
command lines, and error messages that quote any of these can hold control
characters. Every script replaces them before printing. The output of a
guest command you run is the exception: it reaches your terminal as it would
if you ran the command there. JSON output keeps such text exact, escaped.

See the full API guide in [`API.md`](../API.md).
