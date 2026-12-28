"""
Change Governance API routes.

Manages infrastructure change requests with risk-based approval routing:
- Low risk (stop dev instance, tag changes) -> auto-approve
- Medium risk (resize instance, modify security groups) -> single approval
- High risk (delete production, modify IAM) -> requires approval
"""

from flask import Blueprint, abort, request, jsonify, session
from flask_login import login_required, current_user
from models import db, InfrastructureChange, InfrastructureResource
from services.rbac import user_is_admin, user_active_org_ids, write_required
import logging
import re
from src.utils.timeutils import utcnow

logger = logging.getLogger(__name__)


def _can_review(change, user) -> bool:
    """Someone else's change: same reviewer rules as agent requests (2026-10-14)."""
    from services.approval_service import can_review_change
    return can_review_change(change, user)


def _can_confirm_own(change, user) -> bool:
    """The requester's own change, when nobody else could review it."""
    from services.approval_service import can_confirm_own_change
    return can_confirm_own_change(change, user)


def _can_see(change, user) -> bool:
    if change.user_id == user.id or user_is_admin(user):
        return True
    from services.approval_service import reviewable_requester_ids
    visible = reviewable_requester_ids(user)
    return visible is None or change.user_id in visible


def _notify_change(change, event):
    """Send notification for change events (best-effort, never fails the request)."""
    try:
        from services.notification_service import notify_change_event
        details = change.change_details or {}
        notify_change_event(change.user_id, {
            'id': change.id,
            'title': change.title,
            'action_type': change.action_type,
            'resource_type': change.resource_type,
            'resource_name': change.resource_name,
            'risk_level': details.get('risk_level', 'unknown'),
            'approval_comment': change.approval_comment,
        }, event)
    except Exception as e:
        logger.debug(f"Change notification skipped: {e}")

changes_bp = Blueprint('changes', __name__, url_prefix='/api/changes')

# Risk classification for auto-approval routing
RISK_LEVELS = {
    # action_type -> base risk
    'start': 'low',
    'stop': 'low',
    'tag': 'low',
    'update': 'medium',
    'resize': 'medium',
    'create': 'medium',
    'modify_security_group': 'high',
    'delete': 'high',
    'terminate': 'high',
}

# Resource types that escalate risk when in production
PRODUCTION_ESCALATION = {
    'rds': True,
    'ec2': True,
    'security_group': True,
    'iam': True,
    'vpc': True,
    'load_balancer': True,
}


def classify_risk(action_type: str, resource_type: str, change_details: dict) -> str:
    """
    Classify risk level based on action, resource type, and context.
    Returns: low, medium, or high.
    """
    base_risk = RISK_LEVELS.get(action_type, 'medium')

    # Escalate if resource name/tags indicate production
    resource_name = str(change_details.get('resource_name') or '').lower()
    tags = change_details.get('tags')
    tags = tags if isinstance(tags, dict) else {}
    env = str(tags.get('Environment', tags.get('env', '')) or '').lower()

    is_production = 'prod' in resource_name or env in ('production', 'prod')

    if is_production and resource_type in PRODUCTION_ESCALATION:
        if base_risk == 'low':
            base_risk = 'medium'
        elif base_risk == 'medium':
            base_risk = 'high'

    # IAM and delete actions on certain resources are always high
    if resource_type == 'iam' or (action_type in ('delete', 'terminate') and resource_type in ('rds', 'vpc')):
        base_risk = 'high'

    return base_risk


def new_change_request(user_id: int, *, action_type: str, resource_type: str, title: str,
                       resource_id: str = None, resource_name: str = None,
                       description: str = None, cloud_provider: str = 'aws',
                       change_details: dict = None, organization_id: int = None):
    """Build and save a change request. Returns (change, risk_level).

    Shared by the Changes page and the agent's create_change_request tool. Risk is
    judged on the resource's name in the synced inventory and its id as well as the
    name the requester typed: with only the typed one, leaving it blank made a stop
    of a production server "low risk", which is approved without anyone looking.
    """
    details = dict(change_details or {})
    synced = None
    if resource_id:
        synced = InfrastructureResource.query.filter_by(
            user_id=user_id, resource_id=resource_id).first()
    if not details.get('region') and synced and synced.region not in (None, '', 'unknown'):
        details['region'] = synced.region

    names = [resource_name, details.get('resource_name'), resource_id,
             synced.resource_name if synced else None]
    risk_level = classify_risk(action_type, resource_type, {
        **details, 'resource_name': ' '.join(str(n) for n in names if n)})
    details['risk_level'] = risk_level

    change = InfrastructureChange(
        user_id=user_id,
        organization_id=organization_id,
        action_type=action_type,
        resource_type=resource_type,
        resource_id=resource_id,
        resource_name=resource_name,
        cloud_provider=cloud_provider,
        title=title,
        description=description,
        change_details=details,
        status='pending',
    )
    if risk_level == 'low':
        change.status = 'approved'
        change.approver_id = user_id
        change.approval_comment = 'Auto-approved: low risk'
        change.approved_at = utcnow()

    db.session.add(change)
    db.session.commit()
    return change, risk_level


