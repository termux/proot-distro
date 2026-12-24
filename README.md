# PRoot-Distro

PRoot-Distro is a utility for managing rootless Linux containers in
[Termux](https://termux.dev) and on regular Linux hosts. It uses
[proot](https://proot-me.github.io/) to provide a chroot-like
environment without requiring root access on the device.

Containers are created by pulling Docker/OCI images directly from
Docker Hub or any compatible registry — or by extracting a local
tarball / OCI image archive. The container filesystem is assembled from
the image layers and stored locally, ready to be entered at any time.

PRoot-Distro can also **build** OCI images from a Dockerfile (no Docker
daemon required), storing the result in the local manifest cache or
exporting it as a standalone OCI tarball.

### Donate

If you enjoy using PRoot-Distro, I will be grateful for your support! This is
very important to keep the project up in long term, deliver new features and
bugfixes.

**Donate via Patreon**: https://patreon.com/SylirreOSS

Or send a tip in Bitcoin:
```
bc1qxuwtc0sfjt43n3sufck6s0gaeand8eaeguajxs
```

---

## Table of contents

1. [Introduction](#introduction)
2. [Installation](#installation)
3. [Quick start](#quick-start)
4. [Python API](#python-api)
5. [Commands](#commands-reference)
   * [`install`](#install--install-a-container)
   * [`search`](#search--search-docker-hub-for-images)
   * [`build`](#build--build-an-image-from-a-dockerfile)
   * [`push`](#push--push-a-built-image-to-a-registry)
   * [`login`](#login--start-a-shell-inside-a-container)
   * [`run`](#run--run-the-image-defined-entrypoint)
   * [`list`](#list--list-installed-containers)
   * [`ps`](#ps--list-active-sessions)
   * [`kill`](#kill--stop-active-sessions)
   * [`remove`](#remove--delete-a-container)
   * [`rename`](#rename--rename-a-container)
   * [`reset`](#reset--reinstall-a-container-from-scratch)
   * [`backup`](#backup--archive-a-container)
   * [`restore`](#restore--restore-a-container-from-a-backup)
   * [`copy`](#copy--copy-files-to-or-from-a-container)
   * [`sync`](#sync--synchronize-files-to-or-from-a-container)
   * [`clear-cache`](#clear-cache--delete-the-download-cache)
6. [How PRoot-Distro works](#how-proot-distro-works)
7. [Storage layout](#storage-layout)
8. [Environment variables](#environment-variables)
9. [Shell completions](#shell-completions)
10. [Limitations](#limitations)
11. [Donate](#donate)

---

## Introduction

PRoot-Distro lets you run a full Linux userland — Ubuntu, Debian,
Alpine, Arch, openSUSE, distroless server images, anything available as
a Docker/OCI image — on top of Termux on an Android device, or on top
of a regular Linux distribution, **without** root, **without** a kernel
module, and **without** a Docker daemon.

Typical use cases:

- Running a desktop-class Linux distribution on a phone or tablet.
- Cross-compiling for a different CPU architecture using QEMU user-mode.
- Spinning up server software (Nginx, Nextcloud, PostgreSQL, etc.) on
  Android by reusing the same OCI images you'd run on a server.
- Building custom OCI images from a Dockerfile, on-device, without
  needing a Docker daemon — and pushing them straight to Docker Hub,
  GitHub Container Registry, or any other OCI-compatible registry.
- Trying a distribution non-destructively: install, mess around,
  `proot-distro remove` when done.

The CLI is exposed both as `proot-distro` and the shorter alias `pd`.

![Screenshot image](https://raw.githubusercontent.com/termux/proot-distro/master/screenshot.png)

### Installation

PRoot-Distro is primarily distributed via Termux's `pkg` package
manager and via PyPI. Python 3.9 or newer is required. The only runtime
dependency is `proot` (and, optionally, a `qemu-user-*` package for
cross-architecture containers).

#### On Termux (Android)

Install Termux from
[F-Droid](https://f-droid.org/en/packages/com.termux/) or the
[Termux GitHub Releases](https://github.com/termux/termux-app/releases).
Then, inside Termux:

```sh
pkg install proot-distro
```

This pulls in `proot` automatically as a dependency.

To install the latest published version from PyPI instead:

```sh
pkg install python proot
pip install proot-distro
```

#### On a regular Linux host

```sh
# Install proot via your distro's package manager, e.g. on Debian/Ubuntu:
sudo apt install proot python3-pip

pip install proot-distro          # from PyPI
# or
git clone https://github.com/termux/proot-distro
cd proot-distro
pip install .                     # from a local checkout
pip install -e .                  # editable install for development
```

### First-run check

On startup the tool verifies that `proot` is available. If it isn't:

- On **Termux**, with an interactive terminal, you are prompted to
  install it via `pkg install -y -q proot`.
- Otherwise, an install hint is printed and the program exits.

Set `PD_PROOT_BIN` to use a custom `proot` executable instead of the
PATH lookup; see the environment variables table below.

PRoot-Distro also refuses to run inside another `proot` (nested proot
is not supported by `proot` itself) and prints a warning if launched
as the `root` user.

### Quick start

```sh
# Look up images on Docker Hub
proot-distro search ubuntu

# Install Ubuntu 24.04 from Docker Hub
proot-distro install ubuntu:24.04

# Start a shell inside the container
proot-distro login ubuntu

# Same thing, but using the short command alias
pd sh ubuntu

# Run a single command and exit
proot-distro login ubuntu -- /bin/uname -a

# List all installed containers
proot-distro list

# List the OCI images sitting in the local cache
proot-distro list --image

# Build and install a custom image from a Dockerfile
proot-distro build -t myapp:1.0 --install-as myapp ./mycontext

# Publish the built image to a registry
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro push myuser/myapp:1.0

# Rebuild from scratch (loses all in-container data)
proot-distro reset ubuntu

# Permanently remove a container
proot-distro remove ubuntu
```

---

## Python API

Use PRoot-Distro from your own Python programs. The `proot_distro.api` module
can manage containers, images, files, backups, builds and sessions. It shares
containers and cache with the command-line tool.

```python
from proot_distro.api import ProotDistro, ProotDistroError

pd = ProotDistro()
try:
    pd.install("alpine:3.21", name="my-alpine")
    with pd.start("my-alpine", ["uname", "-a"]) as session:
        session.wait()
except ProotDistroError as exc:
    print(f"Failed: {exc}")
```

* Full guide: [`API.md`](API.md).
* Ready-to-run examples: [`samples/`](samples/README.md). Start with the
  guided tour, which never touches your containers:
  `python samples/tour.py`.

---

## Commands reference

The `pd` short alias works everywhere `proot-distro` does.

Every command supports `--help` (also `-h`, `--usage`), which prints
help text laid out for the current terminal width.

### `install` — Install a container

```
proot-distro install [OPTIONS] (IMAGE or PATH)
Aliases: add, i, in, ins
```

Pull a Docker/OCI image and create a container from it, or extract one
from a local archive file.

**Options:**

| Option | Description |
|---|---|
| `-n`, `--name NAME` | Set a custom local name for the container. Defaults to the image name without tag/registry, or the archive filename without extension. Must start with a letter or digit; may contain only letters, digits, `_`, `.`, `-`. Empty name is rejected. The deprecated long form `--override-alias` is still accepted. |
| `-a`, `--architecture ARCH` | Override the target CPU architecture. Accepts native names (`aarch64`, `arm`, `i686`, `riscv64`, `x86_64`) or Docker platform strings (`linux/arm64`, `linux/amd64`, `linux/arm/v7`, `linux/386`, `linux/riscv64`). Defaults to the host CPU. |
| `-q`, `--quiet` | Suppress non-error output. |

#### From a Docker/OCI registry

`IMAGE` is a standard Docker image reference:

| Form | Example |
|---|---|
| Official image | `ubuntu:24.04` |
| Official, no tag (uses `latest`) | `alpine` |
| User image | `myuser/myimage:tag` |
| Custom registry | `ghcr.io/foo/bar:latest` |
| Registry with a port | `localhost:5000/myimage` |
| Pinned by digest | `debian:12@sha256:<64 hex digits>` |

A reference is held to Docker's own grammar and refused, before
anything is fetched, when Docker would refuse it: repository names are
lowercase, a tag is at most 128 characters of letters, digits, `_`, `.`
and `-`, and so on. The first path component names a registry when it
contains `.` or `:`, when it is `localhost`, or when it has an
upper-case letter — exactly as for `docker pull`. Public images on
`ghcr.io`, `quay.io`, `registry.gitlab.com`, etc. are pulled with an
anonymous Bearer token discovered from each registry's `/v2/`
challenge.

A reference **pinned by digest** is pulled by that digest (a tag beside
it is not consulted, as with `docker pull`), and everything under it is
verified against it: the document the digest names, the architecture's
manifest when that is a multi-arch index, the image config and every
layer. The cached copy is held to the same check on every later install,
so a pinned image installs offline only as the exact content the digest
names. Only `sha256` digests are supported.

**Private images** require credentials. Set `PD_DOCKER_AUTH` to
`username:password` (or `username:PAT`) before running the install
command. The colon separator is mandatory. Most registries trade these
credentials for a short-lived access token. Registries that check the
password themselves (for example a self-hosted registry with a
password file) get the credentials directly. Either way, they are sent
only to that registry and its login service:

```sh
# Docker Hub private image
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro install myuser/private-image:tag

# GitHub Container Registry — use your GitHub username and a PAT
# with the read:packages scope
export PD_DOCKER_AUTH=myuser:ghp_xxx
proot-distro install ghcr.io/myorg/private-image:tag

# Any other OCI registry
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro install registry.example.com/private/image:tag
```

When the env var is set, the authentication progress line notes
`(user credentials)` so you can confirm your credentials are being
picked up.

The credentials are checked before anything is downloaded. If the
registry rejects them, the install stops right away and says so. Check
the username and password. An access token may also have expired or
lack the needed scope.

**Pull rate limits.** Registries limit how often you may pull. Docker
Hub counts anonymous pulls per network address, and mobile or shared
networks give one address to many people. When a registry answers
"too many requests" (HTTP 429), the install stops and tells you when to
try again, if the registry says. Pulling with an account
(`PD_DOCKER_AUTH`) gets a limit of its own.

Some registries only pass requests on to Docker Hub. Everyone pulling
through them anonymously shares one Docker Hub limit, so it is often
used up. The error message names the image's Docker Hub name; install
from there instead:

```sh
# Instead of mirror.example.com/n8nio/n8n:latest
proot-distro install n8nio/n8n:latest
```

Others, such as `docker.n8n.io`, send Docker clients on to Docker Hub.
PRoot-Distro is treated as one, so these images install normally:

```sh
proot-distro install docker.n8n.io/n8nio/n8n:latest
```

**Images for one CPU only.** Most images come in a variant for each
architecture, and the one for your CPU (or for `--architecture`) is
picked. If there is none, the install fails and lists what is available.
Some images are published for a single architecture, without such a
list. These are installed anyway. If the architecture is not the one you
need, you get a warning:

```
Warning: image 'example.com/tool:1' is for arm, not for x86_64. Its programs may not run, or may need an emulator.
```

`build` gives the same warning for images used in `FROM` and
`COPY --from`.

Layers are cached in `$BASE_CACHE_DIR/oci_layers/` and reused on
subsequent installs. If both the resolved manifest (cached in
`$BASE_CACHE_DIR/oci_manifests/`) and all of its layers are already
present, installation runs fully offline.

**Examples:**

```sh
proot-distro install ubuntu:24.04
proot-distro install alpine:3.21 --name my-alpine
proot-distro install debian:bookworm --architecture aarch64
proot-distro install ghcr.io/myorg/myimage:latest
proot-distro install nextcloud:32
```

#### From a local archive

`IMAGE` can also be a path to a local archive file. A path is
recognised only when it starts with `/`, `./`, `../`, or `~` — a bare
token like `ubuntu` is always treated as a Docker image, even if a file
by that name happens to exist in the current directory.

Two archive formats are supported, auto-detected by reading the first
500 entries of the archive:

- **Plain rootfs tarball** — a tar archive whose top-level entries form
  a standard Linux filesystem (`bin/`, `etc/`, `usr/`, …). The tool
  scores strip levels 0–4 and picks the one that lands the most
  recognised rootfs directories at the root. Supported compression:
  gzip, bzip2, xz, lzma, zstd (needs Python 3.14+), or uncompressed. No
  `manifest.json` is written
  for this format (so `reset` and `run` are not available).
- **OCI image layout** — a tar archive that contains an `oci-layout`
  file at its root (as produced by `docker save`, `skopeo copy
  oci-archive:`, `proot-distro backup --type oci`, or similar tools).
  Layers are applied in order with
  full whiteout semantics, layer blobs are cached, and `manifest.json`
  is written so `run` works like with a registry-pulled image. `reset`
  is not available, because it cannot find the archive again.

The container name is derived from the archive filename by stripping
known extensions (`.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`,
`.tar.xz`, `.txz`, `.tar.lzma`, `.tlzma`, `.tar.zst`, `.tzst`,
`.oci.tar`, `.oci.tar.gz`, `.oci.tar.xz`, `.oci.tar.zst`) and
sanitising the result. Use `--name` to set an
explicit name.

**Examples:**

```sh
# Plain rootfs tarball
proot-distro install ./alpine-rootfs.tar.gz

# OCI image layout saved with docker
docker save myimage:latest -o myimage.oci.tar
proot-distro install ./myimage.oci.tar --name myimage

# Explicit name and architecture override
proot-distro install /tmp/debian-arm.tar.xz --name debian --architecture arm
```

After installation the resolved image tag is shown (e.g.
`Installing 'ubuntu:24.04'`). If the image defines an `Entrypoint`, a
`Run entrypoint: proot-distro run <name>` hint is printed alongside
`Start shell: proot-distro login <name>`.

#### From an URL

When URL is specified instead of local path, the content will be fully
downloaded and then processed by same method used for local file installation.

Only HTTP or HTTPS links are supported.

The default container name derived from the last URL component. Use `--name`
to override.

#### If an install fails or is stopped

An install builds the new container in a hidden directory and turns it
into the container only at the very end. So whether an install fails,
is stopped with CTRL-C or is killed, nothing is left that looks
installed, and you can simply install again.

A failed or stopped install removes its unfinished files right away.
CTRL-C stops an install, but the files are still removed first; press
CTRL-C again to skip that. Files that are left that way, or by an
install that was killed, are removed by the next `install`, `restore`
or [`clear-cache`](#clear-cache--delete-the-download-cache):

```
Removing what 1 interrupted install(s) or restore(s) left...
```

If the name holds the leftovers of an incomplete container, for example
after an interrupted `remove`, install refuses it and tells you how to
clear it:

```
Error: 'ubuntu' holds the leftovers of an incomplete container. Remove them with 'proot-distro remove ubuntu'.
```

---

### `search` — Search Docker Hub for images

```
proot-distro search [-l|--limit N] [-q|--quiet] QUERY
Aliases: se, s
```

Search Docker Hub for images matching QUERY — the equivalent of
`docker search`. Any listed name can be handed straight to
[`install`](#install--install-a-container).

| Option | Description |
|---|---|
| `-l`, `--limit N` | Maximum number of results to show. Default: 25, maximum: 1000. Docker Hub serves 100 results per request, so a larger limit is collected page by page (one request per 100). |
| `-q`, `--quiet` | Print only repository names, one per line, on stdout — for piping. Also suppresses the info line. |

```
NAME                   DESCRIPTION                            STARS  PULLS  OFFICIAL
nginx                  Official build of Nginx.               21357  13.3B  [OK]
nginx/nginx-ingress    NGINX and NGINX Plus Ingress Contro…      122   1.1B
ubuntu/nginx           Nginx, a high-performance reverse p…      130  12.4M

Showing 3 of 291103 matches. Narrow the query or raise --limit N.
```

* `STARS` and `PULLS` are Docker Hub's own popularity figures, shown as
  reported. Pull counts are abbreviated (`13.3B` = 13.3 billion).
* `OFFICIAL` marks a Docker-official image with `[OK]`, like
  `docker search` does.
* `DESCRIPTION` takes whatever width is left over and is truncated with
  an ellipsis. On a terminal too narrow for the columns (a phone), each
  result is printed as a stacked block instead.

Pipe-friendly form:

```
# One repository name per line
proot-distro search --quiet alpine

# Install the top hit
proot-distro search -q alpine | head -1 | xargs proot-distro install
```

Notes and limitations:

* **Docker Hub only.** Searching is not part of the OCI distribution
  protocol; a registry that serves `/v2/` says nothing about whether it
  can be searched, and `ghcr.io`, `gallery.ecr.aws` and self-hosted
  registries generally cannot. Browse their own web interface instead.
* **Public repositories only.** `PD_DOCKER_AUTH` is deliberately not
  sent — Hub's search endpoint ignores credentials, so forwarding them
  would hand a registry password to a third endpoint for nothing.
  Private images never appear in results, but can still be installed
  directly by reference.
* A result says nothing about which CPU architectures the image was
  built for, nor whether it holds a usable root filesystem. Both are
  only known once the image is pulled.
* Repository names are validated against Docker's own name grammar and
  descriptions are escaped before display, so a crafted entry cannot
  emit terminal control sequences.

---

### `build` — Build an image from a Dockerfile

```
proot-distro build [OPTIONS] [PATH]
```

Build an OCI/Docker-compatible image from a Dockerfile. `PATH` is the
build context directory (default `.`); all `COPY`/`ADD` source paths
are resolved relative to it.

By default the built image is stored in the local manifest cache
under the tag given by `--tag` (defaulting to
`<basename(PATH)>:latest`). A subsequent
`proot-distro install <tag>` finds the manifest in the cache and
installs entirely without network access.

**Options:**

| Option | Description |
|---|---|
| `-f`, `--file PATH` | Use a Dockerfile at PATH instead of `<PATH>/Dockerfile`. Pass `-` to read the Dockerfile from stdin. |
| `-t`, `--tag REF` | Image reference to assign. Repeatable. Must be a valid Docker reference without a digest (`myapp`, `ghcr.io/org/app:1.0`, `localhost:5000/app`). Defaults to `<basename(PATH)>:latest`, adjusted to Docker's name rules. |
| `--build-arg K=V` | Set a build-time `ARG`. Only `ARG`s declared in the Dockerfile are honoured. Repeatable. |
| `--architecture ARCH` | Target CPU architecture (default: host). Accepts proot-distro names (`aarch64`, `arm`, `i686`, `riscv64`, `x86_64`) or Docker platform strings (`linux/arm64`, …). |
| `--target STAGE` | Stop after the named stage of a multi-stage build. |
| `--emulator PATH` | Override the QEMU user-mode binary for cross-architecture builds. |
| `-o`, `--output FILE` | Write the built image as an OCI image-layout tarball to FILE. Compression is inferred from the extension (`.oci.tar`, `.oci.tar.gz`, `.oci.tar.xz`). Repeatable. |
| `--install-as NAME` | After build, install the image as a container named NAME. |
| `--no-cache` | Disable per-step build caching. |
| `-v`, `--verbose` | Echo each instruction and stream `RUN` output. |
| `-q`, `--quiet` | Suppress non-error output. |

**Supported Dockerfile instructions:**

`FROM` (including multi-stage with `AS name`, `FROM scratch`,
`FROM <stage>`, `COPY --from=<stage-or-image>`), `RUN` (shell + JSON
exec + here-doc forms), `COPY` (with `--from`, `--chown`, `--chmod`),
`ADD` (local files, automatic tar extraction, remote URL fetch),
`CMD`, `ENTRYPOINT`, `ENV`, `ARG` (with `--build-arg`), `LABEL`,
`MAINTAINER`, `USER`, `WORKDIR`, `EXPOSE`, `VOLUME`, `STOPSIGNAL`,
`HEALTHCHECK`, `SHELL`, `ONBUILD`.

Parser directives recognised at the top of the file: `# syntax=…`
(recorded; not acted on), `# escape=` (`\` or `` ` ``; changes the
line-continuation character), `# check=…` (recorded; not acted on).

BuildKit-only features (`RUN --mount`, `RUN --network`,
`RUN --security`, `COPY --link`, `COPY --parents`) are rejected with
an explicit error.

**`proot` requirement:**

If the Dockerfile contains any `RUN` (or `ONBUILD RUN`) instruction,
`proot` must be installed because each `RUN` is executed against the
in-progress rootfs under `proot`. Dockerfiles composed only of
metadata + `COPY`/`ADD`/`ENV`/etc. instructions build in pure-Python
mode and do not require `proot` — they are useful, for example, for
assembling distroless images from prebuilt artefacts on a host that
doesn't have `proot` available.

**Output variants:**

| Output | Trigger | Format |
|---|---|---|
| Manifest cache | Always (free) | `$BASE_CACHE_DIR/oci_manifests/<key>.json` referencing layer blobs in `$BASE_CACHE_DIR/oci_layers/`. Installable via `proot-distro install <tag>` with no network access. |
| OCI tarball | `-o`/`--output FILE` | Standard OCI image-layout tarball (`oci-layout`, `index.json`, `blobs/sha256/*`). Installable via `proot-distro install ./FILE`; also consumable by `docker load`. |
| Container | `--install-as NAME` | Installed container at `containers/<NAME>/`. Performed after the build by invoking the install command with the just-built tag. |

**`RUN` step environment:**

A `RUN` step is told where it is running the way a container session
is (see [Guest environment](#guest-environment)): `container=proot-distro`
always, and for a stage with a base image `PD_IMAGE` (the `FROM`
reference as written) and `PD_IMAGE_ID` (that image's config digest).
A stage built `FROM <earlier stage>` inherits that stage's; `FROM
scratch` has neither. There is no `PD_CONTAINER`, and nothing names the
tag being built — `-t` is optional and repeatable, and a value that
differed between two builds of one Dockerfile would either replay a
cached layer that had baked it in or rebuild everything on a retag.
These win over the base image's own `Env` in the step's environment
(Fedora's `container=oci` stays in the image config, where it is a
statement about the image).

**Build cache:**

Each instruction is keyed by a recipe hash combining the parent layer
digest, the instruction text (with flags and here-doc bodies), and
the relevant inputs (file digests for `COPY`/`ADD`, env+ARG state and
the identity variables for `RUN`). A cache hit applies the
previously-built layer instead of re-running the instruction. Pass
`--no-cache` to skip cache lookups.

The build cache index lives at
`$BASE_CACHE_DIR/build_cache_index.json`; layer blobs themselves are
stored alongside registry-pulled blobs in `$BASE_CACHE_DIR/oci_layers/`.
`proot-distro clear-cache` deletes both;
[`clear-cache --orphan`](#clear-cache--delete-the-download-cache) keeps
the build cache and collects only the blobs it no longer pins — the
layers of a build that failed, or the previous output of a step that
has been rebuilt since. `clear-cache --build-cache` is the opposite
target: it drops the index and the layers only it was holding, leaving
the downloaded base images alone.

**Interrupting a build:**

A build keeps its work-in-progress files in `build-tmp/` and removes
them when it ends. CTRL-C stops a build, but its files are still
removed first; press CTRL-C again to skip that. If a build was killed
or stopped before it could clean up, the next `build` removes what it
left and says so. So does [`clear-cache`](#clear-cache--delete-the-download-cache):

```
Removing scratch left by 1 interrupted build(s)...
```

If `build-tmp/` cannot be used, a build keeps these files in the system
temporary directory (`$TMPDIR`, usually `/tmp`) instead. They are
removed the same way. Files left there by version 5.10 cannot be told
apart from those of a running build, so delete old `pd-build-*`
directories there yourself when no build is running.

**Examples:**

```sh
# Build with the default tag (basename of '.' + ':latest')
proot-distro build .

# Build with an explicit tag and install in one step
proot-distro build -t myapp:1.0 --install-as myapp .

# Cross-arch build, write to an OCI tarball
proot-distro build -t myapp:arm64 \
    --architecture aarch64 \
    --output myapp-arm64.oci.tar.gz .

# Build a specific stage of a multi-stage Dockerfile
proot-distro build -t myapp:debug --target debugger .

# Read the Dockerfile from stdin (build context is still required)
cat Dockerfile.test | proot-distro build -f - -t myapp:test .

# Build-arg propagation into RUN
proot-distro build --build-arg HTTP_PROXY=$HTTP_PROXY -t myapp .
```

**Limitations:**

`RUN` steps run under `proot`, not a real container runtime: no PID,
network, or IPC isolation, no `cgroups`, no `seccomp`. Build steps
that depend on real namespaces or kernel features will fail or
behave subtly differently from a `docker build`. Multi-platform
manifest lists are not produced — build once per target architecture
and use `--tag` to keep them distinct.

An image cannot hold a file whose name starts with `.wh.`. In an image,
such a name deletes the file next to it. `build` leaves these files out
and prints a warning that names them:

- Later steps of the same stage and `COPY --from` can still use them.
- A stage that starts `FROM` that stage does not have them.
- `RUN` steps that follow in the stage are not cached.

---

### `push` — Push a built image to a registry

```
proot-distro push [OPTIONS] IMAGE
```

Upload a locally built image to a Docker/OCI registry. The image must
have been produced by `proot-distro build -t IMAGE` first; `push`
reads the manifest and all blobs directly from the local cache and
streams them to the registry. No Docker daemon and no on-disk
intermediate archive are involved.

`IMAGE` is the same reference passed to `build -t`. When the last
path component lacks an explicit `:tag` suffix, `:latest` is appended
(matching `build`'s behaviour). The registry is derived from the
image reference: a bare or user/repo form goes to Docker Hub, a host
form like `ghcr.io/foo/bar:tag` or `localhost:5000/app` goes to the
named registry. A digest reference cannot be pushed: the registry
computes the digest from what is uploaded.

**Options:**

| Option | Description |
|---|---|
| `--architecture ARCH` | Push the manifest built for the given architecture. Accepts proot-distro names (`aarch64`, `arm`, `i686`, `riscv64`, `x86_64`) or Docker platform strings (`linux/arm64`, `linux/amd64`, …). Default: host architecture. The manifest cache is keyed by `(IMAGE, arch)`, so the value must match the architecture you built for. |
| `-q`, `--quiet` | Suppress non-error output. |

**Authentication:**

`push` uses the same `PD_DOCKER_AUTH=username:password` contract as
`install`. The colon separator is mandatory. The credentials are used
the same way as for `install`, asking for permission to both pull and
push:

```sh
# Docker Hub
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro push myuser/myapp:1.0

# GitHub Container Registry — use a PAT with the write:packages scope
export PD_DOCKER_AUTH=myuser:ghp_xxx
proot-distro push ghcr.io/myorg/myapp:1.0

# Any other OCI registry
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro push registry.example.com/private/myapp:1.0
```

The credentials are checked before anything is uploaded. Wrong
credentials stop the push right away with a message saying so.

Self-hosted registries that allow anonymous push do not need
`PD_DOCKER_AUTH` set — the token endpoint returns an empty token and
the registry accepts unauthenticated `PUT`s.

**Behaviour:**

- Each layer is HEAD-probed against the registry first; blobs that
  already exist are skipped, so re-pushing an unchanged image
  transfers only the manifest.
- New layers stream from disk via a single monolithic `PUT` per
  blob — memory usage stays flat regardless of layer size.
- The image config bytes are re-canonicalised from the cached dict
  and their SHA-256 is verified to match the digest recorded in the
  manifest before upload. A mismatch indicates a corrupted local
  cache and aborts the push. So does a cached manifest that is not an
  image manifest.
- 401/403 responses (on any phase: token fetch, blob upload, manifest
  PUT) are reported with a hint to set or fix `PD_DOCKER_AUTH`.
- The digest shown at the end is the one proot-distro works out from
  the manifest it sent. If the registry reports a different digest,
  the push ends with an error. The tag may still have changed on the
  registry, so check it there.
- A "too many requests" answer (HTTP 429) stops the push with a message
  saying whose limit was reached and when to try again, if the registry
  says. Short waits the registry asks for are waited out automatically.

**Examples:**

```sh
# Build then push to Docker Hub
proot-distro build -t myuser/myapp:1.0 ./mycontext
export PD_DOCKER_AUTH=myuser:mypassword
proot-distro push myuser/myapp:1.0

# Build a cross-arch image and push it
proot-distro build -t myuser/myapp:arm64 --architecture aarch64 .
proot-distro push --architecture aarch64 myuser/myapp:arm64

# Push to a self-hosted, unauthenticated registry
proot-distro build -t registry.lan:5000/internal/tool:dev .
proot-distro push registry.lan:5000/internal/tool:dev

# Quiet mode (only errors print)
proot-distro push -q myuser/myapp:1.0
```

**Limitations:**

Multi-architecture manifest lists are not produced — each push writes
a single-arch manifest under the tag. To publish a multi-arch image,
build and push each architecture separately; the tag is overwritten
on each push, so a higher-level tool would be required to assemble a
manifest list. Cross-repository blob mounting and chunked uploads are
not implemented; layers shared across repositories on the same
registry are re-uploaded in full, and a failed multi-gigabyte layer
upload must restart from zero.

---

### `login` — Start a shell inside a container

```
proot-distro login [OPTIONS] CONTAINER [-- COMMAND ...]
Aliases: sh
```

Spawn an interactive shell (or a custom command) inside an installed
container. The `--` separator passes a command to run inside the
container's login shell (the shell still wraps it, so quoting and
redirection inside `COMMAND` work as expected).

**Examples:**

```sh
# Interactive shell as root
proot-distro login ubuntu

# Interactive shell as a non-root user
proot-distro login ubuntu --user myuser

# Run a single command
proot-distro login ubuntu -- /bin/ls /etc

# Run a shell command string
proot-distro login ubuntu -- bash -c "echo hello"

# Use the short alias
pd login ubuntu

# Inspect the full proot command line without running it
proot-distro login ubuntu --get-proot-cmd
```

**Options always available:**

| Option | Description |
|---|---|
| `-u`, `--user USER` | Log in as USER (default: `root`). Accepts `name`, numeric `uid`, `name:group`, or `uid:gid`. For containers without `/etc/passwd`, only a numeric UID or the literal `root` is accepted (and a numeric GID when `:group` is given). |
| `-P`, `--redirect-ports` | Redirect privileged ports 1–1023 to higher numbers (`22 → 2022`, `80 → 2080`, …). The offset is hardcoded inside `proot`. |
| `--shared-home` | Bind the host home directory into the container (mounted at `/root` for the root user, at the user's home otherwise; for termux-type containers it goes to `/data/data/com.termux/files/home`). |
| `--shared-tmp` | Bind the host `$PREFIX/tmp` to `/tmp` inside the container (Termux only; skipped for termux-type containers). |
| `--shared-x11` | Bind `$PREFIX/tmp/.X11-unix` to `/tmp/.X11-unix` (Termux only; skipped for termux-type containers). |
| `-b`, `--bind SRC[:DST]` | Bind a custom path (repeatable). `SRC` is resolved via `os.path.abspath`. `DST`, when given, must be an absolute path (relative destinations are rejected). Overlap with an existing destination emits a warning but the bind is still added. |
| `--emulator PATH` | Override the QEMU emulator binary for cross-arch containers. PATH must be executable. Only QEMU user-mode and Blink are known to work. |
| `--kernel STRING` | Customize the kernel release string reported by `uname -r`. Default: `6.17.0-PRoot-Distro`. |
| `--hostname STRING` | Customize the hostname inside the container. Default: `localhost`. |
| `-w`, `--work-dir PATH` | Set the initial working directory. Default: the user's home directory. |
| `-e`, `--env VAR=VALUE` | Set an environment variable in the guest (repeatable). Wins over image-defined `Env`, the baseline defaults and the [identity variables](#guest-environment). |
| `-d`, `--detach` | Start the session in the background and return to the prompt immediately. The session is daemonized (double-fork + `setsid`, detached from the controlling terminal) and its stdin/stdout/stderr are redirected to `/dev/null`, so output is discarded — redirect inside your own command if you need logs. A detached `login` with no `-- COMMAND` exits at once (the shell reads EOF). Track it with [`proot-distro ps`](#ps--list-active-sessions) and stop it with [`proot-distro kill`](#kill--stop-active-sessions). |
| `--get-proot-cmd` | Print the fully assembled `env` + `proot` command line (escaped, with line continuations) and exit without running. On a terminal, control characters in it are shown escaped (as `\e`) with a warning; redirect the output to a file to get it byte for byte. |

**Options available only on Termux (Android):**

| Option | Description |
|---|---|
| `--isolated` | Skip non-essential host bindings (Android system dirs, Termux `$HOME`, `/sdcard`, Termux app paths). Keeps the link2symlink/sysvipc/kill-on-exit proot extensions and the kernel-release override. Mutually exclusive with `--minimal`. |
| `--minimal` | Bare-minimum proot: only `/dev`, `/proc`, `/sys` are bound, `--sysvipc` is disabled, no fake `/proc` stubs, no `--kernel-release`. Guest env contains only the image `Env`, the identity variables, your `--env` entries and `TERM`/`COLORTERM`. Mutually exclusive with `--isolated`. |
| `--no-link2symlink` | Disable proot's hard-link emulation. Only safe on devices with SELinux in permissive mode. |
| `--no-sysvipc` | Disable System V IPC emulation. Only useful on kernels that already implement it. |
| `--no-kill-on-exit` | Wait for all child processes before exiting the session. |

#### Host bindings (Termux, default mode)

Without `--isolated` or `--minimal`, the following host paths are
mounted inside the container when present and readable:

```
/apex
/data/app
/data/dalvik-cache
/data/misc/apexdata/com.android.art/dalvik-cache
/data/data/<termux-app-package>
/linkerconfig/com.android.art/ld.config.txt
/linkerconfig/ld.config.txt
/odm
/plat_property_contexts
/product
/property_contexts
/sdcard
/storage/emulated/0
/storage/self/primary
/system
/system_ext
/vendor
```

Each entry is filtered through `realpath` + permission check: traversable
directories (modes `1`/`5`/`7`) and readable files are bound; anything
else is silently skipped.

Plus, for normal-type containers, the Termux `$PREFIX` is bound at its
original path inside the guest so Termux utilities (`termux-api`,
`pkg`, etc.) are reachable.

#### Guest environment

The host's environment is **not** carried into the guest. PRoot-Distro
builds a clean environment dict and passes it to `os.execvpe("proot",
…)`. Precedence (later entries win):

1. Baseline: `PATH` (from `DEFAULT_PATH_ENV`), `MOZ_FAKE_NO_SANDBOX=1`,
   `MOZ_SHM_NO_SEALS=1`, `PULSE_SERVER=127.0.0.1` (Termux only).
2. Image-defined `Env` from `manifest.json`. Cannot override Android
   system vars, `MOZ_FAKE_NO_SANDBOX`, `MOZ_SHM_NO_SEALS`,
   `PULSE_SERVER`, `TERM`, `COLORTERM`, the identity variables below,
   or anything in the `LD_*`/`PROOT_*` namespaces.
3. Identity variables — what the guest may ask about where it is
   running (see the table below).
4. Android system vars (`ANDROID_*`, `BOOTCLASSPATH`, etc.), Termux
   only, when not `--isolated` and not `--minimal`.
5. Your `--env VAR=VALUE` entries.
6. `HOME`, `USER`, `TERM` (defaulting to `xterm-256color`),
   `COLORTERM` (only when set on the host).

The identity variables are exported by both `login` and `run`, in every
mode (`--isolated` and `--minimal` included), because they describe the
container rather than the host:

| Variable | Value |
|---|---|
| `PD_CONTAINER` | The container's name — the `NAME` you pass to `login`, `run`, `copy NAME:PATH`, and so on. |
| `PD_IMAGE` | The image reference the container was installed from, exactly as recorded at install time (`debian:bookworm`, `ghcr.io/foo/bar`, or the URL for a URL install). Unset for a container installed from a plain rootfs tarball, which carries no image metadata. |
| `PD_IMAGE_ID` | The image's ID: the config digest, `sha256:<hex>` — the value `list --image` shows as `ID`. Unset when the container has no image metadata. |
| `container` | Always `proot-distro`. The lowercase marker `systemd`, `podman` and `lxc` set (`container=podman`), for scripts that only need to know they are inside a container. An image's own `container=oci` (Fedora, UBI) is replaced. |

Your own `--env` entries override them; the image's `Env` cannot. A
`build`'s `RUN` steps carry the same variables less `PD_CONTAINER`
(there is no container), with `PD_IMAGE`/`PD_IMAGE_ID` naming the
stage's **base** image — see [build](#build--build-an-image-from-a-dockerfile).

A value that cannot be an environment string at all — one holding a
NUL byte, a code point the filesystem encoding cannot carry, or a
`NAME=value` longer than the 128 KiB `execve(2)` accepts for one
string — is left out, whichever of the sources above it came from.

After the precedence pass, `$PREFIX/bin` is appended to `PATH` so
Termux host tools stay reachable inside the guest. A snippet at
`/etc/profile.d/termux-profile.sh` re-applies every login-time
environment variable (PATH, image Env, identity variables, Android
system vars, `--env` flags) after the distro's `/etc/profile` resets
the environment on login — without it, running `su - someuser` inside
the container would silently drop those values. Per-session vars
(`HOME`, `USER`, `TERM`, `COLORTERM`) and proot-internal vars are
excluded. Every session of a `normal`-type container rewrites the
snippet, in every mode and on every host, so what `su -` re-exports is
what the current session was given; only the `PATH` append is limited
to the default mode on Termux, where the prefix it names is actually
bound.

In `--minimal` mode steps 1 and 4 and the `PATH` post-processing are
skipped; only the image `Env`, the identity variables, your `--env`
entries and `TERM`/`COLORTERM` are exported.

#### Legacy migration

If a container was created by an older version of PRoot-Distro and its
rootfs is still at the legacy path
(`$RUNTIME_DIR/installed-rootfs/<name>`), `login` automatically migrates
it to the new layout (`$RUNTIME_DIR/containers/<name>/rootfs`) on first
use, including rewriting any internal proot link2symlink (l2s)
symlinks. This may take a while on large containers.

---

### `run` — Run the image-defined entrypoint

```
proot-distro run [OPTIONS] CONTAINER [-- ARG ...]
```

Run the `Entrypoint` and/or `Cmd` defined in the container's Docker
image manifest. This is equivalent to `docker run`: the container
starts, executes the image-defined command, and exits when it
finishes.

`run` requires that the container was installed from an OCI image
(plain tarball installs have no `manifest.json` and therefore no
recorded Entrypoint/Cmd).

**Entrypoint and Cmd resolution:**

| Image | Args after `--` | Inner command |
|---|---|---|
| `Entrypoint` + `Cmd` | _(none)_ | `Entrypoint + Cmd` |
| `Entrypoint` + `Cmd` | `ARGS` | `Entrypoint + ARGS` (Cmd replaced) |
| Only `Cmd` | _(none)_ | `Cmd` |
| Only `Cmd` | `ARGS` | `ARGS` (Cmd replaced) |
| Only `Entrypoint` | _(none)_ | `Entrypoint` |
| Only `Entrypoint` | `ARGS` | `Entrypoint + ARGS` |
| Neither | _(none)_ | Error |
| Neither | `ARGS` | `ARGS` |

When `--work-dir` is not given, `run` uses the image's `WorkingDir`
(falling back to `/` if it is empty).

`run` accepts the same options as `login` (`--user`, `--bind`,
`--isolated`, `--minimal`, `--env`, `--shared-tmp`, `--shared-x11`,
`--emulator`, `--detach`, `--get-proot-cmd`, etc.). See
`proot-distro login --help`. `-d`/`--detach` is especially useful here
for server images: it backgrounds the session and returns immediately;
list it with [`proot-distro ps`](#ps--list-active-sessions) and stop it
with [`proot-distro kill`](#kill--stop-active-sessions) (which also tears
down the server's child processes, unlike a bare `kill PID`).

**Examples:**

```sh
# Run the image's default entrypoint
proot-distro run hello-world

# Run with port redirection (so 80 → 2080)
proot-distro run nextcloud --redirect-ports

# Start a server in the background, then check on it
proot-distro run nextcloud --detach
proot-distro ps

# Pass arguments to the entrypoint (overrides image Cmd)
proot-distro run ubuntu -- /bin/echo hi

# Print the proot command line without executing
proot-distro run nextcloud --get-proot-cmd
```

---

### `list` — List installed containers

```
proot-distro list [-i|--image]
Aliases: li, ls
```

Show all installed containers (subdirectories of `containers/` that
have a `rootfs/`). When none are installed, an install suggestion is
printed.

| Option | Description |
|---|---|
| `-i`, `--image` | List cached OCI images instead of containers. |
| `-q`, `--quiet` | Print only container names — or image references with `--image` — one per line (different from the global `--quiet`). |

#### Listing cached images

`proot-distro list --image` inventories the local image cache: every
image pulled by [`install`](#install--install-a-container) or produced
by [`build`](#build--build-an-image-from-a-dockerfile), i.e. a manifest
in `$BASE_CACHE_DIR/oci_manifests/` plus its layer blobs in
`$BASE_CACHE_DIR/oci_layers/`.

```
IMAGE                 ARCH     ID            SIZE      CREATED
ubuntu:24.04          aarch64  a1b2c3d4e5f6  28.9 MiB  2 days ago
ghcr.io/foo/bar:1.0   x86_64   9f8e7d6c5b4a  120.4 MiB 3 weeks ago
myapp:latest*         aarch64  0f1e2d3c4b5a  12.0 MiB  5 minutes ago

* incomplete - some layers are missing from the cache
```

* `SIZE` is the disk space the image's layers currently occupy.
  Layers shared with another image are counted for both.
* `CREATED` comes from the image config, falling back to when the
  image was cached — which is what locally built images show.
* Images are cached **per architecture**, so the same reference can
  appear once per architecture it was pulled or built for.
* A `*` marks an incomplete image: some of its layers are gone from
  the cache, so installing it needs network access again.
* An image whose reference cannot be recovered — cached by a version
  that did not record it, with no container left to identify it —
  shows a `<none>` tag and can still be removed by its ID.

On a terminal too narrow for the columns (a phone), each image is
printed as a two-line block instead.

Pipe-friendly form:

```
# One reference per line, for scripting
proot-distro list --image --quiet

# Drop every cached image
proot-distro list --image -q | xargs -rn1 proot-distro remove --image
```

---

### `ps` — List active sessions

```
proot-distro ps
```

List every active container session — each running `login` and `run`
spawns one. A single container may have several sessions at once; each
is shown on its own line:

```
PID     CONTAINER  TYPE   USER  UPTIME  COMMAND
12345   ubuntu     login  root  3m12s   /bin/bash -l
12388   debian     run*   root  0m44s   nginx -g 'daemon off;'

* detached session
```

The PID is the session's `proot` process. To stop a session reliably,
pass that PID (or the container name) to
[`proot-distro kill`](#kill--stop-active-sessions), which tears down the
whole guest process tree rather than just the `proot` parent.
Sessions started with [`-d`/`--detach`](#login--start-a-shell-inside-a-container)
are marked with a `*` after their `TYPE` (e.g. `run*`).

Tracking is robust: a session is considered active only while its
process is alive. Each session holds an inherited `flock` on its
registry file (under `sessions/`), which the kernel releases
automatically when the process exits — even on a crash or `kill -9` —
so stale entries are never displayed and are cleaned up on the next
`ps`. It does not rely on `os.kill(pid, 0)`, which a recycled PID could
fool.

| Option | Description |
|---|---|
| `-q`, `--quiet` | Print only the PID of each active session, one per line. Handy for scripting (e.g. `proot-distro ps -q \| xargs -r kill`). |

---

### `kill` — Stop active sessions

```
proot-distro kill [OPTIONS] (PID | CONTAINER | --all)
```

Stop one or more active sessions by terminating their **entire process
tree**. The target is a PID from [`proot-distro ps`](#ps--list-active-sessions),
a container name (stops every session of that container), or `--all`
(stops every active session):

```
# Stop one session by PID
proot-distro kill 12345

# Stop every session of a container
proot-distro kill nextcloud

# Force kill everything
proot-distro kill --signal KILL --all
```

By default `SIGTERM` is sent to the whole tree at once. Use `--signal`
to deliver a different signal (for example `KILL` for immediate shut down).
A bare number is always treated as a PID; only sessions tracked by
`proot-distro ps` can be targeted, so `kill` can never touch unrelated
host processes.

| Option | Description |
|---|---|
| `-s`, `--signal` | Signal to send instead of the default `SIGTERM`. Accepts a name (`SIGTERM`, `KILL`, `HUP`) or a number (`15`, `9`, `1`). |
| `--all` | Stop every active session. |

---

### `remove` — Delete a container

```
proot-distro remove [OPTIONS] CONTAINER
proot-distro remove -i|--image [OPTIONS] IMAGE
Aliases: rm
```

Permanently delete the specified container and all its data. **This
cannot be undone and is not confirmed.** Permissions of chmod-000'd
files are fixed on the fly so the rootfs can always be cleared.

| Option | Description |
|---|---|
| `-i`, `--image` | Delete a cached OCI image instead of a container. |
| `-a`, `--architecture` | Only delete the variant built for this architecture. Requires `--image`. |
| `-v`, `--verbose` | Log each deleted file. |
| `-q`, `--quiet` | Suppress non-error output. Mutually exclusive with `--verbose`. |

#### Removing a cached image

With `--image`, the argument names an image from
[`list --image`](#list--list-installed-containers) rather than a
container. Accepted forms:

* a reference — `ubuntu:24.04`, `ghcr.io/foo/bar:1.0`; a missing tag
  defaults to `:latest`, exactly as `install` and `push` treat it;
* an image ID, or any prefix of at least four characters of one — an
  ambiguous prefix is refused with the candidates listed;
* the cache key (the `oci_manifests/` file name).

A reference matches **every architecture** cached under it, so the
image is really gone afterwards. Pass `-a`/`--architecture` to delete
just one variant.

Removal deletes the manifest entry plus every layer blob no remaining
cached image still references — layers shared with another image stay.
The space freed is reported in human-readable units.

If another command is using the cache at that moment (a `build`, an
`install`, a `push`), the image is still removed right away, but its
layers stay on disk until that command ends. A running build may need
them. The command tells you so, and the first command that finds the
cache free deletes them.

Installed containers are **not** affected: their filesystem is an
independent copy, so they keep working. Only
[`reset`](#reset--reinstall-a-container-from-scratch) needs the image
back, and will download it again; the command points this out when a
container was installed from the image being removed.

An image being written by a concurrent
[`build`](#build--build-an-image-from-a-dockerfile) or uploaded by
[`push`](#push--push-a-built-image-to-a-registry) cannot be removed —
the same `BuildLock` guards all three, and the conflict is reported
with the PID holding it.

```
# Every cached architecture of this reference
proot-distro remove --image ubuntu:24.04

# Only the aarch64 variant
proot-distro remove --image --architecture aarch64 myapp:latest

# By image ID prefix, logging each deleted file
proot-distro remove --image 9f8e7d6c -v

# Same thing with short flags and the command alias
proot-distro rm -i 9f8e7d6c -v
```

---

### `rename` — Rename a container

```
proot-distro rename OLDNAME NEWNAME
```

Rename a container from `OLDNAME` to `NEWNAME`. Also rewrites every
proot link2symlink (l2s) symlink whose target is still pointing into
the old rootfs path, so hardlinks remain valid. This may take a while
on large containers.

For data-integrity reasons, **CTRL-C and CTRL-\\ are intercepted**
during the l2s rewrite. The signal is replaced with a one-line warning;
the rewrite continues until done.

| Option | Description |
|---|---|
| `-q`, `--quiet` | Suppress non-error output. |

---

### `reset` — Reinstall a container from scratch

```
proot-distro reset CONTAINER
```

Remove the container rootfs and reinstall it from the Docker image
recorded at install time. **All data inside the container is lost.**

The reset first checks that the image is available. If the registry
cannot be reached or does not have the image, the container is not
changed.

Then the old container is removed completely before the new one is
written, so a reset never needs room for both. If the reset fails after
that (for example, a download is interrupted) or is stopped, the
container is gone, and the reset tells you how to install it again:

```
Container 'ubuntu' was removed, but its new copy was not installed. Install it again with 'proot-distro install --name ubuntu --architecture aarch64 ubuntu:24.04'.
```

The image reference and target architecture are read from
`containers/<name>/manifest.json`. The recorded image must be a registry
image: a local file path or URL found there is refused.

**Containers installed from an archive cannot be reset.** PRoot-Distro is
unable to discover custom rootfs archives, so the command exits with an
error and the container is not changed. This applies to rootfs tarballs
and image archives, from a file or a URL. Reinstall such a container
manually:

```
proot-distro remove mybox
proot-distro install --name mybox /path/to/archive.tar.gz
```

**Images you built yourself** are taken from the cache. If you built the
image again, the reset installs the new one. If the image is no longer in
the cache, for example after `clear-cache`, the reset works only when you
have pushed the image and the registry still has exactly the same one.
Otherwise the container is not changed. Build the image again, then reset
the container:

```
proot-distro build -t myapp:1.0 ./mycontext
proot-distro reset myapp
```

Version 5.12.0 and older did not record whether an image came from an
archive or was built on your device. A container they installed from a
built image can be reset only while that same image is in the cache. If
you removed or rebuilt the image, reinstall the container manually.

| Option | Description |
|---|---|
| `-q`, `--quiet` | Suppress non-error output. |

---

### `backup` — Archive a container

```
proot-distro backup [OPTIONS] CONTAINER
Aliases: bak, bkp
```

Create a TAR archive of the container. By default it is a backup to be
restored with `proot-distro restore`. `backup` can also turn a container
into an image for Docker, or into a plain archive of its files (see
[Archive types](#archive-types)).

**Options:**

| Option | Description |
|---|---|
| `-o`, `--output FILE` | Write to FILE instead of stdout. Refuses to overwrite an existing file. |
| `-c`, `--compress TYPE` | Force compression: `gzip`, `bzip2`, `xz`, `zstd` (needs Python 3.14+), or `none`. Overrides extension-based detection. |
| `--type TYPE` | What to write: `normal` (default), `oci` or `raw`. |
| `-t`, `--tag NAME[:TAG]` | Name of the image. Only with `--type oci`. |
| `-v`, `--verbose` | Log each archived file. |
| `-q`, `--quiet` | Show only warnings and errors. Mutually exclusive with `--verbose`. |

When `--output` is given, the compression algorithm is inferred from
the file extension (`.tar.gz`, `.tgz`, `.tar.bz2`, `.tbz2`, `.tar.xz`,
`.txz`, `.tar.lzma`, `.tlzma`, `.tar.zst`, `.tzst`, or plain `.tar`)
unless `--compress` overrides it. Unsupported extensions (`.tar.lz4`,
`.tar.lz`) are rejected.

Zstandard needs Python 3.14 or newer (built with libzstd), where it is
both faster and smaller than the gzip that `.tar.gz` gives you; asking
for it on an older interpreter is refused with a message saying so.
Archives are written at level 10 whether they go to a file or a pipe.

Without `--output`, the archive is written to stdout, uncompressed by
default. Stdout cannot be a TTY (you must redirect or pipe).

File ownership in the archive is **zeroed** (uid=gid=0, no
uname/gname). Block devices, character devices, FIFOs, and sockets are
silently skipped. Symlinks to directories are stored as single entries.
Before archiving, the rootfs permissions are fixed up so chmod-000'd
subtrees become at least readable by the owner.

You can back up a container while it is in use. Each file is saved as it
was when read. For an exact copy, close the container's sessions first
(`proot-distro kill CONTAINER`).

**Warnings.** A problem with one file does not stop the backup. `backup`
prints a warning naming the file and continues to the end:

| What happened | What the archive holds |
|---|---|
| The file or directory cannot be read, or was removed during the backup. | Nothing for that file, or the directory without its contents. |
| The file grew while it was being read. | The file cut off at its earlier size. |
| The file was changed in place while it was being read. | Possibly a mix of old and new content. |
| The file got shorter while it was being read, or reading it failed partway. | The file with zeros at the end. |
| The content of a hard link (as emulated by `proot`) is missing. | A broken link. |

The rest of the archive is not affected and can be restored. Warnings are
shown even with `--quiet`.

**Exit status.** `0` when everything was archived. `1` when the backup
failed, and also when it finished with warnings. In the second case the
archive is still written.

`backup` is **TTY-safe** when piping into an interactive consumer
(e.g. `gpg -c` with a pinentry prompt): all progress output is
suppressed while the downstream process holds the TTY in
non-canonical/no-echo mode, then resumes once the TTY returns to
normal.

**Examples:**

```sh
# Create a compressed backup
proot-distro backup ubuntu --output ubuntu.tar.xz

# Pipe to another command
proot-distro backup ubuntu | gzip > ubuntu.tar.gz

# Encrypt with GPG (pinentry-safe)
proot-distro backup ubuntu | gpg -c > ubuntu.tar.gpg

# Verbose listing while archiving
proot-distro backup ubuntu --output ubuntu.tar --verbose

# Show only problems, and check the result in a script
proot-distro backup ubuntu --output ubuntu.tar.xz --quiet \
    || echo "The backup failed or has warnings"
```

#### Archive types

| Type | What it is | Use it with |
|---|---|---|
| `normal` | A backup: `<name>/manifest.json` (when present) and `<name>/rootfs/`. | `proot-distro restore` |
| `oci` | An OCI image. | `docker load`, `proot-distro install` and other container tools |
| `raw` | Only the files of the container, as `docker export` writes them. | `docker import`, `tar` |

```sh
# Turn a container into a Docker image and run it
proot-distro backup ubuntu --type oci --tag my-ubuntu:1.0 | docker load
docker run -it my-ubuntu:1.0 /bin/bash

# Save the image to a file and install it on another device
proot-distro backup ubuntu --type oci --output my-ubuntu.tar.xz
proot-distro install ./my-ubuntu.tar.xz --name my-ubuntu

# Archive only the files
proot-distro backup ubuntu --type raw --output ubuntu-rootfs.tar.gz
```

**Image name.** Without `--tag` the image is called
`localhost/<container>:latest`. The name is written in lowercase, as image
names have to be.

**Image content.** The image keeps the settings of the one the container
was installed from: environment variables, entrypoint, default command,
user and working directory. All files are in one layer, so the image does
not share layers with the original.

**What is left out.** Archives of type `oci` and `raw` do not hold what
PRoot-Distro added to the container for your device:

- The values of `--env` options from your last session.
- The entries for your Android user and groups in `/etc/passwd`,
  `/etc/group` and similar files.

Everything else is included. Before you share an archive, remove your own
secrets from the container: SSH keys, shell history, passwords in
configuration files.

**Good to know:**

- To install the archive with PRoot-Distro again, choose `oci`. A container
  installed from a `raw` archive has no `run`. For containers with an
  unusual directory layout, such as `termux/termux-docker`, only `oci`
  works.
- `reset` is not available for a container installed from an archive. To
  start over, remove it and install the archive again.
- `restore` accepts only the `normal` type.
- `oci` needs free space for a temporary copy of the compressed container.
  It is removed automatically.
- A file whose name starts with `.wh.` cannot be stored in an image. It is
  left out with a warning.
- A hard link whose content is missing is left out of `oci` and `raw` with
  a warning.

---

### `restore` — Restore a container from a backup

```
proot-distro restore [OPTIONS] [BACKUP_FILE]
```

Restore a container from a TAR archive. When `BACKUP_FILE` is omitted,
archive data is read from stdin.

Compression is detected automatically — `tarfile`'s `r|*` auto-detect
handles file input; for stdin, the first magic bytes are peeked to
identify gzip / bzip2 / xz / lzma / zstd streams. Reading a zstd
archive needs Python 3.14 or newer; on an older interpreter it is
reported as such rather than as a corrupt archive.

**Options:**

| Option | Description |
|---|---|
| `-v`, `--verbose` | Log each extracted file. |
| `-q`, `--quiet` | Suppress non-error output. Mutually exclusive with `--verbose`. |

**Archive format requirements:**

- Only the default type of `backup` can be restored. Install an archive
  made with `--type oci` or `--type raw` using
  [`proot-distro install`](#from-a-local-archive).
- Files must be stored under a subdirectory named after the container
  (`<name>/manifest.json`, `<name>/rootfs/...`). Bare-root archives
  (e.g. `tar` of a rootfs without any leading directory) are rejected.
- If `manifest.json` is not present in the archive, the container is
  restored without it (login still works, but `reset` and `run` will
  not).
- Legacy archives (`installed-rootfs/<name>/...`) are accepted and
  automatically re-rooted to the new layout.

The existing rootfs for each container in the archive is cleared
recursively on the first entry seen for that container. Hard links
inside the archive are resolved against the archive's own paths and
materialised as independent file copies (via `shutil.copy2`) rather
than real hard links, because the on-disk rootfs uses proot's
link2symlink emulation and a host-level hard link would alias what
the guest treats as separate inodes.

A restore builds the container the way an install does, so if it fails,
is stopped or is killed, no half-restored container is left, just like
a [failed install](#if-an-install-fails-or-is-stopped). A name that
holds the leftovers of an incomplete container is refused the same way.
Restoring over an existing container removes it completely first, so
the restore never needs room for both. If that restore fails, the old
container is gone: restore the archive again to bring it back. The
error says why it failed: a damaged archive is called damaged, while a
full device, for example, is reported as such, with a hint to free up
space.

`restore` is **TTY-safe** when reading from a pipe that involves an
interactive producer (`gpg -d archive.gpg | proot-distro restore`):
progress output stays silent while the upstream pinentry holds the
TTY, then resumes once the TTY returns to normal.

**Examples:**

```sh
# Restore from a file
proot-distro restore ubuntu.tar.xz

# Restore from stdin
cat ubuntu.tar.xz | proot-distro restore

# Decrypt + restore in one pipeline
gpg -d ubuntu.tar.gpg | proot-distro restore
```

---

### `copy` — Copy files to or from a container

```
proot-distro copy [OPTIONS] [CONTAINER:]SRC [CONTAINER:]DEST
Aliases: cp
```

Copy files between the host filesystem and a container rootfs, or
between two containers. Paths inside a container are prefixed with the
container name and a colon: `ubuntu:/etc/resolv.conf`.

| Option | Description |
|---|---|
| `-r`, `--recursive` | Copy directories recursively (preserves symlinks). |
| `-m`, `--move` | Move instead of copying (deletes source after success). |
| `-v`, `--verbose` | Log each copied file. |
| `-q`, `--quiet` | Suppress non-error output. Mutually exclusive with `--verbose`. |

Directories `.` and `..` are accepted only as source, not as
destination. Glob patterns are not supported (rely on the shell).

**Examples:**

```sh
# Copy a local file into a container
proot-distro copy ./file.txt ubuntu:/root/file.txt

# Copy a file out of a container
proot-distro copy ubuntu:/etc/resolv.conf ./resolv.conf.bak

# Copy between two containers
proot-distro copy arch:/etc/pacman.conf ubuntu:/tmp/pacman.conf

# Recursive copy of a local directory
proot-distro copy --recursive ./myapp ubuntu:/opt/myapp
```

---

### `sync` — Synchronize files to or from a container

```
proot-distro sync [OPTIONS] [CONTAINER:]SRC [CONTAINER:]DEST
```

Synchronize SRC to DEST, copying only files that differ. Both paths
may be plain host paths or `container:path` references. Always
recursive — no flag needed.

**Comparison method:**

| Mode | What is compared |
|---|---|
| Default | File size and integer modification time |
| `--checksum` | File size and CRC32 checksum |

**Behavior:**

- Symlinks are copied as-is (target not followed).
- Hard links become independent file copies (no inode tracking).
- Block/char devices, FIFOs, and sockets are silently skipped.
- File ownership is never changed (`chown` is not called).
- Access modes and modification timestamps are preserved.
- Regular files are written atomically (`.~pd_sync` temp file →
  `os.replace`) so a partial copy never leaves a corrupt destination.
- If a source file is not readable, a warning is printed and it is
  skipped.
- If the destination lacks write permission, `sync` first attempts to
  `chmod` it. If that also fails, the command exits with an error.

| Option | Description |
|---|---|
| `-c`, `--checksum` | Compare by size + CRC32 instead of size + mtime (slower, more strict). |
| `-d`, `--delete` | Remove destination files and directories that have no counterpart in the source. Applied after the sync pass; only effective when source is a directory. |
| `-v`, `--verbose` | Log each synced or deleted entry. Suppresses the progress bar. |
| `-q`, `--quiet` | Suppress non-error output. Mutually exclusive with `--verbose`. |

**Examples:**

```sh
# Sync a local directory into a container
proot-distro sync ./app ubuntu:/opt/app

# Sync a directory out of a container
proot-distro sync ubuntu:/etc ./backup/etc

# Use checksum-based comparison
proot-distro sync --checksum ./data ubuntu:/data

# Make destination match source exactly (delete extras)
proot-distro sync --delete ./app ubuntu:/opt/app
```

---

### `clear-cache` — Delete the download cache

```
proot-distro clear-cache [OPTIONS]
Aliases: clear, cl
```

Remove every entry from `$BASE_CACHE_DIR` — registry-pulled and
build-produced layer blobs (`oci_layers/`), resolved single-arch
manifests (`oci_manifests/`), and the build cache index
(`build_cache_index.json`) all go in one pass. Only the cache's lock
files (`locks/`) stay. Disk space freed is reported after the operation
in human-readable units.

`clear-cache` refuses to run while another `proot-distro` command is
using the cache (a build, an install, a push or an image removal) or
changing a container (a restore, a rename, a copy into it). This
includes commands that use another data folder sharing this cache.
Nothing is deleted then; run it again once they have finished. A command
started while `clear-cache` runs waits a few seconds, then reports the
cache busy.

| Option | Description |
|---|---|
| `--orphan` | Remove only unreferenced layer blobs; keep the rest of the cache. |
| `--build-cache` | Drop the build cache index and the layer blobs only it was pinning. |
| `-v`, `--verbose` | Log each deleted file. |
| `-q`, `--quiet` | Suppress non-error output. Mutually exclusive with `--verbose`. |

Whatever the options, `clear-cache` also removes the work-in-progress
files of builds that were killed or interrupted (see
[Interrupting a build](#build--build-an-image-from-a-dockerfile)), and
those of installs and restores (see
[If an install fails or is stopped](#if-an-install-fails-or-is-stopped)).
They are not part of the cache and are not counted in the space
reported.

After `clear-cache`, the next `install` (or `reset`) of an image
requires network access again, and layers must be re-downloaded and
re-verified. Images you built yourself have to be built again, unless you
pushed them to a registry.

To reclaim the space taken by a single image instead of the whole
cache, use
[`remove --image`](#remove--delete-a-container), which keeps the layers
that other cached images still share.

**Orphan layers**

`--orphan` sweeps only the blobs in `oci_layers/` that nothing points
at any more, and leaves every cached image, every manifest, and the
build cache index untouched:

```sh
# Free the blobs nothing references, keep the caches usable
proot-distro clear-cache --orphan

# ...and name each one as it goes
proot-distro clear-cache --orphan --verbose
```

A blob counts as **referenced** while either a cached image lists it
(`list --image` shows those) or a build-cache entry pins it. The build
cache is a reference on purpose — its layers appear in no manifest, so
collecting them would silently empty it; `--build-cache` is what drops
it deliberately.

Orphans are what is left over when a reference disappears without its
blobs:

- a **build that failed** partway leaves the layers of the steps that
  already ran,
- a **rebuild** whose step produced different output replaces that
  step's blob and strands the previous one,
- an image **installed from a local OCI archive** caches its layers
  without ever writing a manifest entry,
- a download killed mid-flight leaves a partial `.tmp` file behind.

Installed containers are never affected: their rootfs is an independent
copy that holds no layers, the same reasoning
[`remove --image`](#remove--delete-a-container) already applies.

Two things make the sweep safe rather than merely convenient. It
**refuses to run** while another `proot-distro` command is using the
cache (see above), and none of them can start until the sweep is done.
A build in progress has layers on disk that nothing references yet, and
from the outside those are indistinguishable from orphans. And a
manifest entry or a build index it **cannot parse** aborts the sweep
with nothing deleted, because an unreadable reference is not an absent
one.

The sweep also deletes layers that
[`remove --image`](#remove--delete-a-container) had to leave because
the cache was busy, even when the build cache still points at them.

**Build cache**

Every `RUN` a build executes is recorded in `build_cache_index.json`
against the layer it produced, so a later build with the same parent,
instruction and inputs applies that layer instead of running the step
again. Nothing evicts those entries, and every edit to a Dockerfile
strands the ones before it, which makes the index and its layers the
one part of the cache that only grows — and the one part `--orphan` is
required to preserve.

```sh
# Reclaim the build cache, keep the downloaded images
proot-distro clear-cache --build-cache
```

It removes the index and then runs the same layer sweep with the index
no longer counted as a reference. Layers that a cached image lists are
kept — including every layer of an image a build produced — so what
actually goes is the build's own bookkeeping and the intermediates no
image held on to: multi-stage stages, and the output of steps that have
been rebuilt since. The next `build` re-runs every instruction.

The flag never reads the index, only deletes it, so it works on one too
corrupt to parse — which is among the reasons to reach for it. The
index is removed first: if that fails, the command stops before
deleting a blob the index still pins. The same lock refusal applies,
for a sharper reason — a build in progress has recorded steps whose
layers the finished image will list.

To skip cache lookups for a single build without discarding anything,
use [`build --no-cache`](#build--build-an-image-from-a-dockerfile)
instead. Note that it still *records* what it builds, so it grows the
cache rather than replacing it.

---

## How PRoot-Distro works

PRoot-Distro is a thin orchestration layer around two primary building
blocks:

### 1. OCI registry client

The `install` command speaks the standard OCI Distribution protocol
directly over `urllib`:

- Public images on **Docker Hub** require no flags
  (e.g. `ubuntu:24.04`).
- Public images on **other registries** are addressed by full reference
  (e.g. `ghcr.io/myorg/myimage:tag`). PRoot-Distro probes
  `https://<registry>/v2/`, follows the OCI Bearer auth challenge, and
  pulls an anonymous token.
- Registries see PRoot-Distro as `docker/<version> (proot-distro)`, where
  the version is PRoot-Distro's own. Some registries only work well with
  clients that introduce themselves this way.
- Manifest lists are resolved to the platform that matches your CPU
  (or the `--architecture` override). An image published without such
  a list is used as it is, with a warning if it is for another CPU.
- Each layer blob is downloaded with its **SHA-256 verified** before
  being promoted into the cache. Cross-host redirects (Docker Hub →
  CDN) have their `Authorization` header stripped to satisfy CDNs that
  reject bearer tokens.
- Layer blobs and the resolved single-arch manifest are cached locally.
  Subsequent installs of the same image are fully offline.

Layers are applied in order on top of an empty rootfs directory, with
full OCI whiteout semantics (`.wh..wh..opq` and `.wh.<name>` markers).
Hard links are materialised as copies for self-containment. Block
devices, character devices, and FIFOs are skipped.

After all layers are applied, PRoot-Distro adds three small fixups when
the image has `/etc/`:

- `/etc/resolv.conf` is replaced with Google DNS (8.8.8.8 / 8.8.4.4).
- `/etc/hosts` is populated with a minimal localhost mapping.
- The host's Termux/Android user is registered as `aid_<name>` in
  `/etc/passwd`, `/etc/shadow`, `/etc/group`, and `/etc/gshadow` so
  Android's UID-based permissions work inside the container.

The full OCI manifest and image config are saved to
`containers/<name>/manifest.json`. This lets `reset` pull the image
again later, and `run` know what to execute by default.

A **local archive** also can be used with `install` command:

- A **plain rootfs tarball** (`alpine.tar.gz`, `debian.tar.xz`, etc.):
  the leading path component count is detected automatically by
  scoring directory names like `bin`, `usr`, `etc`, `var`.
- An **OCI image layout** (as produced by `docker save` or
  `skopeo copy oci-archive:`): detected by the presence of an
  `oci-layout` file at the archive root. The selected platform's layers
  are extracted into the cache and applied with the same code path used
  for registry pulls.

### 2. The proot utility

[proot](https://proot-me.github.io/) is a user-space implementation of
`chroot`, `mount --bind`, and `binfmt_misc`. It uses Linux's `ptrace`
mechanism to intercept system calls made by the guest process and
rewrite filesystem paths on the fly. The result is a chroot-like
environment that does not need root privileges.

When you run `proot-distro login ubuntu`, PRoot-Distro `exec`s into a
`proot` command line that looks roughly like:

```sh
env PATH=… HOME=/root … \
  proot --kill-on-exit --link2symlink --sysvipc \
        --kernel-release=… -L \
        --change-id=0:0 \
        --rootfs=/…/containers/ubuntu/rootfs --cwd=/root \
        --bind=/dev --bind=/proc --bind=/sys \
        --bind=/storage --bind=/system --bind=/apex … \
        /bin/sh -l
```

You can see this exact command for any container by adding the
`--get-proot-cmd` flag to `login` or `run`.

#### Cross-architecture support

Architectures supported as containers: `aarch64`, `arm`, `i686`,
`x86_64`, `riscv64`. The host CPU is detected via `os.uname().machine`.
Cross-architecture execution uses **QEMU user-mode** via proot's `-q`
flag. The matching `qemu-user-<arch>` package must be installed on the
host. 32-bit guests run natively on 64-bit hosts when the kernel
supports `PER_LINUX32` (probed via `ctypes`).

Container architecture is detected automatically at every login by
reading ELF headers of common shell binaries inside the rootfs — there
is no separate config file to remember.

---

## Storage layout

All runtime data is stored under `$RUNTIME_DIR`:

- **Termux**: `$TERMUX__PREFIX/var/lib/proot-distro/`, where
  `TERMUX__PREFIX` defaults to `/data/data/com.termux/files/usr`.
- **Regular Linux**: `$XDG_DATA_HOME/proot-distro/` (default
  `~/.local/share/proot-distro/`).

The OCI download cache (`$BASE_CACHE_DIR`) is under `$RUNTIME_DIR`
on Termux, and under `$XDG_CACHE_HOME/proot-distro/` (default
`~/.cache/proot-distro/`) on a regular Linux host.

All paths below are relative to `$RUNTIME_DIR` unless noted; cache
paths sit under `$BASE_CACHE_DIR` (`$RUNTIME_DIR/cache` on Termux,
`$XDG_CACHE_HOME/proot-distro/` elsewhere).

Several data folders may share one cache folder, for example two
values of `XDG_DATA_HOME` with the same `XDG_CACHE_HOME`. The cache keeps
its own locks, so commands working with any of them still see each
other.

| Path | Contents |
|---|---|
| `containers/<name>/rootfs/` | Container root filesystem |
| `containers/.pd-staging-<pid>-<start>.<random>/` | A container that `install`, `restore` or `reset` is building, or the old one a `reset` or `restore` is removing; locked while it runs, renamed to `containers/<name>/` when complete, or removed by the next `install`, `restore` or `clear-cache` if it was killed |
| `containers/<name>/manifest.json` | Image reference, arch, full OCI manifest, full image config |
| `containers/<name>/rootfs/.l2s/` | Proot link2symlink (l2s) backing store (created on first login) |
| `locks/<name>.lock` | Per-container POSIX flock (shared for `login`/`run`, exclusive for `install`/`remove`/…) |
| `sessions/<pid>.json` | Active-session registry entry for `ps`; holds an inherited `flock` for the session lifetime and is pruned when the session ends |
| `build-tmp/pd-build-<pid>-<start>.<random>/` | Work-in-progress files of a running `build`; locked while it runs, removed when it ends, or by the next `build` or `clear-cache` if it was killed |
| `$BASE_CACHE_DIR/oci_layers/` | Cached OCI layer blobs (registry pulls **and** `build` outputs) |
| `$BASE_CACHE_DIR/oci_manifests/` | Cached resolved single-arch manifests (registry pulls **and** `build -t` tags), each recording the image reference and architecture it was cached for — this is what `list --image` inventories |
| `$BASE_CACHE_DIR/build_cache_index.json` | `build` cache index: recipe-hash → layer-digest |
| `$BASE_CACHE_DIR/locks/build/<sha256-prefix>.lock` | Lock keyed on `(image_ref, arch)` for `build`, `push` and `remove --image` |
| `$BASE_CACHE_DIR/pending_removal/<blob>` | Empty marker for a layer of an image `remove --image` removed while the cache was busy; the layer is deleted by the first command that finds the cache free |
| `$BASE_CACHE_DIR/locks/cache.lock` | Lock on the whole cache: shared by `install`, `reset`, `build`, `push` and `remove --image`, exclusive for `clear-cache` and whenever layers of removed images are deleted |
| `installed-rootfs/<name>/` | **Legacy** layout; auto-migrated by `login`. |

---

## Environment variables

| Variable | Effect |
|---|---|
| `TERMUX__PREFIX` | Override Termux prefix path; drives `PREFIX` and `RUNTIME_DIR` on Termux. Defaults to `/data/data/com.termux/files/usr`. |
| `TERMUX__HOME` | Override the Termux home path used for `--shared-home` and the default storage bindings. Defaults to `/data/data/com.termux/files/home`. |
| `TERMUX_APP__PACKAGE_NAME` | Override the Termux app package (default `com.termux`); used for `--bind=/data/data/<pkg>/...`. |
| `TERMUX_APP__APP_VERSION_NAME`, `TERMUX_VERSION` | Either one (when set) counts as one of the indicators that flips on Termux mode in `_detect_termux()`. |
| `XDG_DATA_HOME` | On non-Termux hosts, base for `$XDG_DATA_HOME/proot-distro/`. Defaults to `~/.local/share`. |
| `XDG_CACHE_HOME` | On non-Termux hosts, base for `$XDG_CACHE_HOME/proot-distro/`. Defaults to `~/.cache`. |
| `PD_DOCKER_AUTH` | Credentials for pulling and pushing Docker/OCI images. Must be in `username:password` or `username:PAT` format (colon required). Sent as HTTP Basic auth to the registry's token endpoint to obtain a scoped bearer token. Takes effect for `install`, `build` (`FROM` base-image pulls), and `push` (with `pull,push` scope). Not sent by `search` — Docker Hub's search endpoint ignores it. |
| `PD_PROOT_BIN` | Absolute path to a custom `proot` executable, used in place of the PATH lookup for `login`, `run`, and `build` RUN steps. Must point at an existing, executable file or the command exits with an error. |
| `PD_FORCE_NO_COLORS` | When set to any value, disables ANSI colors in PRoot-Distro's own output. |
| `PROOT_VERBOSE` | Inherited and forwarded to `proot` for debugging. Skipped in `--minimal` mode. |
| `COLUMNS` | Fallback terminal width for `--help` rendering. |
| `TERM`, `COLORTERM` | Inherited from the host and exported into the guest (always; even in `--minimal`). In `normal`-type containers, `TERM` defaults to `xterm-256color` when unset on the host. |

These are the variables PRoot-Distro *reads*. The ones it *exports* into
a container — `PD_CONTAINER`, `PD_IMAGE`, `PD_IMAGE_ID` and `container`
— are described under [Guest environment](#guest-environment).

---

## Shell completions

The packaged distribution installs completion scripts for Bash, Zsh,
and Fish to the standard locations:

- `share/bash-completion/completions/proot-distro`
- `share/zsh/site-functions/_proot-distro`
- `share/fish/vendor_completions.d/proot-distro.fish`

All three scripts complete both `proot-distro` and the short alias `pd`.

If your shell does not pick them up automatically, copy them by hand:

```sh
# Bash, current user
mkdir -p ~/.local/share/bash-completion/completions
cp proot_distro/completions/proot-distro.bash \
   ~/.local/share/bash-completion/completions/proot-distro

# Zsh, current user
mkdir -p ~/.zsh/completions
cp proot_distro/completions/_proot-distro ~/.zsh/completions/_proot-distro
# and add 'fpath=(~/.zsh/completions $fpath)' to .zshrc before compinit

# Fish, current user
mkdir -p ~/.config/fish/completions
cp proot_distro/completions/proot-distro.fish \
   ~/.config/fish/completions/proot-distro.fish
```

---

## Limitations

### PRoot limitations

- **Performance**: `proot` intercepts every system call via `ptrace`.
  Filesystem-heavy workloads (compilation, package managers) are
  noticeably slower than native execution.
- **Kernel features**: features that depend on Linux kernel modules
  (FUSE, specific iptables targets, custom cgroup hierarchies, etc.)
  do not work.
- **No real root**: proot uses UID/GID remapping to fake root. Programs
  that genuinely need kernel-level root (`sudo`, `mount` of real
  filesystems, `iptables`, etc.) will fail.
- **No background services**: starting service supervisors (`systemd`,
  `OpenRC`, socket-activated daemons) is generally not possible. You
  can run individual long-running processes, but a full init system is
  out of scope.
- **No cgroups / namespaces**: features that need real Linux kernel
  namespaces (`unshare`, container-in-container, network namespaces)
  do not work — proot is path translation, not kernel isolation.
- **No nesting**: PRoot-Distro refuses to run inside another `proot`,
  because `proot` itself cannot trace a process already being traced.

### PRoot-Distro limitations

- **Registry authentication**: pulling private images and pushing to
  private repositories require setting
  `PD_DOCKER_AUTH=user:password` (or `user:personal-access-token`).
  Credential helpers and Docker config file (`~/.docker/config.json`) are
  not read — only the environment variable is supported.
- **No zstd-compressed layers**: Python's `tarfile` module does not
  support zstd. Images using zstd-compressed layers (some newer Docker
  Hub images) fail to install with an explicit error. Try a different
  image or an older tag.
- **Image building runs under proot, not BuildKit**: `proot-distro
  build` produces OCI/Docker-compatible images, but each `RUN` step
  executes under `proot` (no PID/network/IPC isolation, no `cgroups`,
  no `seccomp`). BuildKit-only Dockerfile features
  (`RUN --mount=type=cache|secret|ssh`, `RUN --network`,
  `RUN --security=insecure`, `COPY --link`, `COPY --parents`) are
  rejected with an explicit error. Multi-platform manifest lists are
  not produced — build (and `push`) once per architecture. For complex
  builds that depend on a real container runtime, use `docker build` /
  `buildah` / `nerdctl` on a full host and `proot-distro install
  ./myimage.oci.tar`.
- **`push` is single-arch, single-stream**: each `proot-distro push`
  writes a single-arch manifest, with no manifest-list assembly,
  cross-repository blob mounting, or chunked uploads. Layers shared
  across repos on the same registry are re-uploaded in full, and a
  failed upload of a large layer must restart from zero.
- **Fixed system statistics on Termux**: Android blocks some `/proc`
  files. For those (such as `/proc/stat`, `/proc/uptime`,
  `/proc/loadavg` and `/proc/vmstat`) a container sees fixed stand-ins,
  so `top` and `uptime` show a snapshot, not live numbers. The CPU list
  in `/proc/stat` always follows `/proc/cpuinfo`, so both show the same
  cores. `--minimal` turns the stand-ins off.
- **No live state migration**: `backup`/`restore` archive the rootfs
  and the OCI manifest, but in-memory state of running processes is
  not preserved.
- **Program names starting with `-` are refused**: `proot` would read
  such a name as one of its own options. This applies to the program a
  `RUN` step starts (also through `SHELL` or a base image's shell), an
  image's `ENTRYPOINT`/`CMD`, the command given to `run`, and a
  container's login shell. Name the program by its path instead, for
  example `./-tool` or `/usr/bin/-tool`. Arguments after the program
  name may start with `-` as usual.
- **Cross-architecture Termux-type containers are not supported**: the
  host and the container share the same Termux prefix path, so QEMU
  emulation cannot hide the host's architecture-specific binaries.
- **Termux-only flags on non-Termux hosts**: `--isolated`, `--minimal`,
  `--no-link2symlink`, `--no-sysvipc`, and `--no-kill-on-exit` are not
  exposed by argparse when running outside Termux. Most are
  Android-specific in spirit, and on a regular Linux host the default
  behavior is already isolated in the sense that there are no Android
  bindings to drop.

---

## Issues and contributing

- **Bug reports**: https://github.com/termux/proot-distro/issues
- **License**: GPL-3.0-only. See `LICENSE`.
