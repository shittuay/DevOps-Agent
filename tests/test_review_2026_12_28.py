"""Change requests report and undo what really happened (2026-12-28 scheduled review)."""
import copy
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

import routes.changes as rc
from tests.test_change_approvals_unified import _login, _user, team  # noqa: F401  (fixture)

SG, OTHER, NEW = 'sg-0aaaaaaaaaaaaaaaa', 'sg-0bbbbbbbbbbbbbbbb', 'sg-0cccccccccccccccc'
IID = 'i-0123456789abcdef0'


@pytest.fixture(autouse=True)
def _clean_rows(app, db_session):
    """The suite shares one SQLite database, which reuses the ids of deleted users."""
    yield
    from models import CostOptimization, InfrastructureChange, InfrastructureResource, db
    db.session.rollback()
    for model in (CostOptimization, InfrastructureChange, InfrastructureResource):
        model.query.delete()
    db.session.commit()


def _err(code, op='Op'):
    return ClientError({'Error': {'Code': code, 'Message': code}}, op)


def _change(user, action, rtype, rid, status='approved', **kw):
    from models import InfrastructureChange, db
    c = InfrastructureChange(user_id=user.id, action_type=action, resource_type=rtype,
                             resource_id=rid, title='t', status=status,
                             cloud_provider=kw.pop('cloud_provider', 'aws'),
                             change_details=kw.pop('details', {}), **kw)
    db.session.add(c)
    db.session.commit()
    return c


def _reload(change_id):
    from models import InfrastructureChange, db
    db.session.expire_all()
    return db.session.get(InfrastructureChange, change_id)


def _tcp(port, **sources):
    return {'IpProtocol': 'tcp', 'FromPort': port, 'ToPort': port, **sources}


ALL_OUT = {'IpProtocol': '-1', 'IpRanges': [{'CidrIp': '0.0.0.0/0'}]}


class FakeEC2:
    """Enough of EC2 to hold security-group rules and one server's state."""

    def __init__(self, groups=None, state='running'):
        self.groups = {g['GroupId']: g for g in copy.deepcopy(groups or [])}
        self.state, self.fail = state, {}
        self.calls = []

    def _hit(self, name):
        self.calls.append(name)
        if name in self.fail:
            raise self.fail[name]

    def describe_security_groups(self, GroupIds=None):
        self._hit('describe')
        if GroupIds is None:
            return {'SecurityGroups': copy.deepcopy(list(self.groups.values()))}
        if GroupIds[0] not in self.groups:
            raise _err('InvalidGroup.NotFound')
        return {'SecurityGroups': [copy.deepcopy(self.groups[GroupIds[0]])]}

    def get_paginator(self, _name):
        return MagicMock(paginate=lambda: [{'SecurityGroups': copy.deepcopy([g])}
                                           for g in self.groups.values()])

    def create_security_group(self, GroupName, Description, VpcId):
        self.groups[NEW] = {'GroupId': NEW, 'IpPermissions': [], 'IpPermissionsEgress': [ALL_OUT]}
        return {'GroupId': NEW}

    def delete_security_group(self, GroupId):
        self._hit('delete')
        del self.groups[GroupId]

    def create_tags(self, **kw):
        self._hit('tags')

    def _edit(self, field, gid, perms, add):
        rules = rc._single_rules(self.groups[gid][field])
        for key, rule in rc._single_rules(perms).items():
            if add:
                assert key not in rules, 'AWS refuses a duplicate rule'
                rules[key] = rule
            else:
                del rules[key]
        self.groups[gid][field] = list(rules.values())

    def authorize_security_group_ingress(self, GroupId, IpPermissions):
        self._hit('authorize_in')
        self._edit('IpPermissions', GroupId, IpPermissions, True)

    def revoke_security_group_ingress(self, GroupId, IpPermissions):
        self._hit('revoke_in')
        self._edit('IpPermissions', GroupId, IpPermissions, False)

    def authorize_security_group_egress(self, GroupId, IpPermissions):
        self._hit('authorize_out')
        self._edit('IpPermissionsEgress', GroupId, IpPermissions, True)

    def revoke_security_group_egress(self, GroupId, IpPermissions):
        self._hit('revoke_out')
        self._edit('IpPermissionsEgress', GroupId, IpPermissions, False)

    def stop_instances(self, InstanceIds):
        previous, self.state = self.state, 'stopped'
        return {'StoppingInstances': [{'PreviousState': {'Name': previous}}]}

    def start_instances(self, InstanceIds):
        self._hit('start')
        self.state = 'running'

    def get_waiter(self, _name):
        return MagicMock()

    def modify_instance_attribute(self, **kw):
        self._hit('modify')

    def keys(self, gid, field='IpPermissions'):
        return set(rc._single_rules(self.groups[gid][field]))


