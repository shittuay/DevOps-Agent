"""
API Gateway Service for DevOps Agent.

Provides public API access, API key management, rate limiting, and webhooks out.
Uses database persistence for all data.
"""

from src.utils.client_ip import client_ip
import logging
from typing import Optional, List, Dict, Any, Callable
from datetime import datetime, timedelta, date
from enum import Enum
import secrets
import hashlib
import hmac
import json
from functools import wraps

from flask import request, jsonify, g

from src.utils.network_safety import safe_request, assert_safe_external_webhook_url, UnsafeUrlError
from src.utils.timeutils import utcnow

logger = logging.getLogger(__name__)


def _is_safe_webhook_url(url: str) -> bool:
    """Block webhook URLs targeting internal/private networks (SSRF protection).

    Deliberately stricter than src.utils.network_safety.assert_safe_url — these
    are arbitrary user-configured external endpoints, not the self-hosted
    internal-tool trust model (Jenkins/SonarQube/Nexus/etc.) assert_safe_url is
    designed for, so RFC1918/reserved ranges are blocked here too. Shared with
    notification_service.py's Slack/Teams webhooks (same trust model) via
    assert_safe_external_webhook_url() in network_safety.py.
    """
    try:
        assert_safe_external_webhook_url(url)
        return True
    except UnsafeUrlError:
        return False


def _raise_if_unsafe_webhook_url(url: str) -> None:
    """Adapts the bool-returning _is_safe_webhook_url to safe_request()'s
    raise-on-rejection validator contract."""
    assert_safe_external_webhook_url(url)


class APIKeyScope(Enum):
    """API key permission scopes."""
    READ = 'read'
    WRITE = 'write'
    DELETE = 'delete'
    ADMIN = 'admin'


class RateLimitTier(Enum):
    """Rate limit tiers."""
    FREE = 'free'
    STANDARD = 'standard'
    PREMIUM = 'premium'
    ENTERPRISE = 'enterprise'


class WebhookEvent(Enum):
    """Webhook event types."""
    RESOURCE_CREATED = 'resource.created'
    RESOURCE_DELETED = 'resource.deleted'
    COST_THRESHOLD = 'cost.threshold'


RATE_LIMITS = {
    RateLimitTier.FREE: {'requests_per_minute': 60, 'requests_per_day': 1000},
    RateLimitTier.STANDARD: {'requests_per_minute': 300, 'requests_per_day': 10000},
    RateLimitTier.PREMIUM: {'requests_per_minute': 1000, 'requests_per_day': 100000},
    RateLimitTier.ENTERPRISE: {'requests_per_minute': 5000, 'requests_per_day': 1000000}
}


