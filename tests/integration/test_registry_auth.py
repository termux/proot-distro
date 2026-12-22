# The pull and push pipelines end to end against a registry that wants
# authentication: tests/_registry.py's FakeRegistry, served over TLS from
# 127.0.0.1, with nothing in between mocked. The /v2/ probe, the Bearer
# challenge, the token exchange carrying PD_DOCKER_AUTH as Basic
# credentials, the Bearer token on every registry request, blob GETs
# redirected to a storage origin that refuses credentials, and the
# refusal each step can end in.
#
# A registry may also check passwords itself (a Basic challenge, no token
# service): PD_DOCKER_AUTH then goes to the registry as it is, and still
# nowhere else.
#
# PD_DOCKER_AUTH is checked before it is used, the way `docker login`
# checks it: the token service is asked for no scope at all, or a
# registry that checks passwords itself is asked at /v2/. Wrong
# credentials end the pull or push right there, saying they are wrong,
# before any image is asked for or any blob uploaded.
#
# Beyond whether the pull or push worked, every test checks who saw which
# credential (_assert_credentials_in_place): the password only ever goes
# to the token service -- or to a registry that asked for it itself --
# and the token only ever to the registry.

import hashlib
import os
import urllib.error
import threading
from types import SimpleNamespace

import pytest

from _builders import pull_image_into
from _registry import CA_FILE, FakeRegistry, basic
from proot_distro import constants
from proot_distro.api import (
    AuthenticationError, EventKind, InvalidArgumentError, ProotDistro,
    PushResult, OperationCancelledError, RegistryCredentials,
)
from proot_distro.arch import get_device_cpu_arch
from proot_distro.commands.build import command_build
from proot_distro.commands.install import command_install
from proot_distro.commands.push import command_push
from proot_distro.helpers.docker import transport
from proot_distro.helpers.docker.transport import (
    auth_denied_msg, credentials_rejected_msg,
)
from proot_distro.helpers.docker.cache import save_manifest_cache
from proot_distro.helpers.docker.media import (
    OCI_CONFIG_MEDIA, OCI_LAYER_MEDIA, OCI_MANIFEST_MEDIA, canonical_json,
)
from proot_distro.operations.push import _push_registry_image
from proot_distro.paths import container_dir, container_rootfs

ALICE = basic("alice", "s3cret")
FILES = [{"name": "etc/motd", "type": "file", "data": b"private bits\n"}]
CONFIG = {"os": "linux", "config": {"Env": ["FROM_THE_IMAGE=1"]}}


@pytest.fixture
def no_proxy(monkeypatch):
    # The openers are built at import with whatever proxy the environment
    # names; one must not stand between the client and 127.0.0.1.
    monkeypatch.setenv("no_proxy", "*")


def _rebuild_openers(monkeypatch):
    # Since Python 3.12 an HTTPSHandler makes its default context when the
    # handler is made -- at import, for the transport's shared openers --
    # and the trust store SSL_CERT_FILE names is read then. They are made
    # again here, the way the module makes them, under the environment
    # the test has set.
    monkeypatch.setattr(transport, "_verified_opener",
                        transport._build_opener(False))
    monkeypatch.setattr(transport, "_insecure_opener", None)


@pytest.fixture
def registry(no_proxy, monkeypatch):
    """A TLS registry whose certificate the client trusts."""
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    _rebuild_openers(monkeypatch)
    reg = FakeRegistry()
    yield reg
    reg.close()


@pytest.fixture
def basic_registry(no_proxy, monkeypatch):
    """A trusted TLS registry that checks passwords itself (Basic)."""
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    _rebuild_openers(monkeypatch)
    reg = FakeRegistry(scheme="basic")
    yield reg
    reg.close()


@pytest.fixture(params=["bearer", "basic"])
def any_registry(request):
    """The trusted TLS registry, with a token service or checking itself."""
    return request.getfixturevalue(
        "registry" if request.param == "bearer" else "basic_registry")


@pytest.fixture(params=["bearer", "basic"])
def untrusted_registry(request, no_proxy, monkeypatch):
    """A TLS registry whose certificate is signed by nobody it trusts."""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    _rebuild_openers(monkeypatch)
    reg = FakeRegistry(scheme=request.param)
    yield reg
    reg.close()


@pytest.fixture(params=["bearer", "basic"])
def http_registry(request, no_proxy):
    """A registry -- token service and storage too -- on plain HTTP."""
    reg = FakeRegistry(tls=False, scheme=request.param)
    yield reg
    reg.close()


@pytest.fixture
def as_docker_hub(monkeypatch):
    """Make *reg* answer for Docker Hub and its token service."""
    def point(reg):
        monkeypatch.setattr(transport, "REGISTRY_URL", reg.url("registry"))
        monkeypatch.setattr(transport, "AUTH_URL", reg.url("auth") + "/token")
    return point


