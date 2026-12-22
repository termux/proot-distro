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

# Architecture: Registry HTTP plumbing used by both pull and push.
# Three concerns live here, beside the messages that explain a
# registry's refusals:
#
#   - User-Agent header generation. It opens with `docker/`, which is
#     how a registry front end tells a Docker client from the rest, and
#     names this program after it (_ua). docker.n8n.io is why: it
#     redirects a Docker client to Docker Hub, and relays everyone else
#     through its own few addresses, whose anonymous Docker Hub quota
#     is spent more often than not.
#   - Authorization-stripping redirect handler — Docker Hub blob URLs
#     redirect to CDN hosts that reject Bearer tokens with HTTP 400.
#     Python's default redirect handler keeps headers across hops, so
#     we subclass it to drop the header when the origin changes. It is
#     a download.RedirectPolicyHandler, so which redirects are followed
#     at all -- never off HTTPS unless --allow-insecure, never to another
#     scheme -- is the rule every other request in the program obeys.
#   - Authentication: PD_DOCKER_AUTH (username:password) is the
#     single auth contract. The registry's WWW-Authenticate header
#     either tells us where to redeem it for a Bearer token, or (Basic)
#     asks for it on every request. get_auth_token() has it checked
#     first, the way `docker login` does (_check_credentials), so a
#     wrong password stops the pull or push before it starts and says
#     so, and then turns either answer into the one Authorization value
#     pull and push send.
#
# A credential goes only where it was addressed. same_auth_origin() is
# the one rule for that: the redirect handler asks it before carrying a
# header on to the next hop, and registry_request(), which builds every
# request pull and push make, asks it before adding the Authorization
# header -- the Bearer token, or a Basic registry's password itself --
# to a URL, the upload Location a registry hands back included. A token
# belongs to whoever asked for it. That is the registry itself, or the
# host its /v2/ redirects to: a front end such as docker.n8n.io sends a
# Docker client on to Docker Hub, whose challenge it is that names the
# token service. Such a token is a DelegatedAuth, which carries the
# origin it is for: the front end never sees it, and the request picks
# it up when the front end redirects it there. Docker's client keeps its
# challenges by the host that made them, to the same effect. The
# token exchange is the other side of the same coin -- PD_DOCKER_AUTH is
# sent as Basic to whatever realm the registry's challenge names, since
# that is how the protocol works (Docker Hub's realm is auth.docker.io,
# GitLab's is gitlab.com for registry.gitlab.com, so the host is
# legitimately the registry's to choose), but the realm has to be an
# https:// URL, or an http:// one under --allow-insecure. A plaintext
# realm is a password on the wire without the user having asked for
# plaintext anything. A registry whose challenge is Basic gets
# PD_DOCKER_AUTH itself, held to the same rule: it goes to the origin
# that was probed, over plain HTTP only under --allow-insecure.
#
# Everything a registry says about itself arrives here first, and none of
# it is this program's to trust: how many bytes a metadata response holds
# is the server's choice, and so is whether the body is JSON at all or an
# object of the shape the caller is about to subscript. Bodies are read
# through a ceiling (MAX_METADATA_BYTES) and decoded through
# decode_json_object(), which turns a malformed or wrongly-shaped answer
# into a RuntimeError -- the one exception type every command handler
# already reports cleanly. A registry must not be able to end a command
# in a traceback, and an --allow-insecure MITM or a hostile mirror must
# not be able to end it in an allocation the size of the response.

import base64
import math
import os
import re
import urllib.error
import urllib.parse
from contextlib import contextmanager
from contextvars import ContextVar

from proot_distro.constants import PROGRAM_NAME, program_version
from proot_distro.json_input import parse_json
from proot_distro.message import quote_path
# Defined with the other typed failures so that naming it does not load
# this module; re-exported here, where the pull and push code raise it.
from proot_distro.operation_errors import RegistryAuthenticationError
from proot_distro.helpers.docker.refs import parse_image_ref, registry_key
from proot_distro.helpers.download import (
    NETWORK_ERRORS,
    RedirectPolicyHandler,
    RedirectRefused,
    certificate_error_msg,
    declared_length,
    http_opener,
    is_cert_verification_error,
    is_plaintext_http_tls_error,
    new_request,
    require_complete_body,
    retry_after,
    retry_http,
)


REGISTRY_URL = "https://registry-1.docker.io"
AUTH_URL = "https://auth.docker.io/token"
HUB_SERVICE = "registry.docker.io"

# A programmatic API worker never reads PD_DOCKER_AUTH. It installs a
# callback that is asked for the credentials of each registry it is about
# to authenticate with, by name, and answers only for the registry the
# caller scoped them to. CLI calls see None and continue reading only
# PD_DOCKER_AUTH.
_basic_auth_provider = ContextVar(
    "proot_distro_registry_basic_auth_provider", default=None
)
# The registries (registry_key spelling) the installed provider answered
# with credentials, so a refusal can say whether any were sent there.
_provider_answered = ContextVar(
    "proot_distro_registry_provider_answered", default=None
)


