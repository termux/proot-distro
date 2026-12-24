# Project structure

A map of the code base for contributors. For usage, see `README.md`; for the
reasoning behind a module, read the `# Architecture:` comment that opens it.
Most of them are long on purpose: they record the attack or bug that shaped
the code.

## Top-level layout

```
proot-distro.py          Checkout launcher -> cli.main()
pyproject.toml           Packaging, console scripts, pytest config
MANIFEST.in              Extra source-distribution files
README.md                User reference (not technical docs)
API.md                   User guide for the Python API (proot_distro.api)
SECURITY.md              Points to Termux's vulnerability policy
samples/                 Python API example scripts, one file each
proot_distro/            The package (see below)
  completions/           bash / zsh / fish completion scripts
tests/                   unit/, integration/, security/, compatibility/,
                         packaging/, live/ (see Tests)
.github/workflows/       tests.yml (CI), publish.yml (PyPI on `v*` tags)
```

## Package layout

```
proot_distro/
  api/                     Stable in-process Python interface
  py.typed                 PEP 561 marker for installed type information
  operations/              Shared structured operation/service layer
  cli.py  parser.py        Entry point, argparse construction
  commands/                One module (or subpackage) per subcommand
  helpers/                 Registry client, Dockerfile build engine, tar/layer I/O
  constants.py  message.py  names.py  progress.py  execenv.py   Small shared pieces
  dirfd.py  statedir.py  atomic.py  locking.py  paths.py        Safe filesystem layer
  guestfile.py  l2s.py  shm.py  sysdata.py  session.py         Container runtime state
  json_input.py                                                 Parser for JSON others can write
  session_*.py  _bootstrap.py  _detach_worker.py                Session setup/runtime helpers
  _api_worker.py  _api_session_worker.py                        Private API worker entry points
  lazy_exports.py                                               On-demand package indexes
  interrupts.py                                                 Ctrl-C delivery; cleanups that finish
  build_scratch.py                                              Build scratch roots and their sweep
  container_staging.py                                          Staging dirs new containers are built in
  arch.py  compress.py                                          CPU/emulator and zstd knowledge
```

### Entry and dispatch

| Module | Role |
| --- | --- |
| `cli.py` | `main()`: routes SIGQUIT to `KeyboardInterrupt` through Python's own `default_int_handler`, the one `interrupts.defer_interrupts()` holds back, refuses nested proot, probes for `proot`, parses, validates required positionals, enables quiet mode, calls the handler from `_COMMAND_HANDLERS`. |
| `parser.py` | `build_parser()` plus `ALIAS_TO_CANONICAL` and `required_args_for()`. Help is handled manually (`add_help=False`) so a missing positional renders the command's help page instead of an argparse error. Termux-only options exist only when `IS_TERMUX`. |
| `commands/help/` | `pages.py` holds every help page as plain data, `render.py` lays them out (stacked on narrow terminals, two columns on wide ones), `__init__.py` exposes `HELP_COMMANDS`. |

### Programmatic API

`proot_distro.api` is the stable, in-process Python interface. How to use it
is documented in `API.md`; this section records how it is built. It does not
imply a client-server relationship. `ProotDistro` delegates to the same safe
state readers used by the CLI and returns immutable models instead of printing.
Only names re-exported by `proot_distro.api` are public.

| Module | Role |
| --- | --- |
| `api/program.py` | `ProotDistro` facade plus caller-thread multiplexing of live events, credentials, binary streams, cooperative worker cancellation, and interruption-safe worker cleanup. |
| `api/config.py` | Immutable `RuntimeConfig`: independent runtime/cache roots and optional proot path. |
| `api/credentials.py` | Redacted, optionally registry-scoped credentials, provider requests, and the public structural provider protocol. Workers ask for credentials per registry over a private bidirectional channel. |
| `api/cancellation.py` | Public structural protocol for cooperative cancellation tokens. |
| `api/models.py` | Frozen result records, including session launch descriptions, detached sessions, and signal results. |
| `api/errors.py` | Stable typed hierarchy for validation, missing/existing/busy resources, authentication, network, integrity, unsupported, partial, and generic operation failures. The base class escapes every message's control and format characters. |
| `api/events.py` | Optional info, warning, progress, and retry events with phase/resource context (the resource escaped with `quote_path`), plus the public handler protocol. |
| `api/process.py` | Stable foreground `SessionProcess` handle with tracked-tree context cleanup. |
| `_api_worker.py` | One-shot child executor that applies per-instance paths, invokes shared services, and delegates detached startup to the private launcher. Not a daemon or public protocol. |
| `_api_session_worker.py` | Configured child with framed live setup events and a close-on-exec startup handshake. |
| `_bootstrap.py` | Isolated, site-disabled command bootstrap that loads private workers from the exact imported package, with its parent directory after the standard library. |

