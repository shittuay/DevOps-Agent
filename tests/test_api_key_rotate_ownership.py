"""Regression: rotating an API key must enforce ownership (same IDOR class as the
webhook delete/toggle/test bug) and revoke the old key.
"""
import pytest

from services.api_key_service import api_key_service as svc


@pytest.fixture(autouse=True)
def _cleanup(app):
    yield
    from models import db, APIKey
    db.session.rollback()
    try:
        APIKey.query.delete()
        db.session.commit()
    except Exception:
        db.session.rollback()


def test_rotate_rejects_non_owner(app, db_session):
    _key, _plain = svc.create_key(user_id=1, name='k', scopes=['read'])
    # A different user may not rotate it.
    assert svc.rotate_key(_key.id, user_id=2)[0] is None
    assert _key.is_active is True


def test_rotate_owner_succeeds_and_revokes_old(app, db_session):
    from models import APIKey
    old, _plain = svc.create_key(user_id=1, name='k', scopes=['read'])
    old_id = old.id

    new_key, _plain = svc.rotate_key(old_id, user_id=1)
    assert new_key.user_id == 1
    # Old key is revoked, new key is active.
    assert APIKey.query.get(old_id).is_active is False
    assert new_key.is_active is True