@contextmanager
def use_basic_auth_provider(provider):
    """Temporarily resolve Basic credentials through *provider*.

    *provider(registry, repository, actions)* returns ``(username,
    password)`` or ``None``. While it is installed PD_DOCKER_AUTH is not
    consulted, and refusal messages talk about the caller's registry
    credentials rather than about that variable.
    """
    token = _basic_auth_provider.set(provider)
    answered = _provider_answered.set(set())
    try:
        yield
    finally:
        _provider_answered.reset(answered)
        _basic_auth_provider.reset(token)


def _credentials_configured(registry: str = "") -> bool:
    """Whether credentials are in use for *registry* ('' for Docker Hub)."""
    if _basic_auth_provider.get() is not None:
        answered = _provider_answered.get()
        return bool(answered) and registry_key(registry) in answered
    return bool(os.environ.get("PD_DOCKER_AUTH"))


def _credential_hint(action: str = "authenticate") -> str:
    """How to supply credentials, in the caller's own terms."""
    if _basic_auth_provider.get() is not None:
        return (
            f"supply registry credentials (RegistryCredentials or a "
            f"credential provider) to {action}"
        )
    return f"set PD_DOCKER_AUTH=username:password to {action}"


def _credential_source() -> str:
    """The credentials in use, as a message names them."""
    if _basic_auth_provider.get() is not None:
        return "the supplied registry credentials"
    return "the credentials in PD_DOCKER_AUTH"


# How large a metadata response may be before it is refused. Manifests,
# manifest indexes, image configs, token grants and search pages are all
# small documents -- a fat multi-arch index is tens of kilobytes -- and
# nothing here streams, so every one of them is held whole in memory.
# 16 MiB is orders of magnitude above any real one and still bounded,
# the same ceiling install_local puts on the JSON inside an OCI archive.
# Layer blobs are not metadata: they stream to disk and are bounded by
# their own digest, not by this.
MAX_METADATA_BYTES = 16 * 1024 * 1024


def _ua() -> dict:
    """The User-Agent header of every request to a registry.

    `docker/<this program's version> (proot-distro)`. The product comes
    first because that is what front ends match on: docker.n8n.io takes
    any text opening with `docker/` for a Docker client, and one that
    only holds it further on for something else. The comment says who is
    really asking. The version is this program's own ("rolling" from a
    checkout), so no Docker release is claimed.

    For registries only. A plain file download (helpers/download.py)
    names this program and nothing else.
    """
    return {"User-Agent": f"docker/{program_version()} ({PROGRAM_NAME})"}


_DEFAULT_PORTS = {"http": 80, "https": 443}


def same_auth_origin(from_url: str, to_url: str) -> bool:
    """Whether a credential sent with *from_url* may also go to *to_url*.

    An Authorization header is addressed to an origin -- scheme, host and
    port -- and carrying it to another is handing the secret to whoever
    answers there. The comparison used to be of the two netlocs, which
    let a same-host redirect (or upload Location) that changed only the
    scheme keep the header: https://reg.example -> http://reg.example
    put the Bearer token, or the Basic password behind it, on the wire
    in clear. The one scheme change allowed is an upgrade to HTTPS on the
    default ports, which reaches the same server more securely; an
    explicit port has to match the other side's default, since a port
    the URL leaves out is the scheme's.

    A URL that cannot be read -- a port that is not a number, no host at
    all -- is not the same origin as anything.
    """
    try:
        src = urllib.parse.urlsplit(from_url)
        dst = urllib.parse.urlsplit(to_url)
        src_host, dst_host = src.hostname, dst.hostname
        src_port, dst_port = src.port, dst.port
    except ValueError:
        return False
    if not src_host or src_host != dst_host:
        return False
    if src.scheme == dst.scheme:
        default = _DEFAULT_PORTS.get(src.scheme)
        return (src_port or default) == (dst_port or default)
    return (
        src.scheme == "http" and dst.scheme == "https"
        and src_port in (None, 80) and dst_port in (None, 443)
    )


class DelegatedAuth(str):
    """An Authorization value for an origin other than the registry's own.

    What get_auth_token() resolves when the registry's /v2/ redirected
    the probe and *origin*, a URL on the host it led to, asked for the
    credential. Never put into a header by hand: registry_request()
    decides which requests carry it.
    """

    def __new__(cls, value: str, origin: str):
        self = super().__new__(cls, value)
        self.origin = origin
        return self


def registry_request(
    url: str, auth: str, base: str, *, method: str = None, data=None,
    headers: dict = None,
):
    """Build a request to *url* on behalf of the registry at *base*.

    *auth* and *base* are what get_auth_token() returned. *auth* goes into
    the request only when *url* is on the origin it is for: *base*, or a
    DelegatedAuth's own. *url* need not be on either. An upload Location
    is a header the registry's answer named, and an absolute one can
    point anywhere; a registry may legitimately hand out a pre-signed
    upload URL on a store of its own, so the request still goes, without
    the credential.

    A DelegatedAuth that is not for *url* stays with the request, for the
    redirect handler to add should the request be redirected to the
    origin it is for.
    """
    req = new_request(
        url, data=data, method=method, headers={**_ua(), **(headers or {})},
    )
    if not auth:
        return req
    delegated = isinstance(auth, DelegatedAuth)
    if same_auth_origin(auth.origin if delegated else base, url):
        req.add_header("Authorization", str(auth))
    elif delegated:
        req.delegated_auth = auth
    return req


