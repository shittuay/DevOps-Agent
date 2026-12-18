"""
API Keys Management Endpoints

Provides API key CRUD operations.
"""

from flask import jsonify, request, g
from api.v1 import api_v1_bp
from services.api_key_service import (
    require_api_key, api_key_service, normalize_allowed_ips, normalize_rate_limit,
)

# Same scopes Settings > API Keys hands out ('agent' is its default).
ALLOWED_SCOPES = ['read', 'agent', 'write', 'admin']
MAX_NAME_LENGTH = 100
MAX_EXPIRES_DAYS = 365


def _bad_request(message):
    return jsonify({'error': 'Bad request', 'message': message}), 400


def _valid_scopes(scopes):
    return (isinstance(scopes, list) and scopes
            and all(isinstance(s, str) and s in ALLOWED_SCOPES for s in scopes))


def _valid_name(name):
    return isinstance(name, str) and name.strip() and len(name) <= MAX_NAME_LENGTH


@api_v1_bp.route('/api-keys', methods=['GET'])
@require_api_key(scope='read')
def list_api_keys():
    """
    List user's API keys.

    Requires: API key with 'read' scope

    Query Parameters:
        include_revoked (bool): Include revoked keys (default: false)
    """
    include_revoked = request.args.get('include_revoked', 'false').lower() == 'true'

    keys = api_key_service.list_user_keys(
        user_id=g.api_user.id,
        include_revoked=include_revoked
    )

    return jsonify({
        'api_keys': [k.to_dict() for k in keys]
    })


@api_v1_bp.route('/api-keys', methods=['POST'])
@require_api_key(scope='admin')
def create_api_key():
    """
    Create a new API key.

    Requires: API key with 'admin' scope

    Body:
        name (string, required): Friendly name for the key
        scopes (array, optional): Permission scopes (default: ['read'])
        expires_days (int, optional): Days until expiration
        allowed_ips (array, optional): IP whitelist
        rate_limit (int, optional): Requests per hour (default: 1000)

    Note: The plain text key is only returned once upon creation.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request('Send a JSON object')

    if not _valid_name(data.get('name')):
        return _bad_request(f'Key name is required (at most {MAX_NAME_LENGTH} characters)')

    scopes = data.get('scopes', ['read'])
    if not _valid_scopes(scopes):
        return _bad_request(f'Invalid scopes. Allowed: {ALLOWED_SCOPES}')

    expires_days = data.get('expires_days')
    if expires_days is not None and (
            isinstance(expires_days, bool) or not isinstance(expires_days, int)
            or not 1 <= expires_days <= MAX_EXPIRES_DAYS):
        return _bad_request(f'expires_days must be a whole number from 1 to {MAX_EXPIRES_DAYS}')

    try:
        allowed_ips = normalize_allowed_ips(data.get('allowed_ips'))
        rate_limit = normalize_rate_limit(data.get('rate_limit', 1000))
    except ValueError as e:
        return _bad_request(str(e))

    api_key, plain_key = api_key_service.create_key(
        user_id=g.api_user.id,
        name=data['name'].strip(),
        scopes=scopes,
        expires_days=expires_days,
        allowed_ips=allowed_ips,
        rate_limit=rate_limit
    )

    return jsonify({
        'message': 'API key created',
        'api_key': api_key.to_dict(),
        'key': plain_key,
        'warning': 'Save this key now. It will not be shown again.'
    }), 201


@api_v1_bp.route('/api-keys/<int:key_id>', methods=['GET'])
@require_api_key(scope='read')
def get_api_key(key_id):
    """
    Get a specific API key.

    Requires: API key with 'read' scope
    """
    from models import APIKey

    api_key = APIKey.query.filter_by(
        id=key_id,
        user_id=g.api_user.id
    ).first()

    if not api_key:
        return jsonify({
            'error': 'Not found',
            'message': 'API key not found'
        }), 404

    return jsonify(api_key.to_dict())


@api_v1_bp.route('/api-keys/<int:key_id>', methods=['PATCH'])
@require_api_key(scope='admin')
def update_api_key(key_id):
    """
    Update an API key.

    Requires: API key with 'admin' scope

    Body:
        name (string, optional): New name
        scopes (array, optional): New scopes
        allowed_ips (array, optional): New IP whitelist
        rate_limit (int, optional): New rate limit
    """
    from models import APIKey, db

    api_key = APIKey.query.filter_by(
        id=key_id,
        user_id=g.api_user.id,
        is_active=True
    ).first()

    if not api_key:
        return jsonify({
            'error': 'Not found',
            'message': 'API key not found'
        }), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _bad_request('Send a JSON object')

    if 'name' in data and not _valid_name(data['name']):
        return _bad_request(f'Key name must be 1 to {MAX_NAME_LENGTH} characters')
    if 'scopes' in data and not _valid_scopes(data['scopes']):
        return _bad_request(f'Invalid scopes. Allowed: {ALLOWED_SCOPES}')
    try:
        allowed_ips = (normalize_allowed_ips(data['allowed_ips'])
                       if 'allowed_ips' in data else None)
        rate_limit = (normalize_rate_limit(data['rate_limit'])
                      if 'rate_limit' in data else None)
    except ValueError as e:
        return _bad_request(str(e))

    # Validate everything before changing anything.
    if 'name' in data:
        api_key.name = data['name'].strip()
    if 'scopes' in data:
        api_key.scopes = data['scopes']
    if allowed_ips is not None:
        api_key.allowed_ips = allowed_ips
    if rate_limit is not None:
        api_key.rate_limit = rate_limit

    db.session.commit()

    return jsonify({
        'message': 'API key updated',
        'api_key': api_key.to_dict()
    })


@api_v1_bp.route('/api-keys/<int:key_id>', methods=['DELETE'])
@require_api_key(scope='admin')
def revoke_api_key(key_id):
    """
    Revoke an API key.

    Requires: API key with 'admin' scope
    """
    success = api_key_service.revoke_key(
        key_id=key_id,
        user_id=g.api_user.id
    )

    if not success:
        return jsonify({
            'error': 'Not found',
            'message': 'API key not found'
        }), 404

    return jsonify({
        'message': 'API key revoked'
    })


@api_v1_bp.route('/api-keys/<int:key_id>/rotate', methods=['POST'])
@require_api_key(scope='admin')
def rotate_api_key(key_id):
    """
    Rotate an API key (create new, revoke old).

    Requires: API key with 'admin' scope

    Note: The new plain text key is only returned once.
    """
    new_api_key, result = api_key_service.rotate_key(
        key_id=key_id,
        user_id=g.api_user.id
    )

    if not new_api_key:
        return jsonify({
            'error': 'Not found',
            'message': result
        }), 404

    return jsonify({
        'message': 'API key rotated',
        'api_key': new_api_key.to_dict(),
        'key': result,
        'warning': 'Save this key now. It will not be shown again.'
    }), 201
