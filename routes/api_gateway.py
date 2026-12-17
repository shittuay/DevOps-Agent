"""
API Gateway Routes
"""
from src.utils.client_ip import client_ip
from flask import Blueprint, render_template, request, jsonify, flash, redirect, url_for
from flask_login import login_required, current_user
from functools import wraps
import re
import time
from services.credit_service import CreditService
from services.chat_service import ensure_non_empty_response
from src.utils.timeutils import utcnow

api_gateway_bp = Blueprint('api_gateway', __name__, url_prefix='/api-gateway')

_WEBHOOK_EVENTS = [
    # Sent when the agent creates or deletes a resource (chat or an approved request).
    {'id': 'resource.created', 'name': 'Resource Created'},
    {'id': 'resource.deleted', 'name': 'Resource Deleted'},
    # Sent when a budget alert (Settings > Budgets) goes over its threshold.
    {'id': 'cost.threshold', 'name': 'Budget Exceeded'},
]


def _wants_json() -> bool:
    """True for the pages' fetch() calls (Accept */* or JSON), False for a browser form post."""
    return request.accept_mimetypes.best_match(['application/json', 'text/html']) == 'application/json'


def _api_key_from_request():
    """X-API-Key or Authorization: Bearer. Never the query string: a key in a
    URL lands in proxy and access logs and browser history."""
    key = request.headers.get('X-API-Key')
    if not key:
        auth = request.headers.get('Authorization', '')
        if auth.startswith('Bearer '):
            key = auth[7:].strip()
    return key or None


def api_key_required(capability: str):
    """Validate the API key, its scope for ``capability`` and its IP allow-list,
    then inject X-RateLimit-* headers. Capabilities: read, agent, execute
    (see services.api_key_service.key_grants)."""
    def decorator(f):
        return _api_key_checked(f, capability)
    return decorator


def _api_key_checked(f, capability: str):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        from services.api_gateway import APIGatewayService
        from services.api_key_service import key_allows, key_ip_allowed

        api_key = _api_key_from_request()
        if not api_key:
            if request.args.get('api_key'):
                return jsonify({'error': 'Send the API key in the X-API-Key header, not the URL',
                                'docs': '/developers'}), 401
            return jsonify({'error': 'API key required', 'docs': '/developers'}), 401

        service = APIGatewayService()
        key_record = service.get_api_key_by_key(api_key)

        if not key_record:
            return jsonify({'error': 'Invalid API key', 'docs': '/developers'}), 401
        if not key_ip_allowed(key_record, client_ip()):
            return jsonify({'error': 'This API key is not allowed from your IP address'}), 403
        if not key_allows(key_record, capability):
            return jsonify({'error': f"This API key's scopes do not allow '{capability}'",
                            'scopes': list(key_record.scopes or [])}), 403

        allowed, rate_info = service.check_rate_limit(key_record)
        if not allowed:
            resp = jsonify({'error': 'Rate limit exceeded', 'retry_after': rate_info.get('retry_after', 3600)})
            resp.status_code = 429
            resp.headers['X-RateLimit-Limit'] = str(rate_info.get('limit', 1000))
            resp.headers['X-RateLimit-Remaining'] = '0'
            resp.headers['Retry-After'] = str(rate_info.get('retry_after', 3600))
            return resp

        request.api_key = key_record
        request._rate_info = rate_info
        response = f(*args, **kwargs)

        # Inject rate limit headers into every successful response
        if hasattr(response, 'headers'):
            response.headers['X-RateLimit-Limit'] = str(rate_info.get('limit', 1000))
            response.headers['X-RateLimit-Remaining'] = str(rate_info.get('remaining', 0))
        return response
    return decorated_function


# Dashboard routes
@api_gateway_bp.route('/')
@login_required
def dashboard():
    """API Gateway dashboard"""
    return render_template('api_gateway/dashboard.html')


