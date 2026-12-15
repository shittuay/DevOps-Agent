"""
Approval workflow service.

Manages creation, notification, approval, rejection, and tool execution
for high-risk tool calls that require a second human sign-off.
"""
import json
import logging
import os
import threading
from datetime import datetime, timedelta
from typing import Optional
from src.utils.timeutils import utcnow

logger = logging.getLogger(__name__)

_KEY_FIELDS = [
    'instance_id', 'bucket_name', 'cluster_name', 'db_instance_identifier',
    'function_name', 'resource_id', 'name', 'table_name', 'volume_id',
    'image_id', 'stack_name', 'working_dir', 'repository', 'project_key',
    'namespace', 'deployment_name', 'service_name', 'job_name',
]


def _short(value, limit: int = 60) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return text if len(text) <= limit else text[:limit - 1] + '…'


def build_risk_reason(tool_name: str, tool_input: dict) -> str:
    """Generate a human-readable risk reason from tool name and input."""
    tool_input = tool_input or {}
    if tool_name.endswith('_api_write'):
        # The generic escape hatches said only "This will execute: aws api write",
        # so the owner confirmed blind (2026-10-17). Name the call and its arguments.
        service = tool_input.get('service') or tool_input.get('api_group') or ''
        operation = tool_input.get('operation') or tool_input.get('method') or 'an API call'
        params = tool_input.get('params') or {}
        shown = []
        if isinstance(params, dict):
            shown = [f"{k}={_short(v)}" for k, v in list(params.items())[:3]]
        call = f"{service} {operation}".strip()
        return f"This will call {call}" + (f": {', '.join(shown)}" if shown else '')
    parts = []
    for field in _KEY_FIELDS:
        val = tool_input.get(field)
        if val:
            parts.append(f"{field}={val}")
    action = tool_name.replace('_', ' ')
    if parts:
        return f"This will {action}: {', '.join(parts[:3])}"
    return f"This will execute: {action}"


def eligible_approver_ids(req) -> set:
    """Users in the requester's organizations who may approve this request.

    That is every active member of an organization the requester belongs to who
    is either an owner/admin of that organization, or holds the platform-wide
    'approver'/'admin' role. The requester is never included. Platform admins
    outside the requester's organizations can also act (see can_approve), but are
    deliberately not counted here: they know nothing about a customer's account,
    so their existence must not stop a customer confirming their own action.
    """
    from sqlalchemy import or_
    from models import OrganizationMember, User
    from services.rbac import user_active_org_ids, ORG_APPROVER_ROLES

    org_ids = user_active_org_ids(req.requester_id)
    if not org_ids:
        return set()
    rows = (
        OrganizationMember.query
        .join(User, User.id == OrganizationMember.user_id)
        .filter(
            OrganizationMember.organization_id.in_(org_ids),
            OrganizationMember.is_active.is_(True),
            OrganizationMember.user_id != req.requester_id,
            or_(
                OrganizationMember.role.in_(ORG_APPROVER_ROLES),
                User.role.in_(('approver', 'admin')),
            ),
        )
        .with_entities(OrganizationMember.user_id)
        .all()
    )
    return {r[0] for r in rows}


SELF_CONFIRM_ROLES = ('approver', 'admin')
HIGH_RISK_LEVELS = ('high', 'critical')


def needs_approval(user, risk_level: str) -> bool:
    """Whether a risky tool call from this user must wait for a decision.

    Everyone's medium- and high-risk calls wait, except that approvers and
    admins run medium-risk calls directly. Their high-risk calls (deletes,
    terminations, destroys, secret disclosure) still wait for their own
    explicit confirmation: one chat message must not be enough to delete
    production. Callers only ask this for calls the SafetyValidator flagged.
    """
    if not user:
        return True
    if getattr(user, 'role', None) in SELF_CONFIRM_ROLES:
        return risk_level in HIGH_RISK_LEVELS
    return True


def _requester_is_self_confirmer(req) -> bool:
    from models import User
    requester = User.query.get(req.requester_id)
    return bool(requester and requester.role in SELF_CONFIRM_ROLES)


def can_approve(req, user) -> bool:
    """Whether this user may approve or reject someone else's request."""
    from services.rbac import user_is_admin
    if not user or user.id == req.requester_id:
        return False
    if _requester_is_self_confirmer(req):
        # An approver's or admin's own high-risk call is a confirmation step,
        # not a review: only they confirm or cancel it.
        return False
    if user_is_admin(user):
        return True
    return user.id in eligible_approver_ids(req)


def reviewable_requester_ids(user):
    """Requesters whose requests this reviewer may see, or None for platform admins (everyone).

    Members of organizations the reviewer owns or administers, plus, for platform
    approvers, members of any organization they belong to.
    """
    from models import OrganizationMember, db
    from services.rbac import user_is_admin, user_is_approver, user_active_org_ids, user_admin_org_ids
    if user_is_admin(user):
        return None
    org_ids = set(user_admin_org_ids(user.id))
    if user_is_approver(user):
        org_ids |= user_active_org_ids(user.id)
    if not org_ids:
        return set()
    rows = db.session.query(OrganizationMember.user_id).filter(
        OrganizationMember.organization_id.in_(org_ids),
        OrganizationMember.is_active.is_(True),
    ).all()
    return {r[0] for r in rows}


class _ChangeAsRequest:
    """Lets the agent-request rules below judge an InfrastructureChange."""
    def __init__(self, change):
        self.requester_id = change.user_id


def can_review_change(change, user) -> bool:
    """Same rule as agent requests: the requester's org owners/admins (or platform
    approvers in their org, or platform admins) review someone else's change."""
    return can_approve(_ChangeAsRequest(change), user)


