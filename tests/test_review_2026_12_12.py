"""2026-12-12 scheduled review: deleting part of a resource is not deleting the resource.

delete_s3_object / delete_s3_bucket_policy / delete_eks_node_group ... name the parent
(bucket_name, cluster_name). The audit used that id as the deleted resource, so removing
one object purged the whole bucket from the synced inventory (and its cost
recommendations) and sent a resource.deleted webhook for a bucket that still exists.
"""
import logging
import threading

import pytest


def _agent(user_id):
    from src.agent.core import DevOpsAgent
    agent = DevOpsAgent.__new__(DevOpsAgent)
    agent._local = threading.local()
    agent.logger = logging.getLogger('test')
    agent._current_user_id = user_id
    agent._current_conversation_id = None
    return agent


def _bucket(user_id):
    from models import db, InfrastructureResource
    db.session.add(InfrastructureResource(user_id=user_id, cloud_provider='aws',
                                          resource_type='s3', resource_id='logs-1'))
    db.session.commit()


@pytest.mark.parametrize('tool,args', [
    ('delete_s3_object', {'bucket_name': 'logs-1', 'key': 'a.txt'}),
    ('delete_s3_bucket_policy', {'bucket_name': 'logs-1'}),
    ('delete_s3_bucket_tags', {'bucket_name': 'logs-1'}),
])
def test_partial_delete_keeps_parent(app, db_session, test_user, monkeypatch, tool, args):
    import services.api_gateway as gw
    from models import InfrastructureChange, InfrastructureResource
    calls = []
    monkeypatch.setattr(gw, 'dispatch_webhook_event', lambda *a: calls.append(a))
    with app.app_context():
        _bucket(test_user.id)
        _agent(test_user.id)._audit_infrastructure_change(tool, args, {'success': True})
        assert InfrastructureResource.query.filter_by(
            user_id=test_user.id, resource_id='logs-1').count() == 1
        change = InfrastructureChange.query.filter_by(user_id=test_user.id).one()
        assert change.change_details['parent_resource_id'] == 'logs-1'
    assert calls == []


def test_whole_bucket_delete_still_purges(app, db_session, test_user, monkeypatch):
    import services.api_gateway as gw
    from models import InfrastructureResource
    calls = []
    monkeypatch.setattr(gw, 'dispatch_webhook_event', lambda *a: calls.append(a))
    with app.app_context():
        _bucket(test_user.id)
        _agent(test_user.id)._audit_infrastructure_change(
            'delete_s3_bucket', {'bucket_name': 'logs-1'}, {'success': True})
        assert InfrastructureResource.query.filter_by(
            user_id=test_user.id, resource_id='logs-1').count() == 0
    assert calls and calls[0][1] == 'resource.deleted'


def test_partial_delete_tools_exist():
    from src.agent.core import DevOpsAgent
    from src.tools import aws_tools
    names = {t['name'] for t in aws_tools.get_tools()}
    assert DevOpsAgent._PARTIAL_DELETE_TOOLS <= names
