"""
Curriculum routes — DevOps Engineer learning roadmap.
"""
from src.utils.client_ip import client_ip
import json
import os
import logging
import time
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request, render_template, Response, stream_with_context
from flask_login import login_required, current_user

from extensions import limiter
from models import db, UserCurriculumProgress, UserQuizAttempt, UserPendingQuiz
from curriculum.data import CURRICULUM, CERTIFICATIONS, TOTAL_MODULES
from services.model_router import DEFAULT_KIMI_MODEL, KIMI_FALLBACK_MODEL, kimi_model_unavailable
from services.secrets_manager import get_moonshot_api_key
from src.utils.timeutils import utcnow

logger = logging.getLogger(__name__)

# The AI Coach and quiz used to hardcode moonshot-v1-8k / moonshot-v1-32k, which are not in
# Moonshot's current model list (CLAUDE.md, verified 2026-07-22), so every request failed with
# the provider's raw error. They now follow the same model as the rest of the app.
COACH_MAX_TOKENS = 4096  # Kimi K3.x are reasoning models: thinking tokens count against this
QUIZ_MAX_TOKENS = 4096


def _curriculum_models():
    """Models to try, in order: an explicit override first, then the app-wide default."""
    configured = (os.environ.get('CURRICULUM_MODEL') or os.environ.get('KIMI_MODEL')
                  or DEFAULT_KIMI_MODEL)
    return list(dict.fromkeys([configured, DEFAULT_KIMI_MODEL, KIMI_FALLBACK_MODEL]))


def _is_model_unavailable(exc) -> bool:
    return kimi_model_unavailable(exc)


def _create_completion(client, **kwargs):
    """Call the first available model; fall back only when a model itself is unavailable."""
    last_error = None
    for model in _curriculum_models():
        try:
            return model, client.chat.completions.create(model=model, **kwargs)
        except Exception as exc:  # noqa: BLE001 — re-raised unless it is a missing model
            if not _is_model_unavailable(exc):
                raise
            logger.warning('Curriculum model %s unavailable (%s); trying the next one', model, exc)
            last_error = exc
    raise last_error


def _friendly_ai_error(exc) -> str:
    """A message the learner can act on. The raw provider error goes to the log, not the page."""
    import openai
    if isinstance(exc, (openai.AuthenticationError, openai.PermissionDeniedError)):
        return 'The AI service rejected our API key. This is on our side; please let support know.'
    if isinstance(exc, openai.RateLimitError):
        return 'The AI service is busy or out of quota right now. Please try again in a minute.'
    if isinstance(exc, (openai.APITimeoutError, openai.APIConnectionError)):
        return 'Could not reach the AI service. Please try again shortly.'
    if _is_model_unavailable(exc):
        return 'The AI model is unavailable right now. Please let support know.'
    return 'Something went wrong while generating a response. Please try again.'


# Cloudflare drops a connection that sends nothing for ~100s (HTTP 524). kimi-k3 can reason
# for longer than that before its first answer token, and its reasoning is not streamed to the
# page, so the Coach must send something on its own schedule. SSE comment lines are ignored by
# the page's parser.
COACH_KEEPALIVE_SECONDS = 15
SSE_KEEPALIVE = ': keepalive\n\n'


def _sse_with_keepalive(events, interval=COACH_KEEPALIVE_SECONDS):
    """Yield from `events` (run on a worker thread), plus a keep-alive whenever it is quiet.

    The first keep-alive goes out at once so the response headers reach the proxy immediately.
    `events` must not need the Flask request context: it runs on another thread.

    If the client goes away (the WSGI server closes this generator), the worker stops at its
    next item and closes `events`, which ends the model stream instead of reading (and paying
    for) the rest of an answer nobody will see.
    """
    import queue
    import threading

    done = object()
    stop = threading.Event()
    q: queue.Queue = queue.Queue()

    def pump():
        try:
            for item in events:
                if stop.is_set():
                    break
                q.put(item)
        finally:
            close = getattr(events, 'close', None)
            if close is not None:
                try:
                    close()
                except Exception:  # noqa: BLE001 — best effort; the thread is ending anyway
                    pass
            q.put(done)

    threading.Thread(target=pump, daemon=True, name='coach-stream').start()
    try:
        yield SSE_KEEPALIVE
        while True:
            try:
                item = q.get(timeout=interval)
            except queue.Empty:
                yield SSE_KEEPALIVE
                continue
            if item is done:
                return
            yield item
    finally:
        stop.set()