class APIGatewayService:
    """API Gateway service with database persistence."""

    def __init__(self, user_id: Optional[int] = None):
        self.user_id = user_id
        self._rate_limit_cache: Dict[int, Dict] = {}

    def _get_db(self):
        """Get database session."""
        from models import db
        return db

    def _get_api_key_model(self):
        """Get APIKey model."""
        from models import APIKey
        return APIKey

    def _get_webhook_model(self):
        """Get WebhookEndpoint model."""
        from models import WebhookEndpoint
        return WebhookEndpoint

    def _get_delivery_model(self):
        """Get WebhookDelivery model."""
        from models import WebhookDelivery
        return WebhookDelivery

    # API Key Management

    def create_api_key(self, user_id: int, name: str, scopes: List[str],
                       expires_in_days: Optional[int] = None) -> tuple:
        """Create a new API key. Returns (api_key_model, plain_key)."""
        APIKey = self._get_api_key_model()
        db = self._get_db()

        api_key, plain_key = APIKey.create_for_user(user_id, name, scopes)

        if expires_in_days:
            api_key.expires_at = utcnow() + timedelta(days=expires_in_days)

        db.session.add(api_key)
        db.session.commit()

        logger.info(f"Created API key: {name} for user {user_id}")
        return api_key, plain_key

    def get_api_key(self, key_id: int, user_id: Optional[int] = None) -> Optional[Any]:
        """Get API key by ID. When user_id is given, only that owner's key is returned."""
        APIKey = self._get_api_key_model()
        query = APIKey.query.filter_by(id=key_id)
        if user_id is not None:
            query = query.filter_by(user_id=user_id)
        return query.first()

    def get_api_key_by_key(self, key: str) -> Optional[Any]:
        """Get API key by the actual key value."""
        APIKey = self._get_api_key_model()
        return APIKey.verify_key(key)

    def get_user_api_keys(self, user_id: int) -> List[Any]:
        """Get all API keys for a user."""
        APIKey = self._get_api_key_model()
        return APIKey.query.filter_by(user_id=user_id, is_active=True).all()

    def revoke_api_key(self, key_id: int, user_id: int) -> bool:
        """Revoke an API key (user_id enforces ownership)."""
        APIKey = self._get_api_key_model()
        api_key = APIKey.query.filter_by(id=key_id, user_id=user_id).first()
        if api_key:
            api_key.revoke()
            logger.info(f"Revoked API key: {api_key.name}")
            return True
        return False

    def rotate_api_key(self, key_id: int, user_id: Optional[int] = None) -> Optional[tuple]:
        """Rotate an API key (create new, revoke old).

        When user_id is given, only the owner may rotate the key.
        """
        old_key = self.get_api_key(key_id, user_id=user_id)
        if not old_key:
            return None

        # Create new key with same settings
        new_key, plain_key = self.create_api_key(
            old_key.user_id,
            f"{old_key.name} (rotated)",
            old_key.scopes or ['read']
        )
        new_key.rate_limit = old_key.rate_limit

        # Revoke old key (scoped to the owner — revoke_api_key requires user_id)
        self.revoke_api_key(key_id, old_key.user_id)

        return new_key, plain_key

    # Authentication & Authorization

    def authenticate_request(self) -> tuple:
        """Authenticate an API request."""
        auth_header = request.headers.get('Authorization', '')
        api_key_header = request.headers.get('X-API-Key', '')

        key_value = None
        if auth_header.startswith('Bearer '):
            key_value = auth_header[7:]
        elif api_key_header:
            key_value = api_key_header

        if not key_value:
            return None, {'error': 'API key required', 'code': 'missing_key'}

        api_key = self.get_api_key_by_key(key_value)
        if not api_key:
            return None, {'error': 'Invalid API key', 'code': 'invalid_key'}

        if not api_key.is_active:
            return None, {'error': 'API key revoked', 'code': 'revoked_key'}

        if api_key.expires_at and utcnow() > api_key.expires_at:
            return None, {'error': 'API key expired', 'code': 'expired_key'}

        # Update last used
        db = self._get_db()
        api_key.last_used_at = utcnow()
        api_key.last_used_ip = client_ip()
        db.session.commit()

        return api_key, None

    def check_rate_limit(self, api_key) -> tuple:
        """Check rate limit for an API key."""
        db = self._get_db()
        today = date.today()

        # Reset daily counter if new day
        if api_key.last_request_date != today:
            api_key.requests_today = 0
            api_key.last_request_date = today

        # Check rate limit
        rate_limit = api_key.rate_limit or 1000
        if api_key.requests_today >= rate_limit:
            return False, {
                'error': 'Rate limit exceeded',
                'limit': rate_limit,
                'retry_after': 3600
            }

        # Increment counter
        api_key.requests_today += 1
        api_key.total_requests += 1
        db.session.commit()

        return True, {
            'remaining': rate_limit - api_key.requests_today,
            'limit': rate_limit
        }

    def check_scope(self, api_key, required_scope: str) -> bool:
        """Check if API key has required scope."""
        return api_key.has_scope(required_scope)

    # Webhook Management

    def create_webhook(self, user_id: int, name: str, url: str,
                       events: List[str]) -> Any:
        """Create a webhook endpoint."""
        WebhookEndpoint = self._get_webhook_model()
        db = self._get_db()

        webhook = WebhookEndpoint(
            user_id=user_id,
            name=name,
            url=url,
            secret=secrets.token_urlsafe(32),
            events=events,
            is_active=True
        )

        db.session.add(webhook)
        db.session.commit()

        logger.info(f"Created webhook: {url} for events {events}")
        return webhook

    def get_webhook(self, webhook_id: int) -> Optional[Any]:
        """Get webhook by ID."""
        WebhookEndpoint = self._get_webhook_model()
        return WebhookEndpoint.query.get(webhook_id)

    def get_user_webhooks(self, user_id: int) -> List[Any]:
        """Get all webhooks for a user."""
        WebhookEndpoint = self._get_webhook_model()
        return WebhookEndpoint.query.filter_by(user_id=user_id).all()

    def update_webhook(self, webhook_id: int, updates: Dict, user_id: Optional[int] = None) -> Optional[Any]:
        """Update a webhook. When user_id is given, only the owner may update it."""
        db = self._get_db()
        webhook = self.get_webhook(webhook_id)
        if not webhook or (user_id is not None and webhook.user_id != user_id):
            return None

        if 'url' in updates:
            webhook.url = updates['url']
        if 'events' in updates:
            webhook.events = updates['events']
        if 'is_active' in updates:
            webhook.is_active = updates['is_active']
        if 'name' in updates:
            webhook.name = updates['name']

        db.session.commit()
        return webhook

    def delete_webhook(self, webhook_id: int, user_id: Optional[int] = None) -> bool:
        """Delete a webhook. When user_id is given, only the owner may delete it."""
        db = self._get_db()
        webhook = self.get_webhook(webhook_id)
        if not webhook or (user_id is not None and webhook.user_id != user_id):
            return False
        db.session.delete(webhook)
        db.session.commit()
        return True

    def toggle_webhook(self, webhook_id: int, user_id: Optional[int] = None) -> Optional[Any]:
        """Toggle webhook active state. When user_id is given, owner-only."""
        db = self._get_db()
        webhook = self.get_webhook(webhook_id)
        if not webhook or (user_id is not None and webhook.user_id != user_id):
            return None
        webhook.is_active = not webhook.is_active
        db.session.commit()
        return webhook

    def trigger_webhook(self, event: str, payload: Dict, user_id: Optional[int] = None):
        """Trigger webhooks for an event."""
        WebhookDelivery = self._get_delivery_model()
        db = self._get_db()

        webhooks = self.get_user_webhooks(user_id) if user_id else []

        for webhook in webhooks:
            if not webhook.is_active:
                continue
            if event not in (webhook.events or []):
                continue

            delivery = WebhookDelivery(
                endpoint_id=webhook.id,
                event_type=event,
                payload=payload,
                status='pending'
            )
            db.session.add(delivery)
            db.session.flush()  # so the delivery id header is real

            # Create signature
            signature_payload = json.dumps(payload, sort_keys=True)
            signature = hmac.new(
                (webhook.secret or '').encode(),
                signature_payload.encode(),
                hashlib.sha256
            ).hexdigest()

            headers = {
                'Content-Type': 'application/json',
                'X-DevOps-Agent-Event': event,
                'X-DevOps-Agent-Signature': f"sha256={signature}",
                'X-DevOps-Agent-Delivery': str(delivery.id) if delivery.id else 'new'
            }

            try:
                if not _is_safe_webhook_url(webhook.url):
                    delivery.status = 'failed'
                    delivery.response_body = 'Webhook URL targets a private/internal network (blocked by SSRF protection)'
                    db.session.commit()
                    logger.warning(f"Blocked SSRF attempt to {webhook.url}")
                    continue  # one bad endpoint must not stop delivery to the rest
                start_time = utcnow()
                response = safe_request(
                    'POST',
                    webhook.url,
                    validator=_raise_if_unsafe_webhook_url,
                    data=signature_payload.encode(),  # the exact bytes that were signed
                    headers=headers,
                    timeout=webhook.timeout_seconds or 30
                )
                duration_ms = int((utcnow() - start_time).total_seconds() * 1000)

                delivery.response_status_code = response.status_code
                delivery.response_body = response.text[:1000]
                delivery.status = 'success' if 200 <= response.status_code < 300 else 'failed'
                delivery.delivered_at = utcnow()

                if delivery.status == 'success':
                    webhook.successful_deliveries += 1
                else:
                    webhook.failed_deliveries += 1

            except Exception as e:
                delivery.status = 'failed'
                delivery.error_message = str(e)
                webhook.failed_deliveries += 1
                logger.error(f"Webhook delivery failed: {e}")

            webhook.total_deliveries += 1
            webhook.last_delivery_at = utcnow()
            webhook.last_delivery_status = delivery.status

            db.session.commit()

    def test_webhook(self, webhook_id: int, user_id: Optional[int] = None) -> Dict:
        """Send a test event to a webhook. When user_id is given, owner-only."""
        webhook = self.get_webhook(webhook_id)
        if not webhook or (user_id is not None and webhook.user_id != user_id):
            return {'success': False, 'error': 'Webhook not found'}

        test_payload = {
            'event': 'test',
            'timestamp': utcnow().isoformat(),
            'message': 'This is a test webhook delivery'
        }

        if not _is_safe_webhook_url(webhook.url):
            logger.warning(f"Blocked SSRF attempt in test_webhook to {webhook.url}")
            return {'success': False, 'error': 'Webhook URL targets a private/internal network (blocked by SSRF protection)'}

        try:
            signature_payload = json.dumps(test_payload, sort_keys=True)
            signature = hmac.new(
                (webhook.secret or '').encode(),
                signature_payload.encode(),
                hashlib.sha256
            ).hexdigest()

            response = safe_request(
                'POST',
                webhook.url,
                validator=_raise_if_unsafe_webhook_url,
                data=signature_payload.encode(),
                headers={
                    'Content-Type': 'application/json',
                    'X-DevOps-Agent-Event': 'test',
                    'X-DevOps-Agent-Signature': f"sha256={signature}"
                },
                timeout=10
            )

            return {
                'success': 200 <= response.status_code < 300,
                'status_code': response.status_code,
                'response': response.text[:500]
            }

        except UnsafeUrlError:
            return {'success': False, 'error': 'The webhook URL redirected to a private/internal network (blocked by SSRF protection).'}
        except Exception as e:
            logger.info(f"Test delivery to webhook {webhook_id} failed: {e}")
            return {'success': False, 'error': 'Could not reach the webhook URL.'}

    def get_webhook_deliveries(self, webhook_id: int, limit: int = 50,
                                user_id: Optional[int] = None) -> List[Any]:
        """Get recent deliveries for a webhook. When user_id is given, only the owner may view them."""
        webhook = self.get_webhook(webhook_id)
        if not webhook or (user_id is not None and webhook.user_id != user_id):
            return []

        WebhookDelivery = self._get_delivery_model()
        return WebhookDelivery.query.filter_by(endpoint_id=webhook_id)\
            .order_by(WebhookDelivery.created_at.desc())\
            .limit(limit).all()

    # API Usage Stats

    def get_api_usage_stats(self, user_id: int) -> Dict:
        """Get API usage statistics for a user."""
        user_keys = self.get_user_api_keys(user_id)

        total_requests = 0
        by_key = {}

        for key in user_keys:
            total_requests += key.total_requests or 0
            by_key[key.name] = {
                'requests_today': key.requests_today or 0,
                'total_requests': key.total_requests or 0,
                'last_used': key.last_used_at.isoformat() if key.last_used_at else None
            }

        return {
            'total_requests': total_requests,
            'requests_today': sum(k.requests_today or 0 for k in user_keys),
            'by_key': by_key,
            'active_keys': len(user_keys)
        }

    def get_webhook_stats(self, user_id: int) -> Dict:
        """Get webhook statistics for a user."""
        user_webhooks = self.get_user_webhooks(user_id)

        total_deliveries = sum(w.total_deliveries or 0 for w in user_webhooks)
        successful = sum(w.successful_deliveries or 0 for w in user_webhooks)

        return {
            'total_webhooks': len(user_webhooks),
            'active_webhooks': len([w for w in user_webhooks if w.is_active]),
            'total_deliveries': total_deliveries,
            'successful_deliveries': successful,
            'success_rate': (successful / total_deliveries * 100) if total_deliveries > 0 else 100
        }