@changes_bp.route('', methods=['POST'])
@login_required
@write_required
def create_change_request():
    """
    Create a new infrastructure change request.

    Low-risk changes are auto-approved. Higher risk requires approval.
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'A JSON object is required'}), 400

    required = ['action_type', 'resource_type', 'title']
    missing = [f for f in required if not data.get(f)]
    if missing:
        return jsonify({'error': f'Missing required fields: {", ".join(missing)}'}), 400
    text_fields = required + ['resource_id', 'resource_name', 'description', 'cloud_provider']
    not_text = [f for f in text_fields if data.get(f) is not None and not isinstance(data[f], str)]
    if not_text:
        return jsonify({'error': f'These fields must be text: {", ".join(not_text)}'}), 400
    limits = {'action_type': 50, 'resource_type': 50, 'cloud_provider': 20,
              'title': 200, 'resource_id': 200, 'resource_name': 200}
    too_long = [f'{f} ({n})' for f, n in limits.items() if len(data.get(f) or '') > n]
    if too_long:
        return jsonify({'error': f'Too long (maximum characters): {", ".join(too_long)}'}), 400
    if data.get('change_details') is not None and not isinstance(data['change_details'], dict):
        return jsonify({'error': 'change_details must be an object'}), 400

    # Stamp the requester's active organization, if any, so non-admin approvers
    # in that org can see/act on it later. Validated against real membership —
    # a stale/tampered session value can't assign the change to a foreign org.
    organization_id = None
    active_org_id = session.get('active_organization_id')
    if active_org_id and active_org_id in user_active_org_ids(current_user.id):
        organization_id = active_org_id

    change, risk_level = new_change_request(
        current_user.id,
        action_type=data['action_type'],
        resource_type=data['resource_type'],
        title=data['title'],
        resource_id=data.get('resource_id'),
        resource_name=data.get('resource_name'),
        description=data.get('description'),
        cloud_provider=data.get('cloud_provider') or 'aws',
        change_details=data.get('change_details'),
        organization_id=organization_id,
    )

    result = change.to_dict()
    result['risk_level'] = risk_level
    result['auto_approved'] = risk_level == 'low'

    _notify_change(change, 'created')

    return jsonify({'success': True, 'change': result}), 201


@changes_bp.route('', methods=['GET'])
@login_required
def list_changes():
    """List change requests. Admins/approvers see all, users see their own."""
    status_filter = request.args.get('status')
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 20, type=int)

    query = InfrastructureChange.query

    # Your own changes, plus those of everyone you review (organization owners and
    # admins, platform approvers in their orgs); platform admins see all.
    from services.approval_service import reviewable_requester_ids
    visible = reviewable_requester_ids(current_user)
    if visible is not None:
        query = query.filter(InfrastructureChange.user_id.in_(visible | {current_user.id}))

    if status_filter:
        query = query.filter_by(status=status_filter)

    changes = query.order_by(
        InfrastructureChange.created_at.desc()
    ).paginate(page=page, per_page=per_page, error_out=False)

    return jsonify({
        'changes': [c.to_dict() for c in changes.items],
        'total': changes.total,
        'page': page,
        'pages': changes.pages
    })


@changes_bp.route('/<int:change_id>', methods=['GET'])
@login_required
def get_change(change_id):
    """Get a specific change request with full details."""
    change = InfrastructureChange.query.get_or_404(change_id)

    if not _can_see(change, current_user):
        return jsonify({'error': 'Unauthorized'}), 403

    return jsonify(change.to_dict())


@changes_bp.route('/pending', methods=['GET'])
@login_required
def list_pending_approvals():
    """Changes awaiting a decision from you: ones you review, and your own you confirm."""
    from services.approval_service import reviewable_requester_ids
    query = InfrastructureChange.query.filter_by(status='pending')
    visible = reviewable_requester_ids(current_user)
    if visible is not None:
        query = query.filter(InfrastructureChange.user_id.in_(visible | {current_user.id}))
    changes = [c for c in query.order_by(InfrastructureChange.created_at.asc()).all()
               if _can_review(c, current_user) or _can_confirm_own(c, current_user)]

    return jsonify({
        'pending': [c.to_dict() for c in changes],
        'count': len(changes)
    })


@changes_bp.route('/<int:change_id>/approve', methods=['POST'])
@login_required
@write_required
def approve_change(change_id):
    """Approve someone else's change you review, or confirm your own when nobody else can."""
    change = InfrastructureChange.query.get_or_404(change_id)

    if change.status != 'pending':
        return jsonify({'error': f'Change is already {change.status}'}), 400

    if change.user_id == current_user.id:
        if not _can_confirm_own(change, current_user):
            return jsonify({'error': 'An owner or admin of your organization approves this change.'}), 403
    elif not _can_review(change, current_user):
        return jsonify({'error': 'You can\'t approve this change.'}), 403

    data = request.get_json() or {}
    change.status = 'approved'
    change.approver_id = current_user.id
    change.approval_comment = data.get('comment', '')
    change.approved_at = utcnow()

    db.session.commit()

    _notify_change(change, 'approved')

    return jsonify({
        'success': True,
        'change': change.to_dict(),
        'message': f'Change #{change.id} approved'
    })