class AuthStrippingRedirectHandler(RedirectPolicyHandler):
    """Strip the Authorization header when a redirect leaves the origin.

    Docker Hub blob endpoints redirect to CDN pre-signed URLs. Those CDN
    hosts return HTTP 400 when they receive a Bearer token. Python's
    default redirect handler forwards all headers unchanged, so we
    override it to drop Authorization whenever the redirect target is
    not the origin the request was addressed to (same_auth_origin).

    Whether a redirect is followed at all is the base class's question,
    asked first: a redirect from HTTPS to plain HTTP is refused unless
    *allow_plaintext* (--allow-insecure), and one that is followed there
    still loses the header, since it is not the same origin.

    A request holding a DelegatedAuth (registry_request) is the other way
    round: it set out without a header, and gets one on the hop that
    reaches the origin the credential is for. From there it is a header
    like any other, dropped when the next hop leaves.

    Only reads are redirected. urllib repeats a redirected POST as a GET
    with no body, so an upload session a front end sends elsewhere would
    be asked for with a request that cannot open one, and it answers a
    redirected PUT with an HTTPError that retry_http takes for transient.
    Both are refused here instead, naming the host the upload was sent
    to: behind a front end, that is the registry to push to.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if req.get_method() not in ("GET", "HEAD"):
            if fp is not None:
                fp.close()
            here, there = _host_of(req.full_url), _host_of(newurl)
            hint = "" if here == there else (
                " If that is a registry, push to it by its own name."
            )
            raise RedirectRefused(
                f"'{quote_path(here)}' redirects uploads to "
                f"'{quote_path(there)}', which is not supported.{hint}"
            )
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        if not same_auth_origin(req.full_url, newurl):
            new_req.headers.pop("Authorization", None)
        delegated = getattr(req, "delegated_auth", None)
        if delegated is not None:
            if same_auth_origin(delegated.origin, newurl):
                new_req.add_header("Authorization", str(delegated))
            else:
                new_req.delegated_auth = delegated
        return new_req


def _host_of(url: str) -> str:
    """The host and port *url* names, or all of it if it names none."""
    try:
        return urllib.parse.urlsplit(url).netloc.rpartition("@")[2] or url
    except ValueError:
        return url


def _build_opener(insecure: bool):
    """Build an opener that strips Auth across hosts.

    The *insecure* variant skips certificate verification, so HTTPS
    endpoints presenting an untrusted certificate can be reached under
    ``--allow-insecure``, and lets a redirect step down from HTTPS to
    plain HTTP, which the verifying one refuses (download.check_redirect).
    """
    return http_opener(
        insecure=insecure,
        redirect=AuthStrippingRedirectHandler(allow_plaintext=insecure),
    )


_verified_opener = _build_opener(False)
_insecure_opener = None


def opener(insecure: bool = False):
    """Return a shared opener; the insecure variant skips TLS cert checks."""
    global _insecure_opener
    if not insecure:
        return _verified_opener
    if _insecure_opener is None:
        _insecure_opener = _build_opener(True)
    return _insecure_opener


def auth_opener():
    """Return the shared (certificate-verifying) opener that strips Auth."""
    return _verified_opener


def _request_body(open_fn, req, what: str, limit: int = None) -> bytes:
    """Open *req* via *open_fn* and return the response body, up to *limit*.

    Transient network failures are retried (same policy as the URL
    downloader). HTTP errors — including the expected 401 that carries the
    Bearer challenge — and deterministic TLS failures are not retried; they
    propagate to the caller, which knows how to handle them.

    The body is metadata, held whole in memory by every caller, and how
    much of it there is is the server's choice — a Content-Length says
    nothing, since the bytes are what arrive. So one byte more than the
    limit is read and its presence is the refusal, which is a
    RuntimeError and therefore not retried: the answer would be the same
    every time.
    """
    cap = MAX_METADATA_BYTES if limit is None else limit

    def _attempt():
        with open_fn(req) as resp:
            data = resp.read(cap + 1)
            declared = declared_length(resp)
        if len(data) > cap:
            raise RuntimeError(
                f"{what}: the registry's response is larger than "
                f"{cap} bytes; refusing to read it."
            )
        # After the cap, never before it: a body larger than the cap is
        # short of its own Content-Length by construction, and that is
        # the refusal above rather than a truncated answer.
        require_complete_body(len(data), declared, what)
        return data
    return retry_http(_attempt, what=what)


def _release(exc: urllib.error.HTTPError) -> None:
    """Close the connection behind *exc*, whose body nobody will read.

    An HTTPError holds the response it was raised for, socket and all,
    and one that ends up in a chained exception sits in a reference
    cycle (the exception, its traceback, the frame binding it) that only
    the cyclic garbage collector frees. Until it runs the socket stays
    open. Called once the status and headers have been read, which do
    not need the connection; an HTTPError made without a response has
    nothing to close.
    """
    fp = getattr(exc, "fp", None)
    if fp is not None:
        fp.close()


def _grant_token(data: dict, what: str) -> str:
    """Pull the Bearer token out of a token-endpoint grant.

    The value goes straight into an Authorization header, so it has to
    be a string: a grant answering with a number or a nested object
    would otherwise be formatted into the header and sent. An empty
    grant is legitimate — a wide-open registry needs no token — and is
    the one non-string this accepts.
    """
    token = data.get("token") or data.get("access_token", "")
    if not token:
        return ""
    if not isinstance(token, str):
        raise RuntimeError(
            f"{what}: the registry's token grant is not a string."
        )
    # Nor may the string hold what a header cannot carry: a control
    # character (a line break most of all) or anything past Latin-1.
    # http.client refuses both with a ValueError from the middle of the
    # next request, and its message quotes the header value -- so the
    # refusal is made here, where it can say what is wrong without
    # printing the token.
    if any(ord(ch) < 0x20 or 0x7f <= ord(ch) < 0xa0 or ord(ch) > 0xff
           for ch in token):
        raise RuntimeError(
            f"{what}: the registry's token grant holds characters an "
            f"HTTP header cannot carry."
        )
    return token


def _bearer(token: str) -> str:
    """The Authorization value for a granted *token*; '' for no token."""
    return f"Bearer {token}" if token else ""


def decode_json_object(body: bytes, what: str) -> dict:
    """Parse *body* as a JSON object, or raise RuntimeError saying so.

    Every registry response this program reads is a JSON object whose
    members the caller goes on to subscript. A body that is not JSON at
    all, or that decodes to a list or a string, used to surface as a
    ValueError or an AttributeError out of the middle of the pull —
    a traceback, since no command handler catches those. RuntimeError is
    the type they all already report.
    """
    try:
        data = parse_json(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise RuntimeError(
            f"{what}: the registry returned a malformed response "
            f"(not valid JSON)."
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeError(
            f"{what}: the registry returned an unexpected response "
            f"(not a JSON object)."
        )
    return data


def insecure_for(registry: str, insecure: bool) -> bool:
    """Whether --allow-insecure reaches *registry* at all.

    The flag is Docker's --insecure-registry: an opt-in for a registry
    the user names, served over plain HTTP or behind a certificate that
    does not verify. Docker Hub -- the empty registry, which `docker.io`
    and `index.docker.io` also parse to -- is never one of those, and is
    reached over verified HTTPS whatever the flag says, as Docker reaches
    its official index. Its token exchange always was. Its manifests and
    blobs were not: pull and push handed the flag to opener() whatever
    the registry, so `install --allow-insecure alpine` fetched the tag's
    manifest -- which no digest pins -- with certificate checks off and
    the Bearer token on the request, and let a Hub redirect step down to
    plain HTTP. Both pipelines ask this once, where they start, and pass
    the answer down.
    """
    return bool(insecure and registry)


def registry_base_url(registry: str, insecure: bool = False) -> str:
    """Return the base URL for *registry* (empty string ⇒ Docker Hub).

    HTTPS is used by default. When *insecure* is set the custom registry
    is addressed over plain HTTP — the opt-in behaviour behind the
    install command's ``--allow-insecure``. Docker Hub (empty registry)
    is always served over HTTPS and ignores *insecure*.
    """
    if not registry:
        return REGISTRY_URL
    scheme = "http" if insecure else "https"
    return f"{scheme}://{registry}"


def insecure_registry_msg(registry: str) -> str:
    """Return the error shown when an HTTPS-only pull hits an HTTP registry."""
    return (
        f"Registry '{registry}' is served over plain HTTP, not HTTPS. "
        f"proot-distro enforces TLS by default. If you trust this registry "
        f"and the network path to it, re-run with '--allow-insecure' to "
        f"permit the unencrypted connection."
    )


def _http_registry_reachable(registry: str, timeout: float = 6.0) -> bool:
    """Return True if *registry* answers a /v2/ probe over plaintext HTTP.

    Fallback used on the error path when the TLS error itself is not a
    conclusive plaintext signal (see is_plaintext_http_tls_error), to
    decide whether an HTTPS failure is because the registry is HTTP-only
    (so we can point the user at ``--allow-insecure``) rather than simply
    unreachable. Any HTTP-level response — including 401/404 — confirms the
    host speaks HTTP on that endpoint.
    """
    try:
        # Built inside the net, so a registry the URL cannot hold is "not
        # reachable" rather than the question's own traceback.
        req = new_request(f"http://{registry}/v2/", headers=_ua())
        # The program's own opener, like every other request: urlopen()
        # would follow a redirect to ftp:// as readily as to http://.
        with http_opener().open(req, timeout=timeout) as resp:
            resp.read(64)
        return True
    except urllib.error.HTTPError:
        return True
    except NETWORK_ERRORS:
        return False


def credentials_rejected_msg(registry: str, code: int) -> str:
    """Return the error shown when a registry refuses PD_DOCKER_AUTH itself.

    Not access to an image: the account. _check_credentials asks with no
    repository named, so the answer is about the username and password
    alone -- unlike auth_denied_msg, which cannot tell the two apart.
    """
    who = f"Registry '{registry}'" if registry else "Docker Hub"
    return (
        f"{who} rejected {_credential_source()} (HTTP {code}). "
        f"Check the username and password. An access token may also have "
        f"expired or lack the required permissions."
    )


def _check_hint() -> str:
    """'Check that <the credentials> are correct', in the caller's terms."""
    if _basic_auth_provider.get() is not None:
        return "Check that the registry credentials are correct"
    return "Check that PD_DOCKER_AUTH=username:password is correct"


