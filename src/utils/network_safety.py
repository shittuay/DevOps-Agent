"""SSRF guard for tools that make outbound HTTP requests to a caller-supplied URL/host."""
import ipaddress
import os
import re
import socket
from urllib.parse import urlparse, urljoin

import requests

_MAX_REDIRECTS = 5

PRIVATE_TARGETS_ENV = 'ALLOW_PRIVATE_NETWORK_TARGETS'

_NAT64_NETWORK = ipaddress.ip_network('64:ff9b::/96')
_METADATA_IPV6 = frozenset({ipaddress.ip_address('fd00:ec2::254')})  # EC2 metadata over IPv6


class UnsafeUrlError(ValueError):
    """Raised when a URL resolves to a disallowed (internal/link-local) host."""


def private_targets_allowed() -> bool:
    """May tools connect to private network addresses (10.x, 192.168.x, ...)?

    Tool calls leave from the server running this app. On a self-hosted install
    a private address is the operator's own Jenkins or Prometheus. On the hosted
    site it is the platform's network, never the customer's, so it is refused
    unless the operator opts in.
    """
    explicit = os.environ.get(PRIVATE_TARGETS_ENV, '').strip().lower()
    if explicit:
        return explicit in ('1', 'true', 'yes')
    from src.tools.host_local import host_tools_enabled
    return host_tools_enabled()


def _effective_ip(ip_str: str):
    """The address a connection really reaches: unwraps IPv4 carried inside IPv6.

    Before 3.10.16, Python's is_loopback / is_link_local are False for
    ::ffff:127.0.0.1, although connecting to it reaches 127.0.0.1.
    """
    ip = ipaddress.ip_address(ip_str)
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64_NETWORK:
            embedded = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            return embedded
    return ip


def _is_never_allowed(ip) -> bool:
    return (
        ip.is_loopback
        or ip.is_link_local  # covers 169.254.0.0/16 (cloud metadata) and fe80::/10
        or ip.is_multicast
        or ip.is_unspecified
        or ip in _METADATA_IPV6
    )


def _is_internal_ip(ip_str: str) -> bool:
    """True for anything that isn't a public internet address."""
    try:
        ip = _effective_ip(ip_str)
    except ValueError:
        return True  # unparsable - treat as unsafe
    return (_is_never_allowed(ip) or ip.is_reserved or not ip.is_global
            or getattr(ip, 'is_site_local', False))


def _is_blocked_ip(ip_str: str) -> bool:
    """The policy for tool targets. See private_targets_allowed() for private ranges."""
    if not private_targets_allowed():
        return _is_internal_ip(ip_str)
    try:
        return _is_never_allowed(_effective_ip(ip_str))
    except ValueError:
        return True


def _resolve_checked(host: str, is_blocked) -> str:
    """Resolve `host` and refuse it if any address is blocked. Returns the first address."""
    if host.lower().rstrip('.') == 'metadata.google.internal':
        raise UnsafeUrlError(f"Access to {host} is not allowed")
    try:
        addr_infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError) as e:
        raise UnsafeUrlError(f"Could not resolve host {host!r}: {e}")
    if not addr_infos:
        raise UnsafeUrlError(f"Could not resolve host {host!r}")
    for info in addr_infos:
        ip_str = info[4][0]
        if is_blocked(ip_str):
            raise UnsafeUrlError(
                f"host {host!r} resolves to a disallowed internal/private address ({ip_str}). "
                "Requests are made from the DevOps Agent server, so the target needs a public address."
            )
    return addr_infos[0][4][0]


def _http_hostname(url: str) -> str:
    if not url or not isinstance(url, str):
        raise UnsafeUrlError("URL must be a non-empty string")
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
    except ValueError as e:
        raise UnsafeUrlError(f"Invalid URL: {e}")
    if parsed.scheme not in ('http', 'https'):
        raise UnsafeUrlError(f"URL scheme must be http or https, got: {parsed.scheme!r}")
    if not hostname:
        raise UnsafeUrlError("URL must include a hostname")
    return hostname


def assert_safe_host(host: str) -> str:
    """
    Same policy as `assert_safe_url`, for callers that connect at the socket
    level (e.g. a raw TCP probe) with a bare hostname or IP.

    Returns the first resolved IP address string. Raises UnsafeUrlError if the
    host is missing, unresolvable, or resolves to a disallowed address.
    """
    if not host or not isinstance(host, str):
        raise UnsafeUrlError("host must be a non-empty string")
    return _resolve_checked(host, _is_blocked_ip)