def _assert_credentials_in_place(reg, password=ALICE):
    """The password reached the token service only, the token the registry.

    *password* is what the client authenticated with: ALICE, or '' for an
    anonymous one. The /v2/ probe goes bare. On a Bearer registry every
    other registry request carries a token the service issued, and only
    the token service sees the password; on a Basic one the registry
    gets the password itself and there is no token service to see it.
    Storage gets nothing, either way.

    The first request a password goes out on is its check -- the token
    service asked for no scope, or a Basic registry's /v2/ -- and an
    anonymous client has nothing to check.
    """
    tokens = reg.issued()
    for seen in reg.seen():
        if seen.role == "auth":
            assert reg.scheme == "bearer", seen
            assert seen.authorization == password, seen
        elif seen.role == "registry" and seen.path == "/v2/" \
                and reg.scheme == "bearer":
            assert seen.authorization == "", seen
        elif seen.role == "registry" and reg.scheme == "basic":
            assert seen.authorization in ("", password), seen
            if seen.path != "/v2/":
                assert seen.authorization == password, seen
        elif seen.role == "registry":
            assert seen.authorization in tokens, seen
        else:
            assert seen.authorization == "", seen
    if not password:
        assert "" not in reg.token_scopes()
        return
    first = next((s for s in reg.seen() if s.authorization == password),
                 None)
    if first is None:
        return
    if reg.scheme == "bearer":
        assert first.role == "auth" and "scope=" not in first.path, first
    else:
        assert (first.role, first.method, first.path) == (
            "registry", "GET", "/v2/"), first


def _rootfs(tmp_path):
    root = tmp_path / "rootfs"
    root.mkdir()
    return root


def _built(builders, ref, arch, repo):
    """Leave *ref* in the caches the way `build` does."""
    digest, size, diff_id = builders.seed_cached_layer(FILES)
    config = dict(CONFIG, rootfs={"type": "layers", "diff_ids": [diff_id]})
    config_bytes = canonical_json(config)
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST_MEDIA,
        "config": {"mediaType": OCI_CONFIG_MEDIA, "size": len(config_bytes),
                   "digest": _sha256(config_bytes)},
        "layers": [{"mediaType": OCI_LAYER_MEDIA, "size": size,
                    "digest": digest}],
    }
    save_manifest_cache(ref, arch, manifest, repo, config)
    return manifest


def _sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _empty_caches():
    for d in (constants.MANIFEST_CACHE_DIR, constants.LAYER_CACHE_DIR):
        for name in os.listdir(d):
            os.remove(os.path.join(d, name))


def _push_args(ref, **over):
    return SimpleNamespace(**dict(
        image_ref=ref, override_arch=None, quiet=True, allow_insecure=False,
        **over))


# ----- pull ----------------------------------------------------------------