@api_gateway_bp.route('/keys')
@login_required
def list_keys():
    """List API keys"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()
    keys = service.get_user_api_keys(current_user.id)
    return render_template('api_gateway/keys.html', keys=keys)


@api_gateway_bp.route('/keys/create', methods=['GET', 'POST'])
@login_required
def create_key():
    """Create new API key"""
    if request.method == 'POST':
        from services.api_gateway import APIGatewayService
        service = APIGatewayService()

        try:
            rate_limit = max(1, min(int(request.form.get('rate_limit', 1000)), 100000))
        except (ValueError, TypeError):
            rate_limit = 1000
        try:
            expires_days = max(0, min(int(request.form.get('expires_days', 0)), 365))
        except (ValueError, TypeError):
            expires_days = 0

        name = (request.form.get('name') or '')[:100]
        scopes = request.form.getlist('scopes') or ['agent']

        api_key, plain_key = service.create_api_key(
            user_id=current_user.id,
            name=name,
            scopes=scopes,
            expires_in_days=expires_days or None
        )
        if api_key:
            if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
                return jsonify({'success': True, 'key': plain_key, 'id': api_key.id, 'name': api_key.name})
            flash(f'API Key created: {plain_key}. Save this key - it will not be shown again!', 'success')
            return redirect(url_for('api_gateway.list_keys'))
        else:
            if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
                return jsonify({'success': False, 'error': 'Failed to create API key'}), 500
            flash('Failed to create API key.', 'error')

    scopes = [
        {'id': 'read:resources', 'name': 'Read Resources', 'description': 'View infrastructure resources'},
        {'id': 'write:resources', 'name': 'Write Resources', 'description': 'Create/update resources'},
        {'id': 'delete:resources', 'name': 'Delete Resources', 'description': 'Delete resources'},
        {'id': 'read:analytics', 'name': 'Read Analytics', 'description': 'View analytics data'},
        {'id': 'read:incidents', 'name': 'Read Incidents', 'description': 'View incidents'},
        {'id': 'write:incidents', 'name': 'Write Incidents', 'description': 'Create/update incidents'},
        {'id': 'admin', 'name': 'Admin Access', 'description': 'Full administrative access'},
    ]
    return render_template('api_gateway/create_key.html', scopes=scopes)


@api_gateway_bp.route('/keys/<int:key_id>/revoke', methods=['POST'])
@login_required
def revoke_key(key_id):
    """Revoke an API key"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()

    ok = service.revoke_api_key(key_id, current_user.id)
    if _wants_json():
        return jsonify({'success': ok}) if ok else (jsonify({'success': False, 'error': 'API key not found'}), 404)
    flash('API key revoked.' if ok else 'Failed to revoke API key.', 'success' if ok else 'error')
    return redirect(url_for('api_gateway.list_keys'))


@api_gateway_bp.route('/webhooks')
@login_required
def list_webhooks():
    """List webhooks"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()
    webhooks = service.get_user_webhooks(current_user.id)
    return render_template('api_gateway/webhooks.html', webhooks=webhooks)


@api_gateway_bp.route('/webhooks/create', methods=['GET', 'POST'])
@login_required
def create_webhook():
    """Create new webhook"""
    if request.method == 'POST':
        from services.api_gateway import APIGatewayService
        service = APIGatewayService()

        name = (request.form.get('name') or '').strip()
        url = (request.form.get('url') or '').strip()
        if not name or not url:
            flash('Webhook name and URL are required.', 'error')
            return render_template('api_gateway/create_webhook.html', events=_WEBHOOK_EVENTS), 400

        allowed = {e['id'] for e in _WEBHOOK_EVENTS}
        events = [e for e in request.form.getlist('events') if e in allowed]
        if not events:
            flash('Choose at least one event.', 'error')
            return render_template('api_gateway/create_webhook.html', events=_WEBHOOK_EVENTS), 400
        webhook = service.create_webhook(
            user_id=current_user.id,
            name=name,
            url=url,
            events=events,
        )
        if webhook:
            flash('Webhook created successfully!', 'success')
            return redirect(url_for('api_gateway.list_webhooks'))
        flash('Failed to create webhook.', 'error')
        return render_template('api_gateway/create_webhook.html', events=_WEBHOOK_EVENTS), 400

    return render_template('api_gateway/create_webhook.html', events=_WEBHOOK_EVENTS)


@api_gateway_bp.route('/webhooks/<int:webhook_id>/toggle', methods=['POST'])
@login_required
def toggle_webhook(webhook_id):
    """Enable/disable webhook"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()

    ok = bool(service.toggle_webhook(webhook_id, current_user.id))
    if _wants_json():
        return jsonify({'success': ok}) if ok else (jsonify({'success': False, 'error': 'Webhook not found'}), 404)
    flash('Webhook status updated.' if ok else 'Failed to update webhook.', 'success' if ok else 'error')
    return redirect(url_for('api_gateway.list_webhooks'))


@api_gateway_bp.route('/webhooks/<int:webhook_id>/delete', methods=['POST'])
@login_required
def delete_webhook(webhook_id):
    """Delete webhook"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()

    ok = bool(service.delete_webhook(webhook_id, current_user.id))
    if _wants_json():
        return jsonify({'success': ok}) if ok else (jsonify({'success': False, 'error': 'Webhook not found'}), 404)
    flash('Webhook deleted.' if ok else 'Failed to delete webhook.', 'success' if ok else 'error')
    return redirect(url_for('api_gateway.list_webhooks'))


@api_gateway_bp.route('/webhooks/<int:webhook_id>/test', methods=['POST'])
@login_required
def test_webhook(webhook_id):
    """Test webhook delivery"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()

    result = service.test_webhook(webhook_id, current_user.id)
    ok = bool(result.get('success'))
    if ok:
        message = None
    elif result.get('status_code'):
        message = f"The endpoint answered HTTP {result['status_code']}."
    else:
        message = result.get('error') or 'The test delivery failed.'
    if _wants_json():
        return jsonify({'success': ok, 'status_code': result.get('status_code'), 'error': message})
    if ok:
        flash('Test webhook delivered successfully!', 'success')
    else:
        flash(f'Webhook test failed: {message}', 'error')
    return redirect(url_for('api_gateway.list_webhooks'))


