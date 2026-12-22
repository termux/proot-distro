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

# Architecture: All help-page content as plain Python data. Each entry
# in HELP_PAGES is a dict consumed by render.render_page. Termux-only
# options are gated with `*([...] if IS_TERMUX else [])` so the help
# stays in sync with what argparse actually accepts on the current host.

from proot_distro.constants import (
    IS_TERMUX, PROGRAM_NAME, CANONICAL_PROGRAM_NAME, TERMUX_APP_PACKAGE,
)


# What a guest may ask about where it is running. Both `login` and `run`
# say it, so it is written once.
_IDENTITY_NOTE = (
    "The guest environment carries PD_CONTAINER (the container's name), "
    "PD_IMAGE (the image reference it was installed from), PD_IMAGE_ID "
    "(the image's config digest) and container=proot-distro, in every "
    "mode. PD_IMAGE and PD_IMAGE_ID are unset for a container installed "
    "from a plain rootfs tarball, which carries no image metadata. Your "
    "own --env entries override them; the image's Env cannot."
)


HELP_PAGES = {
    "build": {
        "usage": "build [OPTIONS] [PATH]",
        "summary": (
            "Build an OCI/Docker-compatible image from a Dockerfile."
            "\n\n"
            "PATH is the build context directory containing the "
            "Dockerfile (default: '.'). All COPY/ADD source paths "
            "resolve relative to it. A '.dockerignore' file in the "
            "context excludes patterns from COPY/ADD."
            "\n\n"
            "By default the image is stored in the local manifest "
            "cache under the tag given by --tag (default: the "
            "basename of PATH plus ':latest'). Once stored, "
            f"'{PROGRAM_NAME} install <tag>' resolves the tag against "
            "the cache first and installs entirely offline."
            "\n\n"
            "Use --output FILE to additionally write a standalone "
            "OCI image-layout tarball that 'docker load' or "
            f"'{PROGRAM_NAME} install FILE' also understands."
            "\n\n"
            "Use --install-as NAME to turn the freshly built image "
            "into a container in one step."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-f, --file [PATH]",
             "Use a Dockerfile at PATH instead of <PATH>/Dockerfile. "
             "Pass '-' to read the Dockerfile from standard input."),
            ("-t, --tag [REF]",
             "Image reference to assign, without a digest. Repeatable. "
             "Defaults to '<basename(PATH)>:latest', adjusted to Docker's "
             "name rules."),
            ("--build-arg [K=V]",
             "Set a build-time ARG. Only ARGs declared in the "
             "Dockerfile are honoured. Repeatable."),
            ("-a, --architecture [ARCH]",
             "Target CPU architecture (default: host architecture). "
             f"Accepts {PROGRAM_NAME} names (aarch64, arm, i686, "
             "riscv64, x86_64) or Docker platform strings "
             "(linux/arm64, linux/amd64, ...)."),
            ("--target [STAGE]",
             "Stop after the named stage of a multi-stage build."),
            ("--emulator [PATH]",
             "Override the QEMU user-mode binary used for "
             "cross-architecture builds."),
            ("-o, --output [FILE]",
             "Write the built image as an OCI tarball to FILE. "
             "Compression is inferred from the extension "
             "(.oci.tar, .oci.tar.gz, .oci.tar.xz). Repeatable."),
            ("--install-as [NAME]",
             "Install the built image as a container named NAME "
             "after the build completes."),
            ("--no-cache",
             "Disable build-step caching. Each instruction is "
             "executed fresh."),
            ("-v, --verbose",
             "Echo each instruction and stream RUN output to the "
             "terminal."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} build -t myapp:1.0 .",
            f"{PROGRAM_NAME} build -t myapp:1.0 --output myapp.oci.tar.gz .",
            f"{PROGRAM_NAME} build -t myapp --install-as myapp .",
            f"{PROGRAM_NAME} build -f Dockerfile.arm "
                f"--architecture aarch64 .",
        ],
        "footer": [
            {
                "title": "PROOT REQUIREMENT",
                "intro": (
                    "If the Dockerfile contains any RUN (or "
                    "ONBUILD RUN) instruction, proot must be "
                    "installed on the host because RUN executes the "
                    "given command against the in-progress rootfs "
                    "under proot. Dockerfiles composed only of FROM, "
                    "COPY, ADD, ENV, ARG, LABEL, USER, WORKDIR, "
                    "CMD, ENTRYPOINT, EXPOSE, VOLUME, STOPSIGNAL, "
                    "HEALTHCHECK, SHELL, MAINTAINER, and "
                    "ONBUILD<non-RUN> build in pure-Python mode and "
                    "do not require proot."
                    "\n\n"
                    "Each RUN step's environment carries "
                    "container=proot-distro and, for a stage with a "
                    "base image, PD_IMAGE (the FROM reference) and "
                    "PD_IMAGE_ID (that image's config digest); a "
                    "stage built FROM an earlier stage inherits that "
                    "stage's. There is no PD_CONTAINER, and no "
                    "variable names the tag being built: the build "
                    "cache is keyed on what a step can read, and a "
                    "tag would differ between two builds of one "
                    "Dockerfile."
                ),
            },
            {
                "title": "AFTER BUILD",
                "intro": (
                    "Without --output and --install-as, the image is "
                    "stored only in the local cache. "
                    f"'{PROGRAM_NAME} install <tag>' resolves the "
                    "tag against the cache first; install proceeds "
                    "without network access when the manifest and "
                    "all layers are cached."
                ),
            },
            {
                "title": "LIMITATIONS",
                "intro": (
                    "RUN steps run under proot, not a real container "
                    "runtime. No PID, network or IPC isolation, no "
                    "cgroups, no seccomp profiles. BuildKit-only "
                    "features (RUN --mount, --network, --security; "
                    "COPY --link, --parents) are rejected with an "
                    "error. Multi-platform manifest lists are not "
                    "produced — build once per architecture."
                ),
            },
        ],
    },

    "push": {
        "usage": "push [OPTIONS] IMAGE",
        "summary": (
            "Push a locally built image to a Docker/OCI registry. The "
            "image must have been produced by '"
            f"{PROGRAM_NAME} build -t IMAGE' first; the manifest and "
            "blobs are read straight from the local cache."
            "\n\n"
            "IMAGE is the same reference passed to 'build -t', for "
            "example 'myuser/myapp:1.0' (Docker Hub) or "
            "'ghcr.io/myorg/myapp:1.0' (custom registry). When no tag "
            "component is present, ':latest' is appended. A digest "
            "reference cannot be pushed."
            "\n\n"
            "By default the architecture matches the host. Use "
            "--architecture to push an image built for a different "
            "target arch (the manifest cache is keyed by IMAGE+arch)."
            "\n\n"
            "Layers and the image config blob that are already present "
            "on the registry are detected via HEAD requests and "
            "skipped, so re-pushing an unchanged image transfers only "
            "the small manifest."
            "\n\n"
            "Private repositories require authentication. Set "
            "PD_DOCKER_AUTH=\"user:password\" (or "
            "\"user:personal-access-token\") before running push. "
            "The credentials are checked before anything is uploaded. "
            "Self-hosted registries that allow anonymous push do not "
            "need PD_DOCKER_AUTH set."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-a, --architecture [ARCH]",
             "Push the manifest built for the given architecture. "
             f"Accepts {PROGRAM_NAME} names (aarch64, arm, i686, "
             "riscv64, x86_64) or Docker platform strings "
             "(linux/arm64, linux/amd64, ...). Default: host "
             "architecture."),
            ("--allow-insecure",
             "Permit insecure transport to the target registry: a custom "
             "registry served over plain HTTP, an HTTPS registry whose "
             "TLS certificate is untrusted, expired, self-signed, or for a "
             "different hostname, or a redirect from HTTPS to plain HTTP. "
             "Docker Hub is always reached over verified HTTPS. Use only "
             "for trusted registries on a network path you control."),
            ("-q, --quiet", "Suppress non-error output."),
        ],
        "examples": [
            f"{PROGRAM_NAME} push myuser/myapp:1.0",
            f"{PROGRAM_NAME} push ghcr.io/myorg/myapp:1.0",
            f"{PROGRAM_NAME} push --architecture aarch64 myuser/myapp:1.0",
            f"{PROGRAM_NAME} push --allow-insecure 192.168.1.10:5000/app:1.0",
        ],
        "footer": [
            {
                "title": "AUTHENTICATION",
                "intro": (
                    "Set PD_DOCKER_AUTH in 'username:password' format "
                    "before running push. The colon is mandatory; "
                    "bare tokens without a username cannot be used "
                    "because registry auth requires a token exchange "
                    "with Basic credentials. For GitHub Container "
                    "Registry, use a personal access token with the "
                    "'write:packages' scope as the password."
                ),
                "examples": [
                    "export PD_DOCKER_AUTH=user:password",
                    f"{PROGRAM_NAME} push ghcr.io/myorg/myapp:1.0",
                ],
            },
            {
                "title": "NOTES",
                "intro": (
                    "Multi-architecture manifest lists are not "
                    "produced. To publish a multi-arch image, build "
                    "and push each architecture under the same tag — "
                    "the registry overwrites the tag with the "
                    "most-recently pushed manifest. Producing a "
                    "manifest index that points at multiple "
                    "single-arch manifests is out of scope."
                ),
            },
        ],
    },

    "backup": {
        "usage": "backup [OPTIONS] CONTAINER",
        "aliases": ("bak", "bkp"),
        "summary": (
            "Back up a specified container into a TAR archive. "
            "Compression is determined by the output file extension or "
            "by the --compress option. Output to stdout is "
            "uncompressed by default."
            "\n\n"
            "The default archive is for 'restore'. With --type it can "
            "also be an image for Docker or a plain rootfs archive."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-c, --compress [TYPE]",
             "Force a specific compression algorithm, overriding the "
             "file extension. Supported values: gzip, bzip2, xz, "
             "zstd (needs Python 3.14+), none."),
            ("--type [TYPE]",
             "What to write: normal (default, a backup for 'restore'), "
             "oci (an image for 'docker load' or 'install') or raw "
             "(only the files of the container)."),
            ("-t, --tag [NAME[:TAG]]",
             "Name of the image. Only with --type oci. Default: "
             "localhost/CONTAINER:latest."),
            ("-o, --output [FILE]",
             "Write the archive to FILE instead of stdout. When "
             "--compress is not given, compression is inferred from "
             "the file extension like tar.gz or txz."),
            ("-v, --verbose",
             "Log each file name as it is added to the archive."),
            ("-q, --quiet",
             "Show only warnings and errors. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} backup ubuntu --output ~/ubuntu.tar.xz",
            f"{PROGRAM_NAME} backup ubuntu --type oci | docker load",
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "A file that cannot be read, or that is being "
                    "written to while it is read, does not stop the "
                    "backup. It is named in a warning, which --quiet "
                    "does not hide."
                    "\n\n"
                    "Exit status is 1 when the backup failed, and also "
                    "when it finished with warnings. In the second "
                    "case the archive is still written."
                    "\n\n"
                    "Archives of type oci and raw are installed with "
                    "'install', not 'restore'. They leave out what was "
                    "added to the container for this device: the values "
                    "of --env options and the names of your user and "
                    "groups. Type oci needs free space for a temporary "
                    "copy of the compressed container."
                ),
            },
        ],
    },

    "clear-cache": {
        "usage": "clear-cache [OPTIONS]",
        "aliases": ("clear", "cl"),
        "summary": (
            "Remove all files from downloads cache (e.g. Docker image "
            "layers)."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("--orphan",
             "Remove only the layer blobs nothing references any "
             "more, keeping the rest of the cache intact."),
            ("--build-cache",
             "Drop the build cache: the per-instruction index and "
             "the layer blobs only it was holding on to."),
            ("-v, --verbose", "Log each removed file."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} clear-cache --orphan",
            f"{PROGRAM_NAME} clear-cache --build-cache",
        ],
        "footer": [
            {
                "title": "ORPHAN LAYERS",
                "intro": (
                    "A layer blob is referenced while a cached image "
                    "lists it or a build-cache entry pins it; anything "
                    "else is an orphan, left behind by a build that "
                    "failed, by a rebuild that replaced a step's "
                    "output, or by an image installed from a local OCI "
                    "archive. Installed containers hold no layers - "
                    "their rootfs is a separate copy - so they are "
                    "never affected. Because the build cache counts as "
                    "a reference, --orphan never shrinks it; that is "
                    "what --build-cache is for. The sweep also deletes "
                    "the layers 'remove --image' had to leave behind "
                    "while the cache was busy."
                ),
            },
            {
                "title": "CACHE IN USE",
                "intro": (
                    "In every mode, clear-cache refuses to run while "
                    f"another {PROGRAM_NAME} command uses the cache, "
                    "also through another data folder sharing it, or "
                    "changes a container: a build in progress has "
                    "layers on disk that nothing references yet. "
                    "Nothing is deleted then; run it again once that "
                    "command has finished."
                ),
            },
            {
                "title": "BUILD CACHE",
                "intro": (
                    "Each RUN a build executes is recorded in "
                    "build_cache_index.json against the layer it "
                    "produced, so a later build with the same parent, "
                    "instruction and inputs applies that layer instead "
                    "of running the step again. Nothing ever evicts "
                    "those entries, and every edit to a Dockerfile "
                    "strands the ones before it, so the index and its "
                    "layers are the part of the cache that only grows. "
                    "--build-cache is the way to reclaim them without "
                    "also throwing away the downloaded base images a "
                    "plain clear-cache would take with them. It removes "
                    "the index and then sweeps the layer cache with the "
                    "index no longer counted as a reference, so the "
                    "layers of images you still have are kept and the "
                    "build's own intermediates go. The next build "
                    "re-runs every step. To skip cache lookups for one "
                    f"build without discarding anything, use "
                    f"'{PROGRAM_NAME} build --no-cache' instead."
                ),
            },
        ],
    },

    "copy": {
        "usage": "copy [OPTIONS] [DIST:]SRC [DIST:]DEST",
        "aliases": ("cp",),
        "summary": (
            "Copy files between the host filesystem and a proot "
            "container. Both source and destination may be a local "
            "path or a 'container:path' reference."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-m, --move",
             "Delete source file after a successful copy."),
            ("-r, --recursive", "Recursive mode for copying directories."),
            ("-v, --verbose", "Log each copied file."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} copy ./file.txt ubuntu:/root/file.txt",
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "Directories '.' or '..' are only accepted as "
                    "source, not as destination. Glob patterns are "
                    "not supported. Copying onto an existing directory "
                    "places the source inside it. Hard links become "
                    "independent copies, so a tree that shares content "
                    "between names grows on the way over. An entry that "
                    "cannot be read is reported and stepped over; the "
                    "exit status is non-zero when any were, and "
                    "'--move' then leaves the source in place."
                ),
            },
        ],
    },

    "install": {
        "usage": "install [OPTIONS] (IMAGE:TAG or URL or FILE)",
        "aliases": ("add", "i", "in", "ins"),
        "summary": (
            "Create a proot container from a given source: Docker image, "
            "OCI image archive, rootfs tarball or a web URL providing "
            "either of supported archive file formats."
            "\n\n"
            "Installation from Docker image require specifying a reference, "
            "for example 'ubuntu:24.04'. Official images can be specified by "
            "name alone ('ubuntu'), while user images require the "
            "'user/image' form. If no tag (version) specified, the 'latest' "
            "will be used instead."
            "\n\n"
            "By default Docker images will be pulled from Docker Hub. Custom "
            "registry needs to be specified as part of image reference. "
            "Example: 'ghcr.io/foo/bar:tag' or 'localhost:5000/foo'. A "
            "reference Docker would refuse is refused here too."
            "\n\n"
            "An image can be pinned by digest, for example "
            "'debian:12@sha256:<64 hex digits>'. It is then pulled by that "
            "digest and everything under it is verified against it, the "
            "cached copy included, so it installs as exactly that content "
            "or not at all."
            "\n\n"
            "Layers are cached locally and reused on subsequent "
            "installs of the same image."
            "\n\n"
            "Container name is being determined from name of Docker image "
            "or rootfs archive file. To be able install multiple instances "
            "of same distribution, you need to override name using a command "
            "line option."
            "\n\n"
            "It is possible to install distribution with architecture "
            "that differs from your host CPU. In such cases you will need "
            "a QEMU user mode emulator to be able run it."
            "\n\n"
            "Private images require authentication. Set the environment "
            "variable PD_DOCKER_AUTH=\"user:password\" before running "
            "the install command. Some registries use a personal access "
            "token instead of password. The credentials are checked "
            "before the download starts."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-n, --name [NAME]",
             "Set a custom name for the container. Must start with "
             "alphanumeric character and then may contain only latin "
             "letters, numbers and special symbols dot, minus, underscore. "
             "Default equals to image name without tag and registry prefix."),
            ("-a, --architecture [ARCH]",
             "Override the target CPU architecture. Accepts native "
             "names (aarch64, arm, i686, riscv64, x86_64) or Docker "
             "platform strings (linux/arm64, linux/amd64, linux/arm/v7, "
             "linux/386, linux/riscv64)."),
            ("--allow-insecure",
             "Permit insecure transport: a custom registry served over "
             "plain HTTP, an HTTPS endpoint (registry or download URL) "
             "whose TLS certificate is untrusted, expired, self-signed, or "
             "for a different hostname, or a redirect from HTTPS to plain "
             "HTTP. Docker Hub is always reached over verified HTTPS. Use "
             "only for trusted sources on a network path you control."),
            ("-q, --quiet", "Suppress non-error output."),
        ],
        "examples": [
            f"{PROGRAM_NAME} install ubuntu:24.04",
            f"{PROGRAM_NAME} install -a x86_64 debian",
            f"{PROGRAM_NAME} install -n dist https://example.com/rootfs.tar",
            f"{PROGRAM_NAME} install -n dist ~/rootfs.tgz"
        ],
        "footer": [
            {
                "title": "WHERE TO FIND IMAGES",
                "intro": (
                    f"{CANONICAL_PROGRAM_NAME} does not provide images on its "
                    "behalf. Users must find desired distribution image "
                    "themselves, but without any guarantee that particular "
                    "chosen distribution exists either as Docker image, "
                    "as ordinary rootfs archive or available for CPU "
                    "architecture of the host.\n\n"
                    "Common web resources where to look for distributions:"
                ),
                "bullets": [
                    ("Docker Hub: https://hub.docker.com/", None),
                    ("AWS Gallery: https://gallery.ecr.aws/", None),
                    ("GitHub GHCR: https://github.com/search (make sure to enable Packages filter)", None),
                    ("Official website of distribution", None),
                ]
            },
            {
                "title": "RECOMMENDED IMAGES",
                "intro": (
                    "This list provided just as reference and is not final. "
                    "Docker Hub and other container image registries provide "
                    "hundreds of builds of bare distributions as well as of "
                    "packaged applications."
                ),
                "bullets": [
                    ("alpine:latest", None),
                    ("archlinux/archlinux:latest", None),
                    ("danhunsaker/archlinuxarm:latest", None),
                    ("chimeralinux/chimera:latest", None),
                    ("debian:stable", None),
                    ("fedora:latest", None),
                    ("gentoo/stage3:latest", None),
                    ("manjarolinux/base:latest", None),
                    ("nixos/nix:latest", None),
                    ("opensuse/leap:latest", None),
                    ("opensuse/tumbleweed:latest", None),
                    ("rockylinux/rockylinux:latest", None),
                    ("aclemons/slackware:current", None),
                    ("termux/termux-docker:latest", None),
                    ("arfshl/trisquel:latest", None),
                    ("ubuntu:24.04", None),
                    ("ghcr.io/void-linux/void-musl:latest", None),
                ]
            },
        ],
    },

    "search": {
        "usage": "search [OPTIONS] QUERY",
        "aliases": ("se", "s"),
        "summary": (
            "Search Docker Hub for images matching QUERY. Equivalent "
            "to 'docker search'."
            "\n\n"
            "Results are printed as a table of repository name, "
            "description, star count, pull count and whether the image "
            "is an official one. Any listed name can be handed straight "
            f"to '{PROGRAM_NAME} install'."
            "\n\n"
            "Only Docker Hub is searchable. Searching is not part of "
            "the OCI distribution protocol, so custom registries "
            "(ghcr.io, gallery.ecr.aws, self-hosted ones) cannot be "
            "queried this way — browse their own web interface instead."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-l, --limit [N]",
             "Maximum number of results to show. Default: 25, "
             "maximum: 1000. Docker Hub serves 100 results per "
             "request, so a larger limit is collected page by page."),
            ("-q, --quiet",
             "Print only repository names, one per line, without the "
             "table. Suitable for piping into other commands."),
        ],
        "examples": [
            f"{PROGRAM_NAME} search ubuntu",
            f"{PROGRAM_NAME} search --limit 50 'linux distro'",
            f"{PROGRAM_NAME} search -q alpine | head -1 | "
                f"xargs {PROGRAM_NAME} install",
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "Only public repositories are searched, and "
                    "PD_DOCKER_AUTH is not sent: the Hub search "
                    "endpoint ignores credentials, so private images "
                    "never appear in results even when authentication "
                    "is configured. They can still be installed "
                    "directly by reference."
                    "\n\n"
                    "A result says nothing about which CPU "
                    "architectures an image was built for, nor whether "
                    "it holds a usable root filesystem. Both are only "
                    "known once the image is pulled."
                    "\n\n"
                    "Star and pull counts are Docker Hub's own "
                    "popularity figures, shown as reported."
                ),
            },
        ],
    },

    "list": {
        "usage": "list [OPTIONS]",
        "aliases": ("li", "ls"),
        "summary": "List installed proot containers or cached OCI images.",
        "options": [
            ("-h, --help", "Show this help."),
            ("-i, --image", "List cached OCI images instead of containers."),
            ("-q, --quiet", "Print only names, one per line."),
        ],
        "footer": [
            {
                "title": "CACHED IMAGES",
                "intro": (
                    "Images are cached per architecture, so the same "
                    "reference can be listed once per architecture it "
                    "was pulled or built for."
                    "\n\n"
                    "A reference marked with '*' is incomplete: some of "
                    "its layers are no longer in the cache, so "
                    "installing it needs network access again."
                    "\n\n"
                    f"Delete a single image with '{PROGRAM_NAME} remove "
                    f"--image REF' or the whole cache with "
                    f"'{PROGRAM_NAME} clear-cache'."
                ),
            },
        ],
    },

    "login": {
        "usage": "login [OPTIONS] CONTAINER [-- COMMAND]",
        "aliases": ("sh",),
        "summary": (
            "Start interactive shell configured for a given account "
            "configured in /etc/passwd. Alternatively user can specify "
            "a custom command to use instead of default shell after "
            "command line separator ('--')."
            + (
                "\n\n"
                "By default container is not isolated from the host file"
                "system. It is highly discouraged to run destructive commands "
                "unless isolated mode enabled."
                if IS_TERMUX else ""
            )
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-u, --user [USER]",
             "User identity to switch to instead of root. Accepted forms: "
             "'name' (username from /etc/passwd), "
             "'name:group' (username and group name from /etc/passwd and /etc/group), "
             "'uid' (numeric UID), "
             "'uid:gid' (numeric UID and GID)."),
            ("-P, --redirect-ports",
             "Replace privileged port bindings with higher port numbers "
              "(22 -> 2022, 80 -> 2080, etc). Port shift offset is "
              "hardcoded into proot executable itself and can't be "
              f"configured through {PROGRAM_NAME}."),
            *([("--isolated",
                "Enable Isolated Mode. No host file system bindings created "
                "unless using QEMU user mode emulation or user manually "
                "requested specific directories to be bound.")] if IS_TERMUX else []),
            *([("--minimal",
                "Enable Isolated Mode with bare minimum proot configuration. "
                "Only /dev, /proc and /sys are bound. All proot extensions "
                "except link2symlink are disabled. No /proc system data "
                "workarounds, no kernel release override. Specific features "
                "may only be enabled through command line options. Could show "
                "higher performance than in other modes.")] if IS_TERMUX else []),
            ("--shared-home",
             "Bind host home directory into the container."
             + (" Takes priority over Isolated Mode."
                " Already included in default mode." if IS_TERMUX else "")),
            ("--shared-tmp",
             "Bind host tmp directory to /tmp."
             + (" Takes priority over Isolated Mode."
                " Already included in default mode." if IS_TERMUX else "")),
            ("--shared-x11",
             "Bind host X11 socket directory to /tmp/.X11-unix."
             + (" Takes priority over Isolated Mode."
                " Inherited by --shared-tmp."
                " Already included in default mode." if IS_TERMUX else "")),
            ("-b, --bind [SRC:DEST]",
             "Custom filesystem binding. Can be specified multiple times."
             + (" Takes priority over Isolated Mode." if IS_TERMUX else "")),
            *([("--no-link2symlink",
                "Disable hardlink emulation by proot. Recommended only for "
                "devices with SELinux in permissive mode.")] if IS_TERMUX else []),
            *([("--no-sysvipc",
                "Disable System V IPC emulation by proot. Recommended only "
                "for devices where kernel has this feature enabled and "
                "SELinux set to permissive mode.")] if IS_TERMUX else []),
            *([("--no-kill-on-exit",
                "Hang indefinitely until all session processes exit.")] if IS_TERMUX else []),
            ("--emulator [FILE]",
             "Override the QEMU emulator binary for cross-arch "
             "execution. Only QEMU user mode and Blink emulators are "
             "supported. FILE must be executable."),
            ("--kernel [TEXT]",
             "Customize the kernel release string reported by uname."),
            ("--hostname [TEXT]", "Customize the system hostname."),
            ("-w, --work-dir [PATH]", "Set the initial working directory."),
            ("-e, --env VAR=VALUE",
             "Set an environment variable. Can be specified multiple "
             "times."),
            ("-d, --detach",
             "Start the session in the background and return immediately. "
             "Standard input and output are redirected to /dev/null. "
             f"The session is listed by '{PROGRAM_NAME} ps' and can be "
             "stopped with 'kill PID'."),
            ("--get-proot-cmd",
             "Print the fully assembled proot command line and exit "
             "without running it. The output is ready to copy and "
             "paste into a terminal. It is meant for inspection: it "
             "names the container's rootfs, which is resolved again "
             "every time the command is run, whereas a real session "
             "resolves the guest root against a directory this program "
             "opened and checked."),
        ],
        "footer": [
            *([{
                "title": "HOST BINDINGS",
                "intro": (
                    "Without --isolated, the following host paths "
                    "are bound inside the container:"
                ),
                "bullets": [
                    ("/apex", None),
                    ("/data/dalvik-cache", None),
                    (f"/data/data/{TERMUX_APP_PACKAGE}", None),
                    ("/linkerconfig/ld.config.txt", None),
                    ("/linkerconfig/com.android.art/ld.config.txt", None),
                    ("/mnt/sdcard", None),
                    ("/odm", None),
                    ("/product", None),
                    ("/sdcard", None),
                    ("/storage/emulated/0", None),
                    ("/storage/self/primary", None),
                    ("/system", None),
                    ("/system_ext", None),
                    ("/vendor", None),
                ],
            }] if IS_TERMUX else []),
            {
                "title": "NOTES",
                "intro": (
                    (
                        "If host utilities like termux-api do not work, "
                        "ensure that PATH includes Termux bin directory as "
                        "well as special environment variables such as "
                        "ANDROID_ART_ROOT, ANDROID_DATA, ANDROID_I18N_ROOT, "
                        "ANDROID_ROOT, ANDROID_TZDATA_ROOT, BOOTCLASSPATH, "
                        "EXTERNAL_STORAGE. Valid values can be retrieved "
                        "through Termux shell."
                        "\n\n"
                        "Host storage bindings such as /sdcard may be "
                        "disabled if Termux app does not have necessary "
                        "permissions."
                        "\n\n"
                        if IS_TERMUX else ""
                    ) +
                    f"{CANONICAL_PROGRAM_NAME} comes without any guarantee "
                    "that any user-selected distribution image will work "
                    "properly. Any kind of observed bugs could happen "
                    "either because of proot (third party dependency) "
                    "design flaws or fundamental incompatibility with "
                    "given container runtime. For example is not possible "
                    "to deliver access to restricted interfaces under "
                    "/dev, /proc and /sys required by udev; cgroups "
                    "or Linux namespaces required by bwrap."
                    "\n\n"
                    "Devices with ARMv9 CPUs require QEMU user mode "
                    "emulator to be able execute 32-bit programs because "
                    "this architecture no longer include necessary "
                    "instruction set."
                    "\n\n"
                    + _IDENTITY_NOTE
                ),
            },
        ],
    },

    "ps": {
        "usage": "ps [OPTIONS]",
        "summary": (
            "List active container sessions. Every running 'login' and "
            "'run' session is shown with its PID, container, session "
            "type, login user, uptime and the command being executed."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-q, --quiet",
             "Print only the PID of each active session, one per line. "),
        ]
    },

    "kill": {
        "usage": "kill [OPTIONS] (PID | CONTAINER | --all)",
        "summary": (
            f"Terminate {CANONICAL_PROGRAM_NAME} sessions by sending a given "
            "signal to their process tree. The scope of affected sessions "
            "determined by target type. Use PID to kill individual container "
            "session or a container name if need to stop all processes "
            "created within given container."
            "\n\n"
            "Default signal is TERM. The session is always torn down, "
            "escalating if the guest outlives the signal it was sent."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-s, --signal [SIGNAL]",
             "Signal to send to the guest processes instead of the "
             "default SIGTERM. Accepts a name (SIGTERM, KILL, HUP) or a "
             "number (15, 9, 1)."),
            ("--all", "Target all sessions system-wide."),
        ],
        "examples": [
            f"{PROGRAM_NAME} kill 12345",
            f"{PROGRAM_NAME} kill --signal KILL nextcloud",
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "PRoot itself ignores every signal but QUIT, KILL "
                    "and the job control ones, so TERM, INT or HUP "
                    "reach the guest processes only. When they do not "
                    "end the session, the container root is sent QUIT "
                    "(which makes proot kill every traced process) and "
                    "anything still left is sent KILL. Job control "
                    "signals (STOP, CONT, TSTP) and USR1/USR2 are "
                    "delivered as asked and never escalated."
                ),
            },
        ],
    },

    "remove": {
        "usage": "remove [OPTIONS] CONTAINER|IMAGE",
        "aliases": ("rm",),
        "summary": (
            "Permanently delete the specified proot container or "
            "cached OCI image. No confirmation is requested, be careful."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-i, --image",
             "Delete a cached OCI image instead of a container. The "
             "image selected by reference or id, both can be obtained by "
             f"command '{PROGRAM_NAME} list --image'."),
            ("-a, --architecture [ARCH]",
             "Delete only image built for ARCH. Requires --image option."),
            ("-v, --verbose", "Log each deleted file."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} remove ubuntu",
            f"{PROGRAM_NAME} remove --image ubuntu:24.04",
            f"{PROGRAM_NAME} rm -i -a aarch64 myapp:latest",
        ],
        "footer": [
            {
                "title": "IMAGE LAYERS",
                "intro": (
                    "Removing an image also deletes the layers no other "
                    "cached image uses. While another "
                    f"{PROGRAM_NAME} command uses the cache (a build may "
                    "need them), they stay on disk; the image is gone "
                    "all the same, and the first command to find the "
                    "cache free deletes them."
                ),
            },
        ],
    },

    "rename": {
        "usage": "rename OLDNAME NEWNAME",
        "summary": "Rename the installed proot container.",
        "options": [
            ("-h, --help", "Show this help."),
            ("-q, --quiet", "Suppress non-error output."),
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "Renaming updates all proot link2symlink "
                    "entries inside the container, which may take a "
                    "while for large rootfs trees. For data integrity "
                    "reasons user may not terminate process by CTRL-C."
                ),
            },
        ],
    },

    "reset": {
        "usage": "reset CONTAINER",
        "summary": (
            "Rebuild the specified container from scratch using the "
            "stored Docker image manifest. All current data inside "
            "the container will be lost."
            "\n\n"
            "If the image is not available, the container is not "
            "changed. Otherwise the old container is removed before the "
            "new one is written. If the reset fails after that, it tells "
            "you how to install the container again."
            "\n\n"
            "A container installed from an archive cannot be reset, "
            "because custom rootfs archives cannot be discovered. Remove "
            "the container and install the archive again."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-q, --quiet", "Suppress non-error output."),
        ],
    },

    "restore": {
        "usage": "restore [OPTIONS] [BACKUP_FILE]",
        "summary": (
            "Restore container from a backup archive. When backup file "
            "is not specified, archive data is read from stdin."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-v, --verbose", "Log each extracted file."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "Compression is detected automatically from the "
                    "file header. Supported: gzip, bzip2, xz, "
                    "zstd (needs Python 3.14+), uncompressed tar. "
                    "Applies to both file and stdin input."
                    "\n\n"
                    "Only one container is restored per archive. An "
                    "archive holding more than one container, or no "
                    "container rootfs at all, is rejected."
                ),
            },
        ],
    },

    "run": {
        "usage": "run [OPTIONS] CONTAINER [-- ARG ...]",
        "summary": (
            "Run the Entrypoint and/or Cmd defined in the "
            "container's Docker image manifest. Arguments given "
            "after '--' are appended to Entrypoint (replacing the "
            "image-defined Cmd). If neither Entrypoint nor Cmd is "
            "defined and no arguments are given, an error is "
            "reported."
            "\n\n"
            "Primarily intended to be used with server images."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-u, --user [USER]",
             "User identity to switch to instead of root. Accepted forms: "
             "'name' (username from /etc/passwd), "
             "'name:group' (username and group name from /etc/passwd and /etc/group), "
             "'uid' (numeric UID), "
             "'uid:gid' (numeric UID and GID)."),
            ("-P, --redirect-ports",
             "Replace privileged port bindings with higher port numbers "
              "(22 -> 2022, 80 -> 2080, etc). Port shift offset is "
              "hardcoded into proot executable itself and can't be "
              f"configured through {PROGRAM_NAME}."),
            *([("--isolated",
                "Enable Isolated Mode. No host file system bindings created "
                "unless using QEMU user mode emulation or user manually "
                "requested specific directories to be bound.")] if IS_TERMUX else []),
            *([("--minimal",
                "Enable Isolated Mode with bare minimum proot configuration. "
                "Only /dev, /proc and /sys are bound. All proot extensions "
                "except link2symlink are disabled. No /proc system data "
                "workarounds, no kernel release override. Specific features "
                "may only be enabled through command line options. Could show "
                "higher performance than in other modes.")] if IS_TERMUX else []),
            ("--shared-home",
             "Bind host home directory into the container."
             + (" Takes priority over Isolated Mode."
                " Already included in default mode." if IS_TERMUX else "")),
            ("--shared-tmp",
             "Bind host tmp directory to /tmp."
             + (" Takes priority over Isolated Mode."
                " Already included in default mode." if IS_TERMUX else "")),
            ("--shared-x11",
             "Bind host X11 socket directory to /tmp/.X11-unix."
             + (" Takes priority over Isolated Mode."
                " Inherited by --shared-tmp."
                " Already included in default mode." if IS_TERMUX else "")),
            ("-b, --bind [SRC:DEST]",
             "Custom filesystem binding. Can be specified multiple times."
             + (" Takes priority over Isolated Mode." if IS_TERMUX else "")),
            *([("--no-link2symlink",
                "Disable hardlink emulation by proot. Recommended only for "
                "devices with SELinux in permissive mode.")] if IS_TERMUX else []),
            *([("--no-sysvipc",
                "Disable System V IPC emulation by proot. Recommended only "
                "for devices where kernel has this feature enabled and "
                "SELinux set to permissive mode.")] if IS_TERMUX else []),
            *([("--no-kill-on-exit",
                "Hang indefinitely until all session processes exit.")] if IS_TERMUX else []),
            ("--emulator [FILE]",
             "Override the QEMU emulator binary for cross-arch "
             "execution. Only QEMU user mode and Blink emulators are "
             "supported. FILE must be executable."),
            ("--kernel [TEXT]",
             "Customize the kernel release string reported by uname."),
            ("--hostname [TEXT]", "Customize the system hostname."),
            ("-w, --work-dir [PATH]", "Set the initial working directory."),
            ("-e, --env VAR=VALUE",
             "Set an environment variable. Can be specified multiple "
             "times."),
            ("-d, --detach",
             "Start the session in the background and return immediately. "
             "Standard input and output are redirected to /dev/null. "
             f"The session is listed by '{PROGRAM_NAME} ps' and can be "
             "stopped with 'kill PID'."),
            ("--get-proot-cmd",
             "Print the fully assembled proot command line and exit "
             "without running it. The output is ready to copy and "
             "paste into a terminal. It is meant for inspection: it "
             "names the container's rootfs, which is resolved again "
             "every time the command is run, whereas a real session "
             "resolves the guest root against a directory this program "
             "opened and checked."),
        ],
        "examples": [
            f"{PROGRAM_NAME} run nextcloud --redirect-ports",
            f"{PROGRAM_NAME} run nextcloud --detach",
            f"{PROGRAM_NAME} run ubuntu --isolated -- /bin/echo hi",
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    f"{CANONICAL_PROGRAM_NAME} comes without any guarantee "
                    "that any user-selected distribution image will work "
                    "properly. Any kind of observed bugs could happen "
                    "either because of proot (third party dependency) "
                    "design flaws or fundamental incompatibility with "
                    "given container runtime. For example is not possible "
                    "to deliver access to restricted interfaces under "
                    "/dev, /proc and /sys required by udev; cgroups "
                    "or Linux namespaces required by bwrap."
                    "\n\n"
                    "Devices with ARMv9 CPUs require QEMU user mode "
                    "emulator to be able execute 32-bit programs because "
                    "this architecture no longer include necessary "
                    "instruction set."
                    "\n\n"
                    + _IDENTITY_NOTE
                ),
            },
        ],
    },

    "sync": {
        "usage": "sync [OPTIONS] [DIST:]SRC [DIST:]DEST",
        "summary": (
            "Efficiently synchronize directory between host and container "
            "by copying only modified files and deleting those which "
            "absent in the source. Files compared by size and modification "
            "timestamp, however it is possible to use more strict "
            "verification by checksum."
            "\n\n"
            "Both source and destination may be a local path or a "
            "'container:path' reference."
        ),
        "options": [
            ("-h, --help", "Show this help."),
            ("-c, --checksum",
             "Compare files by size and CRC32 checksum instead of "
             "size and modification time. Slower but with high precision."),
            ("-d, --delete",
             "After syncing, remove destination files and "
             "directories that have no counterpart in the source. "
             "Requires a directory as the source."),
            ("-v, --verbose", "Log each synced or deleted entry."),
            ("-q, --quiet",
             "Suppress non-error output. Mutually exclusive "
             "with --verbose."),
        ],
        "examples": [
            f"{PROGRAM_NAME} sync ./dotfiles/ ubuntu:/root/",
            f"{PROGRAM_NAME} sync --delete ./app/ ubuntu:/opt/app/"
        ],
        "footer": [
            {
                "title": "NOTES",
                "intro": (
                    "Hard links become independent copies, so a tree "
                    "that shares content between names grows on the "
                    "way over. Special files (devices, FIFOs, sockets) "
                    "are skipped, and ownership is never changed. "
                    "An entry that cannot be read or written is "
                    "reported and stepped over; the exit status is "
                    "non-zero when any were. '--checksum' compares a "
                    "CRC32, which detects changed content but is not "
                    "an integrity check."
                ),
            },
        ],
    },
}


# Top-level command table for the no-args help screen.
TOP_COMMANDS = [
    ("help", "Show this help."),
    ("search", "Search images on Docker Hub."),
    ("install", "Install distribution from OCI image or rootfs archive."),
    ("list", "List created containers or cached images."),
    ("login", "Start interactive shell inside a container."),
    ("run", "Run container entrypoint in server or distroless images."),
    ("ps", "List active container sessions."),
    ("kill", "Stop active container sessions."),
    ("remove", "Delete a container or a cached image.", "Destroys data!"),
    ("rename", "Rename a container."),
    ("reset", "Reinstall a container from scratch.", "Destroys data!"),
    ("backup", "Save container as a TAR archive."),
    ("restore", "Restore container from a TAR archive.", "Destroys data!"),
    ("clear-cache", "Delete cached downloads."),
    ("copy", "Copy files from/to container."),
    ("sync", "Sync files from/to container."),
    ("build", "Build an OCI image from a Dockerfile."),
    ("push", "Push a locally built image to a registry."),
]
