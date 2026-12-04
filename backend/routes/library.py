"""Core library management: membership, invitations, naming and switching.

Archive also registers this blueprint temporarily for older frontend bundles.
Whole-library operations live in library_operations.py. Shared helpers remain
in app.py with the existing late-binding semantics.
"""
from datetime import datetime, timedelta, timezone

from flask import Blueprint

import app

library_bp = Blueprint('library', __name__)


@library_bp.errorhandler(app.library_utils.InviteIndexNotReady)
def invitation_index_unavailable(_error):
    return app.jsonify({'error': 'Library invitations are temporarily unavailable. Please retry shortly.'}), 503


@library_bp.route('/api/library/mine', methods=['GET'])
def library_mine():
    """Libraries the caller belongs to (for the switcher) + the active one."""
    account_id, active_library_id, error = app._require_library_context(require_auth=True)
    if error:
        return error
    if app.library_store is None:
        return app.jsonify({'activeLibraryId': active_library_id, 'libraries': []})
    return app.jsonify({
        'activeLibraryId': active_library_id,
        'libraries': app.library_store.list_user_libraries(account_id),
        'maxMembers': app.library_utils.MAX_LIBRARY_MEMBERS,
        'cleanupInfo': app.library_utils.cleanup_snapshot(app.library_store.get_library(active_library_id) or {}),
        'isPlatformAdmin': app._resolve_user_role(account_id) == 'admin',
        # Members only learn that the library is stopped; the admin's note stays private.
        'suspendedAt': (app._library_suspension(active_library_id) or {}).get('suspendedAt', 0),
    })


@library_bp.route('/api/library/all', methods=['GET'])
def platform_libraries():
    """Platform admin only: every library on this deployment, its owner and
    members. Names and emails only; no access to anyone's photos."""
    _library, error = app._require_admin(require_auth=True)
    if error:
        return error
    if app.library_store is None:
        return app.jsonify({'libraries': []})
    try:
        libraries = app.library_store.platform_overview()
    except Exception:
        app.app.logger.warning('Platform library overview failed', exc_info=True)
        return app.jsonify({'error': 'Could not load libraries. Please retry shortly.'}), 503
    return app.jsonify({'libraries': libraries})


@library_bp.route('/api/library/cost', methods=['GET'])
def library_cost():
    """The owner's view: this month's upper-end cost estimate for the active library."""
    _account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    try:
        return app.jsonify(app._library_cost_estimate(library_id))
    except Exception:
        app.app.logger.warning('Cost estimate failed for %s', library_id, exc_info=True)
        return app.jsonify({'error': 'Could not estimate costs right now. Please retry shortly.'}), 503


@library_bp.route('/api/library/all/<library_id>/cost', methods=['GET'])
def platform_library_cost(library_id: str):
    """Platform admin: the same estimate for any library."""
    _library, error = app._require_admin(require_auth=True)
    if error:
        return error
    if app.library_store is None or not app.library_store.get_library(library_id):
        return app.jsonify({'error': 'Library not found.'}), 404
    try:
        return app.jsonify(app._library_cost_estimate(library_id))
    except Exception:
        app.app.logger.warning('Cost estimate failed for %s', library_id, exc_info=True)
        return app.jsonify({'error': 'Could not estimate costs right now. Please retry shortly.'}), 503


def _platform_target_library(library_id: str):
    """(admin_account_id, library_meta, None) for a platform admin acting on
    another account's library, else (None, None, error_response)."""
    account_id, _active, error = app._require_library_context(require_auth=True)
    if error:
        return None, None, error
    if app._resolve_user_role(account_id) != 'admin':
        return None, None, (app.jsonify({'error': 'Administrator privileges are required.'}), 403)
    meta = app.library_store.get_library(library_id) if app.library_store is not None else None
    if not meta:
        return None, None, (app.jsonify({'error': 'Library not found.'}), 404)
    if app.library_store.is_member(account_id, library_id):
        # Stopping a library you belong to would also lock you out of it.
        return None, None, (app.jsonify({'error': "You can't stop a library you are a member of."}), 409)
    return account_id, meta, None