def can_confirm_own_change(change, user) -> bool:
    """The requester confirms their own change when nobody else could review it."""
    return bool(user) and user.id == change.user_id and can_self_confirm(_ChangeAsRequest(change))


def is_visible_to_approver(req, approver) -> bool:
    """Kept for existing callers: an approver may see a request they can act on."""
    return can_approve(req, approver)


def can_self_confirm(req) -> bool:
    """Whether the requester may confirm (approve) their own request.

    Allowed when nobody in the requester's organizations could approve it: a
    solo account, or an organization with no other owner, admin or approver.
    Otherwise the platform admins were the only reviewers, and they can't judge
    a customer's account, so the request simply expired.
    """
    if _requester_is_self_confirmer(req):
        return True
    return not eligible_approver_ids(req)


def waiting_message(req) -> str:
    """Tool-result text telling the model (and through it, the user) what happens next."""
    if can_self_confirm(req):
        return (
            f"Not run yet: {req.tool_name} is a risky action and needs the user's confirmation. "
            f"Tell the user to confirm or cancel it with the buttons in chat, or on the "
            f"My requests page (/approvals/mine). Request id {req.id}, expires in 24 hours."
        )
    return (
        f"Not run yet: approval request {req.id} for {req.tool_name} was sent to the owners, admins "
        f"and approvers of the user's organization. It runs once one of them approves it on /approvals."
    )


def _canonical(value) -> str:
    import json
    return json.dumps(value or {}, sort_keys=True, default=str)


def _matching_pending_request(requester_id: int, tool_name: str, tool_input: dict, now):
    from models import ApprovalRequest
    wanted = _canonical(tool_input)
    candidates = (
        ApprovalRequest.query
        .filter(
            ApprovalRequest.requester_id == requester_id,
            ApprovalRequest.tool_name == tool_name,
            ApprovalRequest.status == 'pending',
            ApprovalRequest.expires_at > now,
        )
        .order_by(ApprovalRequest.created_at.desc())
        .limit(20)
        .all()
    )
    for req in candidates:
        if _canonical(req.tool_input) == wanted:
            return req
    return None


def create_request(tool_name: str, tool_input: dict, risk_level: str,
                   risk_reason: str, requester_id: int,
                   conversation_id: Optional[str] = None):
    """Create a pending ApprovalRequest and notify approvers.

    An identical request (same requester, tool and input) that is still pending is
    returned instead of filing a duplicate: the model re-calls the tool when the user
    types "approve" in chat, which used to stack up copies of the same action.
    """
    from models import ApprovalRequest, db

    now = utcnow()
    existing = _matching_pending_request(requester_id, tool_name, tool_input, now)
    if existing is not None:
        return existing
    req = ApprovalRequest(
        requester_id=requester_id,
        conversation_id=conversation_id,
        tool_name=tool_name,
        tool_input=tool_input,
        risk_level=risk_level,
        risk_reason=risk_reason,
        status='pending',
        expires_at=now + timedelta(hours=24),
        created_at=now,
    )
    db.session.add(req)
    db.session.commit()

    try:
        if can_self_confirm(req):
            _notify_requester_to_confirm(req)
        else:
            _notify_approvers(req)
    except Exception as e:
        logger.warning(f"Failed to send notifications for approval request {req.id}: {e}")

    return req


def _notify_requester_to_confirm(req):
    """In-app reminder for a solo requester whose action is waiting on their own confirmation."""
    from models import AppNotification, db
    db.session.add(AppNotification(
        user_id=req.requester_id,
        title=f"Confirm action: {req.tool_name}",
        body=f"{(req.risk_reason or '').rstrip('. ')}. Confirm or cancel it within 24 hours.",
        category='warning',
        link='/approvals/mine',
    ))
    db.session.commit()
    _push(req, [req.requester_id], self_confirm=True)


def _push(req, user_ids, self_confirm):
    try:
        from services.push_service import notify_approval
        notify_approval(req, user_ids, self_confirm)
    except Exception as e:  # a phone notification must never block filing the request
        logger.warning(f"Push notification for approval {req.id} failed: {e}")


def _notify_approvers(req):
    """Create in-app notifications and send email to approvers who can act on this request."""
    from models import User, AppNotification, db
    from services.email_service import EmailService

    ids = eligible_approver_ids(req)
    approvers = User.query.filter(User.id.in_(ids)).all() if ids else []
    if not approvers:
        logger.warning("No approvers configured to notify")
        return

    requester_name = req.requester.username if req.requester else f"User {req.requester_id}"
    email_svc = EmailService()
    _push(req, [a.id for a in approvers], self_confirm=False)

    for approver in approvers:
        notif = AppNotification(
            user_id=approver.id,
            title=f"Approval required: {req.tool_name}",
            body=f"{requester_name} requested approval for {req.tool_name}. Risk: {req.risk_level.upper()}",
            category='warning',
            link='/approvals',
        )
        db.session.add(notif)

        try:
            html = (
                f"<h2>Approval Required</h2>"
                f"<p><strong>Requester:</strong> {requester_name}</p>"
                f"<p><strong>Tool:</strong> {req.tool_name}</p>"
                f"<p><strong>Risk Level:</strong> {req.risk_level.upper()}</p>"
                f"<p><strong>Details:</strong> {req.risk_reason}</p>"
                f'<p><a href="{os.environ.get("BASE_URL", "https://devopsagent.io")}/approvals">Review and approve on DevOps Agent</a></p>'
            )
            email_svc.send_email(
                approver.email,
                f"[DevOps Agent] Approval required: {req.tool_name}",
                html,
            )
        except Exception as e:
            logger.warning(f"Failed to email approver {approver.email}: {e}")

    db.session.commit()