Design notes for the worker channel:

* Cancellation and Ctrl-C send `SIGINT` to the worker's process group, then
  `SIGKILL` after a grace period (at once on a repeated Ctrl-C), so a worker
  stuck in an uninterruptible call cannot block the caller. The wait for the
  worker uses an `Event` set by the communicate thread, not `Thread.join()`:
  an interrupted `join()` makes CPython 3.12 report a running thread as
  stopped, which let the call raise before the worker was reaped. A worker
  that exited 0 wins over a late cancel request: the work committed, so its
  result is reported.
* When an event handler, the credential provider or the channel protocol
  fails, the worker gets the same `SIGINT` and grace period, and its event
  and build-output pipes are still read, and discarded, until it exits. It
  reports events while it cleans up, and a pipe left full behind a slow
  handler blocked that cleanup until the `SIGKILL`. A stop already under
  way (a cancel) is not signalled a second time, which would interrupt the
  cleanup it started.
* A caller input stream blocked in `read()` cannot be interrupted. Input pump
  threads are daemons and are joined with a timeout once the worker is gone;
  from then on they start no further `read()` and drop what an in-flight one
  returns, so a caller can keep using its stream after the call.
* A worker's process group is never signalled once the worker is reaped:
  its PID, and so its group ID, may already belong to someone else.
  Session setup interrupted by Ctrl-C gets the same SIGINT, grace period
  and SIGKILL as a worker, and `SessionProcess.close()` always reaps, even
  when the tracked-tree signal fails (it then signals its own child).
* Worker error envelopes and the session-setup status frame both carry a
  `kind` that selects the public exception class. Build failures keep the
  kind of the registry or download error that caused them
  (`operations/errors.py: build_failure`); the subclasses are also
  `OperationFailure`, like every other failure a build raises.
  `tests/integration/test_api_error_contract.py` proves, with real workers,
  which typed errors each method raises, and checks that docstrings and
  `API.md` list exactly those. Only `search`/`NetworkError` is left
  unproven offline (it needs Docker Hub); the TLS cases use a throwaway
  certificate that workers trust through `SSL_CERT_FILE`. Session validation
  failures stay generic because the parent already validated the arguments.
* `restore` replaces an existing container in place and cannot roll that
  back; a container it created itself is removed again if the restore
  fails or is cancelled, so no manifest-less rootfs is left listed.
* Registry credentials never travel in a worker request or environment.
  A worker names each registry when it is about to authenticate
  (`transport.use_basic_auth_provider`), and the parent answers in the
  caller's thread. Credentials scoped to another registry are dropped
  there. Unscoped static ones answer only the registry an `install` or
  `push` argument names; `build` and `reset_container` refuse them,
  because a Dockerfile or a guest-writable manifest picks those
  registries. Asking at the moment of use also means a manifest rewritten
  during a reset cannot redirect credentials chosen earlier.
  `tests/security/test_api_credential_scope.py` tries each route.
* Cancellation reaches a worker as SIGINT and stops it through the
  operation's own KeyboardInterrupt handling, so a SIGINT must never be
  lost inside the worker (`interrupts.py`).
* Event frames are bounded; an oversized message is truncated, never fatal.
* Descriptor waits use `selectors`, because `select.select` rejects
  descriptors numbered 1024 and above.
* Only the registry client uses the network in the parent process
  (`search`); everything else runs in a one-shot worker.
* One call starts one worker. An operation that leaves a container behind
  (install, rename, reset, restore, `build --install-as`, and remove for
  the former record) returns that container's inventory record itself
  (`inventory.container_record`), and a missing container is the
  operation's own `NotFoundFailure`; nothing lists every container in a
  second interpreter first or afterwards.
* A worker's start-up is part of every call, so it imports only what its
  operation uses. The worker modules live outside `api/`, whose
  `__init__` loads the whole facade. `operations/` and `helpers/docker/`
  are indexes that import a submodule on first use (`lazy_exports.py`).
  The version is looked up only for the help screen and a User-Agent.
  `RegistryAuthenticationError` lives in `operation_errors.py` so naming
  it does not load the HTTP stack. `tests/unit/test_worker_startup.py`
  pins what a local worker may not import.

### Shared operations

Core operations live in `operations/`. These services own
locking, secure state access, mutations, structured events, and immutable
internal results. They do not parse CLI namespaces, print failures, or call
`sys.exit()`. Command modules are presentation adapters; API workers call the
same services. A service reports what fails partway through its work itself,
as an error event, and marks the exception it raises `reported`, so the
adapter does not print it a second time; an interrupt it has said
"Aborted by user." for is marked the same way. A failure nobody reported is
printed by the adapter in the form the command has always used for it: a
refusal of the request as `Error: ...`. Container, image, and session inventories plus container and
cached-image removal, rename, cache cleanup, copy, move, synchronization,
backup, restore, install, reset, build orchestration, registry push, session
signalling, and descriptor-pinned login/run preparation are migrated.

