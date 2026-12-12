"""
Health Check API Endpoints

Provides system health and status information.
"""

import logging

from flask import jsonify
from datetime import datetime
from api.v1 import api_v1_bp
from src.utils.timeutils import utcnow

logger = logging.getLogger(__name__)


@api_v1_bp.route('/health', methods=['GET'])
def health_check():
    """
    Basic health check endpoint.

    Returns 200 if the service is running.
    No authentication required.
    """
    return jsonify({
        'status': 'healthy',
        'timestamp': utcnow().isoformat(),
        'service': 'devops-agent',
        'version': '1.0.0'
    })


@api_v1_bp.route('/health/detailed', methods=['GET'])
def detailed_health_check():
    """
    Detailed health check with component status.

    No authentication required.
    """
    from models import db
    from services.cache_service import cache

    health = {
        'status': 'healthy',
        'timestamp': utcnow().isoformat(),
        'components': {}
    }

    # Check database
    try:
        db.session.execute(db.text('SELECT 1'))
        health['components']['database'] = {'status': 'healthy'}
    except Exception:
        # Public endpoint: a driver error names the database host, user and port.
        logger.exception('Detailed health check: database unreachable')
        health['components']['database'] = {'status': 'unhealthy'}
        health['status'] = 'unhealthy'

    # Check cache
    try:
        cache_stats = cache.get_stats()
        health['components']['cache'] = {
            'status': 'healthy' if cache_stats['enabled'] else 'degraded',
            'backend': cache_stats['backend']
        }
    except Exception:
        logger.exception('Detailed health check: cache stats failed')
        health['components']['cache'] = {'status': 'unhealthy'}

    return jsonify(health), 200 if health['status'] == 'healthy' else 503


@api_v1_bp.route('/status', methods=['GET'])
def service_status():
    """
    Service status. No authentication required, so it carries no business numbers
    (it used to publish the total user and conversation counts).
    """
    return jsonify({
        'status': 'operational',
        'timestamp': utcnow().isoformat(),
    })
