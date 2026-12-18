"""2026-12-18 scheduled review: merge debris from parallel PRs.

Three PRs (#346, #347, #349) fixed "an organization keeps an owner" in parallel and
were all merged. That left three ``update_member_role`` definitions in
``services/multi_tenancy.py`` (only the last one ran), two stacked docstrings, a
second last-owner helper in ``routes/organizations.py``, and four flash messages
for one refusal. These tests catch the same shape anywhere in the codebase.
"""
import ast
import pathlib

from models import OrganizationMember
from tests.test_org_role_escalation import org_with_admin_and_member, _login_as  # noqa: F401

ROOT = pathlib.Path(__file__).resolve().parent.parent
SKIP = {'venv', '.venv', 'node_modules', '.git', 'htmlcov', 'mobile'}


def _python_files():
    for path in ROOT.rglob('*.py'):
        if SKIP.intersection(path.relative_to(ROOT).parts):
            continue
        yield path


def _scopes(tree):
    for node in ast.walk(tree):
        body = getattr(node, 'body', None)
        if isinstance(body, list):
            yield body


def test_no_function_defined_twice_in_one_scope():
    problems = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for body in _scopes(tree):
            seen = {}
            for node in body:
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                # @x.setter / @overload / @app.route legitimately reuse a name.
                if node.name in seen and not node.decorator_list:
                    problems.append(f'{path.relative_to(ROOT)}:{node.lineno} {node.name} '
                                    f'(first at line {seen[node.name]})')
                seen[node.name] = node.lineno
    assert not problems, 'Redefined (earlier copy is dead code):\n' + '\n'.join(problems)


def test_no_stacked_docstrings():
    problems = []
    for path in _python_files():
        tree = ast.parse(path.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            b = node.body
            if (len(b) > 1 and all(isinstance(s, ast.Expr) and isinstance(s.value, ast.Constant)
                                   and isinstance(s.value.value, str) for s in b[:2])):
                problems.append(f'{path.relative_to(ROOT)}:{b[1].lineno} {node.name}')
    assert not problems, 'Second docstring (merge debris):\n' + '\n'.join(problems)


def test_one_last_owner_helper():
    src = (ROOT / 'routes' / 'organizations.py').read_text()
    assert 'def _is_last_owner' not in src
    assert 'service.is_last_owner' in src


def _flashes(client):
    with client.session_transaction() as sess:
        return [m for _, m in sess.get('_flashes', [])]


def test_last_owner_refusal_flashes_once(client, org_with_admin_and_member, test_user):
    org, _admin, _member = org_with_admin_and_member
    _login_as(client, test_user.email)
    with client.session_transaction() as sess:
        sess.pop('_flashes', None)
    client.post(f'/organizations/{org.id}/members/{test_user.id}/role', data={'role': 'member'})
    assert len(_flashes(client)) == 1
    with client.session_transaction() as sess:
        sess.pop('_flashes', None)
    client.post(f'/organizations/{org.id}/members/{test_user.id}/remove')
    assert len(_flashes(client)) == 1
    member = OrganizationMember.query.filter_by(organization_id=org.id,
                                                user_id=test_user.id).first()
    assert member.role == 'owner' and member.is_active