@changes_bp.route('/<int:change_id>/reject', methods=['POST'])
@login_required
def reject_change(change_id):
    """Reject a change you review, or cancel your own."""
    change = InfrastructureChange.query.get_or_404(change_id)

    if change.status != 'pending':
        return jsonify({'error': f'Change is already {change.status}'}), 400

    if change.user_id != current_user.id and not _can_review(change, current_user):
        return jsonify({'error': 'You can\'t reject this change.'}), 403

    data = request.get_json() or {}
    reason = data.get('reason', '')
    if not reason:
        return jsonify({'error': 'Rejection reason is required'}), 400

    change.status = 'rejected'
    change.approver_id = current_user.id
    change.approval_comment = reason
    change.approved_at = utcnow()

    db.session.commit()

    _notify_change(change, 'rejected')

    return jsonify({
        'success': True,
        'change': change.to_dict(),
        'message': f'Change #{change.id} rejected'
    })


@changes_bp.route('/<int:change_id>/execute', methods=['POST'])
@login_required
@write_required
def execute_change(change_id):
    """
    Execute an approved change.

    Saves rollback data before execution so the change can be reverted.

    The row is locked (SELECT ... FOR UPDATE) until the final commit, so a double
    click, or a retry after the browser gave up on a slow call, waits and then sees
    the change already executed instead of running it a second time.
    """
    change = _locked_change_or_404(change_id)

    if change.user_id != current_user.id and not _can_review(change, current_user):
        # Running someone else's approved change needs the same standing as
        # approving it: plain org members can't run a teammate's change.
        return jsonify({'error': 'Unauthorized'}), 403

    if change.status != 'approved':
        return jsonify({'error': f'Change must be approved before execution (current: {change.status})'}), 400

    try:
        # Capture rollback data before execution. It is saved by whichever commit
        # ends this request (success, failure or no_action); committing here would
        # release the row lock before the change runs.
        rollback_data = _capture_rollback_data(change)
        change.rollback_data = rollback_data

        # Execute the change
        result = _execute_change(change)

        if result.get('status') in _NOTHING_DONE:
            db.session.commit()
            return jsonify({
                'success': False,
                'error': result.get('reason', 'Unsupported action/resource type — no action was taken'),
                'result': result
            }), 400

        change.status = 'executed'
        change.executed_at = utcnow()
        change.execution_result = result

        # Remove deleted/terminated resources from the sync list immediately
        if change.action_type in _DELETE_ACTIONS and change.resource_id:
            _purge_resource_from_sync(change)

        db.session.commit()

        _notify_change(change, 'executed')

        return jsonify({
            'success': True,
            'change': change.to_dict(),
            'result': result,
            'message': f'Change #{change.id} executed successfully'
        })

    except Exception as e:
        # If a delete finds the resource gone, it was already deleted (likely via chat):
        # treat as executed. Only for deletes: a "not found" from a stop, resize or rule
        # change means nothing happened, and must not be reported as done.
        already_gone = change.action_type in _DELETE_ACTIONS and _aws_says_gone(e)
        if already_gone:
            change.status = 'executed'
            change.executed_at = utcnow()
            change.execution_result = {'note': 'Resource was already deleted (likely via chat)', 'error': str(e)}
            _purge_resource_from_sync(change)
            db.session.commit()
            _notify_change(change, 'executed')
            return jsonify({
                'success': True,
                'change': change.to_dict(),
                'message': f'Change #{change.id} marked executed — resource was already deleted'
            })

        change.status = 'failed'
        change.executed_at = utcnow()
        change.execution_result = {'error': str(e)}
        db.session.commit()

        _notify_change(change, 'failed')

        return jsonify({
            'success': False,
            'error': str(e),
            'change': change.to_dict()
        }), 500


