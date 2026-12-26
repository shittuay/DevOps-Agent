"""Regression: rotating an API key must enforce ownership (same IDOR class as the
webhook delete/toggle/test bug) and revoke the old key.
"""
import pytest

from services.api_key_service import api_key_service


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
    from models import APIKey
    key, _plain = api_key_service.create_key(user_id=1, name='k', scopes=['read'])
    # A different user may not rotate it.
    assert api_key_service.rotate_key(key.id, user_id=2)[0] is None
    assert db_session.get(APIKey, key.id).is_active is True


def test_rotate_owner_succeeds_and_revokes_old(app, db_session):
    from models import APIKey
    old, _plain = api_key_service.create_key(user_id=1, name='k', scopes=['read'])
    old_id = old.id

    new_key, plain = api_key_service.rotate_key(old_id, user_id=1)
    assert new_key is not None and plain
    assert new_key.user_id == 1
    # Old key is revoked, new key is active.
    assert db_session.get(APIKey, old_id).is_active is False
    assert new_key.is_active is True