| Module | Role |
| --- | --- |
| `operations/context.py` | Explicit event emitter and verbose preference supplied to services. |
| `operations/models.py` | Frozen internal results, separate from stable public API models. |
| `operations/locks.py` | Typed, process-control-free adapter around non-blocking state locks. |
| `operations/inventory.py` | Shared immutable container, cached-image, and live-session inventories. |
| `operations/copy.py` | Descriptor-pinned copy and move services, including secure cross-device fallback. |
| `operations/sync.py` | Descriptor-pinned mirroring, metadata comparison, progress, and optional pruning. |
| `operations/backup.py` | Descriptor-safe container archive creation with atomic path publication and stream output. An entry that cannot be read, or that is written to while it is read, is warned about and the archive finished without it or with an inexact copy; `ArchiveBackup.warnings` counts the warnings. Writes three types: `normal` (what `restore` takes), `raw` (the bare rootfs) and `oci` (an image with one layer). |
| `operations/backup_image.py` | What `raw` and `oci` archives leave out because it belongs to this device (session `--env` snippet, `aid_*` entries, l2s store files), the image's default name, and its config out of the guest-writable `manifest.json`, setting by setting and shape-checked. |
| `operations/restore.py`; a failure names its cause (a damaged archive is `IntegrityFailure`; an unreadable archive or an unwritable container is `OperationFailure`), and one that removed the old container carries how to get it back (`attach_recovery`). | Validated single-container archive extraction with deferred destructive commit; the container is built in a staging directory and renamed onto its name only when complete, and an existing one is removed completely first.; a failure names its cause (a damaged archive is `IntegrityFailure`; an unreadable archive or an unwritable container is `OperationFailure`), and one that removed the old container carries how to get it back (`attach_recovery`). |
| `operations/install.py` | Local archive, URL, and OCI installation with rootfs fixups, built in a staging directory and renamed onto the name only when complete. |
| `operations/install_local.py` | Secure plain-rootfs and local OCI-layout detection, validation, and extraction. |
| `operations/reset.py` | Locked OCI-backed container replacement using recorded image metadata: install obtains the image's manifest (`require_manifest`), removes the old container completely, then builds the new one from what it obtained (`replace=Replacement(...)`), and a failure after the removal names the install command that brings it back; only a registry reference is honoured, never a guest-planted path or URL. A container installed from an archive is refused: `installed_from` in manifest.json says so, and for containers of version 5.12.0 and older the stored manifest does (`is_registry_manifest`). One made from a locally built image is reset from a build in the cache, or from a registry that has exactly the same image. |
| `operations/build.py` | Dockerfile validation, deterministic tag locking, build-engine orchestration, OCI publication, optional installation, and the final removal of the build's scratch root (made and swept by `build_scratch.py`). |
| `operations/push.py` | Cached-image resolution, locking, authentication, retrying OCI blob and manifest uploads, progress, and byte accounting. |
| `operations/session_signals.py` | Tracked-session selection, PID-reuse-safe process discovery, signal delivery, escalation, and survivor reporting. |
| `operations/session_prepare.py` | Shared login/run validation, pinned state access, identity and environment resolution, immutable launch metadata, and scoped descriptor ownership. |
| `operations/containers.py` | Shared secure container removal and rename implementations. |
| `operations/images.py` | Cached-image resolution, locking, removal, and dependent-container reporting. Entries go under the shared cache lock; their layers are recorded pending and handed to `layer_gc`. |
| `operations/layer_gc.py` | Deletes the layers of removed images only under the exclusive cache lock, never waited for: `schedule()` records them pending (`pending_removal/`, one empty `O_EXCL` file per blob), `collect()` unlinks the plain, unlisted ones when the cache is free (and no older-version command holds a lock), `collect_pending()` lets install, build and push finish earlier removals after releasing their own lock. |
| `operations/errors.py` | Structured failures carrying image suggestions and ambiguity details. |
| `operations/cache.py` | Shared full/orphan/build cache cleanup and reclaimed-byte accounting, every mode under the exclusive cache lock; the sweeps finish pending layer removals first, and every mode then sweeps the scratch roots of dead builds. |
| `operations/__init__.py` | Lazy index of the services and models above: a name imports its submodule when first used. |

### Commands

Every command module exports `command_<name>(args)`. The lock column shows
what the command takes (see `locking.py`).

