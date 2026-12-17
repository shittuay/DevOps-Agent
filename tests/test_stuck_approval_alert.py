"""Approved runs that never report back are alerted after two minutes.

2026-12-14: a workflow's create_ec2_instance was confirmed, the instance was
created, and the card said "Running" for over five minutes. Nothing alerted anyone;
the owner found out by running the workflow again.
"""
from datetime import timedelta

import pytest

from tests.test_approval_self_confirm import people, _request_for  # noqa: F401 (fixture)


@pytest.fixture
def pushes(monkeypatch):
    sent = []
    from services import push_service
    monkeypatch.setattr(push_service, 'send_async',
                        lambda ids, payload: sent.append((list(ids), payload)))
    return sent


def _approved(user, minutes_ago, executed=False):
    from models import db
    from src.utils.timeutils import utcnow
    req = _request_for(user)
    req.status = 'executed' if executed else 'approved'
    req.decided_at = utcnow() - timedelta(minutes=minutes_ago)
    req.executed_at = utcnow() if executed else None
    db.session.commit()
    return req


def _stuck_notes(user_id):
    from models import AppNotification
    return AppNotification.query.filter(
        AppNotification.user_id == user_id,
        AppNotification.title.like('Still running after%'),
    ).all()


def _stuck_pushes(sent):
    return [p for p in sent if p[1]['aps']['alert']['title'].startswith('Still running after')]


def test_run_past_two_minutes_alerts_requester_and_admins(people, pushes, caplog):
    from services.approval_service import alert_stuck_runs
    solo, admin = people['solo'], people['admin']
    req = _approved(solo, minutes_ago=3)

    with caplog.at_level('ERROR'):
        assert alert_stuck_runs() == 1

    mine = _stuck_notes(solo.id)
    assert len(mine) == 1 and f'request {req.id}' in mine[0].title
    assert 'check your account before confirming it again' in mine[0].body
    assert mine[0].category == 'critical'
    theirs = _stuck_notes(admin.id)
    assert len(theirs) == 1 and 'approval-stuck' in theirs[0].body
    assert {tuple(p[0]) for p in _stuck_pushes(pushes)} == {(solo.id,), (admin.id,)}
    assert any('approval-stuck' in r.getMessage() for r in caplog.records)


def test_each_request_is_alerted_once(people, pushes):
    from services.approval_service import alert_stuck_runs
    _approved(people['solo'], minutes_ago=3)
    assert alert_stuck_runs() == 1
    assert alert_stuck_runs() == 0
    assert len(_stuck_notes(people['solo'].id)) == 1
    assert len(_stuck_pushes(pushes)) == 2  # requester + admin, from the first pass only


@pytest.mark.parametrize('minutes_ago,executed', [
    (1, False),    # still within normal runtime
    (3, True),     # finished
    (45, False),   # past the 30-minute recovery: _recover_interrupted_runs reports it
])
def test_not_alerted(people, pushes, minutes_ago, executed):
    from services.approval_service import alert_stuck_runs
    _approved(people['solo'], minutes_ago=minutes_ago, executed=executed)
    assert alert_stuck_runs() == 0
    assert _stuck_notes(people['solo'].id) == []
    assert _stuck_pushes(pushes) == []


def test_scheduler_runs_the_check_every_minute(monkeypatch):
    from services import scheduler, approval_service
    calls = []
    monkeypatch.setattr(approval_service, 'alert_stuck_runs', lambda: calls.append(1))
    scheduler._run_task('stuck_approvals', None, None)
    assert calls == [1]


def test_health_reports_the_running_version(client):
    data = client.get('/health').get_json()
    assert data['status'] == 'healthy'
    assert isinstance(data['version'], str) and data['version']


def test_queued_run_not_yet_started_is_not_called_cut_off(people, pushes):
    """2026-12-15: a run handed to the worker and waiting behind others got the "it may
    have been cut off, check your account" alert, though nothing had run yet."""
    from models import db
    from services.approval_service import alert_stuck_runs
    from src.utils.timeutils import utcnow
    solo, admin = people['solo'], people['admin']
    req = _approved(solo, minutes_ago=3)
    req.run_queued_at = utcnow() - timedelta(minutes=3)
    db.session.commit()

    assert alert_stuck_runs() == 1

    mine = _stuck_notes(solo.id)
    assert len(mine) == 1
    assert "hasn't started yet" in mine[0].body
    assert 'Nothing has been changed' in mine[0].body
    assert 'may have been cut off' not in mine[0].body
    theirs = _stuck_notes(admin.id)
    assert len(theirs) == 1 and 'waiting to start' in theirs[0].body
    assert {tuple(p[0]) for p in _stuck_pushes(pushes)} == {(solo.id,), (admin.id,)}