def _json_after_keepalive(work, finish, interval=COACH_KEEPALIVE_SECONDS):
    """Run work() on a worker thread, sending a space every `interval` seconds until it ends,
    then the JSON of finish(result, error). Leading whitespace is valid before a JSON value,
    so r.json() / json.loads() read the body unchanged. finish() runs on the caller's thread.
    """
    import threading

    box = {}

    def run():
        try:
            box['result'] = work()
        except Exception as exc:  # noqa: BLE001 — handed to finish()
            box['error'] = exc

    worker = threading.Thread(target=run, daemon=True, name='quiz-generate')
    worker.start()
    yield ' '
    while True:
        worker.join(interval)
        if not worker.is_alive():
            break
        yield ' '
    yield json.dumps(finish(box.get('result'), box.get('error')))

curriculum_bp = Blueprint('curriculum', __name__, url_prefix='/curriculum')

# Quiz question cache: module_id → (questions_list, expiry_timestamp)
# Shared across users — questions are per-module, not per-user.
_quiz_cache: dict[str, tuple[list, float]] = {}
_QUIZ_CACHE_TTL = 3600  # 1 hour


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _get_user_progress(user_id):
    """Return {module_id: {...}} dict for a user."""
    records = UserCurriculumProgress.query.filter_by(user_id=user_id).all()
    return {r.module_id: r.to_dict() for r in records}


def _progress_summary(user_id):
    records = UserCurriculumProgress.query.filter_by(user_id=user_id, completed=True).all()
    completed_ids = {r.module_id for r in records}
    projects_done = sum(1 for r in records if r.project_done)
    pct = round((len(completed_ids) / TOTAL_MODULES) * 100, 1) if TOTAL_MODULES else 0

    phase_progress = {}
    for phase in CURRICULUM:
        phase_mods = [m["id"] for m in phase["modules"]]
        done = len([m for m in phase_mods if m in completed_ids])
        phase_progress[phase["phase"]] = {
            "title": phase["title"],
            "color": phase["color"],
            "completed": done,
            "total": len(phase_mods),
            "pct": round((done / len(phase_mods)) * 100) if phase_mods else 0,
        }

    return {
        "total": TOTAL_MODULES,
        "completed": len(completed_ids),
        "projects_done": projects_done,
        "overall_pct": pct,
        "phases": phase_progress,
    }


# ─── Page Routes ─────────────────────────────────────────────────────────────

@curriculum_bp.route('/')
@login_required
def index():
    progress = _get_user_progress(current_user.id)
    summary = _progress_summary(current_user.id)
    return render_template(
        'curriculum/index.html',
        curriculum=CURRICULUM,
        certifications=CERTIFICATIONS,
        progress=progress,
        summary=summary,
    )


@curriculum_bp.route('/phase/<phase_id>')
@login_required
def phase_detail(phase_id):
    phase = next((p for p in CURRICULUM if p["phase"] == phase_id), None)
    if not phase:
        return render_template('404.html'), 404
    progress = _get_user_progress(current_user.id)

    # Load best quiz scores for all modules in one query (avoids N+1 fetches client-side)
    module_ids = [m["id"] for m in phase["modules"]]
    attempts = (
        UserQuizAttempt.query
        .filter(
            UserQuizAttempt.user_id == current_user.id,
            UserQuizAttempt.module_id.in_(module_ids),
        )
        .all()
    )
    best_scores = {}
    for a in attempts:
        pct = a.pct()
        if a.module_id not in best_scores or pct > best_scores[a.module_id]:
            best_scores[a.module_id] = pct

    return render_template('curriculum/phase.html', phase=phase, progress=progress,
                           best_scores=best_scores)


# ─── API Routes ──────────────────────────────────────────────────────────────

@curriculum_bp.route('/api/phases')
@login_required
def api_list():
    progress = _get_user_progress(current_user.id)
    summary = _progress_summary(current_user.id)
    return jsonify({
        "phases": CURRICULUM,
        "certifications": CERTIFICATIONS,
        "progress": progress,
        "summary": summary,
    })


@curriculum_bp.route('/api/progress', methods=['POST'])
@login_required
def api_update_progress():
    data = request.get_json() or {}
    module_id = str(data.get('module_id') or '').strip()
    phase_id = str(data.get('phase_id') or '').strip()

    if not module_id or not phase_id:
        return jsonify({'error': 'module_id and phase_id are required'}), 400

    record = UserCurriculumProgress.query.filter_by(
        user_id=current_user.id, module_id=module_id
    ).first()

    if not record:
        record = UserCurriculumProgress(
            user_id=current_user.id,
            module_id=module_id,
            phase_id=phase_id,
        )
        db.session.add(record)

    record.completed = bool(data.get('completed', False))
    record.project_done = bool(data.get('project_done', False))
    if data.get('notes') is not None:
        record.notes = data['notes']
    if record.completed and not record.completed_at:
        record.completed_at = utcnow()
    elif not record.completed:
        record.completed_at = None

    db.session.commit()
    return jsonify({'success': True, 'progress': record.to_dict()})