| Command (aliases) | Module | Does | Lock |
| --- | --- | --- | --- |
| `install` (`add`, `i`, `in`, `ins`) | `install.py` | Pull a reference, or unpack a local/URL OCI layout or rootfs tarball, into `containers/<name>/`. Writes `manifest.json`. | container, exclusive; cache, shared (then pending removals) |
| `remove` (`rm`) | `remove.py` | Delete a container, or with `--image` a cached image. | container, exclusive; `--image`: build lock, cache shared, then cache exclusive (not waited for) to delete layers |
| `rename` | `rename.py` | Rename a container and rewrite its l2s symlinks. | exclusive |
| `reset` | `reset.py` | Reinstall from the image recorded in `manifest.json`. | exclusive; cache, shared |
| `login` (`sh`) | `login/` | Adapt CLI arguments to shared preparation, then start a shell or command. | container, shared |
| `run` | `run.py` | Adapt CLI arguments to shared OCI Entrypoint/Cmd preparation. | shared |
| `list` (`li`, `ls`) | `list.py` | Installed containers, or `--image` for cached images. | none |
| `search` (`s`, `se`) | `search.py` | Docker Hub repository search (presentation only). | none |
| `backup` (`bak`, `bkp`) | `backup.py` | Tar a container, optionally compressed, or make an image or a plain rootfs archive of it (`--type`). Exits with status 1 after warnings too. | shared |
| `restore` | `restore.py` | Recreate a container from a backup. | exclusive |
| `copy` (`cp`) | `copy.py` | Copy/move between host and containers. | shared on source, exclusive on destination |
| `sync` | `sync.py` | Mirror a tree (size+mtime or CRC32), optional `--delete`. | same as `copy` |
| `build` | `build.py` | Orchestrate a Dockerfile build, write outputs. | build lock; cache, shared (then pending removals) |
| `push` | `push.py` | Upload a built image to a registry. | build lock; cache, shared (then pending removals) |
| `ps` | `ps.py` | List live sessions from the session registry. | none |
| `kill` | `kill.py` | Tear down a session's whole process tree. | none |
| `clear-cache` (`clear`, `cl`) | `clear_cache.py` | Delete the download cache, or only orphan blobs / the build index. Every mode refuses while another command uses the cache, and keeps any from starting until it ends. | cache, exclusive, plus a probe for held locks |

Session implementation is split by concern:

| Module | Role |
| --- | --- |
| `commands/session.py` | CLI presentation and execution adapter shared by the `login` and `run` handlers. |
| `session_command.py` | `build_proot_args()`: assembles the Proot argv in a fixed order. |
| `session_identity.py` | uid/gid/home/shell lookup, read through `guestfile`. |
| `session_env.py` | Image `Env`, identity variables, `/etc/profile.d` injection (`PROFILE_SNIPPETS` names the files). |
| `session_bindings.py` | Android storage and system `--bind` lists. |
| `session_runtime.py` | Foreground registration/exec and detached-launch protocol; potentially multithreaded callers first exec a fresh helper. |
| `_detach_worker.py` | Isolated single-threaded helper that performs detached double-fork daemonisation with explicit descriptor transfer and a minimal ambient environment. |
| `session_migrate.py` | One-shot move from the legacy `installed-rootfs/` layout. |
| `commands/login/*.py` | Compatibility imports for internal helper locations used before shared preparation. |
| `session_quoting.py` | POSIX double-quoting for `--get-proot-cmd`. |

### Helpers