@pytest.mark.parametrize("keys", [
    ("token", "access_token"),      # what most token services send
    ("token",),
    ("access_token",),              # the OAuth2 name alone
])
def test_a_private_image_is_pulled_with_credentials(
        registry, monkeypatch, tmp_path, keys):
    registry.grant_keys = keys
    registry.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    meta = pull_image_into(f"{registry.host()}/team/private:1", str(root),
                           "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    # The config comes through the same redirect as the layer, and a
    # config that cannot be fetched is quietly {} for a tag -- so this is
    # what shows the token, and the stripping, worked for it too.
    assert meta["image_config"]["config"]["Env"] == ["FROM_THE_IMAGE=1"]
    # The check, asking for nothing, then the token for the image.
    assert registry.token_scopes() == ["", "repository:team/private:pull"]
    assert len(registry.seen("cdn")) == 2           # config and layer
    _assert_credentials_in_place(registry)


def test_api_installs_private_image_with_explicit_credentials(
        registry, monkeypatch):
    registry.add_image("team/api-private", "1", FILES, CONFIG)
    # API credentials are operation-scoped and must win over an ambient CLI
    # variable that the embedding application happened to inherit.
    monkeypatch.setenv("PD_DOCKER_AUTH", "ambient:wrong")

    result = ProotDistro(credentials=RegistryCredentials(
        "alice", "s3cret"
    )).install(
        f"{registry.host()}/team/api-private:1", name="api-private"
    )

    assert result.name == "api-private"
    assert open(os.path.join(
        constants.CONTAINERS_DIR, "api-private", "rootfs", "etc", "motd"
    ), "rb").read() == b"private bits\n"
    _assert_credentials_in_place(registry)


def test_api_reports_rejected_credentials_without_revealing_secret(registry):
    registry.add_image("team/api-refused", "1", FILES, CONFIG)
    secret = "definitely-wrong-secret"

    with pytest.raises(AuthenticationError) as exc:
        ProotDistro(credentials=RegistryCredentials(
            "alice", secret
        )).install(
            f"{registry.host()}/team/api-refused:1", name="api-refused"
        )

    assert exc.value.operation == "install"
    assert "credentials" in str(exc.value).lower()
    assert secret not in str(exc.value)
    assert "PD_DOCKER_AUTH" not in str(exc.value)


def test_api_refusal_advice_names_api_credentials(registry, monkeypatch):
    # The API ignores PD_DOCKER_AUTH; its advice must not send the caller
    # to set it -- even when the embedding process happens to have it.
    registry.add_image("team/api-anonymous", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")

    with pytest.raises(AuthenticationError) as exc:
        ProotDistro().install(
            f"{registry.host()}/team/api-anonymous:1", name="api-anonymous"
        )

    assert "PD_DOCKER_AUTH" not in str(exc.value)
    assert "RegistryCredentials" in str(exc.value)
    assert not any(seen.authorization for seen in registry.seen("auth"))


def test_api_build_pulls_private_base_with_explicit_credentials(
        registry, tmp_path):
    registry.add_image("team/api-base", "1", FILES, CONFIG)
    context = tmp_path / "api-private-build"
    context.mkdir()
    (context / "Dockerfile").write_text(
        f"FROM {registry.host()}/team/api-base:1\n"
        'CMD ["/bin/sh"]\n'
    )

    # A Dockerfile chooses its registries, so build credentials name theirs.
    with pytest.raises(InvalidArgumentError):
        ProotDistro(credentials=RegistryCredentials(
            "alice", "s3cret"
        )).build(context, tags=["api-private-build:1"])
    assert registry.seen() == []

    result = ProotDistro(credentials=RegistryCredentials(
        "alice", "s3cret", registry=registry.host()
    )).build(context, tags=["api-private-build:1"])

    assert [image.reference for image in result.images] == [
        "api-private-build:1"
    ]
    assert registry.token_scopes() == [
        "", "repository:team/api-base:pull",
    ]
    _assert_credentials_in_place(registry)


def test_api_build_provider_authenticates_multiple_registries(
        registry, tmp_path):
    second = FakeRegistry()
    second.users = {"bob": "other-secret"}
    try:
        registry.add_image("team/first", "1", FILES, CONFIG)
        second.add_image("team/second", "1", FILES, CONFIG)
        context = tmp_path / "multi-registry-build"
        context.mkdir()
        (context / "Dockerfile").write_text(
            f"FROM {registry.host()}/team/first:1 AS first\n"
            f"FROM {second.host()}/team/second:1\n"
            "COPY --from=first /etc/motd /first-motd\n"
        )
        requests = []
        events = []
        caller_thread = threading.get_ident()

        def credentials_for(request):
            requests.append((request, threading.get_ident()))
            if request.registry == registry.host():
                return RegistryCredentials("alice", "s3cret")
            if request.registry == second.host():
                return RegistryCredentials("bob", "other-secret")
            return None

        def record_event(event):
            events.append((event, threading.get_ident()))

        result = ProotDistro(
            credential_provider=credentials_for,
            event_handler=record_event,
        ).build(context, tags=["multi-registry-api:1"])

        assert [image.reference for image in result.images] == [
            "multi-registry-api:1"
        ]
        assert {(request.registry, request.repository) for request, _ in requests} == {
            (registry.host(), "team/first"),
            (second.host(), "team/second"),
        }
        assert all(thread_id == caller_thread for _, thread_id in requests)
        assert events
        assert all(thread_id == caller_thread for _, thread_id in events)
        _assert_credentials_in_place(registry)
        _assert_credentials_in_place(second, basic("bob", "other-secret"))
    finally:
        second.close()


def test_slow_credential_provider_delays_and_then_completes_build(
        registry, tmp_path):
    registry.add_image("team/slow-provider", "1", FILES, CONFIG)
    context = tmp_path / "slow-provider-build"
    context.mkdir()
    (context / "Dockerfile").write_text(
        f"FROM {registry.host()}/team/slow-provider:1\n"
    )
    entered = threading.Event()
    release = threading.Event()
    state = {}

    def credentials_for(_request):
        entered.set()
        assert release.wait(10)
        return RegistryCredentials("alice", "s3cret")

    def build():
        try:
            state["result"] = ProotDistro(
                credential_provider=credentials_for
            ).build(context, tags=["slow-provider-api:1"])
        except BaseException as exc:
            state["error"] = exc

    caller = threading.Thread(target=build)
    caller.start()
    try:
        assert entered.wait(5)
        assert caller.is_alive()
        assert "result" not in state
    finally:
        release.set()
    caller.join(20)

    assert not caller.is_alive()
    assert "error" not in state
    assert [image.reference for image in state["result"].images] == [
        "slow-provider-api:1"
    ]
    _assert_credentials_in_place(registry)


def test_build_cancellation_during_credential_request(registry, tmp_path):
    registry.add_image("team/cancel-build", "1", FILES, CONFIG)
    context = tmp_path / "cancel-provider-build"
    context.mkdir()
    (context / "Dockerfile").write_text(
        f"FROM {registry.host()}/team/cancel-build:1\n"
    )
    cancelled = threading.Event()

    def credentials_for(_request):
        cancelled.set()
        return RegistryCredentials("alice", "s3cret")

    with pytest.raises(OperationCancelledError) as exc:
        ProotDistro(credential_provider=credentials_for).build(
            context, tags=["cancel-provider:1"],
            cancel_event=cancelled,
        )

    assert exc.value.operation == "build"


def test_api_build_provider_exception_propagates_to_caller(registry, tmp_path):
    registry.add_image("team/provider-error", "1", FILES, CONFIG)
    context = tmp_path / "provider-error-build"
    context.mkdir()
    (context / "Dockerfile").write_text(
        f"FROM {registry.host()}/team/provider-error:1\n"
    )
    expected = LookupError("credential store unavailable")

    def fail(_request):
        raise expected

    with pytest.raises(LookupError) as exc:
        ProotDistro(credential_provider=fail).build(
            context, tags=["provider-error-api:1"]
        )

    assert exc.value is expected


def test_a_private_image_without_credentials_is_refused(registry, capsys):
    registry.add_image("team/private", "1", FILES, CONFIG)
    with pytest.raises(SystemExit) as exc:
        command_install(SimpleNamespace(
            image_ref=f"{registry.host()}/team/private:1",
            custom_container_name="box", override_arch=None))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "does not exist or is a private image" in err
    assert "PD_DOCKER_AUTH" in err
    assert not os.path.lexists(container_dir("box"))
    # Asked anonymously, got a token granting nothing, and was refused
    # the manifest with it.
    assert registry.token_scopes() == ["repository:team/private:pull"]
    assert registry.seen("cdn") == []
    _assert_credentials_in_place(registry, password="")


def test_a_wrong_password_is_refused_before_the_registry_is_asked(
        registry, monkeypatch, tmp_path):
    registry.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    root = _rootfs(tmp_path)
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{registry.host()}/team/private:1", str(root),
                        "x86_64")
    # Said to be the credentials, not access to the image -- which is
    # what it used to say, leaving the user to guess which.
    assert str(exc.value) == credentials_rejected_msg(registry.host(), 401)
    assert "wrong" not in str(exc.value)    # the password is not printed
    assert os.listdir(root) == []
    # The check was refused, and nothing was asked after it.
    assert registry.token_scopes() == [""]
    assert [s.path for s in registry.seen("registry")] == ["/v2/"]
    assert registry.issued() == set()
    _assert_credentials_in_place(registry, password=basic("alice", "wrong"))


def test_a_public_image_is_pulled_anonymously(registry, tmp_path):
    registry.public.add("team/public")
    registry.add_image("team/public", "1", FILES, CONFIG)
    root = _rootfs(tmp_path)
    pull_image_into(f"{registry.host()}/team/public:1", str(root), "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    _assert_credentials_in_place(registry, password="")


def test_missing_layers_of_a_cached_manifest_are_fetched_with_credentials(
        registry, monkeypatch, tmp_path):
    # The manifest is cached and its layer is not: only a token is asked
    # for, and the layer fetched with it.
    image = registry.add_image("team/private", "1", FILES, CONFIG)
    ref = f"{registry.host()}/team/private:1"
    save_manifest_cache(ref, "x86_64", image["manifest"], "team/private",
                        image["config"])
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    pull_image_into(ref, str(root), "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    assert registry.token_scopes() == ["", "repository:team/private:pull"]
    assert not any("/manifests/" in s.path for s in registry.seen())
    assert len(registry.seen("cdn")) == 1
    _assert_credentials_in_place(registry)


def test_missing_layers_of_a_cached_manifest_with_a_wrong_password(
        registry, monkeypatch, tmp_path):
    image = registry.add_image("team/private", "1", FILES, CONFIG)
    ref = f"{registry.host()}/team/private:1"
    save_manifest_cache(ref, "x86_64", image["manifest"], "team/private",
                        image["config"])
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(ref, str(_rootfs(tmp_path)), "x86_64")
    assert str(exc.value) == credentials_rejected_msg(registry.host(), 401)
    assert registry.token_scopes() == [""]
    assert [s.path for s in registry.seen("registry")] == ["/v2/"]


def test_a_layer_refused_mid_pull_is_access_denied(
        registry, monkeypatch, tmp_path):
    # The token got the manifest, and the registry then refuses the blobs
    # -- a token revoked, or one scoped narrower than the image needs.
    registry.add_image("team/private", "1", FILES, CONFIG)
    registry.deny.add("blob")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{registry.host()}/team/private:1", str(root),
                        "x86_64")
    assert "Access denied" in str(exc.value)
    assert "Network error" not in str(exc.value)
    assert registry.seen("cdn") == []
    _assert_credentials_in_place(registry)


def test_a_docker_hub_pull_authenticates_at_the_hub_token_service(
        registry, as_docker_hub, monkeypatch, tmp_path):
    as_docker_hub(registry)
    registry.add_image("library/alpine", "latest", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    pull_image_into("alpine", str(root), "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    assert registry.token_scopes() == ["", "repository:library/alpine:pull"]
    assert all("service=registry.docker.io" in s.path
               for s in registry.seen("auth"))
    # The token service is known; Docker Hub is never probed for it.
    assert "/v2/" not in [s.path for s in registry.seen("registry")]
    _assert_credentials_in_place(registry)


# ----- transport security --------------------------------------------------

def test_an_untrusted_certificate_gets_no_credentials(
        untrusted_registry, monkeypatch, tmp_path):
    reg = untrusted_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    assert "--allow-insecure" in str(exc.value)
    # Refused in the TLS handshake: not one HTTP request was made.
    assert reg.seen() == []


def test_allow_insecure_reaches_a_registry_with_an_untrusted_certificate(
        untrusted_registry, monkeypatch, tmp_path):
    reg = untrusted_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    pull_image_into(f"{reg.host()}/team/private:1", str(root), "x86_64",
                    insecure=True)
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    _assert_credentials_in_place(reg)


def test_allow_insecure_does_not_unverify_docker_hub(
        untrusted_registry, as_docker_hub, monkeypatch, tmp_path):
    # --allow-insecure is for registries the user names. Docker Hub's
    # token exchange -- the request with the password in it -- stays on
    # verified TLS, so an impostor's certificate stops it cold.
    reg = untrusted_registry
    as_docker_hub(reg)
    reg.add_image("library/alpine", "latest", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    with pytest.raises(RuntimeError):
        pull_image_into("alpine", str(_rootfs(tmp_path)), "x86_64",
                        insecure=True)
    assert reg.seen() == []


def test_a_plain_http_registry_gets_no_credentials_without_allow_insecure(
        http_registry, monkeypatch, tmp_path):
    reg = http_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    assert "--allow-insecure" in str(exc.value)
    assert reg.seen("auth") == []
    assert all(s.authorization == "" for s in reg.seen())


def test_allow_insecure_pulls_from_a_plain_http_registry_with_credentials(
        http_registry, monkeypatch, tmp_path):
    reg = http_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    pull_image_into(f"{reg.host()}/team/private:1", str(root), "x86_64",
                    insecure=True)
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    _assert_credentials_in_place(reg)


# ----- push ----------------------------------------------------------------

def test_a_pushed_image_is_installed_back_with_credentials(
        registry, builders, monkeypatch):
    arch = get_device_cpu_arch()
    ref = f"{registry.host()}/team/app:1"
    _built(builders, ref, arch, "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    command_push(_push_args(ref))
    assert registry.token_scopes() == ["", "repository:team/app:pull,push"]
    assert ("team/app", "1") in registry.manifests
    _assert_credentials_in_place(registry)

    # Nothing left locally, so the install has to come from the registry:
    # what the push wrote is what the pull reads.
    _empty_caches()
    command_install(SimpleNamespace(image_ref=ref,
                                    custom_container_name="back",
                                    override_arch=None))
    with open(os.path.join(container_rootfs("back"), "etc", "motd"),
              "rb") as fh:
        assert fh.read() == b"private bits\n"
    assert registry.token_scopes() == ["", "repository:team/app:pull,push",
                                       "", "repository:team/app:pull"]
    _assert_credentials_in_place(registry)


def test_api_push_uses_explicit_credentials(registry, builders, monkeypatch):
    arch = get_device_cpu_arch()
    ref = f"{registry.host()}/team/api-push:1"
    _built(builders, ref, arch, "team/api-push")
    monkeypatch.setenv("PD_DOCKER_AUTH", "ambient:wrong")

    events = []
    result = ProotDistro(
        credentials=RegistryCredentials("alice", "s3cret"),
        event_handler=events.append,
    ).push(ref)

    assert isinstance(result, PushResult)
    assert result.repository == "team/api-push"
    assert result.tag == "1"
    assert result.bytes_uploaded > 0
    assert ("team/api-push", "1") in registry.manifests
    assert any(
        event.kind == EventKind.PROGRESS
        and event.operation == "push"
        and event.unit == "bytes"
        and event.phase == "upload"
        and event.resource.startswith("sha256:")
        for event in events
    )
    _assert_credentials_in_place(registry)


def test_api_push_reports_rejected_credentials(registry, builders):
    arch = get_device_cpu_arch()
    ref = f"{registry.host()}/team/api-push-refused:1"
    _built(builders, ref, arch, "team/api-push-refused")
    secret = "wrong-push-secret"

    with pytest.raises(AuthenticationError) as exc:
        ProotDistro(credentials=RegistryCredentials(
            "alice", secret
        )).push(ref)

    assert exc.value.operation == "push"
    assert secret not in str(exc.value)


def test_a_push_without_credentials_is_refused(registry, builders, capsys):
    # Anonymous pull is allowed here, so the push gets as far as the
    # upload before the registry says no.
    registry.public.add("team/app")
    ref = f"{registry.host()}/team/app:1"
    _built(builders, ref, get_device_cpu_arch(), "team/app")
    with pytest.raises(SystemExit) as exc:
        command_push(_push_args(ref))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Push denied" in err
    assert "Set PD_DOCKER_AUTH" in err
    assert any(s.method == "POST" for s in registry.seen("registry"))
    assert registry.blobs == {}
    assert registry.manifests == {}
    _assert_credentials_in_place(registry, password="")


def test_a_push_with_a_wrong_password_is_refused(
        registry, builders, monkeypatch, capsys):
    ref = f"{registry.host()}/team/app:1"
    _built(builders, ref, get_device_cpu_arch(), "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(SystemExit) as exc:
        command_push(_push_args(ref))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "rejected the credentials in PD_DOCKER_AUTH (HTTP 401)" in err
    assert "Push denied" not in err
    # Refused at the check: not a blob probed, nothing uploaded.
    assert registry.token_scopes() == [""]
    assert [s.path for s in registry.seen("registry")] == ["/v2/"]
    assert registry.blobs == {}
    assert registry.manifests == {}


def test_an_upload_handed_to_another_origin_goes_without_the_token(
        registry, builders, monkeypatch):
    # The upload session's Location points at storage elsewhere; the
    # PUT goes there bare (storage would answer 400 to a credential).
    registry.upload_origin = "cdn"
    arch = get_device_cpu_arch()
    ref = f"{registry.host()}/team/app:1"
    _built(builders, ref, arch, "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    _push_registry_image(ref, arch)
    assert [s.method for s in registry.seen("cdn")] == ["PUT", "PUT"]
    assert ("team/app", "1") in registry.manifests
    _assert_credentials_in_place(registry)


def test_a_docker_hub_push_authenticates_at_the_hub_token_service(
        registry, as_docker_hub, builders, monkeypatch):
    as_docker_hub(registry)
    arch = get_device_cpu_arch()
    _built(builders, "alice/app:1", arch, "alice/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    result = _push_registry_image("alice/app:1", arch)
    assert result["registry"] == "docker.io"
    assert registry.token_scopes() == ["", "repository:alice/app:pull,push"]
    assert all("service=registry.docker.io" in s.path
               for s in registry.seen("auth"))
    assert "/v2/" not in [s.path for s in registry.seen("registry")]
    assert ("alice/app", "1") in registry.manifests
    _assert_credentials_in_place(registry)


# ----- front ends ----------------------------------------------------------
#
# docker.n8n.io and lscr.io are names in front of Docker Hub and GHCR: they
# redirect a client whose User-Agent opens with "docker/" to the registry
# behind them, and relay any other through a few addresses of their own,
# whose shared quota is spent. proot-distro got the relay's 429. Taken for
# a Docker client, it is redirected, the /v2/ probe included -- so the
# challenge, and the token it leads to, are those of the registry behind.

@pytest.fixture
def front_registry(no_proxy, monkeypatch):
    """The trusted TLS registry, with a front end redirecting to it."""
    monkeypatch.setenv("SSL_CERT_FILE", CA_FILE)
    _rebuild_openers(monkeypatch)
    reg = FakeRegistry(front=True)
    yield reg
    reg.close()


@pytest.mark.parametrize("password", ["", ALICE],
                         ids=["anonymous", "account"])
def test_an_image_is_pulled_through_a_redirecting_front_end(
        front_registry, monkeypatch, tmp_path, password):
    reg = front_registry
    reg.add_image("team/app", "1", FILES, CONFIG)
    if password:
        monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    else:
        monkeypatch.delenv("PD_DOCKER_AUTH", raising=False)
        reg.public.add("team/app")
    root = _rootfs(tmp_path)
    meta = pull_image_into(f"{reg.host('front')}/team/app:1", str(root),
                           "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    assert meta["image_config"]["config"]["Env"] == ["FROM_THE_IMAGE=1"]
    # Manifest, config and layer all went by way of the front end, and
    # the token was asked for once.
    front = [s.path for s in reg.seen("front")]
    assert front[0] == "/v2/" and len(front) == 4
    assert reg.token_scopes()[-1] == "repository:team/app:pull"
    assert len(reg.token_scopes()) == (2 if password else 1)
    _assert_credentials_in_place(reg, password)


def test_every_registry_request_introduces_the_program_as_docker(
        front_registry, monkeypatch, tmp_path):
    reg = front_registry
    reg.add_image("team/app", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    pull_image_into(f"{reg.host('front')}/team/app:1",
                    str(_rootfs(tmp_path)), "x86_64")
    agents = {s.user_agent for s in reg.seen()}
    assert agents == {
        f"docker/{constants.program_version()} (proot-distro)"}
    assert {s.role for s in reg.seen()} == {"front", "registry", "auth",
                                            "cdn"}


def test_a_push_through_a_front_end_names_the_registry_behind_it(
        front_registry, builders, monkeypatch, capsys):
    reg = front_registry
    ref = f"{reg.host('front')}/team/app:1"
    _built(builders, ref, get_device_cpu_arch(), "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    with pytest.raises(SystemExit) as exc:
        command_push(_push_args(ref))
    assert exc.value.code == 1
    err = " ".join(capsys.readouterr().err.split())
    assert (f"'{reg.host('front')}' redirects uploads to "
            f"'{reg.host('registry')}'") in err
    assert "retrying" not in err
    assert reg.blobs == {} and reg.manifests == {}
    _assert_credentials_in_place(reg)


# ----- registries that check passwords themselves --------------------------
#
# A registry whose /v2/ challenge is Basic has no token service: Docker
# sends the credentials to it, on every request. proot-distro used to
# take any challenge but Bearer for an open registry and send nothing at
# all, so PD_DOCKER_AUTH never reached the registry, and the refusal
# told the user to check credentials that had not been sent.

def test_a_basic_registry_gets_the_credentials_on_a_pull(
        basic_registry, monkeypatch, tmp_path):
    reg = basic_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    root = _rootfs(tmp_path)
    meta = pull_image_into(f"{reg.host()}/team/private:1", str(root),
                           "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    assert meta["image_config"]["config"]["Env"] == ["FROM_THE_IMAGE=1"]
    # Off to storage for config and layer -- without the password, which
    # storage would have refused with 400.
    assert len(reg.seen("cdn")) == 2
    _assert_credentials_in_place(reg)


def test_a_basic_registry_without_credentials_is_refused(
        basic_registry, tmp_path):
    reg = basic_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    assert "does not exist or is a private image" in str(exc.value)
    _assert_credentials_in_place(reg, password="")


def test_a_basic_registry_with_a_wrong_password_is_refused(
        basic_registry, monkeypatch, tmp_path):
    reg = basic_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    assert str(exc.value) == credentials_rejected_msg(reg.host(), 401)
    # The probe, then the check with the password; no manifest asked for.
    assert [(s.path, s.authorization) for s in reg.seen("registry")] == [
        ("/v2/", ""), ("/v2/", basic("alice", "wrong"))]
    _assert_credentials_in_place(reg, password=basic("alice", "wrong"))


def test_a_basic_registry_public_image_is_pulled_anonymously(
        basic_registry, tmp_path):
    reg = basic_registry
    reg.public.add("team/public")
    reg.add_image("team/public", "1", FILES, CONFIG)
    root = _rootfs(tmp_path)
    pull_image_into(f"{reg.host()}/team/public:1", str(root), "x86_64")
    assert (root / "etc" / "motd").read_bytes() == b"private bits\n"
    _assert_credentials_in_place(reg, password="")


def test_a_basic_registry_gets_the_credentials_on_a_push(
        basic_registry, builders, monkeypatch):
    reg = basic_registry
    arch = get_device_cpu_arch()
    ref = f"{reg.host()}/team/app:1"
    _built(builders, ref, arch, "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    command_push(_push_args(ref))
    assert ("team/app", "1") in reg.manifests
    _assert_credentials_in_place(reg)

    _empty_caches()
    command_install(SimpleNamespace(image_ref=ref,
                                    custom_container_name="back",
                                    override_arch=None))
    with open(os.path.join(container_rootfs("back"), "etc", "motd"),
              "rb") as fh:
        assert fh.read() == b"private bits\n"
    _assert_credentials_in_place(reg)


def test_a_basic_registry_upload_handed_elsewhere_goes_without_the_password(
        basic_registry, builders, monkeypatch):
    reg = basic_registry
    reg.upload_origin = "cdn"
    arch = get_device_cpu_arch()
    ref = f"{reg.host()}/team/app:1"
    _built(builders, ref, arch, "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:s3cret")
    _push_registry_image(ref, arch)
    assert [s.method for s in reg.seen("cdn")] == ["PUT", "PUT"]
    assert ("team/app", "1") in reg.manifests
    _assert_credentials_in_place(reg)


def test_a_basic_registry_push_without_credentials_is_refused(
        basic_registry, builders, capsys):
    reg = basic_registry
    reg.public.add("team/app")
    ref = f"{reg.host()}/team/app:1"
    _built(builders, ref, get_device_cpu_arch(), "team/app")
    with pytest.raises(SystemExit):
        command_push(_push_args(ref))
    assert "Push denied" in capsys.readouterr().err
    assert reg.blobs == {}
    assert reg.manifests == {}
    _assert_credentials_in_place(reg, password="")


# ----- credentials checked before they are used ----------------------------
#
# A wrong password used to surface as the registry refusing the image --
# "Access denied ... check that PD_DOCKER_AUTH is correct and the account
# has pull access" -- and on a registry checking passwords itself, only
# once the pull or push was under way. It is now asked about on its own
# first, as `docker login` asks, so the answer is about the account and
# nothing else, and comes before anything is fetched or uploaded.

def test_a_wrong_docker_hub_password_is_refused_at_the_hub_token_service(
        registry, as_docker_hub, monkeypatch, tmp_path):
    as_docker_hub(registry)
    registry.add_image("library/alpine", "latest", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into("alpine", str(_rootfs(tmp_path)), "x86_64")
    assert str(exc.value) == credentials_rejected_msg("", 401)
    assert str(exc.value).startswith("Docker Hub rejected the credentials")
    assert registry.token_scopes() == [""]
    assert registry.seen("registry") == []


def test_an_install_with_a_wrong_password_says_so_and_leaves_nothing(
        registry, monkeypatch, capsys):
    # GHCR answers a wrong password with 403 DENIED rather than 401; it
    # is the same refusal, and it is reported as one.
    registry.reject_code = 403
    registry.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(SystemExit) as exc:
        command_install(SimpleNamespace(
            image_ref=f"{registry.host()}/team/private:1",
            custom_container_name="box", override_arch=None))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert credentials_rejected_msg(registry.host(), 403) in err
    assert "Traceback" not in err
    assert not os.path.lexists(container_dir("box"))
    assert registry.token_scopes() == [""]
    assert [s.path for s in registry.seen("registry")] == ["/v2/"]


def test_a_basic_registry_answering_400_to_a_wrong_password_rejects_it(
        basic_registry, monkeypatch, tmp_path):
    # Amazon ECR's answer to a bad password: 400 and a DENIED error.
    reg = basic_registry
    reg.reject_code = 400
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    assert str(exc.value) == credentials_rejected_msg(reg.host(), 400)
    assert [s.path for s in reg.seen("registry")] == ["/v2/", "/v2/"]


def test_an_account_without_access_is_not_told_its_password_is_wrong(
        any_registry, monkeypatch, tmp_path):
    # The password is right and the account may simply not pull this
    # image: the check passes, and the refusal that follows is the
    # image's, said the way it always was.
    reg = any_registry
    reg.users["bob"] = "hunter2"
    reg.outsiders.add("bob")
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "bob:hunter2")
    ref = f"{reg.host()}/team/private:1"
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(ref, str(_rootfs(tmp_path)), "x86_64")
    assert str(exc.value) == auth_denied_msg(ref, 401)
    assert any("/manifests/" in s.path for s in reg.seen("registry"))
    _assert_credentials_in_place(reg, password=basic("bob", "hunter2"))


def test_a_basic_registry_push_with_a_wrong_password_uploads_nothing(
        basic_registry, builders, monkeypatch, capsys):
    # The first blob's HEAD used to be what said no, as "Push denied".
    reg = basic_registry
    ref = f"{reg.host()}/team/app:1"
    _built(builders, ref, get_device_cpu_arch(), "team/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(SystemExit) as exc:
        command_push(_push_args(ref))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert credentials_rejected_msg(reg.host(), 401) in err
    assert "Push denied" not in err
    assert [s.path for s in reg.seen("registry")] == ["/v2/", "/v2/"]
    assert reg.blobs == {}
    assert reg.manifests == {}


def test_a_docker_hub_push_with_a_wrong_password_uploads_nothing(
        registry, as_docker_hub, builders, monkeypatch):
    as_docker_hub(registry)
    arch = get_device_cpu_arch()
    _built(builders, "alice/app:1", arch, "alice/app")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        _push_registry_image("alice/app:1", arch)
    assert str(exc.value) == credentials_rejected_msg("", 401)
    assert registry.token_scopes() == [""]
    assert registry.seen("registry") == []
    assert registry.manifests == {}


def test_a_build_from_a_private_image_with_a_wrong_password_says_so(
        any_registry, monkeypatch, tmp_path, capsys):
    # FROM pulls through the same pipeline; its refusal is the build's.
    reg = any_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    ctx = tmp_path / "ctx"
    ctx.mkdir()
    (ctx / "Dockerfile").write_text(f"FROM {reg.host()}/team/private:1\n")
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(SystemExit) as exc:
        command_build(SimpleNamespace(
            path=str(ctx), dockerfile=None, tags=["out:1"], build_args=[],
            override_arch=None, target_stage=None, emulator=None,
            outputs=[], install_as=None, no_cache=False, verbose=False,
            quiet=True,
        ))
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert credentials_rejected_msg(reg.host(), 401) in err
    assert not any("/manifests/" in s.path for s in reg.seen("registry"))


def test_a_rejected_check_leaves_no_connection_open(
        any_registry, monkeypatch, tmp_path):
    # The refusal chains the probe's 401 and the check's own, and each
    # HTTPError holds the response it was raised for. The chain is a
    # reference cycle that only the garbage collector frees, so a
    # response left open in it is a socket held until then: enough of
    # them, waiting on a collection, pushed a later test's descriptor
    # count past its bound. Both are closed once their headers are read.
    reg = any_registry
    reg.add_image("team/private", "1", FILES, CONFIG)
    monkeypatch.setenv("PD_DOCKER_AUTH", "alice:wrong")
    with pytest.raises(RuntimeError) as exc:
        pull_image_into(f"{reg.host()}/team/private:1",
                        str(_rootfs(tmp_path)), "x86_64")
    chain = []
    err = exc.value
    while err is not None:
        chain.append(err)
        err = err.__cause__ or err.__context__
    responses = [e.fp for e in chain
                 if isinstance(e, urllib.error.HTTPError)]
    assert len(responses) == 2          # the probe's and the check's
    assert all(r.closed for r in responses)