@changes_bp.route('/<int:change_id>/rollback', methods=['POST'])
@login_required
@write_required
def rollback_change(change_id):
    """Rollback an executed change using saved rollback data. Each change rolls back once."""
    change = _locked_change_or_404(change_id)

    if change.user_id == current_user.id:
        if not (_can_confirm_own(change, current_user) or user_is_admin(current_user)):
            return jsonify({'error': 'An owner or admin of your organization rolls back this change.'}), 403
    elif not _can_review(change, current_user):
        return jsonify({'error': 'You can\'t roll back this change.'}), 403

    if change.status != 'executed':
        return jsonify({'error': 'Only executed changes can be rolled back'}), 400

    if not change.rollback_data:
        return jsonify({'error': 'No rollback data available'}), 400

    if (change.change_details or {}).get('rolled_back_by'):
        return jsonify({'error': 'This change has already been rolled back'}), 400

    try:
        result = _execute_rollback(change)

        # Create a new change record for the rollback
        rollback_change = InfrastructureChange(
            user_id=current_user.id,
            action_type='rollback',
            resource_type=change.resource_type,
            resource_id=change.resource_id,
            resource_name=change.resource_name,
            cloud_provider=change.cloud_provider,
            title=f'Rollback: {change.title}',
            description=f'Rollback of change #{change.id}',
            change_details={'original_change_id': change.id, 'risk_level': 'medium'},
            status='executed',
            approver_id=current_user.id,
            approval_comment='Rollback approved',
            approved_at=utcnow(),
            executed_at=utcnow(),
            execution_result=result
        )
        db.session.add(rollback_change)
        db.session.flush()
        # Reassign (not mutate) so SQLAlchemy sees the JSON column change.
        change.change_details = {**(change.change_details or {}), 'rolled_back_by': rollback_change.id}
        db.session.commit()

        _notify_change(rollback_change, 'rollback')

        return jsonify({
            'success': True,
            'message': f'Change #{change.id} rolled back',
            'rollback_change': rollback_change.to_dict()
        })

    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


_DELETE_ACTIONS = ('delete', 'terminate', 'delete_security_group')

# _execute_change outcomes where no cloud call changed anything: never "executed".
_NOTHING_DONE = ('no_action', 'skipped')

_GONE_CODES = {
    'InvalidInstanceID.NotFound', 'InvalidGroup.NotFound', 'InvalidGroupId.NotFound',
    'NoSuchBucket', 'DBInstanceNotFound', 'DBInstanceNotFoundFault',
}


def _aws_error_code(e: Exception) -> str:
    response = getattr(e, 'response', None)
    if isinstance(response, dict):
        return (response.get('Error') or {}).get('Code') or ''
    match = re.search(r'An error occurred \(([\w.]+)\)', str(e))
    return match.group(1) if match else ''


def _aws_says_gone(e: Exception) -> bool:
    """True only for AWS's own "this resource doesn't exist" codes.

    Matching the words "not found" also caught unrelated failures (a malformed id, a
    role that couldn't be assumed), which then marked a live resource as deleted.
    """
    return _aws_error_code(e) in _GONE_CODES