def assert_safe_url(url: str) -> str:
    """
    Validate that `url` is http(s) and does not resolve to a disallowed address:
    always loopback, link-local (cloud metadata), multicast and unspecified; and
    private ranges too unless private_targets_allowed(). Returns the url
    unchanged if safe, raises UnsafeUrlError if not.
    """
    _resolve_checked(_http_hostname(url), _is_blocked_ip)
    return url


def assert_safe_external_webhook_url(url: str) -> str:
    """
    Stricter sibling of assert_safe_url() for arbitrary user-configured EXTERNAL
    webhook endpoints (Slack/Teams/generic outbound webhooks). There is never a
    legitimate reason for these to target private address space, so only public
    addresses pass, whatever private_targets_allowed() says.
    """
    _resolve_checked(_http_hostname(url), _is_internal_ip)
    return url


# Any header that looks like a credential, not a fixed list: GitLab sends its token
# as PRIVATE-TOKEN, others as X-Api-Key and so on.
_SENSITIVE_HEADER_RE = re.compile(r'auth|cookie|token|key|secret|password', re.IGNORECASE)


def _origin(url: str) -> tuple:
    parsed = urlparse(url)
    return (parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))


def _keeps_credentials(current_url: str, next_url: str) -> bool:
    """Same origin, or the same host moving from http:80 to https:443 (as `requests` does)."""
    current, following = _origin(current_url), _origin(next_url)
    return current == following or (
        current[1] == following[1] and current[0::2] == ('http', 80)
        and following[0::2] == ('https', 443))


def safe_request(
    method: str,
    url: str,
    max_redirects: int = _MAX_REDIRECTS,
    validator=assert_safe_url,
    **kwargs,
) -> requests.Response:
    """
    SSRF-safe drop-in for requests.request()/get()/post()/etc.

    assert_safe_url() only validates the URL you hand it — it has no say over
    what happens next. If the caller then lets `requests` auto-follow
    redirects (the default), a server that passed validation can 302 straight
    to a blocked target (e.g. the cloud metadata endpoint) and `requests`
    will silently follow it, since redirect-following happens inside
    urllib3 with zero knowledge of this app's SSRF policy. This validates
    every hop — the original URL and every `Location` the response points at
    — before connecting to it, and raises UnsafeUrlError instead of
    following anywhere unvalidated.

    `validator` defaults to assert_safe_url but can be swapped for a
    stricter/different policy (must raise on rejection, not return bool) —
    e.g. api_gateway.py's outbound platform webhooks intentionally also block
    RFC1918 (arbitrary user-configured external endpoints, not the
    self-hosted-internal-tool trust model assert_safe_url is designed for),
    and must not have that stricter policy silently loosened on a redirect hop.

    Also drops credential-looking headers when a redirect crosses to a different
    origin (scheme+host+port) — otherwise a
    caller-supplied base_url (Grafana/SonarQube/Nexus/etc., typically called
    with a bearer token in headers) that gets redirected to a different host
    would hand that live credential to whatever responded with the redirect.

    Does not address DNS-rebinding (the IP validated here vs. the IP requests
    actually connects to a moment later) — see CLAUDE_RUNBOOK.md.
    """
    kwargs.pop('allow_redirects', None)
    current_url = url
    for _ in range(max_redirects + 1):
        validator(current_url)
        response = requests.request(method, current_url, allow_redirects=False, **kwargs)
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get('Location')
            if not location:
                return response
            next_url = urljoin(current_url, location)
            if not _keeps_credentials(current_url, next_url):
                if kwargs.get('headers'):
                    kwargs['headers'] = {
                        k: v for k, v in kwargs['headers'].items()
                        if not _SENSITIVE_HEADER_RE.search(k)
                    }
                kwargs.pop('auth', None)  # e.g. Nexus's HTTPBasicAuth tuple
            if kwargs.get('stream'):
                response.close()
            kwargs.pop('params', None)  # the Location is the whole next URL
            current_url = next_url
            continue
        return response
    raise UnsafeUrlError(f"Too many redirects (>{max_redirects}) resolving {url!r}")
