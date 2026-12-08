"""2026-12-08 scheduled review: self-grant keeps earlier grants; sensitive check follows IAM matching."""
import json

from services import aws_permissions as ap


class _FakeIam:
    def __init__(self):
        self.doc = None

    def get_role_policy(self, RoleName, PolicyName):
        if self.doc is None:
            raise Exception('An error occurred (NoSuchEntity) when calling the GetRolePolicy operation')
        return {'PolicyDocument': self.doc}

    def put_role_policy(self, RoleName, PolicyName, PolicyDocument):
        self.doc = json.loads(PolicyDocument)


def test_second_resource_grant_keeps_the_first(monkeypatch):
    iam = _FakeIam()
    import services.credential_service as cs
    monkeypatch.setattr(cs, 'get_user_boto_client', lambda uid, svc: iam)
    a = 'arn:aws:ec2:us-east-1:111122223333:instance/i-aaaaaaaaaaaaaaaaa'
    b = 'arn:aws:ec2:us-east-1:111122223333:instance/i-bbbbbbbbbbbbbbbbb'
    principal = {'name': 'DevOpsAgentRole'}
    ap._put_self_policy(1, principal, ap.build_policy('ec2:StopInstances', a))
    ap._put_self_policy(1, principal, ap.build_policy('ec2:StopInstances', b))
    stmts = iam.doc['Statement']
    assert len(stmts) == 1
    assert set(stmts[0]['Resource']) == {a, b}
    # A wildcard grant for the same action covers everything.
    ap._put_self_policy(1, principal, ap.build_policy('ec2:StopInstances', '*'))
    assert iam.doc['Statement'][0]['Resource'] == '*'


def test_unrelated_grants_are_kept_side_by_side(monkeypatch):
    iam = _FakeIam()
    import services.credential_service as cs
    monkeypatch.setattr(cs, 'get_user_boto_client', lambda uid, svc: iam)
    ap._put_self_policy(1, {'name': 'r'}, ap.build_policy('ec2:RunInstances'))
    ap._put_self_policy(1, {'name': 'r'}, ap.build_policy('ecs:CreateService'))
    assert len(iam.doc['Statement']) == 2


def test_sensitive_check_matches_iam_case_and_wildcards():
    for action in ('IAM:CreateUser', 'Sts:AssumeRole', 'SecretsManager:GetSecretValue',
                   'secretsmanager:GetSecretValu?', 'ssm:GetParameter?', 'ec2:Run?nstances',
                   'S3:GetObject'):
        assert ap.is_sensitive(action), action
    assert not ap.is_sensitive('EC2:Describe*')
    assert not ap.is_sensitive('ec2:RunInstances')