@library_bp.route('/api/library/all/<library_id>/suspend', methods=['POST'])
def platform_library_suspend(library_id: str):
    """Platform admin: stop a library. Its members keep read-only, preview-size
    access; uploads, downloads, deletes, clean and every edit are refused, and
    its share links show as unavailable, until it is resumed."""
    account_id, meta, error = _platform_target_library(library_id)
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    if not app.library_utils.suspension_snapshot(meta):
        app.library_store.set_suspended(library_id, by_user_id=account_id, reason=str(data.get('reason') or '').strip())
    app._forget_library_suspension(library_id)
    app._sync_share_snapshots_for_suspension(library_id, suspended=True)
    return app.jsonify({'libraryId': library_id, 'suspension': app._library_suspension(library_id, fresh=True)})


@library_bp.route('/api/library/all/<library_id>/resume', methods=['POST'])
def platform_library_resume(library_id: str):
    account_id, meta, error = _platform_target_library(library_id)
    if error:
        return error
    if app.library_utils.suspension_snapshot(meta):
        app.library_store.clear_suspended(library_id, by_user_id=account_id)
    app._forget_library_suspension(library_id)
    app._sync_share_snapshots_for_suspension(library_id, suspended=False)
    return app.jsonify({'libraryId': library_id, 'suspension': None})

@library_bp.route('/api/library/members', methods=['GET'])
def library_members():
    account_id, library_id, error = app._require_library_context(require_auth=True)
    if error:
        return error
    if app.library_store is None:
        return app.jsonify({'members': []})
    meta = app.library_store.get_library(library_id) or {}
    is_owner = app.library_store.is_owner(account_id, library_id)
    body = {
        'libraryId': library_id,
        'name': str(meta.get('name') or ''),
        'ownerUserId': str(meta.get('ownerUserId') or ''),
        'isOwner': is_owner,
        'members': app._member_view(library_id, account_id),
        'maxMembers': app.library_utils.MAX_LIBRARY_MEMBERS,
        'cleanupInfo': app.library_utils.cleanup_snapshot(meta),
    }
    if is_owner:
        # Only the owner (who controls membership) sees outstanding invites.
        body['pendingInvites'] = [
            {
                'inviteId': str(inv.get('RowKey') or ''),
                'email': app.email_utils.masked_recipient(inv.get('emailNorm')),
                'targetType': str(inv.get('targetType') or ''),
                'expiresAt': int(inv.get('expiresAt', 0) or 0),
            }
            for inv in app.library_store.pending_invites(library_id)
        ]
    body['invitationsForYou'] = _received_invites(account_id)
    return app.jsonify(body)


def _received_invites(account_id: str):
    """Join invitations addressed to the caller's own email, from other libraries."""
    email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    out = []
    for inv in app.library_store.invites_for_email(email):
        library_id = str(inv.get('PartitionKey') or '')
        if app.library_store.is_member(account_id, library_id):
            continue
        inviter = app.library_store.get_user(str(inv.get('invitedBy') or '')) or {}
        out.append({
            'inviteId': str(inv.get('RowKey') or ''),
            'libraryId': library_id,
            'libraryName': str((app.library_store.get_library(library_id) or {}).get('name') or ''),
            'invitedBy': str(inviter.get('email') or ''),
            'expiresAt': int(inv.get('expiresAt', 0) or 0),
        })
    return out


def _invite_expiry():
    return datetime.now(timezone.utc) + timedelta(seconds=app.library_utils.INVITE_TTL_SECONDS)


@library_bp.route('/api/library/invite', methods=['POST'])
def library_invite():
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    email = app.library_utils.normalize_email(data.get('email'))
    target_type = 'fresh' if str(data.get('targetType') or 'join') == 'fresh' else 'join'
    if not email or '@' not in email:
        return app.jsonify({'error': 'A valid email address is required.'}), 400
    # Invites are delivered only by email; without it the invitee would never get
    # the link, so refuse up front rather than reserving a seat for a dead invite.
    if not app.email_utils.is_configured():
        return app.jsonify({'error': 'Email delivery is not configured, so invitations cannot be sent.'}), 503
    if target_type == 'join' and not app.library_store.has_capacity(library_id):
        return app.jsonify({'error': f'This library is full (max {app.library_utils.MAX_LIBRARY_MEMBERS}).'}), 409
    if target_type == 'join' and app.library_store.is_member_email(email, library_id):
        return app.jsonify({'error': 'That person is already a member of this library.'}), 409
    if app.library_store.find_pending_invite_for_email(library_id, email):
        return app.jsonify({
            'error': 'An invitation was already sent to that email and is still pending. '
                     'Revoke it in the list below if you want to send a new one.',
        }), 409
    if not app.library_store.invite_send_allowed(library_id):
        return app.jsonify({'error': 'Too many invites sent recently. Please wait and try again.'}), 429

    raw = app.library_store.create_invite(
        library_id=library_id, email=email, target_type=target_type, invited_by=account_id,
    )
    meta = app.library_store.get_library(library_id) or {}
    inviter_email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    base = (app.PUBLIC_APP_BASE_URL or '').rstrip('/')
    invite_url = f'{base}/accept-invite?token={raw}'
    try:
        app.email_utils.send_invite_email(
            email, invite_url,
            library_name=str(meta.get('name') or '') if target_type == 'join' else '',
            inviter=inviter_email,
            member_count=app.library_store.member_count(library_id),
            expires_at=_invite_expiry(),
        )
    except Exception as exc:
        app.app.logger.warning('Invite email failed: %s', exc)
        # The link never went out; free the reserved seat rather than leave a
        # dangling pending invite the owner believes was delivered.
        invite = app.library_store.find_pending_invite_for_email(library_id, email)
        if invite:
            app.library_store.revoke_invite(library_id, str(invite.get('RowKey') or ''))
        return app.jsonify({
            'error': 'The invitation email could not be sent. Please try again.',
        }), 502
    app.library_store.audit(library_id, actor=account_id, action=f'invite:{target_type}', target=email)
    # Uniform response: never reveal whether the email already had an account.
    return app.jsonify({'status': 'sent'})

