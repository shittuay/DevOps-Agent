"""The real client address behind Cloudflare and nginx.

Production is Cloudflare -> nginx -> gunicorn. nginx appends its peer (a Cloudflare
edge) to X-Forwarded-For and ProxyFix(x_for=1) takes that last entry, so
``request.remote_addr`` is a Cloudflare edge address, shared by every visitor routed
through the same data centre. Rate limits keyed on it put unrelated users in one
bucket (ten failed logins from anyone near you lock you out of /login for a minute),
and API-key IP allow-lists compare the customer's address with Cloudflare's, so they
never match.

``CF-Connecting-IP`` carries the real client, but anyone who reaches the origin
directly can set it. It is trusted only when the request itself came from one of
Cloudflare's published ranges (https://www.cloudflare.com/ips/). Add ranges without a
code change through ``TRUSTED_PROXY_CIDRS`` (comma separated).
"""
import ipaddress
import os
from functools import lru_cache
from typing import Optional

from flask import has_request_context, request

CLOUDFLARE_RANGES = (
    '173.245.48.0/20', '103.21.244.0/22', '103.22.200.0/22', '103.31.4.0/22',
    '141.101.64.0/18', '108.162.192.0/18', '190.93.240.0/20', '188.114.96.0/20',
    '197.234.240.0/22', '198.41.128.0/17', '162.158.0.0/15', '104.16.0.0/13',
    '104.24.0.0/14', '172.64.0.0/13', '131.0.72.0/22',
    '2400:cb00::/32', '2606:4700::/32', '2803:f800::/32', '2405:b500::/32',
    '2405:8100::/32', '2a06:98c0::/29', '2c0f:f248::/32',
)


@lru_cache(maxsize=1)
def _trusted_networks():
    extra = [c.strip() for c in os.environ.get('TRUSTED_PROXY_CIDRS', '').split(',') if c.strip()]
    networks = []
    for cidr in (*CLOUDFLARE_RANGES, *extra):
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return tuple(networks)


def _parse(value: Optional[str]):
    try:
        return ipaddress.ip_address((value or '').strip())
    except ValueError:
        return None


def is_trusted_proxy(address: Optional[str]) -> bool:
    ip = _parse(address)
    return bool(ip) and any(ip in net for net in _trusted_networks() if net.version == ip.version)


def client_ip(req=None) -> Optional[str]:
    """The visitor's address: CF-Connecting-IP from a Cloudflare edge, else remote_addr."""
    if req is None:
        if not has_request_context():
            return None
        req = request
    remote = req.remote_addr
    if is_trusted_proxy(remote):
        forwarded = _parse(req.headers.get('CF-Connecting-IP'))
        if forwarded:
            return str(forwarded)
    return remote
