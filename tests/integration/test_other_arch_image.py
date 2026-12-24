# An image published for one CPU only, without a multi-arch index, asked
# for on another. The index is where a pull picks an architecture and
# where it fails for one that is not offered; an image without it was
# installed whatever its CPU, and nothing said so. It still is installed,
# with a warning now: out of the registry, out of the cache, by `reset`,
# and as a base or a COPY source of a build. Every pull here goes to
# tests/_registry.py's FakeRegistry, with nothing in between mocked.

import json
import os

import pytest

from _registry import CA_FILE, FakeRegistry, canonical, sha256
from proot_distro.api import EventKind, ProotDistro
from proot_distro.arch import get_device_cpu_arch
from proot_distro.cli import main
from proot_distro.constants import PROGRAM_NAME
from proot_distro.helpers.docker import transport
from proot_distro.helpers.docker.media import OCI_INDEX_MEDIA
from proot_distro.helpers.docker.refs import ARCH_TO_DOCKER
from proot_distro.paths import container_manifest, container_rootfs

ARCH = get_device_cpu_arch()
OTHER_ARCH = "aarch64" if ARCH != "aarch64" else "x86_64"
FILES = [{"name": "etc/motd", "type": "file", "data": b"hello\n"}]

pytestmark = pytest.mark.skipif(
    ARCH not in ARCH_TO_DOCKER, reason="no Docker name for this CPU")


def _config(arch):
    return {"os": "linux", "architecture": ARCH_TO_DOCKER[arch][0],
            "config": {}}


@pytest.fixture
def cli(monkeypatch, capsys):
    """Run a command line that has to succeed; return its stderr."""
    monkeypatch.setattr("shutil.which", lambda *_a, **_k: "/bin/true")

    def run(*arguments):
        monkeypatch.setattr("sys.argv", [PROGRAM_NAME, *arguments])
        capsys.readouterr()
        try:
            main()
        except SystemExit as exc:
            assert not exc.code, capsys.readouterr().err
        return capsys.readouterr().err
    return run


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    # Made at import with the trust store of that time (Python 3.12+).
    monkeypatch.setattr(transport, "_verified_opener",
                        transport._build_opener(False))
    reg = FakeRegistry()
    reg.public.update(("team/other", "team/native", "team/multi"))
    reg.add_image("team/other", "1", FILES, _config(OTHER_ARCH))
    reg.add_image("team/native", "1", FILES, _config(ARCH))
    yield reg
    reg.close()


@pytest.fixture
def other(registry):
    """The image that exists for OTHER_ARCH alone."""
    return f"{registry.host()}/team/other:1"


def _warned(ref):
    return f"image '{ref}' is for {OTHER_ARCH}, not for {ARCH}."


def _motd(name):
    with open(os.path.join(container_rootfs(name), "etc", "motd"),
              "rb") as fh:
        return fh.read()


def test_it_is_installed_with_a_warning_fresh_and_cached(cli, registry,
                                                         other):
    fetched = cli("install", "--name", "one", other)
    assert fetched.count(_warned(other)) == 1
    # Said while there is still a download to call off.
    assert fetched.index("is for ") < fetched.index("Downloading layer")
    assert _motd("one") == b"hello\n"

    asked = len(registry.seen())
    cached = cli("install", "--name", "two", other)
    assert cached.count("is for ") == 1
    assert len(registry.seen()) == asked
    assert _motd("two") == b"hello\n"


def test_reset_warns_once(cli, other):
    cli("install", "--name", "box", other)
    assert cli("reset", "box").count("is for ") == 1
    assert _motd("box") == b"hello\n"


def test_no_warning_when_it_was_asked_for(cli, registry, other):
    assert "is for " not in cli(
        "install", "--name", "box", "--architecture", OTHER_ARCH, other)
    with open(container_manifest("box")) as fh:
        assert json.load(fh)["arch"] == OTHER_ARCH
    assert "is for " not in cli(
        "install", "--name", "own", f"{registry.host()}/team/native:1")


def test_no_warning_for_the_match_out_of_an_index(cli, registry):
    entries = []
    for arch in (OTHER_ARCH, ARCH):
        docker_arch, variant = ARCH_TO_DOCKER[arch]
        platform = {"os": "linux", "architecture": docker_arch}
        if variant:
            platform["variant"] = variant
        image = registry.add_image("team/multi", arch, FILES, _config(arch))
        body = canonical(image["manifest"])
        entries.append({"mediaType": image["manifest"]["mediaType"],
                        "digest": sha256(body), "size": len(body),
                        "platform": platform})
    index = canonical({"schemaVersion": 2, "mediaType": OCI_INDEX_MEDIA,
                       "manifests": entries})
    registry.manifests[("team/multi", "1")] = (index, OCI_INDEX_MEDIA)
    assert "is for " not in cli(
        "install", "--name", "box", f"{registry.host()}/team/multi:1")


@pytest.mark.parametrize("dockerfile", [
    "FROM {other}\nCOPY note /note\n",
    "FROM scratch\nCOPY --from={other} /etc/motd /motd\n",
])
def test_a_build_warns_and_goes_on(cli, other, tmp_path, dockerfile):
    (tmp_path / "Dockerfile").write_text(dockerfile.format(other=other))
    (tmp_path / "note").write_text("x")
    err = cli("build", "-t", "out:1", str(tmp_path))
    assert err.count(_warned(other)) == 1


def test_the_api_gets_a_warning_event(registry, other):
    events = []
    ProotDistro(event_handler=events.append).install(other, name="box")
    warnings = [e.message for e in events if e.kind is EventKind.WARNING]
    assert len(warnings) == 1
    assert _warned(other) in warnings[0]


def test_an_architecture_of_any_size_or_content_stays_one_line(
        cli, registry, other):
    # The name comes out of the image's config, which is the publisher's
    # text: it may neither drive the terminal nor bury the message.
    config = dict(_config(ARCH), architecture="\x1b[2Jx\n" + "A" * 100_000)
    registry.add_image("team/other", "1", FILES, config)
    err = cli("install", "--name", "box", other)
    line, = [ln for ln in err.splitlines() if "is for " in ln]
    assert "\x1b[2J" not in err
    assert "is for \\e[2Jx\\nAAA" in line
    assert f"A, not for {ARCH}." in line
    assert len(line) < 400
