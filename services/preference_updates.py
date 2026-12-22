"""Validated updates to UserPreferences (PUT /api/preferences and /api/v1/users/me/preferences).

Only the fields named here can be set by a request: never user_id or id. Learning
levels, favorites, shortcuts and the model choice have their own endpoints.
"""
from typing import Any, Dict, Iterable

API_FIELDS = (
    'aws_default_region', 'aws_default_instance_type',
    'azure_default_region', 'azure_default_vm_size',
    'gcp_default_region', 'gcp_default_zone',
    'k8s_default_namespace', 'k8s_default_replicas',
    'preferred_cloud_provider', 'enable_cost_warnings',
    'enable_suggestions', 'verbose_mode',
)
WEB_FIELDS = API_FIELDS + (
    'aws_default_key_pair', 'gcp_default_machine_type',
    'learning_mode', 'sandbox_mode', 'swarm_enabled',
)
_CLEARABLE = {'aws_default_key_pair'}
_MAX_REPLICAS = 1000


def _checked(field: str, value: Any) -> Any:
    from models import UserPreferences

    if value is None and field in _CLEARABLE:
        return None
    column_type = UserPreferences.__table__.columns[field].type
    kind = column_type.python_type
    if kind is bool:
        if not isinstance(value, bool):
            raise ValueError(f'{field} must be true or false')
    elif kind is int:
        if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= _MAX_REPLICAS:
            raise ValueError(f'{field} must be a whole number from 0 to {_MAX_REPLICAS}')
    else:
        if not isinstance(value, str) or not value.strip() or len(value) > column_type.length:
            raise ValueError(f'{field} must be text of at most {column_type.length} characters')
        value = value.strip()
        if field == 'preferred_cloud_provider' and value not in ('aws', 'azure', 'gcp'):
            raise ValueError('preferred_cloud_provider must be aws, azure or gcp')
    return value


def apply_preferences(prefs, data: Dict[str, Any], fields: Iterable[str]) -> None:
    """Set the allowed fields present in data; ValueError (nothing changed) if one is invalid."""
    if not isinstance(data, dict):
        raise ValueError('Send a JSON object')
    updates = {f: _checked(f, data[f]) for f in fields if f in data}
    for field, value in updates.items():
        setattr(prefs, field, value)