@library_bp.route('/api/library/invite/resend', methods=['POST'])
def library_invite_resend():
    """Send a pending invite again with a fresh link and a fresh 72 hours. The old link
    stops working only once the new email has gone out, so a failed send changes nothing."""
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    invite_id = str(data.get('inviteId', '') or '').strip()
    if not invite_id:
        return app.jsonify({'error': 'inviteId is required.'}), 400
    old = next((inv for inv in app.library_store.pending_invites(library_id)
                if str(inv.get('RowKey') or '') == invite_id), None)
    if old is None:
        return app.jsonify({'error': 'That invitation is no longer pending.'}), 404
    if not app.email_utils.is_configured():
        return app.jsonify({'error': 'Email delivery is not configured, so invitations cannot be sent.'}), 503
    if not app.library_store.invite_send_allowed(library_id):
        return app.jsonify({'error': 'Too many invites sent recently. Please wait and try again.'}), 429
    email = str(old.get('emailNorm') or '')
    target_type = 'fresh' if str(old.get('targetType') or '') == 'fresh' else 'join'
    raw = app.library_store.create_invite(
        library_id=library_id, email=email, target_type=target_type, invited_by=account_id,
    )
    meta = app.library_store.get_library(library_id) or {}
    inviter_email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    base = (app.PUBLIC_APP_BASE_URL or '').rstrip('/')
    try:
        app.email_utils.send_invite_email(
            email, f'{base}/accept-invite?token={raw}',
            library_name=str(meta.get('name') or '') if target_type == 'join' else '',
            inviter=inviter_email,
            member_count=app.library_store.member_count(library_id),
            expires_at=_invite_expiry(),
        )
    except Exception as exc:
        app.app.logger.warning('Invite email failed: %s', exc)
        fresh = next((inv for inv in app.library_store.pending_invites(library_id)
                      if inv.get('tokenHash') == app.library_utils.hash_invite_token(raw)), None)
        if fresh:
            app.library_store.revoke_invite(library_id, str(fresh.get('RowKey') or ''))
        return app.jsonify({'error': 'The invitation email could not be sent. Please try again.'}), 502
    app.library_store.revoke_invite(library_id, invite_id)
    app.library_store.audit(library_id, actor=account_id, action='invite-resent', target=email)
    return app.jsonify({'status': 'sent'})

@library_bp.route('/api/library/invite/revoke', methods=['POST'])
def library_invite_revoke():
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    invite_id = str(data.get('inviteId', '') or '').strip()
    if not invite_id:
        return app.jsonify({'error': 'inviteId is required.'}), 400
    if not app.library_store.revoke_invite(library_id, invite_id):
        return app.jsonify({'error': 'That invitation is no longer pending.'}), 404
    app.library_store.audit(library_id, actor=account_id, action='invite-revoked', target=invite_id)
    return app.jsonify({'status': 'ok'})