def approve(approval_id: int, approver_id: int, note: Optional[str] = None,
            background: bool = False) -> dict:
    """Approve a request, execute the tool, and notify the requester.

    background=True (the web pages) returns as soon as the run starts; the page
    polls /api/approvals/<id>/status. A long tool call inside the HTTP request
    outlived Cloudflare's ~100s limit, so the browser saw an error while the
    tool kept running.
    """
    from models import ApprovalRequest, User

    req = ApprovalRequest.query.get(approval_id)
    if not req:
        return {'success': False, 'error': 'Request not found'}

    if approver_id == req.requester_id:
        return {'success': False, 'error': 'Cannot approve your own request'}

    approver = User.query.get(approver_id)
    if not can_approve(req, approver):
        return {'success': False, 'error': 'Unauthorized'}

    if req.status != 'pending':
        return {'success': False, 'error': f'Request is already {req.status}'}

    return _run_approved(req, approver, note, self_confirmed=False, background=background)


def confirm_own(approval_id: int, user_id: int, background: bool = False,
                return_raw: bool = False) -> dict:
    """The requester confirms their own request. Only allowed for solo accounts.

    return_raw=True (the developer API, where the caller is the requester and
    has no other way to receive a new key) returns the unredacted result.
    """
    from models import ApprovalRequest, User

    _expire_stale()
    req = ApprovalRequest.query.get(approval_id)
    if not req or req.requester_id != user_id:
        return {'success': False, 'error': 'Request not found'}
    if req.status != 'pending':
        return {'success': False, 'error': f'Request is already {req.status}'}
    if not can_self_confirm(req):
        return {'success': False, 'error': 'An approver in your organization must approve this request'}
    user = User.query.get(user_id)
    if not user:
        return {'success': False, 'error': 'Request not found'}
    return _run_approved(req, user, None, self_confirmed=True, background=background,
                         return_raw=return_raw)


def cancel_own(approval_id: int, user_id: int) -> dict:
    """The requester withdraws their own pending request."""
    from models import ApprovalRequest, db

    _expire_stale()
    req = ApprovalRequest.query.get(approval_id)
    if not req or req.requester_id != user_id:
        return {'success': False, 'error': 'Request not found'}
    if req.status != 'pending':
        return {'success': False, 'error': f'Request is already {req.status}'}
    req.status = 'rejected'
    req.approver_id = user_id
    req.decided_at = utcnow()
    req.approver_note = 'Cancelled by the requester'
    db.session.commit()
    return {'success': True}


def get_pending_for_requester(user_id: int) -> list:
    """The user's own non-expired pending requests, newest first."""
    from models import ApprovalRequest

    _expire_stale()
    return (
        ApprovalRequest.query
        .filter(ApprovalRequest.requester_id == user_id, ApprovalRequest.status == 'pending')
        .order_by(ApprovalRequest.created_at.desc())
        .all()
    )


# How long a run may stay 'approved' (running) before it is treated as cut off,
# e.g. by a deploy restart. Tool calls are bounded far below this.
RUN_STALE_MINUTES = 30

NEVER_STARTED_RESULT = {
    'success': False,
    'interrupted': True,
    'error': ('The run never started (the service that runs approved actions did not '
              'pick it up), so nothing was changed. Ask again to run it.'),
}

INTERRUPTED_RESULT = {
    'success': False,
    'interrupted': True,
    'error': ('The run was cut off before it reported back (for example by a server '
              'restart). It may or may not have made the change; check your account '
              'before trying again.'),
}


def _start_background(fn) -> None:
    """Run fn on a daemon thread. Tests replace this to run inline."""
    threading.Thread(target=fn, daemon=True, name='approval-run').start()


def summarize_result(tool_name: str, result) -> str:
    """One plain sentence about what an approved tool call did."""
    label = (tool_name or 'The action').replace('_', ' ')
    label = label[:1].upper() + label[1:]
    if not isinstance(result, dict):
        return f"{label} finished."
    if result.get('interrupted'):
        return result.get('error')
    if result.get('success') is False:
        err = str(result.get('error') or 'no error message was returned')
        return f"{label} failed: {err[:400]}"
    msg = str(result.get('message') or '').strip()
    text = f"{label} finished. {msg[:400]}" if msg else f"{label} finished."
    verification = result.get('_verification') or {}
    if verification.get('status') == 'unconfirmed':
        text += " A read-back hasn't confirmed the change yet; it may still be in progress."
    return text


def _result_message(req, decided_by, result, self_confirmed: bool) -> str:
    heading = "**Confirmed by you.**" if self_confirmed else f"**Approval granted** by {decided_by.username}."
    details = json.dumps(result, indent=2, default=str)
    if len(details) > 3000:
        details = details[:3000] + '\n... (truncated)'
    return (
        f"{heading} {summarize_result(req.tool_name, result)}\n\n"
        f"Details ({req.tool_name}):\n```json\n{details}\n```"
    )


# How long the requester has to download a result kept back from storage.
DOWNLOAD_TTL_MINUTES = 60