def _locked_change_or_404(change_id: int) -> InfrastructureChange:
    """Load a change with a row lock held until the request's next commit (no-op on SQLite)."""
    change = (InfrastructureChange.query.filter_by(id=change_id)
              .populate_existing().with_for_update().first())
    if change is None:
        abort(404)
    return change


def _purge_resource_from_sync(change: InfrastructureChange) -> None:
    """Remove a deleted/terminated resource from the infrastructure sync table.

    Runs in a savepoint: the cloud change has already happened, so a failure here
    must not break the commit that records it (the change would stay 'approved' and
    could be run again).
    """
    from src.agent.core import DevOpsAgent
    try:
        with db.session.begin_nested():
            DevOpsAgent._purge_synced_resource(
                change.user_id, change.resource_type, change.resource_id,
                region=(change.change_details or {}).get('region'))
    except Exception as e:
        logger.warning(f"Failed to purge resource from sync after execute: {e}")


def _resize_ec2(ec2, instance_id: str, instance_type: str) -> None:
    """Stop, change type, start again. A server that was running is running afterwards,
    even when AWS refuses the new type; one that was stopped stays stopped."""
    stopping = ec2.stop_instances(InstanceIds=[instance_id])['StoppingInstances'][0]
    was_running = (stopping.get('PreviousState') or {}).get('Name') != 'stopped'
    try:
        ec2.get_waiter('instance_stopped').wait(InstanceIds=[instance_id])
        ec2.modify_instance_attribute(InstanceId=instance_id, InstanceType={'Value': instance_type})
    except Exception as e:
        if was_running:
            try:
                ec2.start_instances(InstanceIds=[instance_id])
            except Exception as start_error:
                raise RuntimeError(
                    f'Resize failed ({e}) and {instance_id} could not be started again '
                    f'({start_error}). It may be stopped: start it from the AWS console.') from e
        raise
    if was_running:
        ec2.start_instances(InstanceIds=[instance_id])


# The four places an EC2 IpPermission lists its sources, and what identifies one.
_SG_SOURCES = (('IpRanges', 'CidrIp'), ('Ipv6Ranges', 'CidrIpv6'),
               ('PrefixListIds', 'PrefixListId'), ('UserIdGroupPairs', 'GroupId'))


def _single_rules(permissions: list) -> dict:
    """Split IpPermissions into one-source rules, keyed by what makes each distinct.

    AWS groups every source that shares a port into one permission, so passing a whole
    permission to revoke removes all of them, not just the one of interest.
    """
    rules = {}
    for perm in permissions or []:
        base = {k: perm[k] for k in ('IpProtocol', 'FromPort', 'ToPort') if perm.get(k) is not None}
        for field, id_key in _SG_SOURCES:
            for source in perm.get(field) or []:
                key = (base.get('IpProtocol'), base.get('FromPort'), base.get('ToPort'),
                       field, source.get(id_key))
                rules[key] = {**base, field: [source]}
    return rules


def _missing_rules(wanted: list, present: list) -> list:
    have = _single_rules(present)
    return [rule for key, rule in _single_rules(wanted).items() if key not in have]


def _delete_security_group(ec2, group_id: str) -> dict:
    """Delete a group, first removing other groups' rules that point at it.

    Only the rule entries naming this group are removed. If the delete is then refused
    (still attached to something), they are put back.
    """
    removed = []  # (direction, other group id, rules)
    notes = []

    def _restore():
        for direction, other_id, rules in removed:
            try:
                getattr(ec2, f'authorize_security_group_{direction}')(
                    GroupId=other_id, IpPermissions=rules)
            except Exception as e:
                logger.error(f"Could not restore {direction} rules on {other_id}: {e}")

    for page in ec2.get_paginator('describe_security_groups').paginate():
        for sg in page['SecurityGroups']:
            if sg['GroupId'] == group_id:
                continue
            for direction, field in (('ingress', 'IpPermissions'), ('egress', 'IpPermissionsEgress')):
                rules = [rule for key, rule in _single_rules(sg.get(field)).items()
                         if key[3] == 'UserIdGroupPairs' and key[4] == group_id]
                if not rules:
                    continue
                try:
                    getattr(ec2, f'revoke_security_group_{direction}')(
                        GroupId=sg['GroupId'], IpPermissions=rules)
                    removed.append((direction, sg['GroupId'], rules))
                    notes.append(f"{direction} ref removed from {sg['GroupId']} ({sg.get('GroupName', '')})")
                except Exception as e:
                    logger.warning(f"Could not remove {direction} ref from {sg['GroupId']}: {e}")

    try:
        ec2.delete_security_group(GroupId=group_id)
    except Exception as e:
        if not _aws_says_gone(e):
            _restore()
        if _aws_error_code(e) in ('DependencyViolation', 'InvalidGroup.InUse'):
            raise RuntimeError(
                f'Security group {group_id} is still in use by network interfaces '
                f'(ENIs or EC2 instances). Terminate or reassign those resources first.') from e
        raise
    return {'action': 'delete_security_group', 'group_id': group_id, 'status': 'deleted',
            'references_removed': notes}