@library_bp.route('/api/library/invitations/accept', methods=['POST'])
def library_invitation_accept():
    """Accept an invitation listed in the signed-in account's own Library and sharing page."""
    account_id, _active, error = app._require_library_context(require_auth=True)
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    library_id = str(data.get('libraryId', '') or '').strip()
    invite_id = str(data.get('inviteId', '') or '').strip()
    email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    invite = app.library_store.get_invite_for_email(library_id, invite_id, email)
    if not invite:
        return app.jsonify({'error': 'This invitation is no longer available.'}), 404
    if app._library_is_suspended(library_id):
        return app._library_suspended_response()
    if not app.library_store.is_member(account_id, library_id):
        if app.library_store.member_count(library_id) >= app.library_utils.MAX_LIBRARY_MEMBERS:
            return app.jsonify({'error': f'This library is now full (max {app.library_utils.MAX_LIBRARY_MEMBERS}).'}), 409
        app.library_store.add_membership(account_id, library_id, is_owner=False)
    app.library_store.mark_invite_accepted(invite)
    app.library_store.audit(library_id, actor=account_id, action='invite-accepted', target=invite.get('emailNorm'))
    app.library_store.set_current_library(account_id, library_id)
    return app.jsonify({'status': 'accepted', 'activeLibraryId': library_id})


@library_bp.route('/api/library/invitations/decline', methods=['POST'])
def library_invitation_decline():
    account_id, _active, error = app._require_library_context(require_auth=True)
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    library_id = str(data.get('libraryId', '') or '').strip()
    invite_id = str(data.get('inviteId', '') or '').strip()
    email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    if not app.library_store.get_invite_for_email(library_id, invite_id, email):
        return app.jsonify({'error': 'This invitation is no longer available.'}), 404
    app.library_store.revoke_invite(library_id, invite_id)
    app.library_store.audit(library_id, actor=account_id, action='invite-declined', target=email)
    return app.jsonify({'status': 'ok'})


def _invite_probe_row() -> str:
    ip = app.request.remote_addr or ''
    return 'invite-throttle:ip:' + app.hashlib.sha256(ip.encode('utf-8')).hexdigest()[:16]


def _invite_probe_blocked():
    """429 once one address has made too many invalid-token lookups. These
    endpoints are unauthenticated, so bad guesses are throttled like logins."""
    if not app.password_auth.login_attempt_allowed(app.config_table_client, _invite_probe_row()):
        return app.jsonify({'error': 'Too many attempts. Please wait and try again.'}), 429
    return None


def _invite_probe_failed():
    app.password_auth.record_login_failure(app.config_table_client, row_key=_invite_probe_row(), free_attempts=10)


@library_bp.route('/api/library/invite/info', methods=['GET'])
def library_invite_info():
    """Public: minimal, non-sensitive details so the accept page can render.

    Reveals only what the recipient already knows (they hold the emailed link):
    the target library name and whether they must set a password (new account).
    """
    blocked = _invite_probe_blocked()
    if blocked:
        return blocked
    token = str(app.request.args.get('token', '') or '')
    invite = app.library_store.get_invite_by_token(token) if app.library_store else None
    if not invite:
        _invite_probe_failed()
        return app.jsonify({'valid': False}), 404
    library_id = str(invite.get('PartitionKey') or '')
    target_type = str(invite.get('targetType') or 'join')
    meta = app.library_store.get_library(library_id) or {}
    email = str(invite.get('emailNorm') or '')
    needs_password = not app.library_store.user_exists_for_email(email) and app.AUTH_MODE == 'password'
    return app.jsonify({
        'valid': True,
        'email': email,
        'targetType': target_type,
        'libraryName': str(meta.get('name') or '') if target_type == 'join' else '',
        'accountExists': app.library_store.user_exists_for_email(email),
        'needsPassword': needs_password,
    })

