# A registry that has its /v2/ probe answered by someone else's registry.
#
# The probe follows redirects, and the challenge that answers it says where
# to get a token. A registry could redirect the probe to another one -- say
# Docker Hub -- and the client then took that one's challenge, traded the
# user's credentials for a token of that one's, and sent the token with the
# manifest request: to the registry that had redirected the probe. It got a
# token for a repository of its choosing on a registry it does not run, with
# whatever the user's account may do there; `pull,push` when pushing.
#
# A token now belongs to the host whose challenge asked for it, and only
# that host is sent it (transport.DelegatedAuth).
#
# The attacker is FakeRegistry's front end with front_redirects="probe": it
# redirects /v2/ to the victim and answers everything else itself.

import hashlib

import pytest

from _builders import pull_image_into
from _registry import CA_FILE, FakeRegistry, basic
from proot_distro.arch import get_device_cpu_arch
from proot_distro.helpers.docker import transport
from proot_distro.helpers.docker.cache import save_manifest_cache
from proot_distro.helpers.docker.media import (
    OCI_CONFIG_MEDIA, OCI_LAYER_MEDIA, OCI_MANIFEST_MEDIA, canonical_json,
)
from proot_distro.operations.push import _push_registry_image

FILES = [{"name": "etc/motd", "type": "file", "data": b"private bits\n"}]


@pytest.fixture
def victim(monkeypatch):
    """A private registry, and an attacker's name redirecting to it."""
    monkeypatch.setenv("no_proxy", "*")
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    # The shared openers read the trust store when they are made.
    monkeypatch.setattr(transport, "_verified_opener",
                        transport._build_opener(False))
    monkeypatch.setattr(transport, "_insecure_opener", None)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    reg = FakeRegistry(front=True)
    reg.front_redirects = "probe"
    reg.add_image("team/private", "1", FILES, {"os": "linux", "config": {}})
    yield reg
    reg.close()


def _assert_attacker_saw_no_credential(reg):
    seen = reg.seen("front")
    # The probe and at least one request the token used to come with.
    assert len(seen) >= 2 and seen[0].path == "/v2/"
    assert [s.authorization for s in seen] == [""] * len(seen)
    # There was a token to steal: the victim's service issued one.
    assert any("team/private" in scope for scope in reg.token_scopes())
    assert basic("alice", "s3cret") in {
        s.authorization for s in reg.seen("auth")}


def test_a_pull_token_does_not_reach_the_registry_that_redirected(
        victim, tmp_path):
    root = tmp_path / "rootfs"
    root.mkdir()
    with pytest.raises(RuntimeError, match="does not exist"):
        pull_image_into(f"{victim.host('front')}/team/private:1", str(root),
                        "x86_64")
    _assert_attacker_saw_no_credential(victim)


def test_a_push_token_does_not_reach_the_registry_that_redirected(
        victim, builders):
    arch = get_device_cpu_arch()
    ref = f"{victim.host('front')}/team/private:2"
    digest, size, diff_id = builders.seed_cached_layer(FILES)
    config = {"os": "linux", "rootfs": {"type": "layers",
                                        "diff_ids": [diff_id]}}
    config_bytes = canonical_json(config)
    save_manifest_cache(ref, arch, {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST_MEDIA,
        "config": {
            "mediaType": OCI_CONFIG_MEDIA, "size": len(config_bytes),
            "digest": "sha256:" + hashlib.sha256(config_bytes).hexdigest()},
        "layers": [{"mediaType": OCI_LAYER_MEDIA, "size": size,
                    "digest": digest}],
    }, "team/private", config)
    with pytest.raises(OSError):
        _push_registry_image(ref, arch)
    _assert_attacker_saw_no_credential(victim)
    assert ("team/private", "2") not in victim.manifests