def _recreate_security_group(ec2, saved: dict) -> dict:
    """Create a deleted group again from its saved rules (AWS gives it a new id)."""
    old_id = saved['group_id']
    if not all(saved.get(k) for k in ('vpc_id', 'group_name', 'group_description')):
        raise ValueError('The saved copy of this security group is incomplete, so it can\'t be recreated')

    new_id = ec2.create_security_group(
        GroupName=saved['group_name'], Description=saved['group_description'],
        VpcId=saved['vpc_id'])['GroupId']

    def _own_id(permissions):
        """A rule that allowed the group itself must name the new id."""
        return [{**perm, 'UserIdGroupPairs': [
            {**pair, 'GroupId': new_id} if pair.get('GroupId') == old_id else pair
            for pair in perm.get('UserIdGroupPairs') or []]} for perm in permissions or []]

    try:
        ingress = _own_id(saved.get('ingress_rules'))
        if ingress:
            ec2.authorize_security_group_ingress(
                GroupId=new_id, IpPermissions=list(_single_rules(ingress).values()))
        # A new group starts with AWS's allow-all outbound rule; keep it only if the
        # original had it.
        egress = _own_id(saved.get('egress_rules'))
        default = ec2.describe_security_groups(
            GroupIds=[new_id])['SecurityGroups'][0].get('IpPermissionsEgress', [])
        to_add, to_drop = _missing_rules(egress, default), _missing_rules(default, egress)
        if to_add:
            ec2.authorize_security_group_egress(GroupId=new_id, IpPermissions=to_add)
        if to_drop:
            ec2.revoke_security_group_egress(GroupId=new_id, IpPermissions=to_drop)
        tags = [t for t in saved.get('tags') or [] if not t['Key'].startswith('aws:')]
        if tags:
            ec2.create_tags(Resources=[new_id], Tags=tags)
    except Exception:
        # Leave no half-built group behind, so the rollback can be tried again.
        try:
            ec2.delete_security_group(GroupId=new_id)
        except Exception as cleanup_error:
            logger.error(f"Could not remove partly restored group {new_id}: {cleanup_error}")
        raise
    return {'action': 'rollback_delete_security_group', 'status': 'recreated', 'group_id': new_id}


def _capture_rollback_data(change: InfrastructureChange) -> dict:
    """Capture current state of the resource before making changes, for rollback."""
    try:
        from services.credential_service import get_user_boto_client

        if change.cloud_provider != 'aws' or not change.resource_id:
            return {'note': 'Rollback data not available for this resource'}

        region = (change.change_details or {}).get('region')

        if change.resource_type == 'ec2':
            ec2 = get_user_boto_client(change.user_id, 'ec2', region)
            response = ec2.describe_instances(InstanceIds=[change.resource_id])
            reservations = response.get('Reservations', [])
            if reservations and reservations[0].get('Instances'):
                instance = reservations[0]['Instances'][0]
                return {
                    'resource_type': 'ec2',
                    'instance_id': change.resource_id,
                    'previous_state': instance['State']['Name'],
                    'instance_type': instance.get('InstanceType'),
                    'tags': instance.get('Tags', [])
                }

        elif change.resource_type == 'rds':
            rds = get_user_boto_client(change.user_id, 'rds', region)
            response = rds.describe_db_instances(DBInstanceIdentifier=change.resource_id)
            instances = response.get('DBInstances', [])
            if instances:
                db_instance = instances[0]
                return {
                    'resource_type': 'rds',
                    'db_identifier': change.resource_id,
                    'instance_class': db_instance.get('DBInstanceClass'),
                    'status': db_instance.get('DBInstanceStatus'),
                    'multi_az': db_instance.get('MultiAZ')
                }

        elif change.resource_type == 'security_group':
            ec2 = get_user_boto_client(change.user_id, 'ec2', region)
            response = ec2.describe_security_groups(GroupIds=[change.resource_id])
            groups = response.get('SecurityGroups', [])
            if groups:
                sg = groups[0]
                return {
                    'resource_type': 'security_group',
                    'group_id': change.resource_id,
                    'group_name': sg.get('GroupName'),
                    'group_description': sg.get('GroupDescription'),
                    'vpc_id': sg.get('VpcId'),
                    'ingress_rules': sg.get('IpPermissions', []),
                    'egress_rules': sg.get('IpPermissionsEgress', []),
                    'tags': sg.get('Tags', [])
                }

    except Exception as e:
        return {'error': f'Failed to capture rollback data: {str(e)}'}

    return {}