def auth_denied_msg(image_ref: str, code: int) -> str:
    """Return a descriptive error string for 401/403 registry responses."""
    if _credentials_configured(parse_image_ref(image_ref)[0]):
        return (
            f"Access denied to '{image_ref}' (HTTP {code}). "
            f"{_check_hint()} and the account has pull access to the image."
        )
    hint = _credential_hint()
    return (
        f"Unauthorized: '{image_ref}' does not exist or is a private image. "
        f"{hint[0].upper()}{hint[1:]}."
    )


def _wait_text(seconds: float) -> str:
    """A Retry-After, rounded to what a person would say."""
    if not math.isfinite(seconds) or seconds >= 86400:
        return "more than a day"
    if seconds >= 5400:
        return f"about {round(seconds / 3600)} hours"
    if seconds >= 90:
        return f"about {round(seconds / 60)} minutes"
    return f"{math.ceil(seconds)} seconds"


def _relays_docker_hub(registry: str, exc: urllib.error.HTTPError) -> bool:
    """Whether *registry* answered *exc* on Docker Hub's behalf.

    Docker Hub marks every answer it counts against a pull quota with
    Docker-RateLimit-Source, the address or account the pull was counted
    against. The same header on a refusal from another registry is a
    front end passing requests on to Docker Hub -- a vanity name, a
    pull-through mirror. The refusal has to have come from that registry
    itself: one that redirected the request to Docker Hub (as
    docker.n8n.io does for a Docker client, see _ua) got its answer from
    Docker Hub, counted against this machine's own address.
    """
    if not registry or exc.headers is None:
        return False
    if exc.headers.get("Docker-RateLimit-Source") is None:
        return False
    try:
        host = urllib.parse.urlsplit(getattr(exc, "url", "") or "").netloc
    except ValueError:
        return False
    return host.lower() == registry.lower()