@api_gateway_bp.route('/usage')
@login_required
def usage_stats():
    """API usage statistics"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()
    stats = service.get_api_usage_stats(current_user.id)
    return render_template('api_gateway/usage.html', stats=stats)


@api_gateway_bp.route('/docs')
@login_required
def api_docs():
    """API documentation"""
    return render_template('api_gateway/docs.html')


def _resource_json(r, detail: bool = False) -> dict:
    """A synced resource as the developer API returns it.

    The model's fields are resource_name / cloud_provider / resource_metadata. These
    endpoints used to read name / provider / metadata, which don't exist, so both
    crashed with a 500 for any user with at least one synced resource.
    """
    data = {
        'id': r.id,
        'name': r.resource_name,
        'type': r.resource_type,
        'provider': r.cloud_provider,
        'status': r.status,
        'region': r.region,
        'created_at': r.created_at.isoformat() if r.created_at else None,
    }
    if detail:
        data.update({
            'resource_id': r.resource_id,
            'metadata': r.resource_metadata or {},
            'last_synced': r.last_synced.isoformat() if r.last_synced else None,
        })
    return data


# External API endpoints (for SDK/external use)
@api_gateway_bp.route('/v1/resources', methods=['GET'])
@api_key_required('read')
def api_list_resources():
    """External API: List resources"""
    from models import InfrastructureResource

    resources = InfrastructureResource.query.filter_by(
        user_id=request.api_key.user_id
    ).all()

    return jsonify({'resources': [_resource_json(r) for r in resources]})


@api_gateway_bp.route('/v1/resources/<resource_id>', methods=['GET'])
@api_key_required('read')
def api_get_resource(resource_id):
    """External API: Get resource details"""
    from models import InfrastructureResource

    resource = InfrastructureResource.query.filter_by(
        id=resource_id,
        user_id=request.api_key.user_id
    ).first()

    if not resource:
        return jsonify({'error': 'Resource not found'}), 404

    return jsonify({'resource': _resource_json(resource, detail=True)})


@api_gateway_bp.route('/v1/analytics/costs', methods=['GET'])
@api_key_required('read')
def api_get_costs():
    """External API: Get cost data"""
    from services.analytics_service import AnalyticsService
    from datetime import datetime, timedelta

    period = request.args.get('period', '30d')
    try:
        days = max(1, min(int(period.rstrip('dh')), 365))
    except (ValueError, TypeError):
        days = 30

    service = AnalyticsService(request.api_key.user_id)
    start_date = utcnow() - timedelta(days=days)
    end_date = utcnow()

    data = service.get_cost_analytics(start_date, end_date)
    return jsonify(data)


@api_gateway_bp.route('/v1/health', methods=['GET'])
def api_health():
    """External API: Health check — no auth required."""
    return jsonify({
        'status': 'healthy',
        'version': '1.0.0',
        'timestamp': time.time(),
        'docs': '/developers',
    })


@api_gateway_bp.route('/v1/conversations', methods=['GET'])
@api_key_required('read')
def api_list_conversations():
    """List the authenticated user's API conversations.

    Query params:
      limit  (int, default 20, max 100)
      offset (int, default 0)

    Response:
      { "conversations": [{ "id", "title", "message_count", "updated_at" }],
        "total": N }
    """
    from models import Conversation, ChatMessage
    api_key_record = request.api_key
    user_id = api_key_record.user_id

    try:
        limit = min(int(request.args.get('limit', 20)), 100)
        offset = max(int(request.args.get('offset', 0)), 0)
    except ValueError:
        return jsonify({'error': 'limit and offset must be integers'}), 400

    # Only return conversations created via API (prefixed with 'api-')
    query = Conversation.query.filter(
        Conversation.user_id == user_id,
        Conversation.id.like('api-%')
    )
    total = query.count()
    convs = query.order_by(Conversation.updated_at.desc()).offset(offset).limit(limit).all()

    return jsonify({
        'conversations': [
            {
                'id': c.id,
                'title': c.title or c.id,
                'message_count': ChatMessage.query.filter_by(user_id=user_id, conversation_id=c.id).count(),
                'updated_at': c.updated_at.isoformat() if c.updated_at else None,
            }
            for c in convs
        ],
        'total': total,
        'limit': limit,
        'offset': offset,
    })


@api_gateway_bp.route('/v1/tools', methods=['GET'])
@api_key_required('read')
def api_list_tools():
    """List all available DevOps tools.

    Query params:
      provider  (aws | k8s | azure | gcp)  — filter by provider
      search    (string)                    — filter by name keyword

    Response:
      { "tools": [{ "name", "description", "provider" }], "total": N }
    """
    from flask import current_app
    try:
        from src.tools.aws_tools import get_tools as aws_tools
        from src.tools.kubernetes_tools import get_tools as k8s_tools
        from src.tools.azure_tools import get_tools as azure_tools
        from src.tools.gcp_tools import get_tools as gcp_tools
    except Exception as e:
        return jsonify({'error': f'Could not load tools: {e}'}), 500

    all_tools = (
        [{'name': t['name'], 'description': t['description'], 'provider': 'aws'} for t in aws_tools()] +
        [{'name': t['name'], 'description': t['description'], 'provider': 'k8s'} for t in k8s_tools()] +
        [{'name': t['name'], 'description': t['description'], 'provider': 'azure'} for t in azure_tools()] +
        [{'name': t['name'], 'description': t['description'], 'provider': 'gcp'} for t in gcp_tools()]
    )

    provider_filter = request.args.get('provider', '').lower()
    search = request.args.get('search', '').lower()

    if provider_filter:
        all_tools = [t for t in all_tools if t['provider'] == provider_filter]
    if search:
        all_tools = [t for t in all_tools if search in t['name'].lower() or search in t['description'].lower()]

    return jsonify({'tools': all_tools, 'total': len(all_tools)})


@api_gateway_bp.route('/v1/execute', methods=['POST'])
@api_key_required('execute')
def api_execute_tool():
    """Execute a specific DevOps tool directly (no AI layer).

    Requires Professional or Business tier.

    Request body:
      {
        "tool": "list_ec2_instances",
        "params": { "region": "us-east-1" },
        "approval_id": 123          // only when confirming a pending request
      }

    Medium- and high-risk tools follow the same approval rules as chat: the
    first call files an approval request and returns 202 with an approval_id.
    If the caller may confirm it themselves, re-sending the same call with that
    approval_id runs it; otherwise an owner, admin or approver of their
    organization approves it on /approvals, and re-sending reports its status.

    Response:
      { "result": { ... }, "tool": "list_ec2_instances", "credits_remaining": N }
    """
    from flask import current_app
    from models import db, UserSubscription, UsageLog

    api_key_record = request.api_key
    user_id = api_key_record.user_id

    sub = UserSubscription.query.filter_by(user_id=user_id).first()
    tier_name = sub.tier.name if (sub and sub.tier) else 'free'
    if tier_name not in ('professional', 'business'):
        return jsonify({
            'error': 'api_access_restricted',
            'message': 'Direct tool execution requires Professional ($99/mo) or Business ($299/mo).',
            'upgrade_url': '/billing'
        }), 403

    sub.refresh_credits_if_due()
    if not sub.has_credits():
        return jsonify({'error': 'insufficient_credits', 'credits_remaining': 0}), 402

    data = request.get_json(silent=True) or {}
    tool_name = (data.get('tool') or '').strip()
    params = data.get('params') or {}
    approval_id = data.get('approval_id')

    if not tool_name:
        return jsonify({'error': 'tool is required'}), 400
    if not isinstance(params, dict):
        return jsonify({'error': 'params must be an object'}), 400

    # Find the tool handler
    from src.tools.aws_tools import get_tools as aws_tools
    from src.tools.kubernetes_tools import get_tools as k8s_tools
    from src.tools.azure_tools import get_tools as azure_tools
    from src.tools.gcp_tools import get_tools as gcp_tools

    all_tools = {}
    for t in aws_tools() + k8s_tools() + azure_tools() + gcp_tools():
        all_tools[t['name']] = t

    if tool_name not in all_tools:
        return jsonify({'error': f'Unknown tool: {tool_name}. See GET /v1/tools for available tools.'}), 404

    # Safety gate — run SafetyValidator before any execution. Fails closed: a
    # broken validator must not turn every risky call into an unchecked one.
    try:
        from src.agent.safety import SafetyValidator
        validation = SafetyValidator().validate_tool_call(tool_name, params)
    except Exception as e:
        current_app.logger.error(f"Safety validator raised for tool '{tool_name}', refusing to run it: {e}")
        return jsonify({'error': 'safety_check_unavailable',
                        'message': 'The safety check failed, so the tool was not run. Try again later.'}), 503

    if not validation.is_safe:
        return jsonify({'error': 'tool_blocked', 'risk': validation.risk_level,
                        'reason': validation.reason}), 403

    if validation.requires_confirmation:
        # Same approval rules as chat and the Claude.ai connector
        # (services/approval_service.py). The request runs through the approval
        # service, which verifies and audits it.
        from models import User
        from services.approval_service import needs_approval, gate_api_call
        api_user = User.query.get(user_id)
        if needs_approval(api_user, validation.risk_level) or approval_id is not None:
            status, payload = gate_api_call(api_user, tool_name, params,
                                            validation.risk_level, approval_id)
            ran_now = payload.pop('ran_now', False)
            if ran_now:
                db.session.add(UsageLog(
                    user_id=user_id, action_type='api_tool_use',
                    tool_name=tool_name, credits_used=1, success=True,
                ))
                payload['credits_remaining'] = CreditService.deduct(user_id, commit=False)
                db.session.commit()
            return jsonify(payload), status

        current_app.logger.warning(
            f"API medium-risk tool run by approver/admin: user={user_id} "
            f"key={api_key_record.id} tool={tool_name} risk={validation.risk_level}"
        )

    # Set the requester's cloud credential context before running the tool —
    # without it, aws_tools._get_boto_client (and the Azure/GCP equivalents)
    # have no user to resolve credentials for; they either fail closed or,
    # worse, run against whatever context a previous request left on this
    # worker (see services/approval_service.py::_execute_tool for the same
    # pattern, and CLAUDE.md's "Any code path that runs a tool outside
    # process_message_isolated/process_message_streaming" note).
    from app import agent as _agent
    _agent._set_cloud_user_context(user_id)
    try:
        result = all_tools[tool_name]['handler'](**params)
    except TypeError as e:
        return jsonify({'error': f'Invalid params for {tool_name}: {e}'}), 400
    except Exception as e:
        current_app.logger.error(f"Tool execution error {tool_name}: {e}", exc_info=True)
        return jsonify({'error': f'Tool execution failed: {e}'}), 500
    finally:
        _agent._clear_cloud_user_context()

    db.session.add(UsageLog(
        user_id=user_id, action_type='api_tool_use',
        tool_name=tool_name, credits_used=1, success=True,
    ))
    remaining = CreditService.deduct(user_id, commit=False)
    db.session.commit()

    return jsonify({
        'result': result,
        'tool': tool_name,
        'credits_remaining': remaining,
    })


_API_CONV_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{1,46}$')


def _api_conversation(user_id, api_key_id, raw_conv_id):
    """Resolve the caller's conversation id and make sure its Conversation row exists.

    Returns (conversation_id, error). ChatMessage.conversation_id is a foreign key to
    conversations.id (String(50)), so saving a turn under an id with no row, or a longer
    one, fails on Postgres. Conversation ids are global, so an id another user already
    owns is refused rather than written into.
    """
    from models import db, Conversation
    if raw_conv_id is None or raw_conv_id == '':
        conversation_id = f'api-{api_key_id}-default'
    elif not isinstance(raw_conv_id, str) or not _API_CONV_ID_RE.match(raw_conv_id):
        return None, 'conversation_id must be letters, digits, hyphens or underscores, max 46 characters'
    else:
        # The api- prefix keeps API conversations apart from web-chat ids.
        conversation_id = raw_conv_id if raw_conv_id.startswith('api-') else f'api-{raw_conv_id}'
    conv = Conversation.query.get(conversation_id)
    if conv is None:
        db.session.add(Conversation(id=conversation_id, user_id=user_id,
                                    title='API conversation', preview='API conversation'))
        db.session.commit()
    elif conv.user_id != user_id:
        return None, 'conversation_id is already in use; choose another'
    return conversation_id, None


def _api_history(user_id, conversation_id, limit=20):
    from models import ChatMessage
    rows = ChatMessage.query.filter_by(
        user_id=user_id, conversation_id=conversation_id
    ).order_by(ChatMessage.timestamp.desc()).limit(limit).all()
    return [{'role': r.role, 'content': r.content} for r in reversed(rows)]


def _api_sandbox_context(prefs):
    """(prompt text, active) for a user's Sandbox Mode on the developer API.

    Sandbox promises nothing touches real infrastructure, so it must apply here
    exactly as on the web chat; without it an API call ran real tools.
    """
    if not (prefs and prefs.sandbox_mode):
        return None, False
    from app import SANDBOX_MODE_ADDENDUM
    return SANDBOX_MODE_ADDENDUM, True


@api_gateway_bp.route('/v1/agent/stream', methods=['POST'])
@api_key_required('agent')
def api_agent_stream():
    """Stream an agent response via Server-Sent Events.

    Requires Professional or Business tier.

    Request body:  same as POST /v1/agent
    SSE events:
      data: {"type": "chunk",   "content": "..."}
      data: {"type": "tool",    "name": "list_ec2_instances"}
      data: {"type": "done",    "tools_used": [...], "credits_remaining": N, "conversation_id": "..."}
      data: {"type": "error",   "message": "..."}
    """
    from flask import Response, current_app, stream_with_context
    from models import db, UserSubscription, UsageLog, ChatMessage
    import json as _json

    api_key_record = request.api_key
    user_id = api_key_record.user_id

    sub = UserSubscription.query.filter_by(user_id=user_id).first()
    tier_name = sub.tier.name if (sub and sub.tier) else 'free'
    if tier_name not in ('professional', 'business'):
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Developer API requires Professional or Business plan.'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    sub.refresh_credits_if_due()
    if not sub.has_credits():
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Insufficient credits.'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    data = request.get_json(silent=True) or {}
    from services.input_sanitizer import sanitize_input, validate_message
    from src.agent.guardrails import screen_message
    from models import User

    message = sanitize_input((data.get('message') or '').strip())
    if not message:
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'message is required'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    api_user = User.query.get(user_id)

    # Guardrail layer 1: check if account is locked out from repeated violations
    if api_user.is_guardrail_blocked():
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Account temporarily restricted due to repeated policy violations.'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    # Guardrail layer 2: injection pattern check
    is_valid, reason = validate_message(message)
    if not is_valid:
        api_user.record_guardrail_violation()
        db.session.commit()
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': reason})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    # Guardrail layer 3: Haiku harmlessness screen
    guardrail_result = screen_message(message)
    if guardrail_result.blocked:
        api_user.record_guardrail_violation()
        db.session.commit()
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Message blocked by content policy. Repeated violations may result in account suspension.'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    conversation_id, conv_error = _api_conversation(user_id, api_key_record.id, data.get('conversation_id'))
    if conv_error:
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': conv_error})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')
    history = _api_history(user_id, conversation_id)

    agent_instance = current_app.config.get('DEVOPS_AGENT')
    if not agent_instance:
        def _err():
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Agent not initialized'})}\n\n"
        return Response(stream_with_context(_err()), mimetype='text/event-stream')

    from services.model_router import resolve_model_with_preference
    from models import UserPreferences
    prefs = UserPreferences.query.filter_by(user_id=user_id).first()
    prefs_provider = getattr(prefs, 'preferred_model_provider', None) if prefs else None
    model_config = resolve_model_with_preference(tier_name, prefs_provider)
    sandbox_context, sandbox_active = _api_sandbox_context(prefs)
    from services.agent_preferences import agent_preferences
    preferences_context, sandbox_active = agent_preferences(prefs)

    def generate():
        from services.secret_detector import redact_secrets, StreamingRedactor
        _secret_redactor = StreamingRedactor()
        try:
            full_response = []
            for chunk in agent_instance.process_message_streaming(
                user_message=message,
                conversation_history=history,
                user_id=user_id,
                user_preferences_context=sandbox_context,
                provider=model_config.provider if model_config.provider == 'kimi' else None,
                model_override=model_config.model,
                user_preferences_context=preferences_context,
                sandbox_mode=sandbox_active,
            ):
                if isinstance(chunk, dict):
                    if chunk.get('type') == 'tool_use':
                        yield f"data: {_json.dumps({'type': 'tool', 'name': chunk.get('name', '')})}\n\n"
                    elif chunk.get('type') == 'text':
                        text = chunk.get('text', '')
                        full_response.append(text)
                        _safe = _secret_redactor.feed(text)
                        if _safe:
                            yield f"data: {_json.dumps({'type': 'chunk', 'content': _safe})}\n\n"
                elif isinstance(chunk, str):
                    full_response.append(chunk)
                    _safe = _secret_redactor.feed(chunk)
                    if _safe:
                        yield f"data: {_json.dumps({'type': 'chunk', 'content': _safe})}\n\n"

            _safe = _secret_redactor.flush()
            if _safe:
                yield f"data: {_json.dumps({'type': 'chunk', 'content': _safe})}\n\n"

            response_text = redact_secrets(ensure_non_empty_response(''.join(full_response)))
            tools_used = getattr(agent_instance, 'last_tools_used', [])

            with current_app.app_context():
                from models import db, ChatMessage, UsageLog, UserSubscription
                _sub = UserSubscription.query.filter_by(user_id=user_id).first()
                db.session.add(ChatMessage(user_id=user_id, conversation_id=conversation_id, role='user', content=message))
                db.session.add(ChatMessage(user_id=user_id, conversation_id=conversation_id, role='assistant', content=response_text))
                db.session.add(UsageLog(user_id=user_id, conversation_id=conversation_id,
                    action_type='api_tool_use' if tools_used else 'api_message',
                    tool_name=tools_used[0] if tools_used else None,
                    credits_used=1, success=True, ai_model=model_config.model))
                credits_left = CreditService.deduct(user_id, commit=False)
                db.session.commit()

            yield f"data: {_json.dumps({'type': 'done', 'tools_used': tools_used, 'credits_remaining': credits_left, 'conversation_id': conversation_id})}\n\n"

        except Exception as e:
            current_app.logger.error(f"API stream error for user {user_id}: {e}", exc_info=True)
            yield f"data: {_json.dumps({'type': 'error', 'message': 'Agent error. Please try again.'})}\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={
            'Cache-Control': 'no-cache',
            'X-Accel-Buffering': 'no',
        }
    )


@api_gateway_bp.route('/v1/agent', methods=['POST'])
@api_key_required('agent')
def api_agent():
    """
    Developer REST API — run an agent query programmatically.

    Required header:  X-API-Key: <your_api_key>
    Content-Type:     application/json

    Request body:
      {
        "message": "List all EC2 instances in us-east-1",
        "conversation_id": "optional-string-for-session-continuity"
      }

    Response:
      {
        "response": "...",
        "tools_used": ["list_ec2_instances"],
        "credits_remaining": 42,
        "conversation_id": "..."
      }

    This endpoint requires Professional or Business tier.
    Free and Starter tier users receive a 403 with an upgrade message.
    """
    from flask import current_app
    from models import db, UserSubscription, UsageLog, ConversionEvent
    import json as _json

    api_key_record = request.api_key
    user_id = api_key_record.user_id

    # Enforce Professional/Business tier gate
    sub = UserSubscription.query.filter_by(user_id=user_id).first()
    tier_name = sub.tier.name if (sub and sub.tier) else 'free'
    if tier_name not in ('professional', 'business'):
        return jsonify({
            'error': 'api_access_restricted',
            'message': 'Developer API access requires Professional ($99/mo) or Business ($299/mo) plan.',
            'upgrade_url': '/billing'
        }), 403

    sub.refresh_credits_if_due()
    if not sub.has_credits():
        return jsonify({'error': 'insufficient_credits', 'credits_remaining': 0}), 402

    from services.input_sanitizer import sanitize_input, validate_message
    from src.agent.guardrails import screen_message
    from models import User

    data = request.get_json(silent=True) or {}
    message = sanitize_input((data.get('message') or '').strip())
    if not message:
        return jsonify({'error': 'message is required'}), 400

    api_user = User.query.get(user_id)

    # Guardrail layer 1: check if account is locked out from repeated violations
    if api_user.is_guardrail_blocked():
        return jsonify({'error': 'Account temporarily restricted due to repeated policy violations.'}), 403

    # Guardrail layer 2: injection pattern check
    is_valid, validation_reason = validate_message(message)
    if not is_valid:
        api_user.record_guardrail_violation()
        db.session.commit()
        return jsonify({'error': validation_reason}), 400

    # Guardrail layer 3: Haiku harmlessness screen
    guardrail_result = screen_message(message)
    if guardrail_result.blocked:
        api_user.record_guardrail_violation()
        db.session.commit()
        return jsonify({'error': 'Message blocked by content policy. Repeated violations may result in account suspension.'}), 400

    conversation_id, conv_error = _api_conversation(user_id, api_key_record.id, data.get('conversation_id'))
    if conv_error:
        return jsonify({'error': conv_error}), 400
    from models import ChatMessage
    history = _api_history(user_id, conversation_id)

    # Run the agent
    from src.agent.core import DevOpsAgent
    from services.model_router import resolve_model_with_preference

    agent_instance = current_app.config.get('DEVOPS_AGENT')
    if agent_instance is None:
        return jsonify({'error': 'Agent not initialized'}), 503

    prefs_provider = None
    from models import UserPreferences
    prefs = UserPreferences.query.filter_by(user_id=user_id).first()
    if prefs:
        prefs_provider = getattr(prefs, 'preferred_model_provider', None)

    model_config = resolve_model_with_preference(tier_name, prefs_provider)
    provider = model_config.provider
    sandbox_context, sandbox_active = _api_sandbox_context(prefs)
    from services.agent_preferences import agent_preferences
    preferences_context, sandbox_active = agent_preferences(prefs)

    try:
        response_text = agent_instance.process_message_isolated(
            user_message=message,
            conversation_history=history,
            user_id=user_id,
            user_preferences_context=sandbox_context,
            provider=provider if provider == 'kimi' else None,
            model_override=model_config.model,
            user_preferences_context=preferences_context,
            sandbox_mode=sandbox_active,
        )
        from services.secret_detector import redact_secrets
        response_text = redact_secrets(response_text)
        response_text = ensure_non_empty_response(response_text)
        tools_used = agent_instance.last_tools_used
        success = True
    except Exception as e:
        current_app.logger.error(f"API agent error for user {user_id}: {e}", exc_info=True)
        return jsonify({'error': 'Agent error'}), 500

    # Save user message + assistant response
    db.session.add(ChatMessage(user_id=user_id, conversation_id=conversation_id, role='user', content=message))
    db.session.add(ChatMessage(user_id=user_id, conversation_id=conversation_id, role='assistant', content=response_text))

    # Log usage
    db.session.add(UsageLog(
        user_id=user_id,
        conversation_id=conversation_id,
        action_type='api_tool_use' if tools_used else 'api_message',
        tool_name=tools_used[0] if tools_used else None,
        credits_used=1,
        success=success,
        ai_model=model_config.model,
    ))
    for t in tools_used[1:]:
        db.session.add(UsageLog(
            user_id=user_id, conversation_id=conversation_id,
            action_type='api_tool_use', tool_name=t, credits_used=0,
            success=True, ai_model=model_config.model,
        ))

    remaining = CreditService.deduct(user_id, commit=False)
    db.session.commit()

    return jsonify({
        'response': response_text,
        'tools_used': tools_used,
        'credits_remaining': remaining,
        'conversation_id': conversation_id,
    })


# Dashboard API endpoints
@api_gateway_bp.route('/api/keys')
@login_required
def api_list_keys():
    """JSON endpoint: list current user's API keys."""
    from services.api_gateway import APIGatewayService
    keys = APIGatewayService().get_user_api_keys(current_user.id)
    return jsonify({'keys': [k.to_dict() for k in keys]})


