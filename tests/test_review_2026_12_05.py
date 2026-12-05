"""2026-12-05 scheduled review.

- Drift's Terraform import stored raw tfstate attributes as the baseline, so every
  attribute a scan doesn't read (ami, arn, user_data, an RDS `password`...) was
  reported as a "removed property" on every scan, with the secret printed as the
  expected value. RDS baselines were keyed by provider v5's dbi- `id`, which
  describe_db_instances can't find, so the database itself showed as removed.
- Budget-alert and notification-channel PUTs skipped the validation their POSTs do.
- Skills could be toggled for any string id.
"""
import pytest

from services.drift_detection import DriftDetectionService, ResourceType
from tests.drift_fakes import FakeRds, patch_boto, clear_drift_state


@pytest.fixture(autouse=True)
def _isolate_baselines(app, db_session):
    with app.app_context():
        clear_drift_state()
    yield


TF_STATE = {
    'resources': [
        {
            'type': 'aws_db_instance',
            'name': 'main',
            'instances': [{'attributes': {
                'id': 'db-ABCDEFGHIJKL',
                'identifier': 'mydb-instance',
                'engine': 'postgres',
                'engine_version': '14',
                'engine_version_actual': '14.9',
                'instance_class': 'db.t3.medium',
                'publicly_accessible': False,
                'storage_encrypted': True,
                'multi_az': True,
                'password': 'hunter2-super-secret',
                'arn': 'arn:aws:rds:us-east-1:123:db:mydb-instance',
            }}],
        },
        {
            'type': 'aws_instance',
            'name': 'web',
            'instances': [{'attributes': {
                'id': 'i-0123456789abcdef0', 'instance_type': 't3.small',
                'instance_state': 'running', 'ami': 'ami-123',
                'user_data': 'secret-bootstrap', 'vpc_security_group_ids': ['sg-1'],
                'tags': {'Name': 'web'},
            }}],
        },
        {
            'type': 'aws_security_group',
            'name': 'web',
            'instances': [{'attributes': {
                'id': 'sg-1', 'name': 'web', 'vpc_id': 'vpc-1', 'arn': 'x',
                'ingress': [{'from_port': 443, 'to_port': 443,
                             'cidr_blocks': ['10.0.0.0/8'], 'ipv6_cidr_blocks': []}],
            }}],
        },
    ],
}


def test_terraform_import_keeps_only_scanned_keys_and_no_secrets(app, db_session, test_user):
    service = DriftDetectionService()
    assert service.import_terraform_state(test_user.id, TF_STATE) == 3

    by_id = {b.resource_id: b for b in service.get_baselines(test_user.id)}
    rds = by_id['mydb-instance']
    assert 'password' not in rds.expected_config
    assert rds.expected_config['engine_version'] == '14.9'
    assert set(rds.expected_config) <= {
        'id', 'engine', 'engine_version', 'instance_class',
        'publicly_accessible', 'storage_encrypted', 'multi_az'}

    ec2 = by_id['i-0123456789abcdef0']
    assert ec2.expected_config == {
        'id': 'i-0123456789abcdef0', 'instance_type': 't3.small', 'state': 'running',
        'security_groups': ['sg-1'], 'tags': {'Name': 'web'}}

    sg = by_id['sg-1']
    assert sg.expected_config['ingress'] == [{'port': 443, 'cidr': '10.0.0.0/8'}]


def test_terraform_imported_rds_scans_clean(app, db_session, test_user, monkeypatch):
    service = DriftDetectionService()
    service.import_terraform_state(test_user.id, {'resources': TF_STATE['resources'][:1]})
    patch_boto(monkeypatch, {'rds': FakeRds({'mydb-instance': {
        'DBInstanceIdentifier': 'mydb-instance', 'Engine': 'postgres',
        'EngineVersion': '14.9', 'DBInstanceClass': 'db.t3.medium',
        'PubliclyAccessible': False, 'StorageEncrypted': True, 'MultiAZ': True,
    }})})
    report = service.scan_for_drift(test_user.id)
    assert report.summary['total_drifts'] == 0, report.summary


def test_terraform_import_route_rejects_non_object_state(authenticated_client, test_user):
    from models import db
    test_user.role = 'approver'
    db.session.commit()
    resp = authenticated_client.post('/drift/api/import/terraform', json={'state': 'nope'})
    assert resp.status_code == 400


def test_budget_alert_put_validates_threshold(authenticated_client):
    created = authenticated_client.post('/api/budget-alerts', json={
        'name': 'Monthly', 'threshold_amount': 100, 'period': 'monthly'})
    assert created.status_code == 201
    alert_id = created.get_json()['alert']['id']
    for bad in (0, -5, 'abc', 'nan', None):
        resp = authenticated_client.put(f'/api/budget-alerts/{alert_id}', json={'threshold_amount': bad})
        assert resp.status_code == 400, bad
    assert authenticated_client.post('/api/budget-alerts', json={
        'name': 'x', 'threshold_amount': 'nan'}).status_code == 400
    ok = authenticated_client.put(f'/api/budget-alerts/{alert_id}', json={'threshold_amount': '250'})
    assert ok.status_code == 200
    assert ok.get_json()['alert']['threshold_amount'] == 250
    assert authenticated_client.put(f'/api/budget-alerts/{alert_id}', data='x',
                                    content_type='text/plain').status_code == 400


def test_notification_channel_put_rejects_non_json_and_bad_values(authenticated_client, test_user):
    from models import db, UserNotificationChannel
    ch = UserNotificationChannel(user_id=test_user.id, channel_type='slack', name='n',
                                 webhook_url='https://hooks.slack.com/services/T/B/X')
    db.session.add(ch)
    db.session.commit()
    url = f'/api/notification-channels/{ch.id}'
    assert authenticated_client.put(url, data='x', content_type='text/plain').status_code == 400
    assert authenticated_client.put(url, json={'is_active': 'no'}).status_code == 400
    assert authenticated_client.put(url, json={'webhook_url': 123}).status_code == 400
    assert authenticated_client.put(url, json={'is_active': False}).status_code == 200


def test_unknown_skill_cannot_be_toggled(authenticated_client):
    assert authenticated_client.post('/api/skills/not-a-skill/activate').status_code == 404
    assert authenticated_client.delete('/api/skills/' + 'x' * 300 + '/activate').status_code == 404
    resp = authenticated_client.delete('/api/skills/kubernetes-troubleshooting/activate')
    assert resp.status_code == 200 and resp.get_json()['is_active'] is False
    learned = authenticated_client.post('/api/skills/refresh-learned').get_json()
    assert learned['success'] is True and 'context' in learned
