"""2026-12-03 scheduled review.

1. Behind Cloudflare, request.remote_addr is a Cloudflare edge address. Rate limits,
   API-key IP allow-lists and login IP records must use the visitor's address, and
   CF-Connecting-IP may only be believed when the request came from Cloudflare.
2. The unauthenticated /api/v1 health and status endpoints must not echo driver
   errors or publish user/conversation totals.
"""
import pathlib
import re

from flask import Flask

from src.utils.client_ip import client_ip, is_trusted_proxy

ROOT = pathlib.Path(__file__).resolve().parent.parent
_flask = Flask(__name__)

CF_EDGE = '172.70.1.2'  # inside 172.64.0.0/13
VISITOR = '203.0.113.7'


def _ip(remote, header=None):
    headers = {'CF-Connecting-IP': header} if header else {}
    with _flask.test_request_context('/', headers=headers, environ_base={'REMOTE_ADDR': remote}):
        return client_ip()


def test_cloudflare_edge_header_is_used():
    assert _ip(CF_EDGE, VISITOR) == VISITOR


def test_ipv6_cloudflare_edge_header_is_used():
    assert _ip('2606:4700::1', '2001:db8::5') == '2001:db8::5'


def test_header_from_a_direct_caller_is_ignored():
    # Anyone who reaches the origin directly could otherwise pick any address per
    # request and slip every IP-keyed rate limit.
    assert _ip('198.51.100.9', VISITOR) == '198.51.100.9'


def test_garbage_header_falls_back_to_remote_addr():
    assert _ip(CF_EDGE, 'not-an-ip') == CF_EDGE


def test_trusted_ranges():
    assert is_trusted_proxy(CF_EDGE)
    assert not is_trusted_proxy('127.0.0.1')
    assert not is_trusted_proxy(None)


def test_no_request_context_returns_none():
    assert client_ip() is None


def test_limiter_keys_on_the_visitor():
    src = (ROOT / 'extensions.py').read_text()
    assert 'get_remote_address' not in src
    assert 'client_ip()' in src


def test_no_ip_decision_reads_remote_addr_directly():
    # Allow-lists, login records and rate limits all go through client_ip().
    for rel in ('app.py', 'routes/auth.py', 'routes/mcp.py', 'routes/api_gateway.py',
                'routes/sso_auth.py', 'routes/workflows.py', 'services/api_key_service.py',
                'services/api_gateway.py', 'services/currency_detection.py'):
        src = (ROOT / rel).read_text()
        assert not re.search(r'request\.remote_addr', src), rel
        assert "headers.get('X-Forwarded-For')" not in src, rel


def test_public_health_hides_errors_and_counts(client, monkeypatch):
    from models import db

    def boom(*a, **k):
        raise RuntimeError('connection to server at "db.internal" failed for user "devops"')

    monkeypatch.setattr(db.session, 'execute', boom)
    resp = client.get('/api/v1/health/detailed')
    assert resp.status_code == 503
    assert b'db.internal' not in resp.data and b'devops"' not in resp.data

    resp = client.get('/api/v1/status')
    body = resp.get_json()
    assert resp.status_code == 200
    assert 'metrics' not in body
    assert b'total_users' not in resp.data
