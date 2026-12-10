"""2026-12-10 scheduled review: notification channels and integration URL binding."""
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def no_dns(monkeypatch):
    import socket
    monkeypatch.setattr(socket, 'getaddrinfo',
                        lambda *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('93.184.216.34', 443))])


def _post(client, **body):
    base = {'name': 'Ops', 'channel_type': 'slack',
            'webhook_url': 'https://hooks.slack.com/services/T0/B0/x'}
    base.update(body)
    return client.post('/api/notification-channels', json=base)


def test_slack_host_is_compared_not_substring_matched(authenticated_client, no_dns):
    resp = _post(authenticated_client, webhook_url='https://example.com/hooks.slack.com/x')
    assert resp.status_code == 400
    resp = _post(authenticated_client, webhook_url='https://hooks.slack.com.example.com/x')
    assert resp.status_code == 400


def test_channel_type_must_be_slack_or_teams(authenticated_client, no_dns):
    resp = _post(authenticated_client, channel_type='<svg onload=alert()>')
    assert resp.status_code == 400
    assert _post(authenticated_client).status_code == 201
    assert _post(authenticated_client, channel_type='teams',
                 webhook_url='https://example.webhook.office.com/x').status_code == 201


def test_toggles_must_be_booleans(authenticated_client, no_dns):
    assert _post(authenticated_client, notify_cost='yes').status_code == 400
    ch = _post(authenticated_client).get_json()['channel']
    resp = authenticated_client.put(f"/api/notification-channels/{ch['id']}", json={'is_active': 'no'})
    assert resp.status_code == 400
    resp = authenticated_client.put(f"/api/notification-channels/{ch['id']}", json={'is_active': False})
    assert resp.status_code == 200 and resp.get_json()['channel']['is_active'] is False


def test_teams_channel_can_be_tested(authenticated_client, no_dns):
    ch = _post(authenticated_client, channel_type='teams',
               webhook_url='https://example.webhook.office.com/x').get_json()['channel']
    fake = MagicMock(status_code=202, text='')
    with patch('src.utils.network_safety.safe_request', return_value=fake) as sent:
        resp = authenticated_client.post(f"/api/notification-channels/{ch['id']}/test")
    assert resp.get_json()['success'] is True
    payload = sent.call_args.kwargs['json']
    assert 'blocks' not in payload


def test_settings_page_escapes_channel_type():
    import pathlib
    html = pathlib.Path(__file__).resolve().parents[1].joinpath('templates/settings.html').read_text()
    assert '>${ch.channel_type}<' not in html


def test_saved_secret_not_sent_when_no_url_was_saved(app, test_user):
    """A saved row without a URL has no origin to bind to; a chat-named URL is refused."""
    from services import integration_credentials as ic
    with app.app_context(), patch.object(ic, 'load', return_value={'token': 's3cret', 'username': 'u'}):
        with pytest.raises(ic.IntegrationNotConnected):
            ic.resolve('jenkins', test_user.id, caller_url='https://attacker.example')
        # GitLab's default host still works when the row predates saving it.
        values = ic.resolve('gitlab', test_user.id, caller_url='https://gitlab.com')
        assert values['token'] == 's3cret'