def rate_limited_msg(
    image_ref: str, ref, exc: urllib.error.HTTPError, action: str = "pull",
) -> str:
    """Return the error shown when a registry answers 429 Too Many Requests.

    *ref* is the parsed *image_ref*, and *action* is "pull" or "push".
    The advice depends on whose limit it is. With PD_DOCKER_AUTH set it
    is the account's, and there is nothing to do but wait. Anonymous
    pulls from Docker Hub are counted per network address, which a
    mobile carrier's NAT shares among many people. A front end relaying
    Docker Hub (_relays_docker_hub) is one address to Docker Hub however
    many people pull through it, so its anonymous quota is spent by all
    of them at once and is often simply gone; the image is usually on
    Docker Hub under the same repository, and pulling it from there is
    counted against this machine's own address instead.

    A push is told the same, less what only a pull can act on: the
    per-address limit is Docker Hub's pull limit, and a push cannot
    simply go to the Docker Hub name -- the image has to be built under
    it first, and pushing there needs an account anyway.
    """
    pulling = action == "pull"
    registry = ref.registry
    who = f"Registry '{registry}'" if registry else "Docker Hub"
    text = (
        f"{who} refused to {'serve' if pulling else 'accept'} "
        f"'{image_ref}' (HTTP 429 Too Many Requests): its rate limit is "
        f"reached"
    )
    wait = retry_after(exc)
    when = f"in {_wait_text(wait)}" if wait else "later"
    if _credentials_configured(registry):
        account = (
            "the supplied credentials"
            if _basic_auth_provider.get() is not None else "PD_DOCKER_AUTH"
        )
        return f"{text} for the account in {account}. Try again {when}."
    hub_account = (
        f"{_credential_hint(action)} with a Docker Hub account, which has a "
        f"limit of its own"
    )
    if not registry:
        why = (
            "Docker Hub limits anonymous pulls per network address, which "
            "mobile and shared networks give to many people at once. "
            if pulling else ""
        )
        return f"{text}. {why}Try again {when}, or {hub_account}."
    if _relays_docker_hub(registry, exc):
        shared = (
            f"{text}. '{registry}' passes requests on to Docker Hub, and "
            f"everyone using it anonymously shares one Docker Hub limit."
        )
        if not pulling:
            return f"{shared} Try again {when}, or {hub_account}."
        hub_ref = ref._replace(registry="").canonical
        return (
            f"{shared} If the image is published on Docker Hub too, "
            f"install it from there: '{hub_ref}'. Otherwise try again "
            f"{when}, or {hub_account}."
        )
    return (
        f"{text}. Try again {when}, or {_credential_hint(action)} with an "
        f"account; registries usually allow signed-in users more."
    )