@api_gateway_bp.route('/api/webhooks')
@login_required
def api_list_webhooks():
    """JSON endpoint: list current user's webhooks (the dashboard and Webhooks page call it)."""
    from services.api_gateway import APIGatewayService
    webhooks = APIGatewayService().get_user_webhooks(current_user.id)
    return jsonify({'webhooks': [w.to_dict() for w in webhooks]})


@api_gateway_bp.route('/api/stats')
@login_required
def dashboard_stats():
    """Get API gateway stats for dashboard"""
    from services.api_gateway import APIGatewayService
    service = APIGatewayService()

    stats = service.get_api_usage_stats(current_user.id)
    keys = service.get_user_api_keys(current_user.id)
    webhooks = service.get_user_webhooks(current_user.id)

    return jsonify({
        'total_keys': len(keys),
        'active_keys': len([k for k in keys if k.is_active]),
        'total_webhooks': len(webhooks),
        'active_webhooks': len([w for w in webhooks if w.is_active]),
        'requests_today': stats.get('requests_today', 0),
        'requests_month': stats.get('requests_month', 0),
        'rate_limit_hits': stats.get('rate_limit_hits', 0)
    })


# ---------------------------------------------------------------------------
# One developer API (2026-10-14). /api/v1 is deprecated; everything it offered
# that /api-gateway/v1 didn't is served here by the same handlers, with the same
# key check (scopes, IP allow-list, daily limit) so behaviour is identical.
# ---------------------------------------------------------------------------

