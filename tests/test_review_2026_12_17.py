"""2026-12-17 scheduled review: the Coach keep-alive stops when the learner leaves,
and the curriculum endpoints reject malformed JSON with a 400 instead of a 500."""
import threading
import time

import pytest

from routes import curriculum


def test_leaving_mid_answer_stops_reading_the_model_stream():
    produced = []
    closed = threading.Event()

    def events():
        try:
            for i in range(1000):
                produced.append(i)
                time.sleep(0.01)
                yield f'data: {i}\n\n'
        finally:
            closed.set()

    gen = curriculum._sse_with_keepalive(events(), interval=5)
    assert next(gen) == curriculum.SSE_KEEPALIVE
    assert next(gen) == 'data: 0\n\n'
    gen.close()  # what the WSGI server does when the client disconnects
    assert closed.wait(2), 'the events generator was not closed'
    assert len(produced) < 1000


def test_coach_closes_the_provider_stream(authenticated_client, monkeypatch):
    from unittest.mock import MagicMock
    monkeypatch.setattr(curriculum, 'get_moonshot_api_key', lambda: 'k')

    class Stream:
        closed = False

        def __iter__(self):
            return iter([])

        def close(self):
            Stream.closed = True

    monkeypatch.setattr(curriculum, '_create_completion', lambda client, **kw: ('m', Stream()))
    import openai
    monkeypatch.setattr(openai, 'OpenAI', MagicMock())
    import src.agent.guardrails as g
    monkeypatch.setattr(g, 'screen_message', lambda q: MagicMock(blocked=False))
    resp = authenticated_client.post('/curriculum/api/ai-guide',
                                     json={'module_id': 'linux-cli', 'question': 'what is ls?'})
    resp.get_data()
    assert Stream.closed


QUIZ = [{'question': f'q{i}', 'options': ['a', 'b', 'c', 'd'], 'correct': 0} for i in range(5)]


@pytest.mark.parametrize('answers', [{str(i): 0 for i in range(5)}, [0, 0, 0, 0, 'x'],
                                     [True, True, True, True, True]])
def test_quiz_submit_rejects_malformed_answers(authenticated_client, test_user, answers):
    curriculum._save_pending_quiz(test_user.id, 'linux-cli', QUIZ)
    resp = authenticated_client.post('/curriculum/api/quiz/submit',
                                     json={'module_id': 'linux-cli', 'answers': answers})
    assert resp.status_code == 400


@pytest.mark.parametrize('path', ['/curriculum/api/quiz/generate', '/curriculum/api/progress',
                                  '/curriculum/api/quiz/submit'])
def test_non_string_module_id_is_not_a_500(authenticated_client, path):
    resp = authenticated_client.post(path, json={'module_id': 123, 'phase_id': [], 'answers': [1]})
    assert resp.status_code < 500
