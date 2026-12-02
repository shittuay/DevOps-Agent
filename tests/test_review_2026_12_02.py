"""2026-12-02 scheduled review: the API-gateway pages' buttons.

The Webhooks page and the API dashboard call /webhooks/<id>/test (and toggle,
revoke) with fetch() and read the reply as JSON, but the routes only ever
redirected to an HTML page, so "Test" threw inside response.json() and showed
nothing, and every click left a stray flash message for the next page load.
"""
from pathlib import Path
from unittest.mock import patch

import pytest

from services.api_gateway import APIGatewayService

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def webhook(app, test_user):
    svc = APIGatewayService()
    wh = svc.create_webhook(user_id=test_user.id, name='hook', url='https://example.com/hook', events=['*'])
    yield wh
    from models import db
    db.session.rollback()
    try:
        svc._get_webhook_model().query.delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


def test_test_button_gets_json(authenticated_client, webhook):
    with patch.object(APIGatewayService, 'test_webhook', return_value={'success': False, 'status_code': 500}):
        r = authenticated_client.post(f'/api-gateway/webhooks/{webhook.id}/test', headers={'Accept': '*/*'})
    assert r.status_code == 200
    assert r.get_json() == {'success': False, 'status_code': 500, 'error': 'The endpoint answered HTTP 500.'}


def test_toggle_and_missing_webhook_json(authenticated_client, webhook):
    r = authenticated_client.post(f'/api-gateway/webhooks/{webhook.id}/toggle', headers={'Accept': '*/*'})
    assert r.get_json() == {'success': True}
    r = authenticated_client.post('/api-gateway/webhooks/999999/toggle', headers={'Accept': '*/*'})
    assert r.status_code == 404


def test_browser_navigation_still_redirects(authenticated_client, webhook):
    r = authenticated_client.post(
        f'/api-gateway/webhooks/{webhook.id}/toggle',
        headers={'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8'},
    )
    assert r.status_code == 302


def test_delivery_error_text_not_echoed(app, test_user, webhook):
    with patch('services.api_gateway._is_safe_webhook_url', return_value=True), \
            patch('services.api_gateway.safe_request', side_effect=RuntimeError('connect to 10.0.0.5:8443 refused')):
        result = APIGatewayService().test_webhook(webhook.id, test_user.id)
    assert result == {'success': False, 'error': 'Could not reach the webhook URL.'}


@pytest.mark.parametrize('name', ['dashboard.html', 'keys.html', 'webhooks.html'])
def test_names_escaped(name):
    src = (ROOT / 'templates' / 'api_gateway' / name).read_text()
    assert 'function esc(' in src
    for raw in ('${key.name}', '${k.name}', '${wh.name}', '${w.name}', '${w.url.', '${wh.url.'):
        assert raw not in src