# (gateway path, method, api.v1 module, function, old /api/v1 path)
V1_PARITY_ROUTES = [
    ('/v1/me', 'GET', 'auth', 'get_current_user', '/api/v1/auth/me'),
    ('/v1/me', 'PATCH', 'users', 'update_user_profile', '/api/v1/users/me'),
    ('/v1/me/usage', 'GET', 'users', 'get_user_usage', '/api/v1/users/me/usage'),
    ('/v1/me/subscription', 'GET', 'users', 'get_user_subscription', '/api/v1/users/me/subscription'),
    ('/v1/me/preferences', 'GET', 'users', 'get_user_preferences', '/api/v1/users/me/preferences'),
    ('/v1/me/preferences', 'PATCH', 'users', 'update_user_preferences', '/api/v1/users/me/preferences'),
    ('/v1/conversations', 'POST', 'conversations', 'create_conversation', '/api/v1/conversations'),
    ('/v1/conversations/<conversation_id>', 'GET', 'conversations', 'get_conversation',
     '/api/v1/conversations/<id>'),
    ('/v1/conversations/<conversation_id>', 'DELETE', 'conversations', 'delete_conversation',
     '/api/v1/conversations/<id>'),
    ('/v1/conversations/<conversation_id>/messages', 'POST', 'conversations', 'send_message',
     '/api/v1/conversations/<id>/messages'),
    ('/v1/api-keys', 'GET', 'api_keys', 'list_api_keys', '/api/v1/api-keys'),
    ('/v1/api-keys', 'POST', 'api_keys', 'create_api_key', '/api/v1/api-keys'),
    ('/v1/api-keys/<int:key_id>', 'GET', 'api_keys', 'get_api_key', '/api/v1/api-keys/<id>'),
    ('/v1/api-keys/<int:key_id>', 'PATCH', 'api_keys', 'update_api_key', '/api/v1/api-keys/<id>'),
    ('/v1/api-keys/<int:key_id>', 'DELETE', 'api_keys', 'revoke_api_key', '/api/v1/api-keys/<id>'),
    ('/v1/api-keys/<int:key_id>/rotate', 'POST', 'api_keys', 'rotate_api_key',
     '/api/v1/api-keys/<id>/rotate'),
    ('/v1/resources/sync', 'POST', 'resources', 'sync_resources', '/api/v1/resources/sync'),
    ('/v1/resources/stats', 'GET', 'resources', 'get_resource_stats', '/api/v1/resources/stats'),
    ('/v1/security/findings', 'GET', 'resources', 'list_security_findings', '/api/v1/resources/security'),
]


