"""
Skills API routes — list, activate, and deactivate agent skills.
"""

from flask import Blueprint, request, jsonify
from flask_login import login_required, current_user
import logging

logger = logging.getLogger(__name__)

skills_bp = Blueprint('skills', __name__, url_prefix='/api/skills')


@skills_bp.route('', methods=['GET'])
@login_required
def list_skills():
    """List all skills with activation status for the current user."""
    from services.skills_engine import get_skills_engine
    engine = get_skills_engine()
    skills = engine.list_skills_with_status(current_user.id)
    return jsonify({'skills': skills, 'total': len(skills)})


def _set_skill_active(skill_id: str, active: bool):
    """Only built-in skills can be toggled: an unknown id used to store a row
    for any string, and one over the column's 100 characters raised a 500."""
    from models import db, UserSkillActivation
    from services.skills_engine import get_skills_engine
    if skill_id not in get_skills_engine()._builtin_skills:
        return jsonify({'error': 'Unknown skill'}), 404
    row = UserSkillActivation.query.filter_by(user_id=current_user.id, skill_id=skill_id).first()
    if row:
        row.is_active = active
    else:
        db.session.add(UserSkillActivation(
            user_id=current_user.id,
            skill_id=skill_id,
            is_active=active,
            activation_source='manual',
        ))
    db.session.commit()
    return jsonify({'success': True, 'skill_id': skill_id, 'is_active': active})


@skills_bp.route('/<skill_id>/activate', methods=['POST'])
@login_required
def activate_skill(skill_id):
    """Enable a skill for the current user."""
    return _set_skill_active(skill_id, True)


@skills_bp.route('/<skill_id>/activate', methods=['DELETE'])
@login_required
def deactivate_skill(skill_id):
    """Disable a skill for the current user."""
    return _set_skill_active(skill_id, False)


def _learned_context() -> str:
    from services.skills_engine import get_skills_engine
    return get_skills_engine().generate_learned_skills_context(current_user.id)


@skills_bp.route('/learned', methods=['GET'])
@login_required
def get_learned_skills():
    """Return the learned skills text derived from the user's infrastructure."""
    return jsonify({'context': _learned_context()})


@skills_bp.route('/refresh-learned', methods=['POST'])
@login_required
def refresh_learned_skills():
    """Regenerate learned skills from latest infrastructure sync (same data as GET /learned)."""
    return jsonify({'success': True, 'context': _learned_context()})