# Factory function
def get_api_gateway_service(user_id: Optional[int] = None) -> APIGatewayService:
    """Get API gateway service instance."""
    return APIGatewayService(user_id)


# Decorators for API routes

def require_api_key(scopes: List[str] = None):
    """Decorator to require API key authentication."""
    def decorator(f: Callable):
        @wraps(f)
        def decorated_function(*args, **kwargs):
            service = get_api_gateway_service()

            # Authenticate
            api_key, error = service.authenticate_request()
            if error:
                return jsonify(error), 401

            # Check rate limit
            allowed, rate_info = service.check_rate_limit(api_key)
            if not allowed:
                return jsonify(rate_info), 429

            # Check scopes
            if scopes:
                for scope in scopes:
                    if not service.check_scope(api_key, scope):
                        return jsonify({
                            'error': 'Insufficient permissions',
                            'required_scope': scope
                        }), 403

            # Add API key to request context
            g.api_key = api_key
            g.rate_limit_info = rate_info

            return f(*args, **kwargs)
        return decorated_function
    return decorator


# Events a webhook can subscribe to. Only events something actually sends are offered:
# resource.updated, alert.triggered and the deployment.* events were offered and never sent.
DELIVERED_EVENTS = {
    WebhookEvent.RESOURCE_CREATED.value: 'Resource created',
    WebhookEvent.RESOURCE_DELETED.value: 'Resource deleted',
    WebhookEvent.COST_THRESHOLD.value: 'Budget exceeded',
}


def dispatch_webhook_event(user_id: int, event: str, payload: Dict) -> bool:
    """Send an event to the user's subscribed outgoing webhooks, off the request thread.

    Returns True when a delivery was started. Silently does nothing outside an app
    context or when no active webhook subscribes to the event.
    """
    if event not in DELIVERED_EVENTS or not user_id:
        return False
    try:
        from flask import current_app
        flask_app = current_app._get_current_object()
        from models import WebhookEndpoint
        hooks = WebhookEndpoint.query.filter_by(user_id=user_id, is_active=True).all()
    except Exception:
        return False
    if not any(event in (h.events or []) for h in hooks):
        return False

    body = {'event': event, 'timestamp': utcnow().isoformat(), **payload}

    def _run():
        with flask_app.app_context():
            try:
                APIGatewayService().trigger_webhook(event, body, user_id=user_id)
            except Exception:
                logger.exception(f"Webhook dispatch failed for user {user_id} ({event})")

    import threading
    threading.Thread(target=_run, daemon=True, name=f'webhook-{event}').start()
    return True

