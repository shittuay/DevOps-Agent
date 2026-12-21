"""Command execution tools for DevOps Agent."""
import os
import subprocess
import shlex
import shutil
import time
from typing import Dict, Any, List, Optional
from ..utils import get_logger


logger = get_logger(__name__)

# Only binaries in this set may be invoked. Shells and interpreters (sh, bash,
# python, perl, nc, env, ...) are excluded, and find's exec flags are refused
# (_FIND_REFUSED_FLAGS), because each runs any program. This is NOT a sandbox:
# several entries can still run code (awk's system(), GNU sed's `e`, git -c,
# make, ansible -m shell, docker run, kubectl exec). The boundary is that these
# tools register only with DEVOPS_AGENT_HOST_TOOLS=true and execute_command is
# high risk, so every call needs approval.
_ALLOWED_BINARIES: frozenset = frozenset({
    # File / text inspection
    'cat', 'ls', 'find', 'grep', 'awk', 'sed', 'head', 'tail', 'wc',
    'sort', 'uniq', 'cut', 'tr', 'echo', 'printf', 'date', 'hostname',
    'uname', 'whoami', 'id', 'printenv', 'pwd', 'which',
    # System info
    'ps', 'df', 'du', 'free', 'uptime', 'netstat', 'ss',
    # DevOps / cloud CLIs
    'kubectl', 'helm', 'docker', 'docker-compose',
    'terraform', 'ansible', 'ansible-playbook', 'ansible-galaxy',
    'git', 'make', 'jq', 'yq',
    'aws', 'gcloud', 'az',
    # Network diagnostics (read-only)
    'ping', 'nslookup', 'dig', 'host', 'traceroute',
    # Service management
    'systemctl', 'service',
})

# Commands refused outright, even after approval. Config's
# safety.dangerous_commands adds to this list (configure_dangerous_commands)
# and can never remove a built-in entry.
_BUILTIN_DANGEROUS_COMMANDS: tuple = (
    'rm -rf /', 'rm -rf *', 'drop database', 'delete all',
    'mkfs', 'dd if=', '> /dev/sda',
)
_dangerous_commands: tuple = _BUILTIN_DANGEROUS_COMMANDS


def configure_dangerous_commands(extra: Optional[List[str]]) -> None:
    """Add config's safety.dangerous_commands to the built-in blocklist."""
    global _dangerous_commands
    added = tuple(p for p in (extra or []) if isinstance(p, str) and p.strip())
    _dangerous_commands = _BUILTIN_DANGEROUS_COMMANDS + added


# `find -exec sh -c ...` (and -execdir/-ok/-okdir) runs any program; -delete
# and the -f* writers delete or write files anywhere find can reach.
_FIND_REFUSED_FLAGS: frozenset = frozenset({
    '-exec', '-execdir', '-ok', '-okdir', '-delete',
    '-fprint', '-fprint0', '-fprintf', '-fls',
})


def _find_refusal(command_args: List[str]) -> Optional[str]:
    """The refused find flag in this command, or None."""
    if not command_args or command_args[0] != 'find':
        return None
    for arg in command_args[1:]:
        if arg in _FIND_REFUSED_FLAGS:
            return arg
    return None


def _normalize(text: str) -> str:
    return ' '.join(text.lower().split())


def _dangerous_match(command: str) -> Optional[str]:
    """The blocklisted pattern this command contains, or None.

    Checks the raw text and the shell-split form, so quoting ("rm" -rf /) or
    extra spaces can't hide a match.
    """
    forms = [_normalize(command)]
    try:
        forms.append(_normalize(' '.join(shlex.split(command))))
    except ValueError:
        pass
    for pattern in _dangerous_commands:
        needle = _normalize(pattern)
        if needle and any(needle in form for form in forms):
            return pattern
    return None


