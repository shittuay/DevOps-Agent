"""Follow-ups to the 2026-12-11 stuck-terminate fix (PR #361).

- The AWS sync steps caught errors without rolling back, so one failed commit
  left the session unusable for every later step and the cost recommendations.
- The chat audit missed the id of several delete tools (group_id, volume_id, ...)
  and derived 'load' / 'security' as resource types, so the purge never matched.
- An approval whose session was left unusable by the tool run stayed 'approved'.
"""
from unittest.mock import MagicMock, patch

from tests.test_terminate_audit_fk import _make_agent

_DELETED = {'success': True, '_verification': {'action': 'delete', 'status': 'confirmed',
                                               'reads': ['gone', 'gone']}}


def _resource_with_references(user_id, resource_type, resource_id):
    from models import db, InfrastructureResource, CostOptimization, SecurityFinding, Alert
    res = InfrastructureResource(user_id=user_id, cloud_provider='aws',
                                 resource_type=resource_type, resource_id=resource_id)
    db.session.add(res)
    db.session.commit()
    db.session.add_all([
        CostOptimization(user_id=user_id, resource_id=res.id,
                         recommendation_type='idle_resource', title='Idle'),
        SecurityFinding(user_id=user_id, resource_id=res.id, finding_type='security_group',
                        severity='high', title='Open port'),
        Alert(user_id=user_id, resource_id=res.id, alert_type='health_check_failed',
              severity='warning', title='Down'),
    ])
    db.session.commit()
    return res.id


def test_sync_removal_unlinks_references(app, test_user, db_session):
    # Guards the reason the sync never hit the audit's ForeignKeyViolation: the ORM
    # delete clears the link on recommendations, findings and alerts first.
    from models import db, InfrastructureResource, CostOptimization, SecurityFinding, Alert
    from services.infrastructure_sync import _remove_stale_resources
    gone = _resource_with_references(test_user.id, 'ec2', 'i-0vanished000000001')

    assert _remove_stale_resources(test_user.id, 'ec2', set()) == 1
    db.session.commit()

    assert InfrastructureResource.query.get(gone) is None
    for model in (CostOptimization, SecurityFinding, Alert):
        assert model.query.filter_by(resource_id=gone).count() == 0


def test_a_failed_aws_sync_step_rolls_back(app, test_user, db_session):
    from services import infrastructure_sync
    with patch.object(infrastructure_sync, '_get_user_boto_client',
                      side_effect=RuntimeError('boom')), \
            patch.object(infrastructure_sync.db.session, 'rollback') as rollback:
        assert infrastructure_sync.sync_aws_ec2_instances(test_user.id) == 0
    rollback.assert_called_once()


def test_security_group_delete_is_audited_with_its_id_and_type(app, test_user, db_session):
    from models import InfrastructureChange
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change('delete_security_group',
                                       {'group_id': 'sg-0abc', 'region': 'us-east-1'}, _DELETED)

    change = InfrastructureChange.query.filter_by(user_id=test_user.id).one()
    assert change.resource_id == 'sg-0abc'
    assert change.resource_type == 'security_group'


def test_load_balancer_delete_purges_the_synced_row(app, test_user, db_session):
    from models import InfrastructureResource
    arn = 'arn:aws:elasticloadbalancing:us-east-1:123456789012:loadbalancer/app/web/abc'
    row = _resource_with_references(test_user.id, 'load_balancer', arn)
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change('delete_load_balancer',
                                       {'load_balancer_arn': arn}, _DELETED)

    assert InfrastructureResource.query.get(row) is None


def test_approval_result_is_recorded_after_a_poisoned_session(app, test_user, db_session):
    from models import db, ApprovalRequest
    from services import approval_service
    from src.utils.timeutils import utcnow
    from datetime import timedelta

    req = ApprovalRequest(requester_id=test_user.id, tool_name='delete_security_group',
                          tool_input={'group_id': 'sg-0abc'}, risk_level='high',
                          risk_reason='x', status='approved', created_at=utcnow(),
                          expires_at=utcnow() + timedelta(hours=24))
    db.session.add(req)
    db.session.commit()

    real_commit = db.session.commit
    calls = {'n': 0}

    def commit_failing_once():
        calls['n'] += 1
        if calls['n'] == 1:
            raise RuntimeError('InFailedSqlTransaction')
        return real_commit()

    with patch.object(db.session, 'commit', side_effect=commit_failing_once):
        approval_service._record_outcome(req, {'success': True}, None)

    db.session.expire_all()
    fresh = ApprovalRequest.query.get(req.id)
    assert fresh.status == 'executed'
    assert fresh.execution_result == {'success': True}