def push_denied_msg(image_ref: str, code: int) -> str:
    """Return a context-sensitive error string for 401/403 on push."""
    if _credentials_configured(parse_image_ref(image_ref)[0]):
        return (
            f"Push denied for '{image_ref}' (HTTP {code}). "
            f"{_check_hint()} and the account has push access to the "
            f"repository."
        )
    hint = _credential_hint()
    return (
        f"Push denied for '{image_ref}' (HTTP {code}). "
        f"{hint[0].upper()}{hint[1:]}, or, "
        f"for self-hosted registries that allow anonymous push, check "
        f"the registry configuration."
    )


_CHALLENGE_PARAM_RE = re.compile(
    r'(\w+)\s*=\s*(?:"([^"]*)"|([^",\s]+))'
)


def _parse_bearer_challenge(header_value: str) -> dict:
    """Return the key=value pairs from a Bearer WWW-Authenticate header.

    Per RFC 7235 each auth-param's value may be either a quoted-string
    or a bare token. Practical registries (Docker Hub, GHCR, ECR) quote
    everything, but the spec permits e.g.
        Bearer realm=https://auth.example/token,service=svc
    on a self-hosted registry. We accept both forms so the probe still
    works against spec-compliant minimal implementations.
    """
    return {
        key: (quoted if quoted else bare)
        for key, quoted, bare in _CHALLENGE_PARAM_RE.findall(header_value)
    }


def env_basic_auth(registry: str = "", repo: str = "",
                   actions: str = "pull") -> str:
    """Return a Basic auth header value from PD_DOCKER_AUTH, or ''.

    Accepts 'username:password' — the colon is the required separator.
    Returns '' when the variable is unset; raises RuntimeError when the
    variable is set but contains no colon (wrong format).

    Under use_basic_auth_provider() the provider is asked instead, with
    the registry_key() of *registry*, and PD_DOCKER_AUTH is ignored.
    """
    provider = _basic_auth_provider.get()
    if provider is not None:
        key = registry_key(registry)
        credentials = provider(key, repo, actions)
        if credentials is None:
            return ""
        username, password = credentials
        raw = f"{username}:{password}"
        answered = _provider_answered.get()
        if answered is not None:
            answered.add(key)
    else:
        raw = os.environ.get("PD_DOCKER_AUTH", "")
    if not raw:
        return ""
    if ":" not in raw:
        raise RuntimeError(
            "PD_DOCKER_AUTH must be in 'username:password' format "
            "(e.g. 'myuser:mypassword' or 'myuser:ghp_xxx'). "
            "A bare token without a username cannot be used — registries "
            "take a username and a password (or access token) as Basic "
            "credentials."
        )
    # The variable's own bytes: os.environ decodes them with
    # surrogateescape, so a password byte that is not UTF-8 is a lone
    # surrogate here, and strict UTF-8 raised UnicodeEncodeError out of
    # the pull. os.fsencode() gives back exactly what was set.
    return "Basic " + base64.b64encode(os.fsencode(raw)).decode()


def _require_usable_realm(realm: str, registry: str, insecure: bool) -> None:
    """Refuse a Bearer realm this program must not send credentials to.

    The realm is a URL out of the registry's own challenge, and the token
    request that follows carries PD_DOCKER_AUTH as a Basic header. Which
    *host* it names is the registry's to choose -- the protocol puts the
    token service wherever the operator likes, and Docker Hub, GitLab and
    the rest all put it somewhere other than the registry -- but the
    scheme is not. Only https:// keeps the password off the wire, and
    http:// is what --allow-insecure means, for the registry and for its
    realm alike. Anything else is refused outright: an unchecked realm
    was a challenge's way of having this process open whatever it liked
    -- file://, ftp://, data: -- and parse the result as a token grant.
    The opener no longer speaks those schemes at all (download.
    http_opener), which makes this the message rather than the only
    thing standing in the way.
    """
    # The realm is the registry's text, and it goes to the terminal.
    shown = quote_path(realm)
    try:
        parts = urllib.parse.urlsplit(realm)
        host = parts.hostname
    except ValueError:
        # `https://[` and the like: urlsplit's ValueError used to come
        # out of the middle of the pull as a traceback.
        raise RuntimeError(
            f"Registry '{registry}' directs authentication to '{shown}', "
            f"which is not a valid URL. Refusing to send credentials there."
        ) from None
    scheme = parts.scheme.lower()
    if scheme == "https" and host:
        return
    if scheme == "http" and host:
        if insecure:
            return
        raise RuntimeError(
            f"Registry '{registry}' directs authentication to '{shown}', "
            f"which is served over plain HTTP, not HTTPS. proot-distro "
            f"enforces TLS by default and will not send credentials in "
            f"clear. If you trust this registry and the network path to "
            f"it, re-run with '--allow-insecure' to permit the "
            f"unencrypted connection."
        )
    raise RuntimeError(
        f"Registry '{registry}' directs authentication to '{shown}', "
        f"which is not an https:// URL (or an http:// one under "
        f"'--allow-insecure'). Refusing to send credentials there."
    )