def execute_command(
    command: str,
    timeout: Optional[int] = None,
    dry_run: bool = False,
    working_directory: Optional[str] = None
) -> Dict[str, Any]:
    """
    Execute a shell command safely with timeout protection.

    Args:
        command: Command to execute
        timeout: Timeout in seconds (default from config)
        dry_run: If True, don't actually execute
        working_directory: Working directory for command execution

    Returns:
        Dictionary with execution results
    """
    start_time = time.time()

    logger.info(f"Executing command: {command}")

    blocked = _dangerous_match(command)
    if blocked:
        logger.warning(f"Blocked dangerous command (matches '{blocked}'): {command}")
        return {
            'success': False,
            'command': command,
            'stdout': '',
            'stderr': f"Refused: the command matches the dangerous pattern '{blocked}'. "
                      "This is never run, even with approval.",
            'exit_code': -1,
            'execution_time_ms': 0,
            'dry_run': dry_run,
            'error': 'dangerous_command',
        }

    if dry_run:
        return {
            'success': True,
            'command': command,
            'stdout': '',
            'stderr': '',
            'exit_code': 0,
            'execution_time_ms': 0,
            'dry_run': True,
            'message': 'Dry run - command not executed'
        }

    try:
        # Split command string into list to avoid shell=True injection risk
        try:
            command_args = shlex.split(command)
        except ValueError as e:
            return {
                'success': False,
                'command': command,
                'stdout': '',
                'stderr': f'Invalid command syntax: {e}',
                'exit_code': -1,
                'execution_time_ms': 0,
                'dry_run': False,
                'error': str(e)
            }

        # The allowlist names a program, not a file: "/tmp/x/ls" or "./ls"
        # would pass a basename check and run whatever file sits there.
        binary = command_args[0] if command_args else ''
        resolved = shutil.which(binary) if binary and '/' not in binary and '\\' not in binary else None
        if binary not in _ALLOWED_BINARIES or not resolved:
            logger.warning(f"Blocked execution of non-allowlisted binary: {binary}")
            return {
                'success': False,
                'command': command,
                'stdout': '',
                'stderr': f"Binary '{binary}' is not permitted. Allowed tools: {', '.join(sorted(_ALLOWED_BINARIES))}",
                'exit_code': -1,
                'execution_time_ms': 0,
                'dry_run': False,
                'error': 'binary_not_allowed'
            }

        refused_flag = _find_refusal(command_args)
        if refused_flag:
            logger.warning(f"Blocked find with {refused_flag}: {command}")
            return {
                'success': False,
                'command': command,
                'stdout': '',
                'stderr': f"find {refused_flag} is not permitted: it can run programs or "
                          "change files. Use find to list files only.",
                'exit_code': -1,
                'execution_time_ms': 0,
                'dry_run': False,
                'error': 'argument_not_allowed'
            }

        result = subprocess.run(
            [resolved] + command_args[1:],
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout or 300,
            cwd=working_directory
        )

        execution_time_ms = int((time.time() - start_time) * 1000)

        response = {
            'success': result.returncode == 0,
            'command': command,
            'stdout': result.stdout,
            'stderr': result.stderr,
            'exit_code': result.returncode,
            'execution_time_ms': execution_time_ms,
            'dry_run': False
        }

        if result.returncode == 0:
            response['message'] = 'Command executed successfully'
            logger.info(f"Command succeeded in {execution_time_ms}ms")
        else:
            response['message'] = f'Command failed with exit code {result.returncode}'
            logger.error(f"Command failed with exit code {result.returncode}")

        return response

    except subprocess.TimeoutExpired:
        execution_time_ms = int((time.time() - start_time) * 1000)
        logger.error(f"Command timed out after {timeout}s")
        return {
            'success': False,
            'command': command,
            'stdout': '',
            'stderr': f'Command timed out after {timeout} seconds',
            'exit_code': -1,
            'execution_time_ms': execution_time_ms,
            'dry_run': False,
            'error': 'timeout'
        }

    except Exception as e:
        execution_time_ms = int((time.time() - start_time) * 1000)
        logger.error(f"Command execution failed: {str(e)}", exc_info=True)
        return {
            'success': False,
            'command': command,
            'stdout': '',
            'stderr': str(e),
            'exit_code': -1,
            'execution_time_ms': execution_time_ms,
            'dry_run': False,
            'error': str(e)
        }


def execute_script(
    script_path: str,
    args: Optional[List[str]] = None,
    timeout: Optional[int] = None,
    working_directory: Optional[str] = None
) -> Dict[str, Any]:
    """
    Execute a script file with arguments.

    Args:
        script_path: Path to script file
        args: List of arguments to pass to script
        timeout: Timeout in seconds
        working_directory: Working directory for script execution

    Returns:
        Dictionary with execution results
    """
    # Build command
    command_parts = [script_path]
    if args:
        command_parts.extend(args)

    command = ' '.join(shlex.quote(part) for part in command_parts)

    logger.info(f"Executing script: {script_path} with args: {args}")

    return execute_command(
        command=command,
        timeout=timeout,
        working_directory=working_directory
    )


def get_tools() -> List[Dict[str, Any]]:
    """
    Get tool definitions for command execution.

    Returns:
        List of tool definitions
    """
    return [
        {
            'name': 'execute_command',
            'description': (
                'Execute a shell command LOCALLY on the server hosting this agent — '
                'NOT on any EC2 instance, Kubernetes pod, container, or other remote '
                'resource. Use only for local diagnostics (e.g. checking a CLI tool\'s '
                'version) or local git/terraform/ansible/docker-cli operations that '
                'don\'t have a dedicated tool. To run a command ON a remote target, use '
                'the target\'s own tool instead: ssm_run_command for an EC2 instance, '
                'docker_exec for a container, exec_pod_command for a Kubernetes pod. '
                'This tool cannot reach any of those.'
            ),
            'input_schema': {
                'type': 'object',
                'properties': {
                    'command': {
                        'type': 'string',
                        'description': 'The shell command to execute'
                    },
                    'timeout': {
                        'type': 'integer',
                        'description': 'Timeout in seconds (default: 300)',
                        'default': 300
                    },
                    'dry_run': {
                        'type': 'boolean',
                        'description': 'If true, show what would be executed without running it',
                        'default': False
                    },
                    'working_directory': {
                        'type': 'string',
                        'description': 'Working directory for command execution'
                    }
                },
                'required': ['command']
            },
            'handler': execute_command
        },
        {
            'name': 'execute_script',
            'description': (
                'Execute a script file (bash, python, etc.) with arguments. '
                'The script must exist and be executable.'
            ),
            'input_schema': {
                'type': 'object',
                'properties': {
                    'script_path': {
                        'type': 'string',
                        'description': 'Path to the script file'
                    },
                    'args': {
                        'type': 'array',
                        'description': 'List of arguments to pass to the script',
                        'items': {'type': 'string'}
                    },
                    'timeout': {
                        'type': 'integer',
                        'description': 'Timeout in seconds (default: 300)',
                        'default': 300
                    },
                    'working_directory': {
                        'type': 'string',
                        'description': 'Working directory for script execution'
                    }
                },
                'required': ['script_path']
            },
            'handler': execute_script
        }
    ]