@pytest.fixture
def ec2(monkeypatch):
    def _use(fake):
        monkeypatch.setattr('services.credential_service.get_user_boto_client',
                            lambda *a, **k: fake)
        monkeypatch.setattr(rc, '_notify_change', lambda *a, **k: None)
        return fake
    return _use


# --- deleting a security group ---

SHARED = [
    {'GroupId': SG, 'IpPermissions': [], 'IpPermissionsEgress': []},
    {'GroupId': OTHER, 'IpPermissionsEgress': [], 'IpPermissions': [
        _tcp(443, IpRanges=[{'CidrIp': '10.0.0.0/8'}],
             UserIdGroupPairs=[{'GroupId': SG}, {'GroupId': NEW}])]},
]


def test_delete_group_keeps_other_sources_on_the_same_port(app, team, ec2):
    fake = ec2(FakeEC2(SHARED))
    c = _change(team['solo'], 'delete', 'security_group', SG)
    assert _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute').status_code == 200
    assert SG not in fake.groups
    assert {k[4] for k in fake.keys(OTHER)} == {'10.0.0.0/8', NEW}


def test_refused_group_delete_puts_references_back(app, team, ec2):
    fake = ec2(FakeEC2(SHARED))
    before = fake.keys(OTHER)
    fake.fail['delete'] = _err('DependencyViolation')
    c = _change(team['solo'], 'delete', 'security_group', SG)
    r = _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute')
    assert r.status_code == 500 and 'still in use' in r.get_json()['error']
    assert fake.keys(OTHER) == before
    assert _reload(c.id).status == 'failed'


# --- rollback ---

def _executed_sg(user, action, ingress, egress=None):
    return _change(user, action, 'security_group', SG, status='executed', rollback_data={
        'resource_type': 'security_group', 'group_id': SG, 'group_name': 'web',
        'group_description': 'web', 'vpc_id': 'vpc-1', 'ingress_rules': ingress,
        'egress_rules': [ALL_OUT] if egress is None else egress})


def test_failed_rule_rollback_is_not_recorded_and_leaves_rules_alone(app, team, ec2):
    kept = _tcp(22, IpRanges=[{'CidrIp': '10.0.0.0/8'}])
    fake = ec2(FakeEC2([{'GroupId': SG, 'IpPermissions': [kept], 'IpPermissionsEgress': []}]))
    fake.fail['authorize_in'] = _err('UnauthorizedOperation')
    c = _executed_sg(team['solo'], 'modify_security_group',
                     [kept, _tcp(443, IpRanges=[{'CidrIp': '10.0.0.0/8'}])])
    client = _login(app, team['solo'].email)
    assert client.post(f'/api/changes/{c.id}/rollback').status_code == 500
    assert len(fake.keys(SG)) == 1  # the rule that was there still is
    assert 'rolled_back_by' not in (_reload(c.id).change_details or {})

    fake.fail.clear()
    assert client.post(f'/api/changes/{c.id}/rollback').status_code == 200
    assert {k[1] for k in fake.keys(SG)} == {22, 443}


