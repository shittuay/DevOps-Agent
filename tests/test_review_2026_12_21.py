"""2026-12-21 scheduled review: execute_command's allowlist escapes, approval cache helper."""
import inspect

import pytest

from src.tools import command_tools
from src.tools.command_tools import execute_command


def test_env_is_not_allowlisted():
    # `env sh -c ...` ran any program through an allowlisted binary.
    assert 'env' not in command_tools._ALLOWED_BINARIES
    result = execute_command("env sh -c 'echo pwned'")
    assert result['success'] is False
    assert result['error'] == 'binary_not_allowed'
    assert 'pwned' not in result['stdout']


@pytest.mark.parametrize('flag', ['-exec', '-execdir', '-ok', '-okdir', '-delete',
                                  '-fprint', '-fprintf', '-fls'])
def test_find_exec_and_write_flags_refused(flag, tmp_path):
    marker = tmp_path / 'ran'
    cmd = f"find {tmp_path} -maxdepth 0 {flag} touch {marker} ;"
    result = execute_command(cmd)
    assert result['success'] is False
    assert result['error'] == 'argument_not_allowed'
    assert not marker.exists()


def test_plain_find_still_runs(tmp_path):
    (tmp_path / 'a.txt').write_text('x')
    result = execute_command(f"find {tmp_path} -name a.txt")
    assert result['success'] is True
    assert 'a.txt' in result['stdout']


def test_flag_named_value_is_not_refused(tmp_path):
    # Only find's own arguments are checked; another program may mention -exec.
    result = execute_command("echo -exec")
    assert result['success'] is True


def test_approval_service_has_one_cache_helper():
    from services import approval_service
    assert not hasattr(approval_service, '_invalidate_read_cache')
    assert '_invalidate_user_read_cache' in inspect.getsource(approval_service._execute_tool)