def stored_result(tool_name: str, result, approval_id, tool_input=None) -> tuple:
    """Split a tool result into (copy safe to store and show, one-time download or None).

    A key pair's file, or the whole result of a tool whose job is to return a
    secret, goes into the download; what is stored says where to get it.
    """
    from services.secret_detector import discloses_secret, redact_structure

    secret = discloses_secret(tool_name, tool_input)
    if not isinstance(result, dict):
        return redact_structure(result), None
    if result.get('success') is False:
        return redact_structure(result), None

    file = result.get('download_file')
    if isinstance(file, dict) and file.get('content'):
        download = {
            'filename': str(file.get('filename') or f'{tool_name}-{approval_id}.txt'),
            'content': file['content'],
            'content_type': file.get('content_type') or 'application/octet-stream',
        }
    elif secret:
        download = {
            'filename': f'{tool_name}-{approval_id}.json',
            'content': json.dumps(result, indent=2, default=str),
            'content_type': 'application/json',
        }
    else:
        return redact_structure(result), None

    if secret:
        safe = {k: result[k] for k in ('success', 'message', 'warning', '_verification') if k in result}
        safe = redact_structure(safe)
    else:
        safe = redact_structure({k: v for k, v in result.items() if k != 'download_file'})
    safe['download_file'] = {'filename': download['filename'], 'ready_for_download': True}
    safe['note'] = (f"The values this call returned are not stored. Download {download['filename']} "
                    f"once from the approval card within {DOWNLOAD_TTL_MINUTES} minutes.")
    return safe, download


def _encrypt_download(download: dict) -> Optional[str]:
    from services.sso_service import encrypt_secret
    try:
        return encrypt_secret(json.dumps(download))
    except Exception as e:
        logger.error(f"Could not encrypt the download for an approval: {e}")
        return None


def download_result(approval_id: int, user_id: int) -> Optional[dict]:
    """Hand the requester their kept-back file once, then delete it."""
    from models import ApprovalRequest, db
    from services.sso_service import decrypt_secret

    req = ApprovalRequest.query.get(approval_id)
    if not req or req.requester_id != user_id or not req.download_payload:
        return None
    if not req.executed_at or utcnow() - req.executed_at > timedelta(minutes=DOWNLOAD_TTL_MINUTES):
        req.download_payload = None
        db.session.commit()
        return None
    # Clear it in the same statement that reads it, so two requests can't both get it.
    payload = req.download_payload
    taken = ApprovalRequest.query.filter_by(id=req.id, download_payload=payload).update(
        {'download_payload': None}, synchronize_session=False)
    db.session.commit()
    if not taken:
        return None
    try:
        return json.loads(decrypt_secret(payload) or 'null')
    except ValueError:
        return None


def _claim(req, decided_by, note: Optional[str], self_confirmed: bool) -> bool:
    """Move pending -> approved in one UPDATE, so two clicks can't run it twice."""
    from models import ApprovalRequest, db

    claimed = ApprovalRequest.query.filter_by(id=req.id, status='pending').update({
        'status': 'approved',
        'approver_id': decided_by.id,
        'decided_at': utcnow(),
        'approver_note': note if not self_confirmed else 'Confirmed by the requester',
    }, synchronize_session=False)
    db.session.commit()
    db.session.refresh(req)
    return bool(claimed)


def _run_approved(req, decided_by, note: Optional[str], self_confirmed: bool,
                  background: bool = False, return_raw: bool = False) -> dict:
    """Mark a request approved, execute it, and record the outcome.

    background=True (the web pages): hand the run to the worker service when it is
    alive (services/approval_worker.py), else to a thread in this process.
    """
    from flask import current_app
    from models import ApprovalRequest, db

    if not _claim(req, decided_by, note, self_confirmed):
        return {'success': False, 'error': f'Request is already {req.status}'}

    if not background:
        if not _mark_started(req.id):
            return {'success': False, 'error': 'Request is already running'}
        return _finish_run(req, decided_by, self_confirmed, return_raw=return_raw)

    if worker_alive():
        # The worker claims it within a second or two. A deploy restarts the web
        # process, which used to kill a run in a thread here mid-way.
        ApprovalRequest.query.filter_by(id=req.id).update(
            {'run_queued_at': utcnow()}, synchronize_session=False)
        db.session.commit()
        return {'success': True, 'status': 'running', 'approval_id': req.id}

    app = current_app._get_current_object()
    req_id = req.id

    def _worker():
        with app.app_context():
            run_claimed(req_id)

    _start_background(_worker)
    return {'success': True, 'status': 'running', 'approval_id': req_id}


def _mark_started(req_id) -> bool:
    """approved and not yet started -> started, in one UPDATE: only one runner wins."""
    from models import ApprovalRequest, db
    won = ApprovalRequest.query.filter(
        ApprovalRequest.id == req_id,
        ApprovalRequest.status == 'approved',
        ApprovalRequest.run_started_at.is_(None),
    ).update({'run_started_at': utcnow()}, synchronize_session=False)
    db.session.commit()
    return bool(won)


def run_claimed(req_id) -> bool:
    """Start an approved request and record its outcome. False if someone else has it.

    Used by the web thread and the worker service. A run that raises before it
    can record anything gets an honest error instead of staying "Running".
    """
    from models import ApprovalRequest, User, db
    try:
        if not _mark_started(req_id):
            return False
        req = ApprovalRequest.query.get(req_id)
        who = User.query.get(req.approver_id) if req and req.approver_id else None
        if req is None or who is None:
            return False
        try:
            _finish_run(req, who, self_confirmed=(req.approver_id == req.requester_id))
        except Exception as e:
            logger.error(f"Background run failed for approval {req_id}: {e}", exc_info=True)
            db.session.rollback()
            req = ApprovalRequest.query.get(req_id)
            if req is not None and req.status == 'approved':
                _record_outcome(req, {
                    'success': False,
                    'error': (f"The run hit an error before it could report its result ({e}). "
                              "It may or may not have made the change; check your account "
                              "before trying again."),
                }, None)
        return True
    finally:
        db.session.remove()