def _execute_change(change: InfrastructureChange) -> dict:
    """Execute an approved infrastructure change."""
    from services.credential_service import get_user_boto_client

    if change.cloud_provider != 'aws':
        return {'status': 'skipped', 'reason': 'Only AWS execution is supported'}

    action = change.action_type
    resource_type = change.resource_type
    region = (change.change_details or {}).get('region')

    if resource_type == 'ec2':
        ec2 = get_user_boto_client(change.user_id, 'ec2', region)

        if action == 'stop':
            response = ec2.stop_instances(InstanceIds=[change.resource_id])
            return {'action': 'stop', 'state_change': response['StoppingInstances'][0]['CurrentState']['Name']}

        elif action == 'start':
            response = ec2.start_instances(InstanceIds=[change.resource_id])
            return {'action': 'start', 'state_change': response['StartingInstances'][0]['CurrentState']['Name']}

        elif action == 'terminate':
            response = ec2.terminate_instances(InstanceIds=[change.resource_id])
            return {'action': 'terminate', 'state_change': response['TerminatingInstances'][0]['CurrentState']['Name']}

        elif action == 'resize':
            new_type = (change.change_details or {}).get('new_instance_type')
            if not new_type:
                raise ValueError('new_instance_type required in change_details')

            _resize_ec2(ec2, change.resource_id, new_type)
            return {'action': 'resize', 'new_instance_type': new_type}

    elif resource_type == 'rds':
        rds = get_user_boto_client(change.user_id, 'rds', region)

        if action == 'stop':
            rds.stop_db_instance(DBInstanceIdentifier=change.resource_id)
            return {'action': 'stop', 'status': 'stopping'}

        elif action == 'start':
            rds.start_db_instance(DBInstanceIdentifier=change.resource_id)
            return {'action': 'start', 'status': 'starting'}

        elif action == 'resize':
            new_class = (change.change_details or {}).get('new_instance_class')
            if not new_class:
                raise ValueError('new_instance_class required in change_details')

            rds.modify_db_instance(
                DBInstanceIdentifier=change.resource_id,
                DBInstanceClass=new_class,
                ApplyImmediately=True
            )
            return {'action': 'resize', 'new_instance_class': new_class}

    elif resource_type == 's3':
        s3 = get_user_boto_client(change.user_id, 's3', region)
        bucket = change.resource_id if change.resource_id and change.resource_id != 'N/A' else change.resource_name

        if not bucket:
            raise ValueError('Bucket name required (set resource_id or resource_name)')

        if action == 'delete':
            paginator = s3.get_paginator('list_object_versions')
            objects_deleted = 0
            for page in paginator.paginate(Bucket=bucket):
                delete_batch = []
                for obj in page.get('Versions', []):
                    delete_batch.append({'Key': obj['Key'], 'VersionId': obj['VersionId']})
                for marker in page.get('DeleteMarkers', []):
                    delete_batch.append({'Key': marker['Key'], 'VersionId': marker['VersionId']})
                if delete_batch:
                    s3.delete_objects(Bucket=bucket, Delete={'Objects': delete_batch})
                    objects_deleted += len(delete_batch)

            paginator2 = s3.get_paginator('list_objects_v2')
            for page in paginator2.paginate(Bucket=bucket):
                delete_batch = [{'Key': o['Key']} for o in page.get('Contents', [])]
                if delete_batch:
                    s3.delete_objects(Bucket=bucket, Delete={'Objects': delete_batch})
                    objects_deleted += len(delete_batch)

            s3.delete_bucket(Bucket=bucket)
            return {'action': 'delete', 'bucket': bucket, 'objects_deleted': objects_deleted}

    elif resource_type == 'security_group':
        ec2 = get_user_boto_client(change.user_id, 'ec2', region)

        if action == 'modify_security_group':
            rules_to_revoke = (change.change_details or {}).get('rules_to_revoke', [])
            if not rules_to_revoke:
                return {'action': 'modify_security_group', 'status': 'no_action',
                        'reason': 'This request does not say which rules to remove, so nothing was changed. '
                                  'Ask for the rule change in Chat instead.'}

            revoked_count = 0
            errors = []

            for rule in rules_to_revoke:
                try:
                    revoke_params = {
                        'GroupId': change.resource_id,
                        'IpProtocol': rule.get('protocol', 'tcp'),
                        'FromPort': rule.get('from_port', 0),
                        'ToPort': rule.get('to_port', 0),
                    }
                    if rule.get('cidr'):
                        revoke_params['CidrIp'] = rule['cidr']
                    elif rule.get('source_sg_id'):
                        revoke_params['SourceSecurityGroupId'] = rule['source_sg_id']
                    else:
                        errors.append(f"Rule missing cidr or source_sg_id: {rule}")
                        continue

                    ec2.revoke_security_group_ingress(**revoke_params)
                    revoked_count += 1

                except Exception as e:
                    errors.append(f"Failed to revoke rule {rule}: {str(e)}")

            if revoked_count == 0 and errors:
                raise Exception(f'All rule revocations failed: {errors[0]}')

            result = {'action': 'modify_security_group', 'rules_revoked': revoked_count}
            if errors:
                result['errors'] = errors
            return result

        elif action in ('delete', 'delete_security_group'):
            return _delete_security_group(ec2, change.resource_id)

    return {'status': 'no_action', 'reason': f'Unsupported: {action} on {resource_type}'}