@pytest.mark.parametrize('action', ['delete', 'delete_security_group'])
@pytest.mark.parametrize('egress', [[ALL_OUT], [], [_tcp(443, IpRanges=[{'CidrIp': '10.0.0.0/8'}])]])
def test_deleted_group_is_recreated_with_its_own_rules(app, team, ec2, action, egress):
    fake = ec2(FakeEC2())
    c = _executed_sg(team['solo'], action, [_tcp(80, UserIdGroupPairs=[{'GroupId': SG}])], egress)
    r = _login(app, team['solo'].email).post(f'/api/changes/{c.id}/rollback')
    assert r.status_code == 200, r.get_json()
    assert {k[4] for k in fake.keys(NEW)} == {NEW}  # self-reference follows the new id
    assert fake.keys(NEW, 'IpPermissionsEgress') == set(rc._single_rules(egress))


def test_unreadable_account_does_not_count_as_deleted_group(app, team, ec2):
    fake = ec2(FakeEC2())
    fake.fail['describe'] = _err('UnauthorizedOperation')
    c = _executed_sg(team['solo'], 'delete_security_group', [])
    assert _login(app, team['solo'].email).post(f'/api/changes/{c.id}/rollback').status_code == 500
    assert fake.groups == {}


def test_partly_recreated_group_is_removed(app, team, ec2):
    fake = ec2(FakeEC2())
    fake.fail['authorize_in'] = _err('RulesPerSecurityGroupLimitExceeded')
    c = _executed_sg(team['solo'], 'delete', [_tcp(80, IpRanges=[{'CidrIp': '10.0.0.0/8'}])])
    assert _login(app, team['solo'].email).post(f'/api/changes/{c.id}/rollback').status_code == 500
    assert NEW not in fake.groups


# --- resize ---

@pytest.mark.parametrize('state', ['running', 'stopped'])
@pytest.mark.parametrize('refused', [False, True])
def test_resize_leaves_the_server_in_the_state_it_was(app, team, ec2, state, refused):
    fake = ec2(FakeEC2(state=state))
    if refused:
        fake.fail['modify'] = _err('InvalidInstanceAttributeValue')
    c = _change(team['solo'], 'resize', 'ec2', IID, details={'new_instance_type': 'm7g.large'})
    r = _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute')
    assert r.status_code == (500 if refused else 200)
    assert fake.state == state


# --- execute reports the truth ---

@pytest.mark.parametrize('kw', [
    dict(action='stop', rtype='vm', rid='vm-1', cloud_provider='azure'),
    dict(action='modify_security_group', rtype='security_group', rid=SG),
])
def test_nothing_done_is_not_executed(app, team, ec2, kw):
    ec2(FakeEC2([{'GroupId': SG, 'IpPermissions': [], 'IpPermissionsEgress': []}]))
    c = _change(team['solo'], kw.pop('action'), kw.pop('rtype'), kw.pop('rid'), **kw)
    r = _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute')
    assert r.status_code == 400 and r.get_json()['success'] is False
    assert _reload(c.id).status == 'approved'


@pytest.mark.parametrize('error', [
    _err('InvalidInstanceID.Malformed'),
    Exception('Failed to assume role: role not found'),
])
def test_other_errors_do_not_mark_a_live_server_deleted(app, team, monkeypatch, error):
    def boom(_change):
        raise error
    monkeypatch.setattr(rc, '_capture_rollback_data', lambda c: {})
    monkeypatch.setattr(rc, '_execute_change', boom)
    monkeypatch.setattr(rc, '_notify_change', lambda *a, **k: None)
    c = _change(team['solo'], 'terminate', 'ec2', IID)
    _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute')
    assert _reload(c.id).status == 'failed'


def _synced(user, name, region='eu-west-1', rtype='ec2', rid=IID):
    from models import InfrastructureResource, db
    r = InfrastructureResource(user_id=user.id, cloud_provider='aws', resource_type=rtype,
                               resource_id=rid, resource_name=name, region=region)
    db.session.add(r)
    db.session.commit()
    return r