@curriculum_bp.route('/api/progress/summary')
@login_required
def api_progress_summary():
    return jsonify(_progress_summary(current_user.id))


@curriculum_bp.route('/api/ai-guide', methods=['POST'])
@login_required
@limiter.limit("15 per minute", key_func=lambda: str(current_user.id))
def api_ai_guide():
    """Stream Claude's study guidance for a specific module."""
    from services.input_sanitizer import sanitize_input, validate_message
    from src.agent.guardrails import screen_message

    data = request.get_json() or {}
    module_id = str(data.get('module_id') or '').strip()
    question = sanitize_input(str(data.get('question') or '').strip())

    if not module_id or not question:
        return jsonify({'error': 'module_id and question are required'}), 400

    # Guardrail layer 1: check if user is blocked for repeated policy violations
    if current_user.is_guardrail_blocked():
        return jsonify({'error': 'Your account has been temporarily restricted due to repeated policy violations. Please contact support.'}), 403

    # Guardrail layer 2: injection pattern check
    is_valid, validation_reason = validate_message(question)
    if not is_valid:
        current_user.record_guardrail_violation()
        db.session.commit()
        return jsonify({'error': validation_reason}), 400

    # Guardrail layer 3: Haiku harmlessness + crisis-language screen
    guardrail_result = screen_message(question)
    if guardrail_result.blocked:
        if guardrail_result.is_crisis:
            from services.crisis_resources import get_crisis_resources, get_user_country_from_request
            from models import CrisisIncident

            country_code = get_user_country_from_request(request)
            resources = get_crisis_resources(country_code)

            crisis_incident = CrisisIncident(
                user_id=current_user.id,
                conversation_id=f'curriculum:{module_id}',
                message_snippet=question[:500],
                severity=guardrail_result.crisis_severity,
                crisis_keywords=guardrail_result.crisis_keywords or {},
                action='banner_shown',
                resources_provided=resources,
                user_country=country_code,
                user_ip=client_ip(),
                user_agent=request.headers.get('User-Agent', '')[:500],
            )
            db.session.add(crisis_incident)
            db.session.commit()
            logger.warning(f"Crisis incident logged. user_id={current_user.id} severity={guardrail_result.crisis_severity}")

            return jsonify({
                'crisis_response': True,
                'message': 'If you\'re in crisis, please reach out for help.',
                'resources': resources,
                'incident_id': crisis_incident.id,
            }), 200

        current_user.record_guardrail_violation()
        db.session.commit()
        return jsonify({'error': 'Message blocked by content policy. Repeated violations may result in account suspension.'}), 400

    module_ctx = _get_module_ctx(module_id)
    if not module_ctx:
        return jsonify({'error': 'Module not found'}), 404

    phase = module_ctx["phase"]
    module = module_ctx["module"]

    def generate():
        try:
            from openai import OpenAI
            api_key = get_moonshot_api_key()
            if not api_key:
                yield f"data: {json.dumps({'error': 'AI Coach is not configured (missing API key). Please contact support.'})}\n\n"
                yield "data: [DONE]\n\n"
                return

            client = OpenAI(api_key=api_key, base_url="https://api.moonshot.ai/v1")

            system_prompt = (
                f"You are a DevOps learning coach on devopsagent.io. "
                f"You are helping a user study the '{module['title']}' module "
                f"in Phase {phase['phase']}: {phase['title']}.\n\n"
                f"Module topics: {json.dumps(module['topics'])}\n"
                f"Capstone project: {module['project']}\n\n"
                f"Respond in Learning Mode: explain concepts clearly, use real-world DevOps "
                f"examples, provide commands/configs where helpful, and guide toward the "
                f"capstone project. Be concise but thorough. Format with markdown."
            )

            model, stream = _create_completion(
                client,
                max_tokens=COACH_MAX_TOKENS,
                stream=True,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": question},
                ],
            )
            got_text = False
            try:
                for chunk in stream:
                    if not chunk.choices:
                        continue
                    # Only the answer is streamed; a reasoning model's reasoning_content is not shown.
                    text = chunk.choices[0].delta.content or ''
                    if text:
                        got_text = True
                        yield f"data: {json.dumps({'text': text})}\n\n"
            finally:
                # Also runs when the learner leaves mid-answer (_sse_with_keepalive closes this
                # generator): drop the HTTP stream so Moonshot stops generating for us.
                close = getattr(stream, 'close', None)
                if close is not None:
                    close()

            if not got_text:
                logger.warning('AI guide: model %s returned no answer text for module %s', model, module_id)
                yield f"data: {json.dumps({'error': 'The AI Coach did not return an answer this time. Please try again.'})}\n\n"
            yield "data: [DONE]\n\n"

        except Exception as e:
            logger.error('AI guide error (%s, models tried %s): %s', type(e).__name__,
                         _curriculum_models(), e, exc_info=True)
            yield f"data: {json.dumps({'error': _friendly_ai_error(e)})}\n\n"
            yield "data: [DONE]\n\n"

    return Response(
        stream_with_context(_sse_with_keepalive(generate())),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


# ─── Quiz Routes ─────────────────────────────────────────────────────────────

def _save_pending_quiz(user_id, module_id, questions):
    """Upsert quiz questions for a user+module into the DB (TTL: 24 h)."""
    record = UserPendingQuiz.query.filter_by(
        user_id=user_id, module_id=module_id
    ).first()
    expires = utcnow() + timedelta(hours=24)
    if record:
        record.questions = questions
        record.expires_at = expires
    else:
        record = UserPendingQuiz(
            user_id=user_id,
            module_id=module_id,
            questions=questions,
            expires_at=expires,
        )
        db.session.add(record)
    db.session.commit()


def _parse_quiz_questions(raw: str) -> list:
    """Pull the JSON array out of a model reply and check every question is usable.

    Models wrap JSON in code fences or a sentence of prose, so take the outermost [...].
    Raises ValueError on anything the quiz UI could not render or grade.
    """
    start, end = raw.find('['), raw.rfind(']')
    if start == -1 or end <= start:
        raise ValueError('no JSON array in quiz response')
    questions = json.loads(raw[start:end + 1])
    if not isinstance(questions, list) or not questions:
        raise ValueError('quiz response is not a non-empty list')
    for q in questions:
        options = q.get('options') if isinstance(q, dict) else None
        if (not isinstance(q, dict) or not isinstance(q.get('question'), str)
                or not isinstance(options, list) or len(options) != 4
                or not isinstance(q.get('correct'), int) or not 0 <= q['correct'] <= 3):
            raise ValueError(f'malformed quiz question: {q!r}'[:200])
    return questions


def _get_module_ctx(module_id):
    for phase in CURRICULUM:
        for module in phase["modules"]:
            if module["id"] == module_id:
                return {"phase": phase, "module": module}
    return None


@curriculum_bp.route('/api/quiz/generate', methods=['POST'])
@login_required
@limiter.limit("10 per minute", key_func=lambda: str(current_user.id))
def api_quiz_generate():
    """Ask Claude to generate 5 multiple-choice questions for a module."""
    data = request.get_json() or {}
    module_id = str(data.get('module_id') or '').strip()

    ctx = _get_module_ctx(module_id)
    if not ctx:
        return jsonify({'error': 'Module not found'}), 404

    module = ctx['module']
    phase = ctx['phase']

    # Serve from cache if still fresh
    cached = _quiz_cache.get(module_id)
    if cached:
        questions, expiry = cached
        if time.time() < expiry:
            _save_pending_quiz(current_user.id, module_id, questions)
            return jsonify({'success': True, 'questions': questions, 'module_id': module_id})

    api_key = get_moonshot_api_key()
    if not api_key:
        return jsonify({'error': 'Quiz generation is not configured (missing API key). Please contact support.'}), 503

    prompt = f"""Generate exactly 5 multiple-choice quiz questions for a DevOps student studying:

Module: {module['title']} (Phase {phase['phase']}: {phase['title']})
Topics covered: {json.dumps(module['topics'])}

Return ONLY valid JSON — no markdown, no explanation, just the JSON array.

Format:
[
  {{
    "question": "Question text here?",
    "options": ["Option A", "Option B", "Option C", "Option D"],
    "correct": 0,
    "explanation": "Brief explanation of why the correct answer is right."
  }}
]

Rules:
- correct is the index (0-3) of the right answer in options
- Questions must be practical and relevant to real DevOps work
- Vary difficulty: 2 easy, 2 medium, 1 hard
- No trick questions — test genuine understanding"""

    def work():
        # Runs on a worker thread: no request context, no database.
        from openai import OpenAI
        client = OpenAI(api_key=api_key, base_url="https://api.moonshot.ai/v1")
        _, response = _create_completion(
            client,
            max_tokens=QUIZ_MAX_TOKENS,
            messages=[{"role": "user", "content": prompt}],
        )
        return _parse_quiz_questions(response.choices[0].message.content or '')

    def finish(questions, error):
        # Runs in the request context once the model is done.
        if isinstance(error, ValueError):  # json.JSONDecodeError is a ValueError
            logger.error(f"Quiz parse error: {error}")
            return {'error': 'Failed to parse quiz questions. Please try again.'}
        if error is not None:
            logger.error('Quiz generation error (%s, models tried %s): %s', type(error).__name__,
                         _curriculum_models(), error, exc_info=error)
            return {'error': _friendly_ai_error(error)}

        # Cache for 1 hour (shared across users — questions are per-module)
        _quiz_cache[module_id] = (questions, time.time() + _QUIZ_CACHE_TTL)
        # Store questions in DB so submit can't be faked by the client
        # (avoids the ~4 KB Flask cookie session limit that caused silent failures)
        _save_pending_quiz(current_user.id, module_id, questions)
        return {'success': True, 'questions': questions, 'module_id': module_id}

    # The headers (and so the 200) go out before the model answers, so failures are reported
    # in the body as {'error': ...}; the page checks data.error, not the status.
    return Response(
        stream_with_context(_json_after_keepalive(work, finish)),
        mimetype='application/json',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )


@curriculum_bp.route('/api/quiz/submit', methods=['POST'])
@login_required
def api_quiz_submit():
    """Score a completed quiz and save the attempt."""
    data = request.get_json() or {}
    module_id = str(data.get('module_id') or '').strip()
    user_answers = data.get('answers', [])

    if not module_id or not user_answers:
        return jsonify({'error': 'module_id and answers are required'}), 400
    if not isinstance(user_answers, list) or not all(
            isinstance(a, int) and not isinstance(a, bool) for a in user_answers):
        return jsonify({'error': 'answers must be a list of option numbers'}), 400

    # Use server-side questions (stored in DB) to prevent score manipulation
    pending = UserPendingQuiz.query.filter_by(
        user_id=current_user.id, module_id=module_id
    ).first()
    if not pending or pending.is_expired():
        if pending:
            db.session.delete(pending)
            db.session.commit()
        return jsonify({'error': 'No active quiz session for this module. Please generate a quiz first.'}), 400
    questions = pending.questions

    if len(user_answers) != len(questions):
        return jsonify({'error': 'Answer count does not match question count'}), 400

    # Score it
    results = []
    score = 0
    for i, q in enumerate(questions):
        chosen = user_answers[i]
        correct = q.get('correct', -1)
        is_correct = (chosen == correct)
        if is_correct:
            score += 1
        results.append({
            'question': q['question'],
            'options': q['options'],
            'correct': correct,
            'chosen': chosen,
            'is_correct': is_correct,
            'explanation': q.get('explanation', ''),
        })

    # Save attempt (using server-side questions, not client-supplied)
    attempt = UserQuizAttempt(
        user_id=current_user.id,
        module_id=module_id,
        score=score,
        total=len(questions),
        questions=questions,
        user_answers=user_answers,
    )
    db.session.add(attempt)
    # Delete the pending quiz so the same quiz can't be submitted twice
    db.session.delete(pending)
    db.session.commit()

    pct = round((score / len(questions)) * 100)
    passed = pct >= 70

    # Auto-mark module complete on quiz pass
    if passed:
        progress = UserCurriculumProgress.query.filter_by(
            user_id=current_user.id, module_id=module_id
        ).first()
        if progress is None:
            ctx = _get_module_ctx(module_id)
            phase_id = ctx["phase"]["phase"] if ctx else "01"
            progress = UserCurriculumProgress(
                user_id=current_user.id,
                module_id=module_id,
                phase_id=phase_id,
            )
            db.session.add(progress)
        progress.completed = True
        progress.completed_at = utcnow()
        db.session.commit()

    return jsonify({
        'success': True,
        'score': score,
        'total': len(questions),
        'pct': pct,
        'passed': passed,
        'results': results,
        'attempt_id': attempt.id,
    })


@curriculum_bp.route('/api/quiz/history/<module_id>')
@login_required
def api_quiz_history(module_id):
    """Get past quiz attempts for a module."""
    attempts = (
        UserQuizAttempt.query
        .filter_by(user_id=current_user.id, module_id=module_id)
        .order_by(UserQuizAttempt.created_at.desc())
        .limit(10)
        .all()
    )
    best = max((a.pct() for a in attempts), default=None)
    return jsonify({
        'attempts': [a.to_dict() for a in attempts],
        'best_pct': best,
        'attempt_count': len(attempts),
    })
