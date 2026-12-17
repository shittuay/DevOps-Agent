"""Approved actions run in the worker service, never twice, and survive web restarts.

2026-12-14: approved actions ran on a thread in gunicorn, which every deploy
restarts; five deploys that night could each have killed one mid-run.
"""
import os
import time
from pathlib import Path

import pytest

from tests.test_approval_self_confirm import people, _request_for  # noqa: F401 (fixture)

ROOT = Path(__file__).resolve().parent.parent


class _Inline:
    """Runs submitted work immediately (the suite shares one SQLite connection)."""
    def submit(self, fn, *args):
        fn(*args)

    def shutdown(self, wait=True, cancel_futures=False):
        pass


@pytest.fixture
def heartbeat(tmp_path, monkeypatch):
    path = tmp_path / 'approval-worker.heartbeat'
    monkeypatch.setenv('APPROVAL_WORKER_HEARTBEAT', str(path))
    return path


@pytest.fixture
def runs(monkeypatch):
    from services import approval_service
    done = []
    monkeypatch.setattr(approval_service, '_execute_tool',
                        lambda req: done.append(req.id) or {'success': True})
    threads = []
    monkeypatch.setattr(approval_service, '_start_background', lambda fn: threads.append(fn))
    return {'done': done, 'threads': threads}


def _run_in_own_context(app, req_id):
    """As a worker or web thread does: its own app context, so its own session."""
    from models import db
    from services import approval_service
    with app.app_context():
        out = approval_service.run_claimed(req_id)
    db.session.expire_all()
    return out


def _worker(app):
    from services.approval_worker import Worker
    w = Worker(app)
    w.pool = _Inline()
    return w


def test_no_worker_means_a_thread_as_before(people, heartbeat, runs):
    from services import approval_service
    req = _request_for(people['solo'])
    assert not approval_service.worker_alive()
    assert approval_service.confirm_own(req.id, people['solo'].id, background=True)['success']
    assert len(runs['threads']) == 1, 'without a live worker the web process runs it'


def test_live_worker_gets_the_run_and_runs_it_once(app, people, heartbeat, runs):
    from models import ApprovalRequest
    from services import approval_service
    heartbeat.touch()
    assert approval_service.worker_alive()

    req = _request_for(people['solo'])
    out = approval_service.confirm_own(req.id, people['solo'].id, background=True)
    assert out == {'success': True, 'status': 'running', 'approval_id': req.id}
    assert runs['threads'] == [], 'handed to the worker, not a web thread'
    assert ApprovalRequest.query.get(req.id).run_queued_at is not None

    w = _worker(app)
    assert w.poll_once() == 1
    assert w.poll_once() == 0
    from models import db
    db.session.expire_all()  # the worker wrote through its own session, as in production
    fresh = ApprovalRequest.query.get(req.id)
    assert fresh.status == 'executed' and fresh.run_started_at is not None
    assert runs['done'] == [req.id]


def test_a_started_run_is_never_started_again(app, people, runs):
    from services import approval_service
    req = _request_for(people['solo'])
    approval_service._claim(req, people['solo'], None, self_confirmed=True)
    assert _run_in_own_context(app, req.id) is True
    assert _run_in_own_context(app, req.id) is False
    assert runs['done'] == [req.id]


def test_a_run_from_before_the_worker_is_not_picked_up(app, people, runs):
    # Approved before this change: no run_queued_at, and a web thread had it.
    from models import ApprovalRequest, db
    from services import approval_service
    req = _request_for(people['solo'])
    approval_service._claim(req, people['solo'], None, self_confirmed=True)
    assert ApprovalRequest.query.get(req.id).run_queued_at is None
    assert _worker(app).poll_once() == 0
    assert runs['done'] == []
    db.session.rollback()


def test_a_run_that_raises_records_an_honest_error(app, people, monkeypatch):
    from models import ApprovalRequest
    from services import approval_service
    req = _request_for(people['solo'])
    approval_service._claim(req, people['solo'], None, self_confirmed=True)

    def boom(*a, **k):
        raise RuntimeError('database went away')
    monkeypatch.setattr(approval_service, '_finish_run', boom)
    assert _run_in_own_context(app, req.id) is True
    fresh = ApprovalRequest.query.get(req.id)
    assert fresh.status == 'executed'
    assert fresh.execution_result['success'] is False
    assert 'may or may not have made the change' in fresh.execution_result['error']


def test_stopping_removes_the_heartbeat(app, heartbeat):
    w = _worker(app)
    w.heartbeat()
    assert heartbeat.exists()
    w.stop()
    w.serve()
    assert not heartbeat.exists(), 'a stopping worker must stop receiving runs'


def test_stale_heartbeat_is_not_alive(heartbeat):
    from services import approval_service
    heartbeat.touch()
    old = time.time() - approval_service.WORKER_HEARTBEAT_SECONDS - 5
    os.utime(heartbeat, (old, old))
    assert not approval_service.worker_alive()


