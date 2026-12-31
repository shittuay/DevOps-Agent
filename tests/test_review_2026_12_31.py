"""Regression tests for the 2026-12-31 scheduled review."""
import subprocess
import sys

import pytest
import requests
from botocore.exceptions import ClientError

import services.scheduler as sched
import services.security_scanner as scanner
from services.cost_explorer import get_smaller_instance_type
from src.tools import alerting_tools, cicd_tools, nexus_tools
from src.utils import path_segment
from tests.test_security_checks import FakeEC2, FakeS3, _denied, _install, _open


# --- Ids in API URLs stay one path segment ------------------------------------

class _Response:
    status_code = 200
    text = 'log'

    def raise_for_status(self):
        pass

    def json(self):
        return {}


@pytest.fixture
def sent(monkeypatch):
    """The URLs the tools would request, after the client's own path clean-up."""
    urls = []

    def record(method, url, **kwargs):
        urls.append(requests.Request(method, url).prepare().url)
        return _Response()

    monkeypatch.setattr(cicd_tools, 'safe_request', record)
    monkeypatch.setattr(nexus_tools, 'safe_request', record)
    monkeypatch.setattr(alerting_tools.requests, 'get', lambda url, **kw: record('GET', url))
    monkeypatch.setattr(cicd_tools, '_gitlab_auth', lambda *a: ('t', 'https://gitlab.example'))
    monkeypatch.setattr(nexus_tools, '_get_nexus_client', lambda *a: ('https://nexus.example', None))
    monkeypatch.setattr(alerting_tools, '_opsgenie_auth', lambda *a: ({}, 'https://ops.example/v2'))
    monkeypatch.setattr(alerting_tools, '_get_pagerduty_headers', lambda *a: {})
    return urls


def test_job_log_cannot_read_ci_variables(sent):
    cicd_tools.get_gitlab_job_log('1', '../variables?x=')
    assert len(sent) == 1
    assert sent[0].startswith('https://gitlab.example/api/v4/projects/1/jobs/')
    assert '/variables' not in sent[0]


@pytest.mark.parametrize('call, prefix', [
    (lambda i: cicd_tools.get_gitlab_pipeline('1', i), 'https://gitlab.example/api/v4/projects/1/pipelines/'),
    (lambda i: nexus_tools.nexus_get_component('x', i), 'https://nexus.example/service/rest/v1/components/'),
    (lambda i: nexus_tools.nexus_delete_asset('x', i), 'https://nexus.example/service/rest/v1/assets/'),
    (lambda i: alerting_tools.opsgenie_get_alert(i), 'https://ops.example/v2/alerts/'),
    (lambda i: alerting_tools.pagerduty_get_incident(i), 'https://api.pagerduty.com/incidents/'),
])
def test_ids_stay_under_their_own_collection(sent, call, prefix):
    call('../../users')
    call('ABC123')
    assert [u.startswith(prefix) for u in sent] == [True, True]
    assert sent[1] == prefix + 'ABC123'


@pytest.mark.parametrize('bad', ['', ' ', '.', '..'])
def test_path_segment_refuses_dot_segments(bad):
    with pytest.raises(ValueError):
        path_segment(bad, 'id')


def test_gitlab_project_paths_still_work(sent):
    cicd_tools.get_gitlab_pipeline('group/app', 7)
    assert sent == ['https://gitlab.example/api/v4/projects/group%2Fapp/pipelines/7']


# --- Security checks ------------------------------------------------------------

