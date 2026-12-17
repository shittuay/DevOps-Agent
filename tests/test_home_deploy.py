"""Home PC hosting (deploy/home/, docs/home-pc-migration.md). Pins the parts that would
fail quietly: the app reachable only through the tunnel, deploys only after CI, no
duplicate scheduler during the trial, the EC2 deploy job switched off by a variable, and
the PC's AWS user limited to what the app's own identity does."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
HOME = ROOT / 'deploy' / 'home'
SCRIPTS = sorted(HOME.glob('*.sh'))


def test_shell_scripts_parse():
    assert {p.name for p in SCRIPTS} == {'setup.sh', 'restore.sh', 'update.sh'}
    for script in SCRIPTS:
        out = subprocess.run(['bash', '-n', str(script)], capture_output=True, text=True)
        assert out.returncode == 0, f'{script.name}: {out.stderr}'
        assert 'set -euo pipefail' in script.read_text(), script.name


@pytest.mark.skipif(not shutil.which('shellcheck'), reason='shellcheck not installed')
def test_shell_scripts_pass_shellcheck():
    out = subprocess.run(['shellcheck', '-S', 'error', *map(str, SCRIPTS)], capture_output=True, text=True)
    assert out.returncode == 0, out.stdout


def _flags(unit: str):
    return set(re.findall(r'--[\w-]+(?: [^\s\\]+)?', unit))


def test_home_unit_listens_on_localhost_with_the_server_settings():
    home = (HOME / 'devops-agent.service').read_text()
    server = (ROOT / 'devops-agent.service').read_text()
    assert '--bind 127.0.0.1:8000' in home
    assert _flags(home) == _flags(server), 'keep gunicorn flags in step with the EC2 unit'
    assert 'User=devopsagent' in home and 'EnvironmentFile=/var/www/devops-agent/.env' in home


def test_updater_deploys_main_only_after_ci_passed_and_rolls_back():
    script = (HOME / 'update.sh').read_text()
    assert 'git fetch -q origin main' in script
    assert 'CHECK_NAME="All Checks Passed"' in script
    assert '[ "$CONCLUSION" != "success" ]' in script
    assert 'deploy "$CUR"' in script, 'a failed release must roll back'
    assert "X-Forwarded-Proto: https" in script, 'without it /health answers a redirect, not the app'
    ci = (ROOT / '.github' / 'workflows' / 'ci.yml').read_text()
    assert 'name: All Checks Passed' in ci, 'update.sh waits for this check by name'


def test_trial_mode_turns_the_scheduler_off():
    setup = (HOME / 'setup.sh').read_text()
    assert 'DISABLE_SCHEDULER=1' in setup and 'trial.conf' in setup
    assert "os.environ.get('DISABLE_SCHEDULER') != '1'" in (ROOT / 'app.py').read_text()
    guide = (ROOT / 'docs' / 'home-pc-migration.md').read_text()
    assert 'rm /etc/systemd/system/devops-agent.service.d/trial.conf' in guide
    assert 'disable --now devops-agent' in guide, 'cutover must stop the EC2 copy for good'


def test_ci_no_longer_deploys_to_ec2():
    """The EC2 instance was terminated on 2026-12-11; the home PC pulls its own deploys."""
    wf = ROOT / '.github' / 'workflows'
    ci = (wf / 'ci.yml').read_text()
    assert '  deploy:' not in ci
    assert 'ssm send-command' not in ci and 'EC2_INSTANCE_ID' not in ci
    for gone in ('deploy.yml', 'check-errors.yml', 'mcp-diagnose.yml',
                 'run-migration.yml', 'server-python.yml'):
        assert not (wf / gone).exists(), f'{gone} only worked against the EC2 instance'
    for f in wf.glob('*.yml'):
        assert 'send-command' not in f.read_text(), f'{f.name} still targets EC2 over SSM'


def test_home_aws_user_policy_is_narrow():
    policy = json.loads((HOME / 'iam-policy.json').read_text())
    actions = []
    for st in policy['Statement']:
        assert st['Effect'] == 'Allow'
        acts = st['Action'] if isinstance(st['Action'], list) else [st['Action']]
        actions += acts
        assert all('*' not in a for a in acts), st['Sid']
    assert sorted(actions) == sorted([
        'sts:AssumeRole', 'sts:GetCallerIdentity', 'secretsmanager:GetSecretValue',
        's3:PutObject', 's3:AbortMultipartUpload',
    ])
    # The customer roles trust the whole platform account, which is why an IAM user
    # in it can stand in for the EC2 instance role.
    template = json.loads((ROOT / 'cloudformation' / 'devops-agent-role.json').read_text())
    trust = template['Resources']['DevOpsAgentRole']['Properties']['AssumeRolePolicyDocument']
    assert trust['Statement'][0]['Principal']['AWS'].endswith(':root')


def test_access_log_shows_the_forwarded_address():
    conf = (ROOT / 'gunicorn.conf.py').read_text()
    assert "access_log_format = '%({x-forwarded-for}i)s" in conf