def _execute_rollback(change: InfrastructureChange) -> dict:
    """Rollback a change using saved rollback data."""
    from services.credential_service import get_user_boto_client

    rollback = change.rollback_data
    if not rollback or 'error' in rollback:
        raise ValueError('No valid rollback data')

    resource_type = rollback.get('resource_type')
    region = (change.change_details or {}).get('region')

    if resource_type == 'ec2':
        ec2 = get_user_boto_client(change.user_id, 'ec2', region)
        previous_state = rollback.get('previous_state')

        if change.action_type == 'stop' and previous_state == 'running':
            ec2.start_instances(InstanceIds=[rollback['instance_id']])
            return {'action': 'rollback_start', 'instance_id': rollback['instance_id']}

        elif change.action_type == 'start' and previous_state == 'stopped':
            ec2.stop_instances(InstanceIds=[rollback['instance_id']])
            return {'action': 'rollback_stop', 'instance_id': rollback['instance_id']}

        elif change.action_type == 'resize':
            _resize_ec2(ec2, rollback['instance_id'], rollback['instance_type'])
            return {'action': 'rollback_resize', 'restored_type': rollback['instance_type']}

    elif resource_type == 'security_group':
        ec2 = get_user_boto_client(change.user_id, 'ec2', region)
        group_id = rollback['group_id']

        # Any failure below raises: a returned "failed" result used to be recorded as a
        # completed rollback, which also blocked trying again.
        if change.action_type in ('delete', 'delete_security_group'):
            try:
                ec2.describe_security_groups(GroupIds=[group_id])
            except Exception as e:
                if not _aws_says_gone(e):
                    raise
                return _recreate_security_group(ec2, rollback)
            raise ValueError(f'Security group {group_id} still exists, so there is nothing to restore')

        # Add back only what is missing. This used to remove every current rule first, so
        # a failure on the next call left the group with no inbound rules at all.
        current = ec2.describe_security_groups(GroupIds=[group_id])['SecurityGroups'][0]
        missing = _missing_rules(rollback.get('ingress_rules'), current.get('IpPermissions'))
        if missing:
            ec2.authorize_security_group_ingress(GroupId=group_id, IpPermissions=missing)
        return {'action': 'rollback_security_group', 'group_id': group_id,
                'rules_restored': len(missing)}

    raise ValueError(f'Rollback not supported for resource type: {resource_type}')
