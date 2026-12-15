"""Deleting a resource whose sync id is an ARN removes it from the inventory.

The sync stores ARNs for Lambda, DynamoDB, SQS and ElastiCache, but their delete
tools take a name / queue URL / cluster id. Until 2026-12-14 the audit's exact
match never found those rows, so a deleted table or queue stayed on the Dashboard.
"""
import pytest

from tests.test_terminate_audit_fk import _make_agent

ACCT = '123456789012'
CASES = [
    ('delete_lambda_function', {'function_name': 'api-handler'}, 'lambda',
     f'arn:aws:lambda:us-east-1:{ACCT}:function:api-handler'),
    ('delete_dynamodb_table', {'table_name': 'orders'}, 'dynamodb',
     f'arn:aws:dynamodb:us-east-1:{ACCT}:table/orders'),
    ('delete_sqs_queue', {'queue_url': f'https://sqs.us-east-1.amazonaws.com/{ACCT}/jobs'}, 'sqs',
     f'arn:aws:sqs:us-east-1:{ACCT}:jobs'),
    ('delete_elasticache_cluster', {'cluster_id': 'cache-1'}, 'elasticache',
     f'arn:aws:elasticache:us-east-1:{ACCT}:cluster:cache-1'),
]
_OK = {'success': True}


def _row(user_id, rtype, rid, region='us-east-1'):
    from models import db, InfrastructureResource
    r = InfrastructureResource(user_id=user_id, cloud_provider='aws', resource_type=rtype,
                               resource_id=rid, region=region)
    db.session.add(r)
    db.session.commit()
    return r.id


@pytest.mark.parametrize('tool,tool_input,rtype,arn', CASES)
def test_delete_purges_arn_keyed_row(app, test_user, db_session, tool, tool_input, rtype, arn):
    from models import InfrastructureResource
    row = _row(test_user.id, rtype, arn)
    other = _row(test_user.id, rtype, arn + '-keep')
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change(tool, tool_input, _OK)

    assert InfrastructureResource.query.get(row) is None
    assert InfrastructureResource.query.get(other) is not None


def test_region_given_only_purges_that_region(app, test_user, db_session):
    from models import InfrastructureResource
    east = _row(test_user.id, 'dynamodb', f'arn:aws:dynamodb:us-east-1:{ACCT}:table/orders')
    west = _row(test_user.id, 'dynamodb', f'arn:aws:dynamodb:us-west-2:{ACCT}:table/orders',
                region='us-west-2')
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change('delete_dynamodb_table',
                                       {'table_name': 'orders', 'region': 'us-west-2'}, _OK)

    assert InfrastructureResource.query.get(east) is not None
    assert InfrastructureResource.query.get(west) is None


def test_another_users_row_is_never_purged(app, test_user, db_session):
    from models import db, User, InfrastructureResource
    other_user = User(username='purge-other', email='purge-other@example.com')
    other_user.set_password('x' * 12)
    db.session.add(other_user)
    db.session.commit()
    theirs = _row(other_user.id, 'sqs', f'arn:aws:sqs:us-east-1:{ACCT}:jobs')
    agent = _make_agent()
    agent._current_user_id = test_user.id

    agent._audit_infrastructure_change(
        'delete_sqs_queue', {'queue_url': f'https://sqs.us-east-1.amazonaws.com/{ACCT}/jobs'}, _OK)

    assert InfrastructureResource.query.get(theirs) is not None