| Module | Role |
| --- | --- |
| `helpers/docker/` | Pure-Python registry client, with a lazy package index. `refs.py` (Docker's reference grammar, no I/O), `transport.py` (the User-Agent, `registry_request`, auth and the `PD_DOCKER_AUTH` check, redirects, JSON caps, refusal messages), `pull.py` (`pull_image`, and `require_manifest` for its first half; `is_registry_manifest` tells a pulled manifest from an archive's or a built one), `layers.py` (download + apply a layer), `cache.py` (manifest and layer caches, digest checks), `search.py` (Hub only), `media.py` (media types, canonical JSON). |
| `helpers/dockerfile.py` | Pure Dockerfile parser. No execution and no variable expansion. |
| `helpers/build_engine/` | Dockerfile interpreter. `engine.py` (`BuildEngine`: FROM, dispatch, history), `stage.py` (per-FROM state and descriptors), `handlers.py` (metadata-only instructions and the dispatch table), `run_step.py` (RUN under proot), `copy_step.py` (COPY/ADD), `users.py`, `dockerignore.py`, `parsing.py`, `constants.py`, `errors.py`. |
| `helpers/layer_diff.py` | Snapshot the rootfs before and after a RUN, diff, write a gzipped OCI layer with whiteouts. `layer_stream()` is the hash + gzip + hash pipeline, used by `layer_spool.py` too. |
| `helpers/layer_spool.py` | The layer of a `backup --type oci` image in an unnamed temporary file, until its digest is known and the archive around it can be written. Hashed again on the way into the archive. |
| `helpers/build_cache.py` | Recipe-hash index so unchanged steps replay a cached layer. |
| `helpers/whiteouts.py` | The file names that delete in an image layer (`.wh.*`), for the extractor and for every layer writer. No layer can hold a file named that way, so none is packed: `backup --type oci` and `BuildEngine.leave_out()` name what stayed behind. |
| `helpers/oci_writer.py` | Final `build` outputs: manifest cache entry plus atomic path or sequential stream OCI tarballs. `write_image_layout()` writes the archive members for `backup --type oci` as well. |
| `helpers/tar_extract.py` | The single streaming tar -> rootfs extractor, used for layers and plain tarballs. A layer's whiteouts delete what lower layers left and spare the layer's own entries, in whatever order it lists them. |
| `helpers/tar_pack.py` | `add_file_member()`: the one way a file's bytes become a tar member. It always writes the size the header states, pads a file that shrinks or fails mid-read with zeros, and returns the shortfall. `backup` warns about it, a build layer fails. Errors writing the archive propagate. |
| `helpers/rootfs.py` | Post-extraction fixups: `resolv.conf`, `/etc/hosts`, Android uid/gid entries, and taking those entries out again (`strip_android_ids`). |
| `helpers/download.py` | HTTP opener, redirect policy, retries (honouring `Retry-After`, giving up on a spent quota), `download_file`, `sha256_file`. |

### Foundation modules

Roughly bottom-up. Higher entries import lower ones.