@library_bp.route('/api/library/invite/accept', methods=['POST'])
def library_invite_accept():
    blocked = _invite_probe_blocked()
    if blocked:
        return blocked
    data = app.request.get_json(silent=True) or {}
    token = str(data.get('token', '') or '')
    invite = app.library_store.get_invite_by_token(token) if app.library_store else None
    if not invite:
        _invite_probe_failed()
        return app.jsonify({'error': 'This invitation is invalid or has expired.'}), 400
    email = app.library_utils.normalize_email(invite.get('emailNorm'))
    target_type = str(invite.get('targetType') or 'join')
    library_id = str(invite.get('PartitionKey') or '')
    if target_type == 'join' and app._library_is_suspended(library_id):
        return app._library_suspended_response()

    existing = app.library_store.get_user_by_email(email)
    if existing is not None:
        # Existing account: require the caller to be signed in AS that account
        # (email binding + explicit consent click). Works in both auth modes.
        account_id, _active, auth_error = app._require_library_context(require_auth=True)
        if auth_error:
            return app.jsonify({'error': f'Please sign in as {email} to accept this invitation.'}), 401
        if app.library_utils.normalize_email((app.library_store.get_user(account_id) or {}).get('email')) != email:
            return app.jsonify({'error': 'This invitation is for a different account.'}), 403
        new_account = False
    else:
        # New account: only self-service in password mode. In Entra mode the
        # invitee must first sign in with Microsoft (which creates the account),
        # then the existing-account branch above applies.
        if app.AUTH_MODE != 'password':
            return app.jsonify({'error': 'Please sign in first, then open this invitation link again.'}), 401
        password = str(data.get('password', '') or '')
        if len(password) < 8:
            return app.jsonify({'error': 'Please choose a password of at least 8 characters.'}), 400
        if len(password) > 256:
            return app.jsonify({'error': 'Please choose a password of at most 256 characters.'}), 400
        account_id = app.library_utils.new_user_id()
        try:
            app.library_store.create_user(email=email, password_hash=app.password_auth.hash_password(password), user_id=account_id, exclusive=True)
        except app.library_utils.EmailAlreadyRegistered:
            return app.jsonify({'error': 'An account for this email was just created. Please sign in and open the link again.'}), 409
        # Only the "start their own library" invite names the library; a joiner's own
        # personal library keeps the email as its name.
        own_name = str(data.get('libraryName', '') or '').strip()[:100] if target_type != 'join' else ''
        app.library_store.ensure_personal_library(account_id, name=own_name or email)
        if target_type == 'join' and not app.library_utils.INVITEE_LIBRARY_ACTIVE:
            # A joiner's own library starts stopped; the platform admin resumes it to activate.
            app.library_store.set_suspended(
                account_id, by_user_id=account_id, reason=app.library_utils.INVITEE_LIBRARY_PAUSED_REASON)
        new_account = True

    if target_type == 'join':
        if not app.library_store.is_member(account_id, library_id):
            # This invitee's own reserved (pending) seat is about to convert into
            # a membership, so gate on accepted members only — using has_capacity
            # here would double-count the pending invite and wrongly reject the
            # member that fills the final slot.
            if app.library_store.member_count(library_id) >= app.library_utils.MAX_LIBRARY_MEMBERS:
                return app.jsonify({'error': f'This library is now full (max {app.library_utils.MAX_LIBRARY_MEMBERS}).'}), 409
            app.library_store.add_membership(account_id, library_id, is_owner=False)
    app.library_store.mark_invite_accepted(invite)
    app.library_store.audit(library_id, actor=account_id, action='invite-accepted', target=email)

    active_library = library_id if target_type == 'join' else account_id
    # Persist it, not just this session's token -- otherwise the very next
    # plain login (no invite link involved) mints a fresh token defaulting
    # back to the account's own library, silently undoing the join.
    app.library_store.set_current_library(account_id, active_library)
    token_out = app._issue_session_for(account_id, library_id=active_library, email=email, mode=app.AUTH_MODE)
    return app.jsonify({
        'status': 'accepted',
        'token': token_out,
        'activeLibraryId': active_library,
        'newAccount': new_account,
        'expiresIn': app.SESSION_TTL_SECONDS,
    })

@library_bp.route('/api/library/switch', methods=['POST'])
def library_switch():
    account_id, _active, error = app._require_library_context(require_auth=True)
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    target = str(data.get('libraryId', '') or '').strip()
    if not target or not app.library_store.is_member(account_id, target):
        return app.jsonify({'error': 'You are not a member of that library.'}), 403
    app.library_store.set_current_library(account_id, target)
    email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    token = app._issue_session_for(account_id, library_id=target, email=email, mode=app.AUTH_MODE)
    return app.jsonify({'token': token, 'activeLibraryId': target, 'expiresIn': app.SESSION_TTL_SECONDS})

@library_bp.route('/api/library/rename', methods=['POST'])
def library_rename():
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    name = str(data.get('name', '') or '').strip()[:100]
    app.library_store.rename_library(library_id, name)
    app.library_store.audit(library_id, actor=account_id, action='rename', target=name)
    return app.jsonify({'status': 'ok', 'name': name})

