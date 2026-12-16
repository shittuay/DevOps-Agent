"""2026-12-16 scheduled review.

1. Drift's Capture / Scan / baseline buttons work for ordinary accounts. They were
   gated on the platform `approver` role, which only a platform admin can grant, so
   every customer got "Approver access required" on their own account's drift.
2. The EKS CA file cache lives in a private per-process directory, not a fixed
   folder under the shared temp dir that another local account could pre-create.
"""
import base64
import os
import stat
import tempfile


def test_regular_user_can_capture_baselines(authenticated_client, db_session, test_user, monkeypatch):
    from models import db
    from services import drift_detection
    from services.drift_detection import DriftScanError

    test_user.role = 'user'
    db.session.commit()

    def fail(self, user_id, resource_types=None):
        assert user_id == test_user.id
        raise DriftScanError('AWS credentials not configured.')

    monkeypatch.setattr(drift_detection.DriftDetectionService, 'capture_baselines_from_account', fail)
    resp = authenticated_client.post('/drift/api/baselines/capture', json={})
    assert resp.status_code == 502, resp.get_json()
    assert resp.get_json()['scan_failed'] is True


def test_regular_user_can_add_and_remove_baseline(authenticated_client, db_session, test_user):
    from models import db

    test_user.role = 'user'
    db.session.commit()

    resp = authenticated_client.post('/drift/api/baselines', json={
        'resource_type': 's3_bucket', 'resource_id': 'review-1216-bucket',
        'expected_config': {'versioning': 'Enabled'},
    })
    assert resp.status_code == 200, resp.get_json()
    resp = authenticated_client.delete('/drift/api/baselines/s3_bucket/review-1216-bucket')
    assert resp.status_code == 200


def test_viewer_still_cannot_change_baselines(authenticated_client, db_session, test_user):
    from models import db

    test_user.role = 'viewer'
    db.session.commit()
    try:
        resp = authenticated_client.post('/drift/api/scan', json={})
        assert resp.status_code == 403
    finally:
        test_user.role = 'user'
        db.session.commit()


def test_drift_routes_do_not_require_platform_approver():
    source = open(os.path.join(os.path.dirname(__file__), '..', 'routes', 'drift.py')).read()
    assert 'approver_required' not in source


def test_eks_ca_file_is_in_a_private_directory(monkeypatch):
    from src.tools import k8s_access

    # A pre-created shared folder with a planted file must not be used.
    shared = os.path.join(tempfile.gettempdir(), 'devops-agent-eks-ca')
    monkeypatch.setattr(k8s_access, '_ca_dir', None)
    ca = b'-----BEGIN CERTIFICATE-----\nreview\n-----END CERTIFICATE-----\n'
    path = k8s_access._ca_file(base64.b64encode(ca).decode())

    folder = os.path.dirname(path)
    assert os.path.realpath(folder) != os.path.realpath(shared)
    mode = stat.S_IMODE(os.stat(folder).st_mode)
    assert mode & 0o077 == 0
    with open(path, 'rb') as handle:
        assert handle.read() == ca
    assert k8s_access._ca_file(base64.b64encode(ca).decode()) == path