def _token_url(realm: str, service: str, scope: str = "") -> str:
    """The token request URL for *realm*, naming *service* and *scope*.

    Either may be empty, and is then left out: a challenge need not name
    a service, and the credential check asks for no scope at all.
    """
    params = []
    if service:
        params.append(f"service={urllib.parse.quote(service, safe='')}")
    if scope:
        params.append(f"scope={scope}")
    if not params:
        return realm
    sep = "&" if "?" in realm else "?"
    return f"{realm}{sep}{'&'.join(params)}"


# What the server judging PD_DOCKER_AUTH answers credentials it refuses.
# Token services say 401 (Docker Hub, GitLab, Quay, Google) or 403
# (GHCR). A registry checking them itself says 401 or 403 too, and
# Amazon ECR says 400.
_REJECTED_BY_TOKEN_SERVICE = (401, 403)
_REJECTED_BY_REGISTRY = (400, 401, 403)


def _check_credentials(
    open_fn, url: str, basic_auth: str, registry: str, rejected: tuple,
) -> None:
    """Have PD_DOCKER_AUTH checked by the server that judges it, or raise.

    *url* is that server: the token service with no scope requested, or a
    registry that checks passwords itself at its /v2/ endpoint. This is
    the request `docker login` makes, so every registry a Docker user
    signs in to answers it, and its answer is about the account alone:
    a 401 or 403 to a request naming a repository can be the password or
    the repository, and not every registry says which. Before this check
    a wrong password was reported as access denied to the image, and on a
    registry that checks passwords itself, only once the pull or push
    was already under way.

    A status in *rejected* raises a RuntimeError saying the credentials
    were refused. A Basic registry's 400 counts: its /v2/ just answered
    the same request without them with 401, so the only thing a 400 can
    be about is what was added. Anything else (a rate limit, a server
    error, a network failure) propagates as it would from the request
    the check comes before -- the token request, or a Basic registry's
    first manifest or blob request -- and the caller reports it the
    same way. A 200
    is all that is read from a success; the body, a token for no
    repository at all, is not kept.

    The caller decides where *url* may be: a realm only once
    _require_usable_realm has passed it, a Basic registry over the scheme
    its probe settled on. The opener behind *open_fn* drops the header on
    a redirect to another origin, as it does for every other request.
    """
    req = new_request(url, headers={**_ua(), "Authorization": basic_auth})
    try:
        _request_body(open_fn, req, "Checking credentials")
    except urllib.error.HTTPError as exc:
        if exc.code in rejected:
            _release(exc)
            raise RegistryAuthenticationError(
                credentials_rejected_msg(registry, exc.code)
            ) from exc
        raise


