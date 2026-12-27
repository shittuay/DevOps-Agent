"""Guards for the 2026-12-27 scheduled review: GCP key SSRF, unconfirmed public ingress,
and GCP tools that reported success before the operation had finished."""
import concurrent.futures
import http.server
import json
import threading
from unittest.mock import MagicMock, patch

import pytest

GOOGLE_TOKEN_URI = 'https://oauth2.googleapis.com/token'


@pytest.fixture(scope='module')
def key_pem():
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import rsa
    return rsa.generate_private_key(65537, 2048).private_bytes(
        s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()).decode()


def _key(pem, **extra):
    return {'type': 'service_account', 'client_email': 'a@b.c', 'private_key': pem,
            'token_uri': GOOGLE_TOKEN_URI, **extra}


# ---- GCP service-account keys ----

def test_hosts_in_a_key_are_replaced(key_pem):
    from google.oauth2 import service_account
    from services.credential_service import google_service_account_info

    info = google_service_account_info(json.dumps(_key(
        key_pem, token_uri='http://127.0.0.1/admin', universe_domain='evil.example')))
    creds = service_account.Credentials.from_service_account_info(info)
    assert creds._token_uri == GOOGLE_TOKEN_URI
    assert creds.universe_domain == 'googleapis.com'


@pytest.mark.parametrize('raw', ['[1]', '5', 'null', '{"type": "authorized_user"}', '{}'])
def test_other_json_is_refused_not_an_error(raw):
    from services.credential_service import save_user_gcp_credentials
    assert save_user_gcp_credentials(1, 'p', raw) == (False, 'Invalid service account JSON format')


def test_saving_a_key_never_calls_the_host_it_names(key_pem, monkeypatch):
    """The real google-auth stack, with a local server standing in for an internal service."""
    from services.credential_service import save_user_gcp_credentials
    hits = []

    class Internal(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b'INTERNAL-ONLY-BODY')

        def log_message(self, *args):
            pass

    server = http.server.HTTPServer(('127.0.0.1', 0), Internal)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'
    monkeypatch.setenv('NO_PROXY', '127.0.0.1')

    # Google itself is unreachable here; only calls to the named host matter.
    import requests
    real = requests.Session.request

    def only_local(self, method, url, **kwargs):
        if not url.startswith(base):
            raise RuntimeError('blocked in test')
        return real(self, method, url, **kwargs)

    monkeypatch.setattr(requests.Session, 'request', only_local)
    try:
        ok, message = save_user_gcp_credentials(1, 'p', json.dumps(_key(key_pem, token_uri=base + '/admin')))
    finally:
        server.shutdown()
        server.server_close()
    assert not ok
    assert hits == []
    assert 'INTERNAL-ONLY-BODY' not in message


def test_keys_saved_before_the_fix_are_pinned_when_loaded(app, db_session, key_pem, monkeypatch):
    import os
    from models import User, UserCloudCredential, db
    from services.credential_service import get_user_gcp_credentials, get_user_gcp_credentials_file

    monkeypatch.setenv('SECRET_KEY', 'test-only-key')
    user = User(email='gcp-pin@example.com', username='gcppin')
    user.set_password('Str0ng-Passw0rd!')
    db.session.add(user)
    db.session.flush()
    cred = UserCloudCredential(user_id=user.id, cloud_provider='gcp', is_active=True)
    cred.set_credentials({'project_id': 'p',
                          'service_account_json': _key(key_pem, token_uri='http://127.0.0.1/admin')})
    db.session.add(cred)
    db.session.commit()

    assert get_user_gcp_credentials(user.id)['service_account_json']['token_uri'] == GOOGLE_TOKEN_URI
    path, *_ = get_user_gcp_credentials_file(user.id)
    try:
        with open(path) as f:
            assert json.load(f)['token_uri'] == GOOGLE_TOKEN_URI
    finally:
        os.remove(path)


# ---- create_security_group (runs without confirmation) ----

@pytest.mark.parametrize('rule', [
    {'port': 22},
    {'port': 22, 'cidr': '0.0.0.0/0'},
    {'port': 22, 'cidr': '0.0.0.0/1'},
    {'port': 22, 'cidr': '::/0'},
    {'port': 22, 'cidr': 'anywhere'},
])
def test_security_group_refuses_public_or_unstated_sources(rule):
    from src.tools import aws_tools
    with patch.object(aws_tools, '_get_boto_client') as client:
        result = aws_tools.create_security_group('g', 'd', ingress_rules=[rule])
    assert result['success'] is False
    client.assert_not_called()


