"""End-to-end browser tests: the real app, served on a local port, driven by Chromium.

Only the model and the cloud are faked (see test_approval_flow.py); routing,
sessions, the chat page's JavaScript, the approval service and its background
thread all run as in production. Unit tests in tests/ passed for weeks while the
confirm -> run -> result -> continue flow was broken in the browser (2026-12-14).

Run:  pip install -r requirements-e2e.txt && playwright install chromium
      pytest tests_e2e
"""
import os
import sys
import socket
import tempfile
import threading

import pytest

# `pytest tests_e2e` (CI) doesn't put the repo root on sys.path; `python -m pytest` does.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

_DB_DIR = tempfile.mkdtemp(prefix='devops-agent-e2e-')
# A file database: the server's request threads and the approval worker each use
# their own connection, as on Postgres in production (in-memory SQLite can't).
os.environ['DATABASE_URL'] = f"sqlite:///{os.path.join(_DB_DIR, 'e2e.db')}"
os.environ['FLASK_ENV'] = 'testing'
os.environ['TESTING'] = 'true'
# Not a key. The app only starts the agent for a value shaped like one; every
# model call is faked. Built at runtime so secret scanners don't flag a literal.
os.environ.setdefault('ANTHROPIC_API_KEY', 'sk-ant-' + 'not-a-real-key')

PASSWORD = 'E2ePassword123!'


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture(scope='session')
def live_app():
    from app import app as flask_app, limiter
    from models import db

    flask_app.config.update({
        'TESTING': True,
        'WTF_CSRF_ENABLED': False,
        'SECRET_KEY': 'e2e-secret-key',
        'RATELIMIT_ENABLED': False,
    })
    limiter.enabled = False
    with flask_app.app_context():
        db.create_all()
        from services.subscription_tiers import upsert_all_tiers
        upsert_all_tiers(db)  # what production runs at startup
        db.session.commit()
    # The real agent (guardrails included); tests replace only its model call.
    import app as app_module
    ok, err = app_module.initialize_agent()
    assert ok, f'agent did not start: {err}'
    return flask_app


@pytest.fixture(scope='session')
def base_url(live_app):
    from werkzeug.serving import make_server
    port = _free_port()
    server = make_server('127.0.0.1', port, live_app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True, name='e2e-server')
    thread.start()
    yield f'http://127.0.0.1:{port}'
    server.shutdown()


@pytest.fixture
def owner(live_app):
    """A solo owner (confirms their own actions), past every first-run gate."""
    import secrets
    from models import User, db
    from src.utils.timeutils import utcnow

    tag = secrets.token_hex(4)
    with live_app.app_context():
        user = User(email=f'e2e-{tag}@example.com', username=f'e2e_{tag}',
                    full_name='E2E Owner', email_verified=True)
        user.set_password(PASSWORD)
        for attr, value in (('onboarding_completed', True), ('ai_consent_at', utcnow())):
            if hasattr(User, attr):
                setattr(user, attr, value)
        db.session.add(user)
        db.session.commit()
        from services.credit_service import CreditService
        CreditService.grant(user.id, 50)
        yield {'id': user.id, 'email': user.email}
        db.session.remove()


@pytest.fixture
def logged_in_page(page, base_url, owner):
    page.goto(f'{base_url}/login')
    page.fill('input[name="email"]', owner['email'])
    page.fill('input[name="password"]', PASSWORD)
    page.click('button[type="submit"]')
    page.wait_for_load_state('networkidle')
    assert '/login' not in page.url, f'login failed, still on {page.url}'
    return page