ORPHAN_QUEUE_SECONDS = 15


def take_back_if_orphaned(req) -> bool:
    """A run handed to the worker that it never started, with the worker now down:
    run it here instead. Called by the card's status poll. Safe against the worker
    coming back at the same moment: run_claimed starts it only once."""
    from flask import current_app
    if (req.status != 'approved' or req.run_queued_at is None or req.run_started_at is not None
            or utcnow() - req.run_queued_at < timedelta(seconds=ORPHAN_QUEUE_SECONDS)
            or worker_alive()):
        return False
    logger.warning(f"approval {req.id}: the worker never started it; running it in the web process")
    app = current_app._get_current_object()
    req_id = req.id

    def _run():
        with app.app_context():
            run_claimed(req_id)

    _start_background(_run)
    return True


def queued_run_ids() -> list:
    """Requests handed to the worker and not yet started, oldest first."""
    from models import ApprovalRequest
    rows = (ApprovalRequest.query
            .filter(ApprovalRequest.status == 'approved',
                    ApprovalRequest.run_queued_at.isnot(None),
                    ApprovalRequest.run_started_at.is_(None))
            .order_by(ApprovalRequest.run_queued_at.asc())
            .limit(10).all())
    return [r.id for r in rows]


# The worker service touches this file every few seconds; the web process hands runs
# to it only while it is fresh, so with the worker stopped or not installed, approved
# runs still go to a thread here as before.
WORKER_HEARTBEAT_SECONDS = 10


def worker_heartbeat_path() -> str:
    return os.environ.get('APPROVAL_WORKER_HEARTBEAT') or os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        'instance', 'approval-worker.heartbeat')


def worker_alive() -> bool:
    import time
    try:
        return time.time() - os.path.getmtime(worker_heartbeat_path()) < WORKER_HEARTBEAT_SECONDS
    except OSError:
        return False


def _record_outcome(req, result, payload) -> None:
    """Mark the request executed with its result.

    Anything during the tool run (audit, verification, the tool itself) that hit a
    database error without rolling back leaves the session unusable, and the commit
    here then fails: the action has run but the request stays 'approved', the chat
    never gets the result and asks to confirm again (2026-12-11). Roll back and
    write the outcome once more on a clean session.
    """
    from models import db

    for attempt in (1, 2):
        req.download_payload = payload
        req.status = 'executed'
        req.execution_result = result
        req.executed_at = utcnow()
        try:
            db.session.commit()
            return
        except Exception as e:
            db.session.rollback()
            if attempt == 2:
                raise
            logger.warning(f"Recording the result of approval {req.id} failed; retrying "
                           f"after a rollback: {e}")


def _notify_users(req, notes, push_body: str) -> bool:
    """Add in-app notifications and push each recipient its title.

    notes: (user_id, title, body, category, link) tuples, committed together. The push
    carries only the title (it goes through Apple and shows on the lock screen) plus
    the link. Returns False if the notifications couldn't be saved; a failed push never
    raises, since it must not break recording a result.
    """
    from models import AppNotification, db

    try:
        for uid, title, body, category, link in notes:
            db.session.add(AppNotification(user_id=uid, title=title[:200], body=body,
                                           category=category, link=link))
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        logger.warning(f"In-app notification for approval {req.id} failed: {e}")
        return False
    try:
        from services.push_service import build_payload, send_async
        for uid, title, _body, _category, link in notes:
            send_async([uid], build_payload(
                title[:200], push_body, data={'approval_id': req.id, 'link': link}))
    except Exception as e:
        logger.warning(f"Push notification for approval {req.id} failed: {e}")
    return True


def _notify_finished(req, result, approved_by=None) -> None:
    """Tell the requester, in the app and by phone push, that their action has run.

    The in-app body is the same redacted one-line summary the chat card shows. The
    push carries only the action and whether it worked, like notify_approval.
    """
    ok = isinstance(result, dict) and result.get('success') is not False
    label = (req.tool_name or 'The action').replace('_', ' ')
    label = label[:1].upper() + label[1:]
    title = f"{label} {'finished' if ok else 'failed'}"
    body = summarize_result(req.tool_name, result)
    if approved_by is not None:
        body = f"Approved by {approved_by.username}. {body}"
    link = f"/chat?cid={req.conversation_id}" if req.conversation_id else '/approvals/mine'
    _notify_users(req, [(req.requester_id, title, body,
                         'success' if ok else 'warning', link)],
                  'Tap to see the result.')