| Module | Role |
| --- | --- |
| `constants.py` | `IS_TERMUX`, `RUNTIME_DIR`, `BASE_CACHE_DIR` and derived paths. Computed once at import from CLI defaults or private per-worker API overrides. `program_version()` is looked up on first use. |
| `message.py` | Colours, `msg`/`log_*`/`crit_error`, quiet flag, typed info/warning/retry event routing, `quote_path` (escapes control and format characters, C1 and bidi ones included, in names read from disk or network), and `printable_message` (the same for whole messages; `msg` applies it to everything it prints except the colour codes of `C`, every log helper applies it, and so do the API's error classes and its decoding of worker events). |
| `operation_errors.py` `attach_recovery()` has an exception carry a note of what its failure cost the user, which the API worker appends to the error's message and hands the parent for a cancellation's. | Internal RuntimeError subclasses for network, integrity, missing, busy, unsupported, and registry-authentication failures; workers map them to public API exceptions while CLI catches remain unchanged. `attach_recovery()` has an exception carry a note of what its failure cost the user, which the API worker appends to the error's message and hands the parent for a cancellation's. |
| `lazy_exports.py` | `lazy_exports()`: the PEP 562 hooks behind a package index that imports a submodule only when one of its names is used. |
| `interrupts.py` | `defer_interrupts()` holds SIGINT and SIGQUIT (the CLI's Ctrl-\, which raises KeyboardInterrupt through the same `default_int_handler`) back across a place where CPython would lose or misplace their KeyboardInterrupt. It swaps that default handler for one that only takes note, because blocking a signal held it only in a process with no other thread; `open_tar_member()` is the only way the package opens a tar member, because `BufferedReader` discards what tarfile's `tell()` raises. API cancellation is a SIGINT, so a lost one let a cancelled operation finish. `finish_cleanup()` lets the first interrupt landing in a cleanup wait for it to end, while a second stops it; build, install and restore remove what they leave through it. |
| `build_scratch.py` | Makes a build's scratch root in `build-tmp/`, or the system temp dir when that cannot be used (`NoScratchRoot` names both and why each refused when neither can; `build` reports it), named `pd-build-<pid>-<start>.<hex>` and flock'ed while in use. `reclaim_scratch_roots()` sweeps both places for roots this user owns whose lock is free and whose maker is gone: no such process, another user's, or one with another start time (a reused ID). Used by `build` and `clear-cache`. `make_root_in()` and `reclaim_roots()` are the naming and the sweep, shared with `container_staging.py`. |
| `container_staging.py` | The staging directory install and restore build a new container in (`containers/.pd-staging-<pid>-<start>.<hex>`, named and locked like a build scratch root), its rename onto `containers/<name>` (checked against the staging dir's descriptor before and after; `rename(2)` refuses a taken name), `clear_container()`, which `reset` and `restore` over an existing container call to remove the old one first (renamed aside under a staging name, then counted and removed with `remove_left()`, so its progress bar has a real total; a refused rename aside, such as `EBUSY` on a mount point, is an `OperationFailure` that leaves the old container as it was), `refuse_leftovers()` for a name that holds no container but is not free, `Replacement`, which records the rename aside and the final rename as each happens, with a Ctrl-C held back in between, so a failed reset or restore over a container knows whether the old one is lost, whatever stands under the name afterwards, and `reclaim_staging()`, which install, restore and `clear-cache` call. |
| `names.py` | The one container-name rule. |
| `progress.py` | Shared stderr progress bar and structured API progress routing with explicit phase/resource metadata. `BytesProgress` keeps the count of one pass, for `backup` and build layers; what is added to it must be what its total was summed from. |
| `execenv.py` | Which environment variables may reach a proot exec (`LD_*` and `PROOT_*` from an image are refused), and what may follow proot's own options: `guest_command_problem` refuses a guest command that is empty or whose program name is empty or starts with `-`, since proot would read it as an option of its own (it has no `--`). The build's RUN step and the session argv builder both apply it. |
| `dirfd.py` | `openat(2)`-based file operations: every call takes `(dir_fd, name)` and opens with `O_NOFOLLOW`. Also copy, remove, and tree walks that hold one fd per level, and the counts (`count_tree_at()`, `count_removal_at()`) that give a copy's and a removal's progress bar its total. |
| `statedir.py` | Walks down from a trust root (`RUNTIME_DIR`, `BASE_CACHE_DIR`) one `O_NOFOLLOW` step at a time and returns the descriptor. `count_state_tree()` and `remove_state_tree()` count and remove what such a walk leads to. |
| `atomic.py` | Temp file created `O_EXCL` off a directory fd, written through its descriptor, renamed into place. |
| `locking.py` | `flock(2)` locks: `ContainerLock` (shared/exclusive, per name, under `RUNTIME_DIR`), `BuildLock` (per image and arch) and `CacheLock` (the whole download cache: shared by its writers, exclusive for whatever deletes layer blobs), both under `BASE_CACHE_DIR`, so they hold across runtime folders that share a cache. Non-blocking, except that cache writers retry their shared `CacheLock` for `CACHE_WRITER_WAIT` seconds, so a short collection of removed layers does not refuse them. A shared holder does not overwrite a live holder's line in the lock file, so busy messages name the right command. |
| `paths.py` | Container layout helpers, `[container:]path` specs, `pin_path()`, overlap checks. |
| `json_input.py` | `parse_json()`: the one way JSON this program did not just write itself is parsed (state files, registry answers, image archives, Dockerfile exec forms). Nesting past a fixed limit is a `ValueError`, like any other text that is not JSON, instead of a `RecursionError`. |
| `guestfile.py` | Read a file the way the guest sees it (chroot-style symlink following, capped, FIFO-safe). |
| `l2s.py` | Rewrite proot link2symlink targets after a rootfs moves; `is_l2s_store_name()` knows proot's store file names. |
| `shm.py`, `sysdata.py` | Host-side directories bound into the guest as `/dev/shm` and fake `/proc` / `/sys` files. `sysdata` rebuilds the fake `stat` and `uptime` from the host's `/proc/cpuinfo` at every login, so their CPU list matches it. |
| `session.py` | Session registry: one JSON file per PID, liveness by inherited `flock`. |
| `arch.py` | CPU detection, ELF probing, QEMU emulator selection, proot binary lookup. |
| `compress.py` | Everything zstd (usable on Python >= 3.14 only) and the diagnostics when it is missing. |

## Runtime data layout

Paths come from `constants.py`. On Termux the roots sit under
`$TERMUX__PREFIX`. Elsewhere they follow XDG.

```
RUNTIME_DIR                    Termux: <prefix>/var/lib/proot-distro
                               Linux:  $XDG_DATA_HOME/proot-distro
  containers/<name>/
    manifest.json              image_ref, arch, manifest, image_config
    rootfs/                    The container filesystem
    shm/                       Bound as /dev/shm (sibling of rootfs on purpose)
    sysdata/                   Fake /proc and /sys files
  sessions/<pid>.json          Active proot sessions
  locks/<name>.lock            Container locks
  build-tmp/                   Scratch roots for running builds (locked;
                               a dead build's is swept by the next
                               build or clear-cache; see build_scratch.py)
  containers/.pd-staging-*/    New containers being built, and old ones a
                               reset or restore is removing (a dead
                               process's are swept by the next install,
                               restore or clear-cache; see
                               container_staging.py)

BASE_CACHE_DIR                 Termux: <RUNTIME_DIR>/cache
                               Linux:  $XDG_CACHE_HOME/proot-distro
  oci_layers/<algo>_<hex>      Layer and config blobs, named by digest
  oci_manifests/<key>.json     One entry per (reference, arch)
  build_cache_index.json       Recipe hash -> cached layer digests
  pending_removal/<blob>       Layers of removed images waiting for the
                               cache to be free (see layer_gc.py)
  locks/cache.lock             Cache lock (kept by a full clear-cache)
  locks/build/<key>.lock       Build locks
```

A manifest-cache entry plus its blobs is what the commands call an *image*.
Installed containers are independent copies and do not reference the cache.

## Key flows

**install.** `cli` -> `command_install` -> exclusive `ContainerLock` -> refuse
an installed name or leftovers, sweep dead staging dirs, then create a staging
dir (`container_staging.py`) and its `rootfs` as descriptors. Then either
`pull_image` (cache check, manifest and index resolution, a warning when the
image's config names another CPU, per-layer download and digest check,
`apply_layer` -> `tar_extract`) or `install_from_local_file`
(OCI layout or plain tar). Then `manifest.json`, the `rootfs.py` fixups and
the `sysdata` stubs, and last the rename of the staging dir onto
`containers/<name>`. A failed install removes the staging dir; a killed one
leaves it to the next sweep, and never a container.

**login / run.** Shared lock, then pin the rootfs as a descriptor. `passwd`
reads the user through `guestfile`. `env`, `bindings`, `sysdata` and `shm`
prepare binds and environment. `proot_cmd.build_proot_args` builds the argv.
The process either `execvpe`s into proot or, for a detached session, execs the
single-threaded `_detach_worker` before double-fork daemonisation. The final
process enters the pinned rootfs, records itself in `session.py`, and inherits
the container-lock and session-record descriptors, so its pins and locks live
as long as the session. `run` reads Entrypoint/Cmd from `manifest.json`,
validates their shape, and calls `command_login`.

**build.** Parse the Dockerfile (`dockerfile.py`) and decide if proot is
needed (only RUN-family instructions). `operations/build.py` has
`build_scratch.py` create a scratch root under `build-tmp/` (or the system
temp dir when that cannot be used), named after its process's ID and
start time and flock'ed for as long as the build runs, after sweeping the
roots in both places whose process is gone and whose lock is free; a
first interrupt during the final removal lets it finish. `BuildEngine` makes one `Stage` per FROM in it. Each instruction becomes a
history entry and, if it changes files, a layer. RUN looks up the recipe hash
in `build_cache`; on a miss it snapshots, runs under proot, snapshots again,
and `layer_diff` writes the layer. A stage whose rootfs holds a file no layer
can (`Stage.layers_exact`, see `helpers/whiteouts.py`) skips that cache from
then on, both ways. A step is over when nothing of it runs:
leftovers are stopped first, and proot is ended last with SIGQUIT, never
SIGKILL first, because a SIGKILLed proot leaves its tracees running
untraced. Its parent-death signal is that same SIGQUIT, so a step does
not outlive a build process that is killed outright. COPY/ADD build a file map and write the
layer straight from it. `oci_writer` then stores the manifest in the cache, and
optionally writes an OCI tarball (`--output`) or installs a container
(`--install-as`).

**push.** Load the built image from the caches, verify the config digest and
that the manifest's media type is an image manifest's, have `PD_DOCKER_AUTH`
checked and exchange it for a token, HEAD-probe and upload missing blobs,
upload the config, `PUT` the manifest. The digest
reported is the SHA-256 of the manifest bytes sent; a `Docker-Content-Digest`
answer naming another one is an integrity failure.

**copy / sync.** Resolve each `[container:]path` with chroot semantics, take
locks, `pin_path` both ends, and then work only through `dirfd`.

**backup / restore.** Backup archives `<name>/manifest.json` and
`<name>/rootfs/...`; restore also accepts the legacy `installed-rootfs/<name>`
layout. Restore commits only on success: it builds the container in a
staging dir and renames it into place, as install does, after removing an
existing one completely (`clear_container`).

`backup --type raw` and `--type oci` walk and pack the container with the same
code, with names relative to the rootfs and without what `backup_image`
excludes. For `oci` the pack goes into a `LayerSpool` first; then the image
documents and the layer are written to the archive. The layer is gzipped in an
uncompressed archive and a plain tar in a compressed one. `install` takes both
types back; `restore` refuses them and says so.

**ps / kill.** Both read `session.active_sessions()`. `kill` signals only
tracked sessions, finds members by the inherited registry fd, and escalates
to SIGQUIT because proot ignores most other signals.

## Design rules that run through the code

These follow from handling untrusted images and from Termux binding the
runtime tree read-write into non-isolated containers. A guest can therefore
rewrite anything under `RUNTIME_DIR` and `BASE_CACHE_DIR`.

- **Descriptors, not paths.** State directories are walked with `O_NOFOLLOW`
  (`statedir`) and every entry is addressed as `(dir_fd, name)` (`dirfd`).
  Resolving a name and then using it is a race; holding the inode is not.
  New files are created `O_EXCL`, so a hardlink planted under a name is never
  written through.
- **Archive content is hostile.** `tar_extract` drops `..`, resolves parent
  symlinks with every hop clamped inside the rootfs, defers hard links, and
  skips device nodes. Guest files are read through `guestfile`.
- **A name is not evidence.** Blobs are re-hashed before use, pinned
  references are verified top to bottom, and JSON is size-capped, parsed with
  a nesting limit (`json_input`) and shape-checked (`decode_json_object`). A blob that fails is refused, never
  deleted: the copy obtained again is renamed over it, and only the exclusive
  cache lock's holder unlinks blobs (`operations/layer_gc.py`).
- **Credentials go where they were addressed.** `same_auth_origin` guards
  redirects and upload locations. A token is for the host whose challenge
  asked for it: when a front end redirects the `/v2/` probe to another
  registry, only that registry gets the token (`DelegatedAuth`,
  `registry_request`). TLS is the default and plaintext needs
  `--allow-insecure`. Redirects never leave HTTPS or change scheme.
- **Exceptions end in a message.** Network and parse failures are converted to
  a reported error. Everything read from a filesystem or the network goes
  through `quote_path` before it reaches a terminal.
- **Locks and atomic writes.** Container operations take `flock` locks.
  Shared files are written with `atomic.py`.
- **Interrupts are handled.** SIGINT and SIGQUIT both become
  `KeyboardInterrupt`, and long rewrites such as `l2s` finish before exiting.

## Tests

The suite (about 2000 tests) is offline and deterministic by default. See
`tests/README.md` for running it and for how isolation works.

| Directory | Covers |
| --- | --- |
| `tests/unit/` | Pure functions: parsing, naming, digests, caches, quoting, locking, session registry. |
| `tests/integration/` | Whole `command_*` pipelines and public-API concurrency, cancellation, and interruption flows in sandboxed runtime trees. |
| `tests/security/` | Exploit attempts for each closed hole: traversal, symlink and hardlink escapes, TOCTOU swaps, cache poisoning, forged records. |
| `tests/live/` | Opt-in (`RUN_LIVE_TESTS=1`): real registry pulls and real proot. |
| `tests/compatibility/` | Versioned snapshots of public API exports, signatures, models, enums, protocols, and exceptions. |
| `tests/packaging/` | Offline source/wheel build, content, installation, API-contract, dependency, and console-entry-point checks. |

`conftest.py` redirects XDG and `HOME` into a sandbox before importing the
package and refuses to run outside it. `_builders.py` holds shared fixtures
for tars, OCI archives, ELF stubs and rootfs trees. `_registry.py` is an
in-process registry, token service and blob store on 127.0.0.1 (Bearer or
Basic auth, TLS from the test-only CA in `tests/tls/`), against which
`integration/test_registry_auth.py` runs pull and push end to end.

CI (`tests.yml`) first builds proot from a pinned termux/proot commit (the
distro package is never installed) and checks that it confines. It then runs
unit, compatibility, packaging, integration, security and live tests on Python
3.9 (Ubuntu 24.04), 3.12 and 3.15 (latest Ubuntu), plus an end-to-end shell
script on pushes that installs Alpine, Debian and Ubuntu and exercises each
command.

## Adding things

- **A command.** Add `commands/<name>.py` with `command_<name>`, a builder in
  `parser.py`, an entry in `_COMMAND_HANDLERS` (`cli.py`), a page in
  `help/pages.py`, shell completions, and a `README.md` section.
- **A Dockerfile instruction.** Add a handler in `build_engine/handlers.py`
  (or its own step module) and register it in the `HANDLERS` table.
- **A network call.** Build the request with `download.new_request`, use an
  opener from `http_opener()`, catch `NETWORK_ERRORS`, and use
  `require_complete_body` so a truncated body is an error.
- **Anything that writes under a state directory.** Go through `statedir`,
  `dirfd` and `atomic`, never `os.makedirs` or `open` on a composed path.
- **A public API method.** Use it in a sample and add it to the coverage
  table in `samples/README.md`; `tests/unit/test_sample_coverage.py` fails
  until both are done. Samples are single files that share a preamble,
  which `test_sample_preamble.py` keeps identical; `test_samples.py` (fakes
  checked against the real signatures) and
  `integration/test_samples_e2e.py` (real workers) run them.
- **A bug or security fix.** Add a regression test, or for security an
  exploit attempt under `tests/security/`.
