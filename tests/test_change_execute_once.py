"""Change requests run once and roll back once (2026-12-11 scheduled review).

- execute locks the row until its final commit, so a second click waits and then
  finds the change already executed (it used to commit mid-way and run twice).
- a "not found" error only counts as "already done" for deletes; a stop or resize
  that fails that way is a failure, not a fabricated success.
- a change can be rolled back once; rolling back a resize again stopped the
  instance again each time.
"""
import inspect

import pytest

from tests.test_change_approvals_unified import _login, team  # noqa: F401  (fixture)


def _approved(user, action, rollback_data=None, status='approved'):
    from models import InfrastructureChange, db
    c = InfrastructureChange(user_id=user.id, action_type=action, resource_type='ec2',
                             resource_id='i-0123456789abcdef0', resource_name='web-1',
                             title=f'{action} web-1', status=status, cloud_provider='aws',
                             change_details={'risk_level': 'medium'},
                             rollback_data=rollback_data)
    db.session.add(c)
    db.session.commit()
    return c


def test_execute_does_not_commit_before_running():
    import routes.changes as rc
    src = inspect.getsource(rc.execute_change)
    before_run = src.split('_execute_change(change)')[0]
    assert 'db.session.commit()' not in before_run
    assert '_locked_change_or_404' in src and '_locked_change_or_404' in inspect.getsource(rc.rollback_change)
    assert 'with_for_update' in inspect.getsource(rc._locked_change_or_404)


@pytest.mark.parametrize('action,expected', [('stop', 'failed'), ('terminate', 'executed')])
def test_not_found_counts_as_done_only_for_deletes(app, team, monkeypatch, action, expected):
    import routes.changes as rc
    monkeypatch.setattr(rc, '_capture_rollback_data', lambda c: {'note': 'x'})

    def boom(change):
        raise Exception('An error occurred (InvalidInstanceID.NotFound): not found')
    monkeypatch.setattr(rc, '_execute_change', boom)
    c = _approved(team['solo'], action)
    client = _login(app, team['solo'].email)
    client.post(f'/api/changes/{c.id}/execute')
    from models import InfrastructureChange, db
    db.session.expire_all()
    assert db.session.get(InfrastructureChange, c.id).status == expected


def test_change_rolls_back_only_once(app, team, monkeypatch):
    import routes.changes as rc
    calls = []
    monkeypatch.setattr(rc, '_execute_rollback', lambda c: calls.append(c.id) or {'action': 'rollback_start'})
    monkeypatch.setattr(rc, '_notify_change', lambda *a, **k: None)
    c = _approved(team['solo'], 'stop', status='executed',
                  rollback_data={'resource_type': 'ec2', 'instance_id': 'i-0123456789abcdef0',
                                 'previous_state': 'running'})
    client = _login(app, team['solo'].email)
    assert client.post(f'/api/changes/{c.id}/rollback').status_code == 200
    second = client.post(f'/api/changes/{c.id}/rollback')
    assert second.status_code == 400 and 'already been rolled back' in second.get_json()['error']
    assert calls == [c.id]