def _finish_run(req, decided_by, self_confirmed: bool, return_raw: bool = False) -> dict:
    """Execute an already-claimed request and record the outcome.

    The row, the chat copy and every reply to a reviewer get a redacted
    result. A new key pair or a disclosed secret value is kept encrypted for
    the requester to download once (download_result), never stored readable.
    """
    from models import User, AppNotification, ChatMessage, db

    try:
        raw = _execute_tool(req)
    except Exception as e:
        logger.error(f"Tool execution failed for approval {req.id}: {e}", exc_info=True)
        raw = {'success': False, 'error': str(e)}

    result, download = stored_result(req.tool_name, raw, req.id, req.tool_input)
    payload = _encrypt_download(download) if download else None
    if download and not payload:
        result['note'] = ("The values this call returned could not be kept for download. "
                          "They are not stored anywhere; create a new one if you need it.")
    _record_outcome(req, result, payload)

    if req.conversation_id:
        try:
            result_text = _result_message(req, decided_by, result, self_confirmed)
            msg = ChatMessage(
                user_id=req.requester_id,
                conversation_id=req.conversation_id,
                role='assistant',
                content=result_text,
            )
            db.session.add(msg)
            db.session.commit()
        except Exception as e:
            db.session.rollback()
            logger.warning(f"Failed to append result to conversation: {e}")

    returned = raw if return_raw else result
    if self_confirmed:
        # A chat confirmation runs in the background and the card may not be on
        # screen when it ends; before 2026-12-14 nothing said it had finished.
        # Developer-API confirmations (no conversation) get the result in the reply.
        if req.conversation_id:
            _notify_finished(req, result, approved_by=None)
        return {'success': True, 'result': returned}

    _notify_finished(req, result, approved_by=decided_by)
    try:
        result_summary = 'succeeded' if result.get('success') else 'failed'
        requester = User.query.get(req.requester_id)
        if requester:
            from services.email_service import EmailService
            html = (
                f"<h2>Your Request Was Approved</h2>"
                f"<p><strong>Tool:</strong> {req.tool_name}</p>"
                f"<p><strong>Approved by:</strong> {decided_by.username}</p>"
                f"<p><strong>Result:</strong> {result_summary}</p>"
            )
            EmailService().send_email(
                requester.email,
                f"[DevOps Agent] Request approved: {req.tool_name}",
                html,
            )
    except Exception as e:
        db.session.rollback()
        logger.warning(f"Failed to notify requester after approval: {e}")

    return {'success': True, 'result': returned}


def reject(approval_id: int, approver_id: int, note: Optional[str] = None) -> dict:
    """Reject a request and notify the requester."""
    from models import ApprovalRequest, User, AppNotification, db

    req = ApprovalRequest.query.get(approval_id)
    if not req:
        return {'success': False, 'error': 'Request not found'}

    if approver_id == req.requester_id:
        return {'success': False, 'error': 'Cannot reject your own request'}

    approver = User.query.get(approver_id)
    if not can_approve(req, approver):
        return {'success': False, 'error': 'Unauthorized'}

    if req.status != 'pending':
        return {'success': False, 'error': f'Request is already {req.status}'}

    req.status = 'rejected'
    req.approver_id = approver_id
    req.decided_at = utcnow()
    req.approver_note = note
    db.session.commit()

    try:
        note_text = f" Note: {note}" if note else ""
        notif = AppNotification(
            user_id=req.requester_id,
            title=f"Request rejected: {req.tool_name}",
            body=f"Rejected by {approver.username}.{note_text}",
            category='warning',
        )
        db.session.add(notif)
        db.session.commit()

        requester = User.query.get(req.requester_id)
        if requester:
            from services.email_service import EmailService
            html = (
                f"<h2>Your Request Was Rejected</h2>"
                f"<p><strong>Tool:</strong> {req.tool_name}</p>"
                f"<p><strong>Rejected by:</strong> {approver.username}</p>"
                + (f"<p><strong>Note:</strong> {note}</p>" if note else "")
            )
            EmailService().send_email(
                requester.email,
                f"[DevOps Agent] Request rejected: {req.tool_name}",
                html,
            )
    except Exception as e:
        logger.warning(f"Failed to notify requester after rejection: {e}")

    return {'success': True}


def get_pending_for_approver(approver_id: int) -> list:
    """Return non-expired pending requests visible to this approver, newest first.

    Admins see every pending request; other approvers only see requests from
    requesters who share an active organization with them (see
    is_visible_to_approver) — without this filter any role='approver' account could
    see (and, before the approve()/reject() checks above, act on) every
    organization's pending requests platform-wide.
    """
    from models import ApprovalRequest, User

    _expire_stale()
    now = utcnow()
    reqs = (
        ApprovalRequest.query
        .filter(ApprovalRequest.status == 'pending', ApprovalRequest.expires_at > now)
        .order_by(ApprovalRequest.created_at.desc())
        .all()
    )

    approver = User.query.get(approver_id)
    if not approver:
        return []
    return [r for r in reqs if can_approve(r, approver)]


def _execute_tool(req) -> dict:
    """Execute the stored tool call by looking it up in the agent's tool registry.

    Must set the requester's cloud credential context before running the tool —
    without it, aws_tools._get_boto_client has no user to look up credentials for
    (see _set_cloud_user_context's callers in src/agent/core.py), which either
    fails closed with "Authentication required" or, worse, runs against whatever
    user context a previous request left behind on this greenlet.

    Also mirrors the three instrumentation calls every other tool-execution site
    in src/agent/core.py makes around a real handler invocation — this is the
    approve-and-run path for exactly the tool calls flagged high/medium risk, so
    skipping them here left every approved delete/terminate/etc. with no
    InfrastructureChange audit row (and no purge from the synced-resource list)
    and no Execution Integrity read-back verification, the two things this class
    of tool call needs most:
      - _record_tool_call: per-call observability (see core._record_tool_call).
      - _verify_and_annotate: read-back-verifies a create/delete/update and
        attaches result['_verification'].
      - _audit_infrastructure_change: writes the audit trail row — runs last so
        a destructive row can record the verification result (Phase 5 rule 10).
    These read self._current_user_id / self._current_conversation_id
    (greenlet-local, same mechanism as the cloud credential context above), so
    they must be set alongside it and cleared in the same finally, and the
    per-turn trackers reset first (agent._reset_turn_tool_state()).
    """
    from services.aws_permissions import PERMISSION_TOOL
    if req.tool_name == PERMISSION_TOOL:
        # A missing AWS permission (never an agent-callable tool): add it or trust the
        # owner did, then retry the original call through this same instrumented path.
        from types import SimpleNamespace
        from services.aws_permissions import execute_grant

        def _run(name, tool_input):
            return _execute_tool(SimpleNamespace(
                id=req.id, tool_name=name, tool_input=tool_input,
                requester_id=req.requester_id, conversation_id=req.conversation_id))
        return execute_grant(req, _run)

    try:
        from app import agent
        tool_name = req.tool_name
        if tool_name not in agent.tools:
            return {'success': False, 'error': f'Unknown tool: {tool_name}'}
        tool_input = req.tool_input or {}
        try:
            # This is a 4th tool-execution entry point — reset the per-turn
            # trackers _verify_and_annotate reads (stale on a pooled worker).
            agent._reset_turn_tool_state()
            agent._set_cloud_user_context(req.requester_id)
            agent._current_user_id = req.requester_id
            agent._current_conversation_id = req.conversation_id
            try:
                result = agent.tools[tool_name](**tool_input)
            except Exception as e:
                result = {'success': False, 'error': str(e)}
                agent._record_tool_call(tool_name, result, outcome='raised')
                _invalidate_read_cache(req.requester_id)
                return result
            # Order matches core.py's model-loop sites (Phase 5): record, then
            # verify (attaches result['_verification']), then audit — so the
            # rule-10 destructive audit trail can read the verification result.
            agent._record_tool_call(tool_name, result, outcome='ran')
            _invalidate_read_cache(req.requester_id)
            result = agent._verify_and_annotate(tool_name, tool_input, result)
            agent._audit_infrastructure_change(tool_name, tool_input, result)
            return result
        finally:
            agent._current_user_id = None
            agent._current_conversation_id = None
            agent._clear_cloud_user_context()
    except Exception as e:
        logger.error(f"_execute_tool failed for {req.tool_name}: {e}", exc_info=True)
        return {'success': False, 'error': str(e)}


