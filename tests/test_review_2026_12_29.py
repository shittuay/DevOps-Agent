"""2026-12-29 scheduled review: SSRF guard gaps, credential-leaking redirects,
unbounded probe downloads, and SSO role/lock checks."""
import ipaddress
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest
from requests import Response

from src.tools import verification_tools
from src.utils import network_safety
from src.utils.network_safety import (
    UnsafeUrlError, assert_safe_external_webhook_url, assert_safe_host, assert_safe_url, safe_request)


@pytest.fixture(autouse=True)
def _hosted_site(monkeypatch):
    monkeypatch.delenv('ALLOW_PRIVATE_NETWORK_TARGETS', raising=False)
    monkeypatch.delenv('DEVOPS_AGENT_HOST_TOOLS', raising=False)


def _resolves_to(ip):
    family = socket.AF_INET6 if ':' in ip else socket.AF_INET
    return patch('src.utils.network_safety.socket.getaddrinfo',
                 return_value=[(family, socket.SOCK_STREAM, 6, '', (ip, 0))])


# ---- private addresses -----------------------------------------------------

@pytest.mark.parametrize('ip', ['10.0.5.20', '192.168.1.1', '172.20.0.1', '100.64.0.1',
                                'fd12::1', 'fec0::1'])
def test_hosted_site_refuses_the_servers_own_network(ip):
    with _resolves_to(ip):
        for check, arg in ((assert_safe_url, 'http://target.example/'),
                           (assert_safe_host, 'target.example'),
                           (assert_safe_external_webhook_url, 'http://target.example/')):
            with pytest.raises(UnsafeUrlError):
                check(arg)


def test_self_hosted_install_can_reach_private_tools(monkeypatch):
    monkeypatch.setenv('DEVOPS_AGENT_HOST_TOOLS', 'true')
    assert assert_safe_host('192.168.1.1') == '192.168.1.1'
    monkeypatch.setenv('ALLOW_PRIVATE_NETWORK_TARGETS', 'false')
    with pytest.raises(UnsafeUrlError):
        assert_safe_host('192.168.1.1')


# ---- IPv4 inside IPv6 ------------------------------------------------------

@pytest.mark.parametrize('ip', ['::ffff:127.0.0.1', '::ffff:169.254.169.254', '64:ff9b::7f00:1',
                                '2002:7f00:1::', 'fd00:ec2::254'])
def test_loopback_and_metadata_blocked_in_ipv6_form_everywhere(ip, monkeypatch):
    monkeypatch.setenv('ALLOW_PRIVATE_NETWORK_TARGETS', 'true')
    with _resolves_to(ip), pytest.raises(UnsafeUrlError):
        assert_safe_url('http://target.example/')


def test_mapped_addresses_are_judged_as_ipv4():
    """Python before 3.10.16 (the server runs 3.10.12) calls ::ffff:127.0.0.1 not loopback,
    so the guard must unwrap it instead of asking the IPv6 object."""
    assert network_safety._effective_ip('::ffff:127.0.0.1') == ipaddress.ip_address('127.0.0.1')


@pytest.mark.parametrize('ip', ['93.184.216.34', '2606:4700::1111'])
def test_public_addresses_still_pass(ip):
    with _resolves_to(ip):
        assert assert_safe_url('https://target.example/x') == 'https://target.example/x'
        assert assert_safe_external_webhook_url('https://target.example/x')


def test_malformed_url_is_refused_not_raised():
    with pytest.raises(UnsafeUrlError):
        assert_safe_url('http://[::1/')


# ---- redirects -------------------------------------------------------------

def _follow(start, location, **kwargs):
    redirect, ok = Response(), Response()
    redirect.status_code, ok.status_code = 302, 200
    redirect.headers['Location'] = location
    with _resolves_to('93.184.216.34'), \
            patch('src.utils.network_safety.requests.request', side_effect=[redirect, ok]) as req:
        safe_request('GET', start, **kwargs)
    return req.call_args_list[1].kwargs