def test_terminate_purges_recommendations_with_the_resource(app, team, monkeypatch):
    from models import CostOptimization, InfrastructureResource, db
    res = _synced(team['solo'], 'web')
    db.session.add(CostOptimization(user_id=team['solo'].id, resource_id=res.id, title='Idle',
                                    description='d', recommendation_type='rightsizing',
                                    potential_monthly_savings=1))
    db.session.commit()
    monkeypatch.setattr(rc, '_capture_rollback_data', lambda c: {})
    monkeypatch.setattr(rc, '_execute_change', lambda c: {'action': 'terminate'})
    monkeypatch.setattr(rc, '_notify_change', lambda *a, **k: None)
    c = _change(team['solo'], 'terminate', 'ec2', IID)
    assert _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute').status_code == 200
    assert _reload(c.id).status == 'executed'
    assert InfrastructureResource.query.filter_by(user_id=team['solo'].id).count() == 0
    assert CostOptimization.query.filter_by(user_id=team['solo'].id).count() == 0


def test_failed_purge_still_records_the_change(app, team, monkeypatch):
    from sqlalchemy import text
    from models import db
    from src.agent.core import DevOpsAgent
    monkeypatch.setattr(DevOpsAgent, '_purge_synced_resource',
                        staticmethod(lambda *a, **k: db.session.execute(text('SELECT * FROM nope'))))
    monkeypatch.setattr(rc, '_capture_rollback_data', lambda c: {})
    monkeypatch.setattr(rc, '_execute_change', lambda c: {'action': 'terminate'})
    monkeypatch.setattr(rc, '_notify_change', lambda *a, **k: None)
    c = _change(team['solo'], 'terminate', 'ec2', IID)
    assert _login(app, team['solo'].email).post(f'/api/changes/{c.id}/execute').status_code == 200
    assert _reload(c.id).status == 'executed'


def test_purge_drops_only_the_region_deleted(app, team):
    from models import InfrastructureResource
    from src.agent.core import DevOpsAgent
    for region in ('eu-west-1', 'us-east-1'):
        _synced(team['solo'], 'orders', region, 'rds', 'orders')
    DevOpsAgent._purge_synced_resource(team['solo'].id, 'rds', 'orders', region='us-east-1')
    left = InfrastructureResource.query.filter_by(user_id=team['solo'].id).all()
    assert [r.region for r in left] == ['eu-west-1']


# --- filing a request ---

def _file(client, **over):
    return client.post('/api/changes', json={
        'title': 'Stop it', 'action_type': 'stop', 'resource_type': 'ec2', 'resource_id': IID, **over})


def test_blank_name_does_not_auto_approve_a_production_stop(app, team):
    _synced(team['member'], 'prod-api')
    body = _file(_login(app, team['member'].email)).get_json()
    assert body['change']['risk_level'] == 'medium' and body['change']['status'] == 'pending'


def test_ordinary_stop_is_still_auto_approved(app, team):
    _synced(team['member'], 'dev-api')
    assert _file(_login(app, team['member'].email)).get_json()['change']['status'] == 'approved'


def test_agent_tool_uses_the_same_rules_and_region(app, team):
    from src.tools import devops_operations_tools as ops
    _synced(team['member'], 'prod-api')
    ops.set_user_context(team['member'].id)
    try:
        out = ops.create_change_request('Stop it', 'stop', 'ec2', IID)
    finally:
        ops.clear_user_context()
    assert out['success'] and out['status'] == 'pending'
    assert _reload(out['change_id']).change_details['region'] == 'eu-west-1'


@pytest.mark.parametrize('over', [
    {'change_details': 'x'}, {'title': 5}, {'title': 'x' * 201}, {'resource_id': ['i']}])
def test_malformed_request_is_a_400(app, team, over):
    assert _file(_login(app, team['member'].email), **over).status_code == 400


def test_viewer_cannot_file_or_run_changes(app, db_session):
    viewer = _user('viewer', role='viewer')
    client = _login(app, viewer.email)
    assert _file(client).status_code == 403
    c = _change(viewer, 'stop', 'ec2', IID)
    for step in ('execute', 'rollback', 'approve'):
        assert client.post(f'/api/changes/{c.id}/{step}', json={}).status_code == 403
