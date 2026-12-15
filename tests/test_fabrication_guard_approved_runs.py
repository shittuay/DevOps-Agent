"""The fabricated-claim guard counts actions that ran through an approval.

2026-12-14: a workflow's create_ec2_instance was confirmed on the approval card and
the instance was created. Asking "did you create the instance?" then got the
agent's correct "yes" replaced with "nothing was created or changed", because the
approved run happened outside any reply and the guard only looked at the tools
run in the current reply.
"""
from types import SimpleNamespace

from services.approval_service import _result_message
from src.agent.core import (
    _action_claim_verdict, _approved_tools_in_history, _FABRICATED_ACTION_REPLACEMENT,
)

WORKFLOW_PROMPT = ("Execute the following workflow: **Web server**\n\nSteps to complete:\n"
                   "1. Create an EC2 instance named nginx-web\n2. Install nginx")
CLAIM = "Yes. I created the EC2 instance i-02c2d055cb5cca48a (nginx-web); it is running."


def _saved_result(tool_name, result, self_confirmed=True):
    req = SimpleNamespace(tool_name=tool_name)
    who = SimpleNamespace(username='owner')
    return {'role': 'assistant', 'content': _result_message(req, who, result, self_confirmed)}


def _history(*approval_messages, question='did you create the the instance'):
    return [
        {'role': 'user', 'content': WORKFLOW_PROMPT},
        {'role': 'assistant', 'content': 'Creating the instance needs your confirmation.'},
        *approval_messages,
        {'role': 'user', 'content': question},
    ]


def test_confirmed_create_substantiates_the_claim():
    msgs = _history(_saved_result('create_ec2_instance',
                                  {'success': True, 'instance_id': 'i-02c2d055cb5cca48a'}))
    assert _approved_tools_in_history(msgs) == ['create_ec2_instance']
    assert _action_claim_verdict(msgs, CLAIM, []) == ''


def test_approval_granted_by_someone_else_counts_too():
    msgs = _history(_saved_result('create_ec2_instance', {'success': True},
                                  self_confirmed=False))
    assert _action_claim_verdict(msgs, CLAIM, []) == ''


def test_failed_approved_run_does_not_substantiate():
    msgs = _history(_saved_result('create_ec2_instance',
                                  {'success': False, 'error': 'InsufficientInstanceCapacity'}))
    assert _approved_tools_in_history(msgs) == []
    assert _action_claim_verdict(msgs, CLAIM, []) == 'replace'


def test_interrupted_run_does_not_substantiate():
    from services.approval_service import INTERRUPTED_RESULT
    msgs = _history(_saved_result('create_ec2_instance', dict(INTERRUPTED_RESULT)))
    assert _approved_tools_in_history(msgs) == []


def test_without_an_approval_the_claim_is_still_replaced():
    assert _action_claim_verdict(_history(), CLAIM, []) == 'replace'
    assert _FABRICATED_ACTION_REPLACEMENT  # the reply the user saw


def test_continuing_after_approval_gets_no_false_note():
    msgs = _history(_saved_result('create_ec2_instance', {'success': True}),
                    question='The approved action has finished (result above). '
                             'Please continue with the task.')
    assert _action_claim_verdict(msgs, "The instance was created. Next, installing nginx.", []) == ''
