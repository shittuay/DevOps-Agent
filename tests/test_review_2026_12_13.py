"""2026-12-13 scheduled review: only a whole-resource delete purges the synced inventory.

The chat audit took the resource type from the first word of the tool name and the
id from ``bucket_name``/``cluster_name``/..., so deleting one S3 object (or a bucket
policy, tags, website config) was recorded as deleting the bucket: the bucket's
inventory row and its cost recommendations were purged and a ``resource.deleted``
webhook went out for the bucket.
"""
import pytest

from tests.test_sync_fk_and_approval_recording import _DELETED, _resource_with_references
from tests.test_terminate_audit_fk import _make_agent


@pytest.mark.parametrize('tool, tool_input', [
    ('delete_s3_object', {'bucket_name': 'data-1', 'key': 'a.txt'}),
    ('delete_s3_bucket_policy', {'bucket_name': 'data-1'}),
    ('delete_s3_bucket_tags', {'bucket_name': 'data-1'}),
    ('delete_s3_website', {'bucket_name': 'data-1'}),
])
def test_deleting_part_of_a_bucket_keeps_the_bucket(app, test_user, db_session, monkeypatch,
                                                    tool, tool_input):
    from models import InfrastructureResource, InfrastructureChange
    from services import api_gateway as gw
    events = []
    monkeypatch.setattr(gw, 'dispatch_webhook_event',
                        lambda uid, ev, payload: events.append(payload))
    row = _resource_with_references(test_user.id, 's3', 'data-1')
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change(tool, tool_input, _DELETED)

    assert InfrastructureResource.query.get(row) is not None
    change = InfrastructureChange.query.filter_by(user_id=test_user.id).one()
    assert change.resource_type != 's3'
    assert all(e['resource']['type'] != 's3' for e in events)


@pytest.mark.parametrize('tool, tool_input, rtype, rid', [
    ('delete_s3_bucket', {'bucket_name': 'data-2'}, 's3', 'data-2'),
    ('delete_ebs_volume', {'volume_id': 'vol-0abc'}, 'ebs', 'vol-0abc'),
    ('delete_dynamodb_table', {'table_name': 'orders'}, 'dynamodb', 'orders'),
    ('delete_sqs_queue', {'queue_url': 'https://sqs/q'}, 'sqs', 'https://sqs/q'),
])
def test_whole_resource_delete_still_purges(app, test_user, db_session, tool, tool_input,
                                           rtype, rid):
    from models import InfrastructureResource
    row = _resource_with_references(test_user.id, rtype, rid)
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change(tool, tool_input, _DELETED)

    assert InfrastructureResource.query.get(row) is None