def test_gitlab_token_is_not_sent_to_another_host():
    sent = _follow('https://gitlab.example/api', 'https://evil.example/',
                   headers={'PRIVATE-TOKEN': 'x', 'X-Api-Key': 'y', 'Accept': 'json'},
                   params={'ref': 'main'})
    assert sent['headers'] == {'Accept': 'json'}
    assert 'params' not in sent


def test_token_survives_http_to_https_on_the_same_host():
    sent = _follow('http://gitlab.example/api', 'https://gitlab.example/api',
                   headers={'PRIVATE-TOKEN': 'x'})
    assert sent['headers'] == {'PRIVATE-TOKEN': 'x'}
    sent = _follow('https://gitlab.example/api', 'http://gitlab.example/api',
                   headers={'PRIVATE-TOKEN': 'x'})
    assert sent['headers'] == {}


# ---- probes ----------------------------------------------------------------

def test_http_check_does_not_download_an_endless_body():
    sent = []
    stopped = threading.Event()

    class Endless(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            try:
                while len(sent) < 2000:  # 128 MB if nobody hangs up
                    self.wfile.write(b'x' * 65536)
                    sent.append(1)
            except OSError:
                pass
            stopped.set()

        def log_message(self, *args):
            pass

    server = HTTPServer(('127.0.0.1', 0), Endless)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        with patch.object(verification_tools, 'assert_safe_url'), \
                patch.object(network_safety, '_is_blocked_ip', return_value=False):
            out = verification_tools.http_check(f'http://127.0.0.1:{server.server_port}/')
        assert out['status_code'] == 200
        assert out['body_snippet'] == 'x' * 500
        assert stopped.wait(10) and len(sent) < 2000
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize('given,used', [(99999, 30), (5, 5), (0, 10), (-1, 10), (None, 10), ('x', 10)])
def test_probe_timeout_is_bounded(given, used):
    assert verification_tools._clamp_timeout(given, 10) == used


# ---- SSO -------------------------------------------------------------------

@pytest.fixture
def sso_org():
    import secrets
    from app import app
    from models import Organization, OrganizationDomain, User, db
    with app.app_context():
        db.create_all()
        tag = secrets.token_hex(4)
        owner = User(email=f'owner-{tag}@{tag}.example', username=f'owner{tag}', email_verified=True)
        owner.set_password(secrets.token_urlsafe(12))
        db.session.add(owner)
        db.session.flush()
        org = Organization(name=tag, slug=tag, owner_id=owner.id, sso_enabled=True,
                           sso_provider='google', sso_config={'provider': 'google'})
        db.session.add(org)
        db.session.flush()
        db.session.add(OrganizationDomain(organization_id=org.id, domain=f'{tag}.example', verified=True))
        db.session.commit()
        yield org, owner, tag
        db.session.rollback()


def _identity(email):
    from services.sso_service import Identity
    return Identity(subject='s', email=email, email_verified=True, name='N', provider='google')


def test_sso_default_role_cannot_be_owner(sso_org):
    """An org admin could post default_role=owner, then sign in as a new SSO user and own the org."""
    from services import sso_service
    org, _, _ = sso_org
    form = {'provider': 'google', 'client_id': 'c', 'client_secret': 'shh', 'default_role': 'owner'}
    ok, error = sso_service.save_config(org.id, form)
    assert not ok and 'role' in error
    assert sso_service.save_config(org.id, {**form, 'default_role': 'viewer'})[0]


def test_stored_owner_default_role_is_not_honoured(sso_org):
    from models import OrganizationMember, db
    from services import sso_service
    org, _, tag = sso_org
    org.sso_config = {'provider': 'google', 'default_role': 'owner'}
    db.session.commit()
    user, created = sso_service.find_or_provision_user(org, _identity(f'new@{tag}.example'))
    assert created
    assert OrganizationMember.query.filter_by(user_id=user.id).one().role == 'member'


def test_locked_account_cannot_sign_in_through_sso(sso_org):
    from datetime import timedelta
    from models import db
    from services import sso_service
    from src.utils.timeutils import utcnow
    org, owner, _ = sso_org
    owner.locked_until = utcnow() + timedelta(hours=24)
    db.session.commit()
    with pytest.raises(sso_service.SSOError, match='locked'):
        sso_service.find_or_provision_user(org, _identity(owner.email))