class PolicyS3(FakeS3):
    def __init__(self, *args, policy_public=(), acl_denied=(), block=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.policy_public, self.acl_denied, self.block = policy_public, acl_denied, block

    def get_bucket_acl(self, Bucket):
        if Bucket in self.acl_denied:
            raise _denied('GetBucketAcl')
        return super().get_bucket_acl(Bucket)

    def get_bucket_policy_status(self, Bucket):
        return {'PolicyStatus': {'IsPublic': Bucket in self.policy_public}}

    def get_public_access_block(self, Bucket):
        if self.block is None:
            raise ClientError({'Error': {'Code': 'NoSuchPublicAccessBlockConfiguration'}}, 'GetPublicAccessBlock')
        return {'PublicAccessBlockConfiguration': self.block}


def test_bucket_public_through_its_policy_is_found(monkeypatch, test_user, db_session):
    _install(monkeypatch, s3=PolicyS3(['site'], policy_public=['site']))
    r = scanner.scan_aws_security(test_user.id)
    assert [f['finding_type'] for f in r['findings']] == ['open_s3_bucket']


def test_block_public_access_makes_the_grant_harmless(monkeypatch, test_user, db_session):
    _install(monkeypatch, s3=PolicyS3(['a'], public=['a'], policy_public=['a'],
                                      block={'IgnorePublicAcls': True, 'RestrictPublicBuckets': True}))
    assert scanner.scan_aws_security(test_user.id)['total'] == 0


def test_an_unreadable_bucket_keeps_its_open_finding(monkeypatch, test_user, db_session):
    _install(monkeypatch, s3=PolicyS3(['logs'], public=['logs']))
    scanner.scan_aws_security(test_user.id)
    _install(monkeypatch, s3=PolicyS3(['logs'], acl_denied=['logs']))
    r = scanner.scan_aws_security(test_user.id)
    assert r['resolved'] == 0
    assert [f.finding_type for f in _open(test_user)] == ['open_s3_bucket']


def test_scanning_another_region_does_not_close_findings(monkeypatch, test_user, db_session):
    _install(monkeypatch, ec2=FakeEC2(open_ssh=['sg-1']), s3=FakeS3([]))
    scanner.scan_aws_security(test_user.id)
    other = FakeEC2()
    other.meta = type('M', (), {'region_name': 'eu-west-1'})()
    _install(monkeypatch, ec2=other, s3=FakeS3([]))
    assert scanner.scan_aws_security(test_user.id)['resolved'] == 0
    assert len(_open(test_user)) == 1


def test_dismissed_findings_are_not_counted_or_notified(monkeypatch, test_user, db_session):
    from models import db
    _install(monkeypatch, s3=PolicyS3(['logs'], public=['logs']))
    scanner.scan_aws_security(test_user.id)
    _open(test_user)[0].status = 'suppressed'
    db.session.commit()
    notified = []
    monkeypatch.setattr(scanner, '_notify_security', lambda uid, results, url: notified.append(results['critical']))
    r = scanner.scan_aws_security(test_user.id)
    assert (r['total'], r['dismissed'], notified) == (0, 1, [0])


# --- Scheduler lock ---------------------------------------------------------------

_CHILD = '''
import sys, services.scheduler as s
s._LOCK_FILE = sys.argv[1]
print(s._acquire_scheduler_lock(), flush=True)
sys.stdin.read()
'''


@pytest.fixture
def lock_file(tmp_path, monkeypatch):
    path = tmp_path / 'scheduler.lock'
    monkeypatch.setattr(sched, '_LOCK_FILE', str(path))
    monkeypatch.setattr(sched, '_lock_handle', None)
    yield path
    sched._release_scheduler_lock()


def test_only_one_worker_wins_a_simultaneous_start(lock_file):
    """Also after a crash: the file names a dead process, which every worker used to see."""
    lock_file.write_text('999999')
    workers = [subprocess.Popen([sys.executable, '-c', _CHILD, str(lock_file)], text=True,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(3)]
    try:
        got = [w.stdout.readline().strip() for w in workers]
        assert sorted(got) == ['False', 'False', 'True']
        workers[got.index('True')].kill()
        workers[got.index('True')].wait()
        assert sched._acquire_scheduler_lock() is True, 'a killed owner must free the lock'
    finally:
        for w in workers:
            w.kill()
            w.communicate()


def test_a_reused_pid_does_not_stop_the_scheduler(lock_file):
    import os
    lock_file.write_text(str(os.getppid()))  # alive, but not a scheduler
    assert sched._acquire_scheduler_lock() is True


# --- Suggested instance sizes --------------------------------------------------------

@pytest.mark.parametrize('current, smaller', [
    ('m5.12xlarge', 'm5.8xlarge'), ('m5.4xlarge', 'm5.2xlarge'), ('m5.2xlarge', 'm5.xlarge'),
    ('m5.24xlarge', 'm5.12xlarge'), ('c5.12xlarge', 'c5.9xlarge'), ('m5.xlarge', 'm5.large'),
    ('t3.large', 't3.medium'), ('m7g.large', 'm7g.medium'), ('db.t3.medium', 'db.t3.small'),
    # no smaller size, or CPU says nothing about it
    ('m5.large', 'm5.large'), ('db.m6g.large', 'db.m6g.large'), ('g5.xlarge', 'g5.xlarge'),
    ('m5.metal', 'm5.metal'), ('unknown', 'unknown'), ('', ''),
])
def test_smaller_size_is_a_real_size(current, smaller):
    assert get_smaller_instance_type(current) == smaller


def test_one_copy_of_the_size_ladder():
    import services.cost_explorer as ce
    import services.infrastructure_sync as sync
    assert sync.get_smaller_instance_type is ce.get_smaller_instance_type