def _register_v1_parity_routes():
    import importlib
    for path, method, module, func, _old in V1_PARITY_ROUTES:
        view = getattr(importlib.import_module(f'api.v1.{module}'), func)
        api_gateway_bp.add_url_rule(path, endpoint=f'v1p_{func}', view_func=view, methods=[method])


_register_v1_parity_routes()


@api_gateway_bp.route('/v1/openapi.json')
def openapi_spec():
    """OpenAPI 3 description generated from the routes actually registered under /api-gateway/v1."""
    from flask import current_app
    import re
    paths = {}
    for rule in current_app.url_map.iter_rules():
        if not rule.rule.startswith('/api-gateway/v1/') or rule.rule.endswith('/openapi.json'):
            continue
        view = current_app.view_functions.get(rule.endpoint)
        doc = ((view.__doc__ or '').strip().splitlines() or [''])[0] if view else ''
        oa_path = re.sub(r'<(?:[^:<>]+:)?([^<>]+)>', r'{\1}', rule.rule[len('/api-gateway/v1'):])
        params = [{'name': p, 'in': 'path', 'required': True, 'schema': {'type': 'string'}}
                  for p in re.findall(r'{([^}]+)}', oa_path)]
        for method in sorted((rule.methods or set()) - {'HEAD', 'OPTIONS'}):
            op = {'summary': doc or rule.endpoint, 'responses': {'200': {'description': 'OK'}}}
            if params:
                op['parameters'] = params
            paths.setdefault(oa_path, {})[method.lower()] = op
    return jsonify({
        'openapi': '3.0.3',
        'info': {'title': 'DevOps Agent Developer API', 'version': '1.0.0',
                 'description': 'Authenticate with the X-API-Key header. Docs: https://devopsagent.io/developers'},
        'servers': [{'url': '/api-gateway/v1'}],
        'components': {'securitySchemes': {
            'ApiKeyAuth': {'type': 'apiKey', 'in': 'header', 'name': 'X-API-Key'}}},
        'security': [{'ApiKeyAuth': []}],
        'paths': dict(sorted(paths.items())),
    })