@library_bp.route('/api/library/verify-password', methods=['POST'])
def library_verify_password():
    """The owner's password check for "Delete everything in this library", run on core so the
    dialog answers at once. Returns a short-lived proof the archive's clean request requires."""
    guard = app._password_mode_guard()
    if guard:
        return guard
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    password = str((app.request.get_json(silent=True) or {}).get('password', '') or '')
    row = f'clean-reauth-throttle:{account_id}'
    if not app.password_auth.login_attempt_allowed(app.config_table_client, row):
        return app.jsonify({'error': 'Too many attempts. Please wait and try again.'}), 429
    stored_hash = str((app.library_store.get_user(account_id) or {}).get('passwordHash') or '')
    if not stored_hash or not app.password_auth.verify_password(password, stored_hash):
        app.password_auth.record_login_failure(app.config_table_client, row_key=row)
        return app.jsonify({'error': 'Incorrect password.'}), 401
    app.password_auth.record_login_success(app.config_table_client, row)
    return app.jsonify({
        'proof': app._library_clean_reauth_proof(account_id, library_id),
        'expiresIn': app.LIBRARY_CLEAN_REAUTH_TTL_SECONDS,
    })

@library_bp.route('/api/library/transfer', methods=['POST'])
def library_transfer():
    """Hand the active library to another member. The caller becomes a plain member and
    gets a new personal library. Password mode needs the proof from /verify-password;
    other modes (no password to check) need the new owner's email typed back."""
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    if library_id == app.password_auth.OWNER_USER_ID:
        return app.jsonify({'error': "This library can't be transferred."}), 400
    data = app.request.get_json(silent=True) or {}
    target = str(data.get('userId', '') or '').strip()
    if not target or target == account_id:
        return app.jsonify({'error': 'Choose another member to hand the library to.'}), 400
    if not app.library_store.is_member(target, library_id):
        return app.jsonify({'error': 'That person is not a member of this library.'}), 404
    if app.AUTH_MODE == 'password':
        if not app._library_clean_reauth_valid(str(data.get('proof', '') or ''), account_id, library_id):
            return app.jsonify({'error': 'Please confirm your password again.'}), 401
    else:
        email = str((app.library_store.get_user(target) or {}).get('email') or '')
        if not email or app.library_utils.normalize_email(data.get('confirmEmail')) != app.library_utils.normalize_email(email):
            return app.jsonify({'error': "Type the new owner's email to confirm."}), 400
    new_library = app.library_store.transfer_ownership(library_id, account_id, target)
    app.library_store.audit(library_id, actor=account_id, action='transfer-ownership', target=target)
    return app.jsonify({'status': 'ok', 'personalLibraryId': new_library})

@library_bp.route('/api/library/members/remove', methods=['POST'])
def library_remove_member():
    account_id, library_id, error = app._require_owner_context()
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    target = str(data.get('userId', '') or '').strip()
    if not target:
        return app.jsonify({'error': 'userId is required.'}), 400
    if target == account_id:
        return app.jsonify({'error': "You can't remove yourself; delete the library instead."}), 400
    if not app.library_store.is_member(target, library_id):
        return app.jsonify({'error': 'That person is not a member of this library.'}), 404
    app.library_store.remove_membership(target, library_id)
    # No token-version bump needed: the per-request membership check makes the
    # removal take effect immediately for this library, without disturbing the
    # removed user's access to their *own* library.
    app.library_store.audit(library_id, actor=account_id, action='remove-member', target=target)
    return app.jsonify({'status': 'ok'})

@library_bp.route('/api/library/leave', methods=['POST'])
def library_leave():
    account_id, _active, error = app._require_library_context(require_auth=True)
    if error:
        return error
    data = app.request.get_json(silent=True) or {}
    target_library = str(data.get('libraryId', '') or '').strip()
    if not target_library:
        return app.jsonify({'error': 'libraryId is required.'}), 400
    if app.library_store.library_owner_id(target_library) == account_id or app.library_store.is_owner(account_id, target_library):
        return app.jsonify({'error': "You can't leave a library you own."}), 400
    if not app.library_store.is_member(account_id, target_library):
        return app.jsonify({'error': 'You are not a member of that library.'}), 404
    app.library_store.remove_membership(account_id, target_library)
    app.library_store.audit(target_library, actor=account_id, action='leave', target=account_id)
    # Drop the caller back into their own library.
    own_library = app.library_store.personal_library_id(account_id)
    app.library_store.set_current_library(account_id, own_library)
    email = str((app.library_store.get_user(account_id) or {}).get('email') or '')
    token = app._issue_session_for(account_id, library_id=own_library, email=email, mode=app.AUTH_MODE)
    return app.jsonify({'status': 'ok', 'token': token, 'activeLibraryId': own_library})
