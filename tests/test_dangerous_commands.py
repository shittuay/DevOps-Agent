"""execute_command refuses commands on the dangerous-commands list.

Config's safety.dangerous_commands was only read by SafetyValidator.validate_command,
which had no callers, so the list never blocked anything (found 2026-10-17). It is
now enforced inside execute_command itself, so every path (chat, approvals, MCP,
the APIs, execute_script) hits it, even after approval.
"""
from unittest.mock import patch

import pytest

from src.tools import command_tools
from src.tools.command_tools import configure_dangerous_commands, execute_command, execute_script


@pytest.fixture(autouse=True)
def _reset_list():
    configure_dangerous_commands(None)
    yield
    configure_dangerous_commands(None)


@pytest.mark.parametrize('command', [
    'kubectl delete all --all',
    'KUBECTL   DELETE   ALL -n prod',
    'docker run alpine mkfs.ext4 /dev/sdb',
    'aws rds execute-statement --sql "DROP  DATABASE prod"',
    'find / -exec "rm" -rf / ;',
    'docker run alpine dd if=/dev/zero of=/dev/sda',
])
def test_builtin_patterns_are_refused(command):
    with patch.object(command_tools.subprocess, 'run') as run:
        result = execute_command(command)
    run.assert_not_called()
    assert result['success'] is False
    assert result['error'] == 'dangerous_command'


def test_refused_even_in_dry_run():
    result = execute_command('kubectl delete all --all', dry_run=True)
    assert result['error'] == 'dangerous_command'


def test_execute_script_args_are_checked():
    with patch.object(command_tools.subprocess, 'run') as run:
        result = execute_script('kubectl', args=['delete', 'all', '--all'])
    run.assert_not_called()
    assert result['error'] == 'dangerous_command'


def test_config_adds_patterns():
    configure_dangerous_commands(['terraform destroy'])
    assert execute_command('terraform destroy -auto-approve')['error'] == 'dangerous_command'


def test_config_cannot_remove_builtins():
    configure_dangerous_commands([])
    assert execute_command('kubectl delete all --all')['error'] == 'dangerous_command'
    configure_dangerous_commands(['', '   ', None])
    assert execute_command('kubectl delete all --all')['error'] == 'dangerous_command'


def test_ordinary_commands_still_run():
    # Don't depend on kubectl being installed where the tests run.
    with patch.object(command_tools.subprocess, 'run') as run, \
            patch.object(command_tools.shutil, 'which', return_value='/usr/bin/kubectl'):
        run.return_value.returncode = 0
        run.return_value.stdout = 'ok'
        run.return_value.stderr = ''
        result = execute_command('kubectl get pods -n default')
    run.assert_called_once()
    assert result['success'] is True


def test_agent_applies_config_list():
    import inspect
    from src.agent.core import DevOpsAgent
    assert 'configure_dangerous_commands(config.dangerous_commands)' in inspect.getsource(DevOpsAgent.__init__)