def gate_api_call(user, tool_name: str, params: dict, risk_level: str,
                  approval_id=None) -> tuple:
    """Approval gate for the direct tool-execution APIs (developer API and /api/v1).

    The same rules as chat and the Claude.ai connector (see needs_approval and
    can_self_confirm). Returns (http_status, payload). A first call files a
    request and answers 202. When the caller may confirm it themselves, they
    re-send with that approval_id and it runs through _execute_tool (so it is
    verified and audited like an approved chat action). Otherwise it waits for
    an owner, admin or approver of their organization, and re-sending with the
    approval_id reports its status and, once run, its result.
    """
    from models import ApprovalRequest

    if approval_id is None:
        req = create_request(
            tool_name=tool_name,
            tool_input=params,
            risk_level=risk_level,
            risk_reason=build_risk_reason(tool_name, params),
            requester_id=user.id,
        )
        can_confirm = can_self_confirm(req)
        return 202, {
            'status': 'pending_approval',
            'approval_id': req.id,
            'tool': tool_name,
            'risk_level': risk_level,
            'can_confirm': can_confirm,
            'expires_at': req.expires_at.isoformat() + 'Z',
            'message': (
                f"'{tool_name}' is a {risk_level}-risk operation and has not run. "
                + ("Re-send the same request with \"approval_id\" set to confirm and run it."
                   if can_confirm else
                   "An owner, admin or approver of your organization must approve it on "
                   "/approvals. Re-send with \"approval_id\" to check its status.")
            ),
        }

    _expire_stale()
    try:
        approval_id = int(approval_id)
    except (TypeError, ValueError):
        return 400, {'error': 'approval_id must be an integer'}
    req = ApprovalRequest.query.get(approval_id)
    if not req or req.requester_id != user.id:
        return 404, {'error': 'Approval request not found'}
    if req.tool_name != tool_name or (req.tool_input or {}) != (params or {}):
        return 400, {'error': 'approval_id was issued for a different tool or different params'}

    base = {'approval_id': req.id, 'tool': tool_name}
    if req.status == 'executed':
        return 200, {**base, 'status': 'executed', 'result': req.execution_result, 'ran_now': False}
    if req.status in ('rejected', 'expired'):
        return 409, {**base, 'status': req.status,
                     'error': f'This request was {req.status}; send the call again to file a new one.'}
    if req.status != 'pending':
        return 409, {**base, 'status': req.status, 'error': f'Request is {req.status}'}
    if not can_self_confirm(req):
        return 202, {**base, 'status': 'pending_approval', 'can_confirm': False,
                     'message': 'Still waiting for an owner, admin or approver of your organization.'}
    outcome = confirm_own(req.id, user.id, return_raw=True)
    if not outcome.get('success'):
        return 409, {**base, 'error': outcome.get('error', 'Could not confirm')}
    return 200, {**base, 'status': 'executed', 'result': outcome.get('result'), 'ran_now': True}


def _invalidate_read_cache(user_id) -> None:
    """Drop the requester's cached reads so nothing stale contradicts the change just made.

    DevOpsAgent._invoke_tool does this for the chat paths; this path calls the
    handler directly, so it has to do it itself.
    """
    try:
        from services.tool_cache import READ_CACHE
        READ_CACHE.invalidate_user(user_id)
    except Exception as e:
        logger.warning(f"Read-cache invalidation failed for user {user_id}: {e}")


def _expire_stale():
    """Mark stale pending requests as expired (lazy, no background job needed)."""
    from models import ApprovalRequest, db

    now = utcnow()
    ApprovalRequest.query.filter(
        ApprovalRequest.status == 'pending',
        ApprovalRequest.expires_at <= now,
    ).update({'status': 'expired'})
    db.session.commit()
    _recover_interrupted_runs()
    _drop_expired_downloads()