def test_security_group_with_named_sources_still_works():
    from src.tools import aws_tools
    ec2 = MagicMock()
    ec2.create_security_group.return_value = {'GroupId': 'sg-1'}
    with patch.object(aws_tools, '_get_boto_client', return_value=ec2), \
            patch.object(aws_tools, '_get_effective_region', return_value='us-east-1'):
        result = aws_tools.create_security_group('g', 'd', ingress_rules=[
            {'port': 443, 'cidr': '203.0.113.10/32'}, {'port': 80, 'cidr': '10.0.0.0/8'}])
    assert result['success'] is True
    assert ec2.authorize_security_group_ingress.call_count == 2


def test_failed_rule_does_not_leave_a_group_behind():
    from src.tools import aws_tools
    ec2 = MagicMock()
    ec2.create_security_group.return_value = {'GroupId': 'sg-1'}
    ec2.authorize_security_group_ingress.side_effect = RuntimeError('rule refused')
    with patch.object(aws_tools, '_get_boto_client', return_value=ec2):
        result = aws_tools.create_security_group('g', 'd', ingress_rules=[{'cidr': '203.0.113.10/32'}])
    assert result == {'success': False, 'error': 'rule refused'}
    ec2.delete_security_group.assert_called_once_with(GroupId='sg-1')


def test_cloudformation_fallback_keeps_the_port():
    from services.iac_fallback import generate_cloudformation
    out = generate_cloudformation('create_security_group', {
        'group_name': 'g', 'description': 'd',
        'ingress_rules': [{'protocol': 'tcp', 'port': 443, 'cidr': '203.0.113.10/32'}]})
    rule = json.loads(out['template'])['Resources']['SecurityGroup']['Properties']['SecurityGroupIngress'][0]
    assert (rule['FromPort'], rule['ToPort']) == (443, 443)


# ---- GCP operations ----

def _firewall(client_method, operation, call):
    from google.cloud import compute_v1
    from src.tools import gcp_tools
    client = MagicMock()
    getattr(client, client_method).return_value = operation
    with patch.object(gcp_tools, '_get_gcp_credentials_kwargs', return_value={}), \
            patch.object(gcp_tools, '_resolve_project_id', return_value='p'), \
            patch.object(compute_v1, 'FirewallsClient', return_value=client):
        return call(gcp_tools), client


def test_failed_operation_is_reported_as_failure():
    operation = MagicMock()
    operation.result.side_effect = RuntimeError('quota exceeded')
    result, _ = _firewall('insert', operation,
                          lambda t: t.create_firewall_rule('r', source_ranges=['203.0.113.10/32']))
    assert result == {'success': False, 'error': 'quota exceeded'}


def test_running_operation_is_not_called_done():
    operation = MagicMock()
    operation.result.side_effect = concurrent.futures.TimeoutError()
    result, _ = _firewall('delete', operation, lambda t: t.delete_firewall_rule('r'))
    assert result['status'] == 'in_progress'
    assert 'Successfully' not in result['message']


def test_finished_operation_is_done():
    result, _ = _firewall('delete', MagicMock(), lambda t: t.delete_firewall_rule('r'))
    assert (result['success'], result['status']) == (True, 'done')


def test_ingress_rule_needs_a_source():
    result, client = _firewall('insert', MagicMock(), lambda t: t.create_firewall_rule('r'))
    assert result['success'] is False and 'source_ranges' in result['error']
    client.insert.assert_not_called()


def test_egress_rule_sends_no_source_ranges():
    result, client = _firewall('insert', MagicMock(),
                               lambda t: t.create_firewall_rule('r', direction='EGRESS'))
    assert result['success'] is True
    assert list(client.insert.call_args.kwargs['firewall_resource'].source_ranges) == []


# ---- Settings ----

@pytest.mark.parametrize('url,kind', [
    ('https://evil.example/hooks.slack.com', 'slack'),
    ('https://hooks.slack.com.evil.example/x', 'slack'),
    ('https://hooks.slack.com/x', '<img src=x>'),
    (None, 'teams'),
])
def test_notification_channel_checks(url, kind):
    from app import _validate_webhook_url
    with patch('src.utils.network_safety.assert_safe_external_webhook_url'):
        assert _validate_webhook_url(url, kind)
        assert _validate_webhook_url('https://hooks.slack.com/services/x', 'slack') is None


def test_settings_escapes_api_key_names():
    with open('templates/settings.html', encoding='utf-8') as f:
        page = f.read()
    assert "${k.name" not in page
    assert "_escBudget(k.name" in page