def test_card_poll_alerts_a_stuck_run(app, people, authenticated_client, monkeypatch):
    from services import approval_service
    called = []
    monkeypatch.setattr(approval_service, 'alert_stuck_runs',
                        lambda only_id=None: called.append(only_id) or 0)
    from models import User
    test_user = User.query.filter_by(email='test@example.com').first()
    req = _request_for(test_user)
    approval_service._claim(req, test_user, None, self_confirmed=True)
    resp = authenticated_client.get(f'/api/approvals/{req.id}/status')
    assert resp.status_code == 200
    assert called == [req.id]


def test_home_deploy_runs_and_restarts_the_worker():
    unit = (ROOT / 'deploy' / 'home' / 'devops-agent-worker.service').read_text()
    assert 'ExecStart=/var/www/devops-agent/venv/bin/python -m services.approval_worker' in unit
    assert 'User=devopsagent' in unit and 'TimeoutStopSec=330' in unit
    update = (ROOT / 'deploy' / 'home' / 'update.sh').read_text()
    assert update.index('systemctl restart devops-agent-worker') < \
        update.index('systemctl restart devops-agent ||'), 'worker drains before the web restarts'
    setup = (ROOT / 'deploy' / 'home' / 'setup.sh').read_text()
    assert 'devops-agent-worker.service' in setup and 'enable --now devops-agent-worker' in setup


def test_a_queued_run_the_worker_never_started_is_taken_back(app, people, heartbeat, runs):
    from datetime import timedelta
    from models import ApprovalRequest, db
    from services import approval_service
    from src.utils.timeutils import utcnow
    heartbeat.touch()
    req = _request_for(people['solo'])
    approval_service.confirm_own(req.id, people['solo'].id, background=True)
    fresh = ApprovalRequest.query.get(req.id)
    assert fresh.run_queued_at is not None and runs['threads'] == []

    with app.test_request_context():
        assert approval_service.take_back_if_orphaned(fresh) is False, 'too soon'
        fresh.run_queued_at = utcnow() - timedelta(seconds=approval_service.ORPHAN_QUEUE_SECONDS + 1)
        db.session.commit()
        assert approval_service.take_back_if_orphaned(fresh) is False, 'the worker is still up'
        heartbeat.unlink()
        assert approval_service.take_back_if_orphaned(fresh) is True
    assert len(runs['threads']) == 1
    runs['threads'][0]()
    db.session.expire_all()
    assert ApprovalRequest.query.get(req.id).status == 'executed'
    assert runs['done'] == [req.id]


def test_stopping_does_not_start_queued_runs(app, heartbeat):
    """2026-12-15 review: ThreadPoolExecutor.shutdown(wait=True) still runs work that
    was submitted but not started, so a SIGTERM with more than MAX_PARALLEL runs queued
    started new actions during the stop, which systemd's timeout could cut off."""
    import threading
    from services.approval_worker import Worker
    started, release = [], threading.Event()
    w = Worker(app, max_parallel=1)

    def fake_run(req_id):
        started.append(req_id)
        release.wait(5)

    w._run = fake_run
    w.pool.submit(w._run, 1)
    w.pool.submit(w._run, 2)  # waits behind 1
    for _ in range(100):
        if started:
            break
        time.sleep(0.01)
    w.stop()
    threading.Timer(0.2, release.set).start()
    w.serve()
    assert started == [1], 'a run not yet started when the worker stops must stay queued'


def test_a_queued_run_that_never_started_is_reported_as_not_run(app, people, runs):
    """2026-12-15 review: the 30-minute recovery said "may or may not have made the
    change" for a run the worker never started, though nothing ran; and the worker
    must not start it afterwards."""
    from datetime import timedelta
    from models import ApprovalRequest, db
    from services import approval_service
    from services.approval_service import utcnow
    from services.approval_service import create_request
    started = _request_for(people['solo'])
    queued = create_request(  # a different call: identical ones are deduplicated
        tool_name='terminate_ec2_instance', tool_input={'instance_id': 'i-0neverstarted'},
        risk_level='high', risk_reason='terminate i-0neverstarted',
        requester_id=people['solo'].id)
    assert queued.id != started.id
    for req in (started, queued):
        approval_service._claim(req, people['solo'], None, self_confirmed=True)
    old = utcnow() - timedelta(minutes=approval_service.RUN_STALE_MINUTES + 1)
    ApprovalRequest.query.filter_by(id=queued.id).update(
        {'decided_at': old, 'run_queued_at': old}, synchronize_session=False)
    ApprovalRequest.query.filter_by(id=started.id).update(
        {'decided_at': old, 'run_queued_at': old, 'run_started_at': old},
        synchronize_session=False)
    db.session.commit()

    approval_service._recover_interrupted_runs()
    db.session.expire_all()

    q = ApprovalRequest.query.get(queued.id)
    assert q.status == 'executed'
    assert 'nothing was changed' in q.execution_result['error']
    s = ApprovalRequest.query.get(started.id)
    assert 'may or may not have made the change' in s.execution_result['error']
    assert _run_in_own_context(app, queued.id) is False
    assert runs['done'] == []
