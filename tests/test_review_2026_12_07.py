"""2026-12-07 scheduled review.

- key_ip_allowed compared with `in`, so an allow-list stored as a string (the
  /api/v1 key endpoints stored whatever JSON they were sent) was a substring test:
  allowed_ips="11.22.33.44" let 1.22.33.4 through.
- /api/v1/api-keys POST/PATCH and /api/v1/users/me PATCH stored request values
  unchecked (any rate_limit, any avatar_color, non-string names), unlike the
  website forms for the same fields.
- /api/dashboard/sync/status/<task_id> answered for any task id, not only the
  caller's, and echoed exception text.
"""
from types import SimpleNamespace

import pytest

from services.api_key_service import (
    key_ip_allowed, normalize_allowed_ips, normalize_rate_limit,
)


def _key(ips):
    return SimpleNamespace(scopes=['read'], allowed_ips=ips)


def test_string_allow_list_is_not_a_substring_test():
    assert not key_ip_allowed(_key('11.22.33.44'), '1.22.33.4')
    assert key_ip_allowed(_key('11.22.33.44'), '11.22.33.44')
    assert key_ip_allowed(_key('10.0.0.1, 10.0.0.2'), '10.0.0.2')


def test_allow_list_accepts_networks_and_fails_closed():
    assert key_ip_allowed(_key(['10.0.0.0/24']), '10.0.0.9')
    assert not key_ip_allowed(_key(['10.0.0.0/24']), '10.0.1.9')
    assert not key_ip_allowed(_key(['not-an-ip']), '10.0.0.1')
    assert not key_ip_allowed(_key(['10.0.0.1']), 'garbage')
    assert key_ip_allowed(_key([]), None)


def test_normalizers():
    assert normalize_allowed_ips(['10.0.0.1', '10.0.0.0/8']) == ['10.0.0.1/32', '10.0.0.0/8']
    assert normalize_allowed_ips(None) == []
    with pytest.raises(ValueError):
        normalize_allowed_ips(['10.0.0.1; drop'])
    assert normalize_rate_limit(10 ** 9) == 100000
    assert normalize_rate_limit(0) == 1
    for bad in ('abc', None, True, 5.5, [1]):
        with pytest.raises(ValueError):
            normalize_rate_limit(bad)


def test_v1_create_key_validates(client, api_headers):
    bad_bodies = [
        {'name': 'x', 'allowed_ips': '11.22.33.44; x'},
        {'name': 'x', 'rate_limit': 'lots'},
        {'name': 'x', 'expires_days': -5},
        {'name': 'x', 'expires_days': 10 ** 9},
        {'name': {'a': 1}},
        {'name': 'x' * 101},
        {'name': 'x', 'scopes': 'read'},
    ]
    for body in bad_bodies:
        r = client.post('/api/v1/api-keys', json=body, headers=api_headers)
        assert r.status_code == 400, (body, r.status_code, r.get_data(as_text=True))

    r = client.post('/api/v1/api-keys', headers=api_headers, json={
        'name': 'ci', 'scopes': ['agent'], 'allowed_ips': '11.22.33.44',
        'rate_limit': 10 ** 9, 'expires_days': 30})
    assert r.status_code == 201, r.get_data(as_text=True)
    made = r.get_json()['api_key']
    assert made['allowed_ips'] == ['11.22.33.44/32']
    assert made['rate_limit'] == 100000


def test_v1_patch_key_changes_nothing_on_a_bad_field(client, api_headers, test_api_key):
    from models import APIKey
    key_id = test_api_key['model'].id
    r = client.patch(f'/api/v1/api-keys/{key_id}', headers=api_headers,
                     json={'name': 'renamed', 'rate_limit': 'nope'})
    assert r.status_code == 400
    assert APIKey.query.get(key_id).name == 'Test API Key'


def test_v1_profile_patch_validates(client, api_headers, test_user):
    from models import User
    for body in ({'avatar_color': 'red;x:y'}, {'full_name': {'x': 1}},
                 {'full_name': 'x' * 121}, {'language': '<script>'}):
        r = client.patch('/api/v1/users/me', json=body, headers=api_headers)
        assert r.status_code == 400, body
    r = client.patch('/api/v1/users/me', headers=api_headers,
                     json={'avatar_color': '#112233', 'full_name': '  Ada  ', 'language': 'pt-BR'})
    assert r.status_code == 200
    user = User.query.get(test_user.id)
    assert (user.avatar_color, user.full_name, user.language) == ('#112233', 'Ada', 'pt-BR')


def test_sync_status_only_for_own_task(authenticated_client):
    r = authenticated_client.get('/api/dashboard/sync/status/someone-elses-task')
    assert r.status_code == 404
