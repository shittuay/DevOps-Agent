"""Terminating a synced resource from an approval used to leave the request stuck.

2026-12-11: the agent terminated an EC2 instance after the owner approved it, but
the audit step deleted the instance's InfrastructureResource row while a
CostOptimization still referenced it. Postgres raised ForeignKeyViolation, the
audit swallowed it without rolling back, and approval_service's next commit failed
with InFailedSqlTransaction. The request never reached 'executed', the chat never
got the result, and the owner was asked to confirm again.
"""
from unittest.mock import MagicMock, patch

EC2_ID = 'i-0fkfkfkfkfkfkfk01'


def _make_agent():
    from src.agent.core import DevOpsAgent
    cfg = MagicMock()
    cfg.get.side_effect = lambda key, default=None: (True if key.endswith('.enabled') else default)
    cfg.claude_model = 'claude-sonnet-4-6'
    cfg.claude_max_tokens = 4096
    cfg.claude_temperature = 0.0
    with patch('src.agent.core.anthropic.Anthropic'):
        return DevOpsAgent(cfg)


_DELETED = {'success': True, '_verification': {
    'action': 'delete', 'status': 'confirmed', 'reads': ['gone', 'gone'], 'resource_id': EC2_ID}}


def _synced_instance(user_id):
    from models import db, InfrastructureResource, CostOptimization, SecurityFinding, Alert
    res = InfrastructureResource(user_id=user_id, cloud_provider='aws',
                                 resource_type='ec2', resource_id=EC2_ID)
    db.session.add(res)
    db.session.commit()
    db.session.add_all([
        CostOptimization(user_id=user_id, resource_id=res.id,
                         recommendation_type='idle_resource', title='Stopped instance'),
        SecurityFinding(user_id=user_id, resource_id=res.id, finding_type='security_group',
                        severity='high', title='Open port'),
        Alert(user_id=user_id, resource_id=res.id, alert_type='health_check_failed',
              severity='warning', title='Instance down'),
    ])
    db.session.commit()
    return res.id


def test_terminate_purges_resource_and_its_references(app, test_user, db_session):
    from models import (InfrastructureChange, InfrastructureResource, CostOptimization,
                        SecurityFinding, Alert)
    row_id = _synced_instance(test_user.id)
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change('manage_ec2_instance',
                                       {'instance_id': EC2_ID, 'action': 'terminate'}, _DELETED)

    assert InfrastructureChange.query.filter_by(
        user_id=test_user.id, resource_id=EC2_ID, action_type='delete').count() == 1
    assert InfrastructureResource.query.get(row_id) is None
    assert CostOptimization.query.filter_by(resource_id=row_id).count() == 0
    assert SecurityFinding.query.filter_by(user_id=test_user.id).one().resource_id is None
    assert Alert.query.filter_by(user_id=test_user.id).one().resource_id is None


def test_failed_audit_rolls_back_so_the_callers_commit_works(app, test_user, db_session):
    from models import db, InfrastructureChange
    agent = _make_agent()
    agent._current_user_id = test_user.id

    with patch.object(type(agent), '_purge_synced_resource',
                      side_effect=RuntimeError('foreign key violation')):
        agent._audit_infrastructure_change('manage_ec2_instance',
                                           {'instance_id': EC2_ID, 'action': 'terminate'},
                                           _DELETED)

    # Without the rollback the half-built audit row stays pending in the shared
    # session and rides along with whatever the caller commits next (on Postgres
    # the caller's commit fails outright instead).
    db.session.commit()
    assert InfrastructureChange.query.filter_by(resource_id=EC2_ID).count() == 0


def test_approval_polling_is_not_rate_limited(app):
    # Every page polls the count and the chat card polls the status every few
    # seconds; under the 100/hour and 500/day per-IP defaults both went 429.
    from extensions import limiter
    from flask_limiter import ExemptionScope
    exempt = limiter.limit_manager._route_exemptions
    for view in ('get_count', 'get_status'):
        scope = next((v for k, v in exempt.items()
                      if k.startswith(f'routes.approvals.{view}')), ExemptionScope.NONE)
        assert scope & ExemptionScope.DEFAULT, view