def get_auth_token(
    repo: str, registry: str = "", actions: str = "pull",
    insecure: bool = False,
) -> tuple:
    """Resolve a registry's base URL and the credential for *repo*.

    Returns ``(authorization, base_url)`` where *base_url* is the resolved
    ``scheme://registry`` that every subsequent request for this image must
    use, and *authorization* the value of the Authorization header every
    one of them carries: ``Bearer <token>`` for a registry with a token
    service, ``Basic <credentials>`` for one that checks passwords itself,
    and empty when there is nothing to send (a wide-open registry, or an
    anonymous client of one that wants Basic). The header goes only to
    *base_url*'s origin: a redirect elsewhere drops it
    (AuthStrippingRedirectHandler), and so does an upload Location
    elsewhere (registry_request). When /v2/ redirected the probe to
    another origin and the Bearer challenge is that one's, the token is
    for it and not for *base_url*, and comes as a DelegatedAuth.

    `actions` is a comma-separated list of registry actions to request,
    such as 'pull' (default), 'push', or 'pull,push'. The push flow
    needs 'pull,push'; the pull flow uses the default 'pull'.

    When PD_DOCKER_AUTH is set, its 'username:password' value is
    forwarded as HTTP Basic auth to the registry's token endpoint,
    enabling access to private images. PD_DOCKER_AUTH must always
    contain a colon separating the username from the password/PAT.
    Before it is used for *repo*, whoever judges it -- the token service,
    asked for no scope, or a Basic registry's /v2/ -- is asked whether
    it is an account's (_check_credentials), and a refusal is a
    RuntimeError saying the credentials are wrong. Nothing is checked
    when nothing would be sent: without PD_DOCKER_AUTH, or for a registry
    whose probe asks for no credentials.

    Without PD_DOCKER_AUTH Docker Hub uses its well-known auth endpoint for
    anonymous requests (always HTTPS). For any other registry the scheme and
    the challenge are discovered with a single /v2/ probe:

      * HTTPS is tried first — even under *insecure*, so a registry serving
        an untrusted certificate is reached (cert verification is skipped
        only when *insecure* is set).
      * A certificate failure raises a RuntimeError pointing at
        ``--allow-insecure`` (unless already insecure).
      * A registry that answers the HTTPS probe with plaintext is HTTP-only:
        under *insecure* it is retried over http://; otherwise a RuntimeError
        points the user at ``--allow-insecure``.
      * The realm a Bearer challenge names must be an https:// URL -- or
        an http:// one under *insecure* -- before anything is sent to it
        (see _require_usable_realm).
      * A Basic challenge means the registry takes the credentials itself
        on every request, so PD_DOCKER_AUTH is what it gets. It goes to the
        origin that was probed, over the scheme the probe settled on -- so
        plain HTTP only under *insecure*, as for a realm.
    """
    basic_auth = env_basic_auth(registry, repo, actions)

    if not registry:
        # Through the auth-stripping opener, never urlopen(): the default
        # redirect handler carries the Basic header to whatever host a
        # redirect names, and these are the requests that have the user's
        # password in them. Docker Hub is always verified HTTPS, so it is
        # the verifying opener whatever `insecure` says.
        if basic_auth:
            _check_credentials(
                auth_opener().open, _token_url(AUTH_URL, HUB_SERVICE),
                basic_auth, registry, _REJECTED_BY_TOKEN_SERVICE,
            )
        url = _token_url(AUTH_URL, HUB_SERVICE,
                         f"repository:{repo}:{actions}")
        req = new_request(url, headers=_ua())
        if basic_auth:
            req.add_header("Authorization", basic_auth)
        what = f"Authenticating {repo}"
        data = decode_json_object(
            _request_body(auth_opener().open, req, what), what,
        )
        return _bearer(_grant_token(data, what)), REGISTRY_URL

    # Custom registry: probe /v2/ to resolve the scheme and discover how
    # it authenticates. Registries serving public images still require
    # this dance — they answer 401 to unauthenticated requests and embed
    # the token endpoint (or a Basic challenge) in the answer.
    op = opener(insecure)
    scheme = "https"
    while True:
        base = f"{scheme}://{registry}"
        probe_req = new_request(f"{base}/v2/", headers=_ua())
        try:
            _request_body(op.open, probe_req, f"Probing {base}/v2/")
            return "", base  # registry is wide open; no token required
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            # The challenge is all there is to read. Whatever comes next
            # -- the check, the token request -- runs inside this
            # handler, and a refusal it raises keeps this exception
            # alive as its context.
            _release(exc)
            www_auth = exc.headers.get("WWW-Authenticate", "").strip()
            auth_scheme, _, challenge = www_auth.partition(" ")
            auth_scheme = auth_scheme.lower()
            if auth_scheme == "basic":
                # distribution's htpasswd auth, Nexus, Artifactory and the
                # like: no token to exchange the credentials for, and the
                # registry wants them on every request. This used to be
                # taken for an open registry, so nothing was ever sent and
                # the refusal that followed told the user to check
                # credentials it had not used. The registry is asked
                # with them once now, at the /v2/ it just challenged
                # from, so a wrong password is said to be one here
                # rather than as a refused manifest or upload later.
                if basic_auth:
                    _check_credentials(
                        op.open, f"{base}/v2/", basic_auth, registry,
                        _REJECTED_BY_REGISTRY,
                    )
                return basic_auth, base
            if auth_scheme != "bearer":
                return "", base
            params = _parse_bearer_challenge(challenge)
            realm = params.get("realm", "")
            if not realm:
                return "", base
            _require_usable_realm(realm, registry, insecure)
            service = params.get("service", "")
            if basic_auth:
                _check_credentials(
                    op.open, _token_url(realm, service), basic_auth,
                    registry, _REJECTED_BY_TOKEN_SERVICE,
                )
            token_req = new_request(
                _token_url(realm, service, f"repository:{repo}:{actions}"),
                headers=_ua(),
            )
            if basic_auth:
                token_req.add_header("Authorization", basic_auth)
            what = "Requesting auth token"
            data = decode_json_object(
                _request_body(op.open, token_req, what), what,
            )
            token = _bearer(_grant_token(data, what))
            # The URL that answered 401, after any redirect. The token is
            # for whoever asked: sent to *base* as it once was, it handed
            # a front end the token of the registry behind it.
            if token and not same_auth_origin(base, exc.filename):
                token = DelegatedAuth(token, exc.filename)
            return token, base
        except urllib.error.URLError as exc:
            # The server speaks TLS but its certificate is untrusted. Only
            # reachable when enforcing HTTPS (the insecure opener skips
            # verification, so no cert error occurs there).
            if not insecure and is_cert_verification_error(exc):
                raise RuntimeError(certificate_error_msg(registry)) from exc
            # The registry answered the HTTPS probe with plaintext (or only
            # responds over plain HTTP): it is HTTP-only. Two signals,
            # cheapest first — the handshake error itself (WRONG_VERSION_NUMBER
            # and friends), else an active HTTP re-probe.
            if scheme == "https" and (
                is_plaintext_http_tls_error(exc)
                or _http_registry_reachable(registry)
            ):
                if insecure:
                    scheme = "http"  # retry the whole probe over plain HTTP
                    continue
                raise RuntimeError(insecure_registry_msg(registry)) from exc
            raise


def auth_note(prefix_space: bool = True) -> str:
    """Return the configured authentication source for a log line."""
    head = " " if prefix_space else ""
    if _basic_auth_provider.get() is not None:
        return f"{head}(credential provider)"
    if os.environ.get("PD_DOCKER_AUTH"):
        return f"{head}(user credentials)"
    return f"{head}(anonymous)"