def _drop_expired_downloads():
    """A result nobody downloaded in time is deleted, not kept indefinitely."""
    from models import ApprovalRequest, db

    cutoff = utcnow() - timedelta(minutes=DOWNLOAD_TTL_MINUTES)
    dropped = ApprovalRequest.query.filter(
        ApprovalRequest.download_payload.isnot(None),
        ApprovalRequest.executed_at <= cutoff,
    ).update({'download_payload': None}, synchronize_session=False)
    if dropped:
        db.session.commit()


def _recover_interrupted_runs():
    """A run left 'approved' long past any tool's runtime was cut off (e.g. a restart).

    Record that honestly instead of leaving the card saying "Running" forever.
    """
    from models import ApprovalRequest, db

    cutoff = utcnow() - timedelta(minutes=RUN_STALE_MINUTES)
    # Handed to the worker and never started: nothing ran, so say so instead of
    # "may or may not have made the change". One conditional UPDATE that also
    # stamps run_started_at, so a worker can't start it at the same moment.
    now = utcnow()
    never_started = ApprovalRequest.query.filter(
        ApprovalRequest.status == 'approved',
        ApprovalRequest.executed_at.is_(None),
        ApprovalRequest.decided_at <= cutoff,
        ApprovalRequest.run_queued_at.isnot(None),
        ApprovalRequest.run_started_at.is_(None),
    ).update({
        'status': 'executed',
        'execution_result': dict(NEVER_STARTED_RESULT),
        'executed_at': now,
        'run_started_at': now,
    }, synchronize_session=False)
    if never_started:
        db.session.commit()

    stuck = ApprovalRequest.query.filter(
        ApprovalRequest.status == 'approved',
        ApprovalRequest.executed_at.is_(None),
        ApprovalRequest.decided_at <= cutoff,
    ).all()
    for req in stuck:
        req.status = 'executed'
        req.execution_result = dict(INTERRUPTED_RESULT)
        req.executed_at = utcnow()
    if stuck:
        db.session.commit()


# An approved run normally reports back within a minute (the slowest read-back,
# a delete's two "gone" reads, is about a minute). Past this it is probably dead
# (restart, crash, the host asleep) or hung, well before the 30-minute recovery.
STUCK_ALERT_MINUTES = 2


def _stuck_title(req) -> str:
    """Unique per request, so an alert is sent once and found again without a new column."""
    label = (req.tool_name or 'an action').replace('_', ' ')
    return f"Still running after {STUCK_ALERT_MINUTES} min: {label} (request {req.id})"[:200]


def alert_stuck_runs(only_id=None) -> int:
    """Tell the requester and the platform admins about approved runs that haven't reported back.

    Run by the scheduler every minute, and for one request by its card's status
    poll (the scheduler is off on a host with DISABLE_SCHEDULER=1). Each stuck request is alerted once per
    recipient. Before 2026-12-14 a stuck run was invisible until the requester
    noticed the card had said "Running" for minutes, and nobody else ever knew.
    Returns the number of newly alerted requests.
    """
    from models import ApprovalRequest, AppNotification, User, db

    now = utcnow()
    query = ApprovalRequest.query.filter(
        ApprovalRequest.status == 'approved',
        ApprovalRequest.executed_at.is_(None),
        ApprovalRequest.decided_at <= now - timedelta(minutes=STUCK_ALERT_MINUTES),
        ApprovalRequest.decided_at > now - timedelta(minutes=RUN_STALE_MINUTES),
    )
    if only_id is not None:
        query = query.filter(ApprovalRequest.id == only_id)
    stuck = query.all()
    if not stuck:
        return 0

    admin_ids = [u.id for u in User.query.filter(User.role == 'admin').all()]
    alerted = 0
    for req in stuck:
        title = _stuck_title(req)
        minutes = int((now - req.decided_at).total_seconds() // 60)
        # Handed to the worker and not picked up yet (it is busy with other runs, or
        # down): nothing has run, so "it may have been cut off" would be wrong.
        not_started = req.run_queued_at is not None and req.run_started_at is None
        state = 'waiting to start' if not_started else 'running'
        logger.error(
            "approval-stuck: request %s (%s) for user %s has been %s %s min without "
            "reporting back", req.id, req.tool_name, req.requester_id, state, minutes,
        )
        recipients = [req.requester_id] + [a for a in admin_ids if a != req.requester_id]
        already = {n.user_id for n in AppNotification.query.filter(
            AppNotification.title == title,
            AppNotification.user_id.in_(recipients),
        ).all()}
        new = [uid for uid in recipients if uid not in already]
        if not new:
            continue
        link = f"/chat?cid={req.conversation_id}" if req.conversation_id else '/approvals/mine'
        notes = []
        for uid in new:
            if uid != req.requester_id:
                notes.append((uid, title,
                              f"Request {req.id} ({req.tool_name}) for user {req.requester_id} "
                              f"has been {state} for {minutes} min without reporting back. "
                              f"Check the server log for 'approval-stuck' and "
                              f"'Background run failed'.",
                              'critical', '/approvals/history'))
            elif not_started:
                notes.append((uid, title,
                              "It hasn't started yet: the service that runs approved actions "
                              "is busy or down. Nothing has been changed so far. If it doesn't "
                              f"start within {RUN_STALE_MINUTES} minutes it is cancelled and "
                              "you can ask again.",
                              'critical', link))
            else:
                notes.append((uid, title,
                              "It may still finish, or it may have been cut off. It may or may "
                              "not have made the change: check your account before confirming "
                              f"it again. If nothing reports back, it is marked interrupted "
                              f"after {RUN_STALE_MINUTES} minutes.",
                              'critical', link))
        if _notify_users(req, notes, 'Tap to see what happened.'):
            alerted += 1
    return alerted
