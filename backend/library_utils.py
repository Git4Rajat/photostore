"""Multi-tenant library membership, accounts, and invites for Photostore.

Introduces ``library_id``, decoupled from ``user_id``:

  * Every user has exactly one personal library (``library_id == user_id``).
  * A "shared library" is simply a personal library that has other members.
  * All photo / face / album data is partitioned by the *active* library id,
    resolved per request from the signed session token.

This module is the single home for the account, library, membership, invite,
and audit tables. It is deliberately storage-agnostic: a :class:`LibraryStore`
is constructed with ``azure.data.tables`` table clients, so there is no global
state and it is easy to unit-test with in-memory fakes (mirroring the design of
``password_auth.py``).

Table layout
------------
users (``photousers``)
    account:      PK=``user``            RK=``user_id``     -> credential + tokenVersion
    email lookup: PK=``email``           RK=``email_norm``  -> {userId}
libraries (``photolibraries``)
    PK=``library`` RK=``library_id`` -> {name, ownerUserId, createdAt}
memberships (``photomemberships``) — stored in both orientations:
    by library:   PK=``lib:``+library_id RK=``user_id``     -> {isOwner, joinedAt}
    by user:      PK=``usr:``+user_id     RK=``library_id``  -> {isOwner, joinedAt}
invites (``photoinvites``)
    invite:       PK=``library_id``       RK=``invite_id``   -> {emailNorm, tokenHash, ...}
    token lookup: PK=``token``            RK=``token_hash``  -> {inviteId, libraryId}
    active lookup:PK=``library_id``       RK=``pending:{expiry:012d}:{invite_id}`` -> {inviteId}
    readiness:    PK=``library_id``       RK=``_pending_index_v1`` -> {version: 1}
    send throttle:PK=``throttle``         RK=``library_id``  -> {lastSentAt, window...}
audit (``photoaudit``)
    PK=``library_id`` RK=``{iso_ts}-{uuid}`` -> {actor, action, target, at}
clean requests (``photolibraryclean``) — a destructive "wipe this library's
content" action, gated behind an emailed, single-use token per required
approver (the owner, plus one other member picked at random if the library is
shared):
    request:      PK=``library_id``       RK=``request_id``  -> {requestedBy,
                   requiredUserIds, confirmedUserIds, status, createdAt, expiresAt}
    token lookup: PK=``token``            RK=``token_hash``  -> {requestId,
                   libraryId, userId}
    send throttle:PK=``throttle``         RK=``library_id``  -> {lastSentAt, window...}
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Dict, List, Optional

from azure.core.exceptions import ResourceExistsError
from azure.data.tables import UpdateMode

# The cap on how many members a single library may have, counting the owner and
# any outstanding (pending) invites. Settled with the product owner.
MAX_LIBRARY_MEMBERS = 15
# An account created by accepting a "join" invite also gets a library of its own.
# It starts stopped (view-only) until the platform admin resumes it; set
# INVITEE_LIBRARY_ACTIVE to create it already active.
INVITEE_LIBRARY_ACTIVE = os.environ.get('INVITEE_LIBRARY_ACTIVE', '').strip().lower() in ('1', 'true', 'yes', 'on')
INVITEE_LIBRARY_PAUSED_REASON = 'Not activated yet'

# Invited accounts / memberships expire if the link is not used within 72h.
INVITE_TTL_SECONDS = 72 * 3600

# Invite-send throttle (mirrors password_auth.reset_email_allowed): a minimum
# interval between sends plus a rolling hourly cap, per library.
_INVITE_MIN_INTERVAL_SECONDS = 30
_INVITE_MAX_PER_HOUR = 30

# A library-clean confirmation request must be acted on quickly: it's a
# destructive action, and a long-lived link sitting in an inbox is a bigger
# risk than the inconvenience of asking the owner to retry.
CLEAN_REQUEST_TTL_SECONDS = 30 * 60

# Clean-request-send throttle (mirrors the invite throttle), per library.
_CLEAN_MIN_INTERVAL_SECONDS = 60
_CLEAN_MAX_PER_HOUR = 5

def _is_not_found_error(exc: Exception) -> bool:
    """True when a table lookup failed because the row does not exist, as opposed
    to a transient/service error. Matches both the real Azure
    ``ResourceNotFoundError`` and the in-memory test fake's ``ResourceNotFound``,
    by type name and message so it needs no azure import."""
    if type(exc).__name__ in ('ResourceNotFoundError', 'ResourceNotFound'):
        return True
    message = str(exc).lower()
    return '404' in message or 'resourcenotfound' in message or 'does not exist' in message or 'not found' in message


# Partition-key namespaces / well-known keys.
_USER_PK = 'user'
_EMAIL_PK = 'email'
_LIBRARY_PK = 'library'
_MEMBER_LIB_PREFIX = 'lib:'
_MEMBER_USR_PREFIX = 'usr:'
_TOKEN_PK = 'token'
_FOR_EMAIL_PK = 'for-email:'   # recipient index: partition per address, one row per join invite
_THROTTLE_PK = 'throttle'
_INVITE_INDEX_MARKER = '_pending_index_v1'
# Per-user password reset (stored in the users table).
_RESET_PK = 'reset'
_RESET_THROTTLE_PK = 'reset-throttle'


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def normalize_email(email: Optional[str]) -> str:
    return str(email or '').strip().lower()


def new_user_id() -> str:
    """Opaque, collision-resistant id for a freshly created account."""
    return 'u' + uuid.uuid4().hex


def new_invite_id() -> str:
    return 'inv' + uuid.uuid4().hex


def new_clean_request_id() -> str:
    return 'clean' + uuid.uuid4().hex


def generate_invite_token() -> str:
    return secrets.token_urlsafe(32)


def hash_invite_token(raw: str) -> str:
    return hashlib.sha256((raw or '').encode('utf-8')).hexdigest()


def _now() -> int:
    return int(time.time())


def _iso_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _as_bool(value) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ('1', 'true', 'yes')


class EmailAlreadyRegistered(RuntimeError):
    """Another account already owns this email's lookup row."""


class InviteIndexNotReady(RuntimeError):
    """Core must not fall back to scanning historical invitation records."""


def cleanup_snapshot(meta: Dict) -> Dict:
    """A point-read snapshot, with no reconciliation or worker interaction."""
    return {
        'lastCleanupStatus': str(meta.get('lastCleanupStatus') or ''),
        'lastCleanupTime': int(meta.get('lastCleanupTime', 0) or 0),
        'lastCleanupPhotosDeleted': int(meta.get('lastCleanupPhotosDeleted', 0) or 0),
        'lastCleanupBlobsDeleted': int(meta.get('lastCleanupBlobsDeleted', 0) or 0),
        'lastCleanupError': str(meta.get('lastCleanupError') or ''),
    }


def suspension_snapshot(meta: Dict) -> Optional[Dict]:
    """The library's Stop state, or None while it runs normally."""
    suspended_at = int(meta.get('suspendedAt', 0) or 0)
    if not suspended_at:
        return None
    return {
        'suspendedAt': suspended_at,
        'suspendedBy': str(meta.get('suspendedBy') or ''),
        'reason': str(meta.get('suspendedReason') or ''),
    }


# How long a replica may reuse an account/membership lookup. Revocation, token
# version bumps, removal and account deletion done on another replica take effect
# here within this many seconds; on the same replica they take effect immediately.
AUTH_CACHE_SECONDS = 3.0

_AUTH_MUTATORS = (
    'create_user', 'set_user_email', 'set_user_password', 'set_current_library', 'delete_user',
    'bump_token_version', 'revoke_session', 'create_library', 'delete_library', 'add_membership',
    'remove_membership', 'delete_all_memberships', 'ensure_personal_library', 'transfer_ownership',
    'consume_reset_token',
)


class LibraryStore:
    """Reads/writes the account, library, membership, invite, and audit tables."""

    # Per-process memo of the per-request auth lookups (see get_user_cached).
    # Class-level so stores built without __init__ (tests) still work; the
    # first use gives each instance its own dict.
    _auth_cache_lock = threading.Lock()

    def __init__(
        self,
        *,
        users_table,
        libraries_table,
        memberships_table,
        invites_table,
        audit_table,
        clean_requests_table=None,
        before_create=None,
        require_invite_index=False,
    ) -> None:
        self.users = users_table
        self.libraries = libraries_table
        self.memberships = memberships_table
        self.invites = invites_table
        self.audit_table = audit_table
        self.clean_requests = clean_requests_table
        self.before_create = before_create
        self.require_invite_index = require_invite_index

    # -- generic table helpers ------------------------------------------------
    @staticmethod
    def _get(table, pk: str, rk: str) -> Optional[Dict]:
        try:
            return dict(table.get_entity(partition_key=pk, row_key=rk))
        except Exception:
            return None

    @staticmethod
    def _get_checked(table, pk: str, rk: str) -> Optional[Dict]:
        """Like _get, but distinguishes an absent row (returns None) from a
        lookup failure (raises). Access/tenancy checks must use this so a
        transient storage error is never mistaken for 'row does not exist' —
        which would wrongly deny a valid member (403) or a live account (401)."""
        try:
            return dict(table.get_entity(partition_key=pk, row_key=rk))
        except Exception as exc:
            if _is_not_found_error(exc):
                return None
            raise

    @staticmethod
    def _query(table, filter_str: str) -> List[Dict]:
        try:
            return [dict(row) for row in table.query_entities(filter_str)]
        except Exception:
            return []

    @staticmethod
    def _delete(table, pk: str, rk: str) -> None:
        try:
            table.delete_entity(partition_key=pk, row_key=rk)
        except Exception:
            pass

    # -- accounts -------------------------------------------------------------
    def get_user(self, user_id: str) -> Optional[Dict]:
        if not user_id:
            return None
        return self._get(self.users, _USER_PK, str(user_id))

    def get_user_checked(self, user_id: str) -> Optional[Dict]:
        """get_user that raises on a lookup failure instead of returning None."""
        if not user_id:
            return None
        return self._get_checked(self.users, _USER_PK, str(user_id))

    def get_membership_checked(self, user_id: str, library_id: str) -> Optional[Dict]:
        """get_membership that raises on a lookup failure instead of returning
        None (which the auth path would read as 'not a member')."""
        if not user_id or not library_id:
            return None
        return self._get_checked(self.memberships, _MEMBER_LIB_PREFIX + str(library_id), str(user_id))

    def _cached_checked(self, key: tuple, loader):
        now = time.monotonic()
        with self._auth_cache_lock:
            cache = self.__dict__.setdefault('_auth_cache', {})
            hit = cache.get(key)
        if hit and now - hit[0] < AUTH_CACHE_SECONDS:
            return dict(hit[1]) if hit[1] is not None else None
        value = loader()  # raises on a storage error: failures are never cached
        with self._auth_cache_lock:
            cache = self.__dict__.setdefault('_auth_cache', {})
            if len(cache) > 20000:
                cache.clear()
            cache[key] = (now, dict(value) if value is not None else None)
        return value

    def get_user_cached(self, user_id: str) -> Optional[Dict]:
        """get_user_checked, memoised for AUTH_CACHE_SECONDS per process. Writes made
        through this store drop the memo at once; a change made by another replica
        (token-version bump, sign-out, account delete) is seen within the TTL."""
        if not user_id:
            return None
        return self._cached_checked(('u', str(user_id)), lambda: self.get_user_checked(user_id))

    def get_membership_cached(self, user_id: str, library_id: str) -> Optional[Dict]:
        """get_membership_checked with the same short memo and invalidation."""
        if not user_id or not library_id:
            return None
        return self._cached_checked(
            ('m', str(user_id), str(library_id)), lambda: self.get_membership_checked(user_id, library_id))

    def invalidate_auth_cache(self) -> None:
        with self._auth_cache_lock:
            self.__dict__.setdefault('_auth_cache', {}).clear()

    def get_user_by_email(self, email: str) -> Optional[Dict]:
        norm = normalize_email(email)
        if not norm:
            return None
        lookup = self._get(self.users, _EMAIL_PK, norm)
        if not lookup:
            return None
        return self.get_user(str(lookup.get('userId') or ''))

    def user_exists_for_email(self, email: str) -> bool:
        return self.get_user_by_email(email) is not None

    def create_user(
        self,
        *,
        email: str,
        password_hash: Optional[str] = None,
        user_id: Optional[str] = None,
        exclusive: bool = False,
    ) -> Dict:
        """Create an account + its email lookup row. Idempotent per user_id.

        ``exclusive=True`` claims the email lookup row atomically and raises
        ``EmailAlreadyRegistered`` if another account already holds it, so two
        concurrent self-service sign-ups for one address can't both succeed.

        The account's personal library id equals its user id. Callers are
        responsible for also creating the library + owner membership (see
        :meth:`ensure_personal_library`).
        """
        uid = str(user_id or new_user_id())
        norm = normalize_email(email)
        now = _now()
        entity = {
            'PartitionKey': _USER_PK,
            'RowKey': uid,
            'email': email or '',
            'emailNorm': norm,
            'tokenVersion': 1,
            'personalLibraryId': uid,
            'createdAt': now,
        }
        if password_hash:
            entity['passwordHash'] = password_hash
        if exclusive and norm:
            try:
                self.users.create_entity({'PartitionKey': _EMAIL_PK, 'RowKey': norm, 'userId': uid})
            except ResourceExistsError:
                raise EmailAlreadyRegistered(norm)
            self.users.upsert_entity(entity)
            return entity
        self.users.upsert_entity(entity)
        if norm:
            self.users.upsert_entity({
                'PartitionKey': _EMAIL_PK,
                'RowKey': norm,
                'userId': uid,
            })
        return entity

    def set_user_email(self, user_id: str, email: str) -> None:
        """Update an account's email and rewrite its email->id lookup row.

        Lets an operator recover login-by-email for an owner that was seeded
        without an email (e.g. OWNER_EMAIL set after the fact)."""
        account = self.get_user(user_id)
        if account is None:
            return
        old_norm = normalize_email(account.get('emailNorm') or account.get('email'))
        new_norm = normalize_email(email)
        account['email'] = email or ''
        account['emailNorm'] = new_norm
        account['PartitionKey'] = _USER_PK
        account['RowKey'] = str(user_id)
        self.users.upsert_entity(account)
        if old_norm and old_norm != new_norm:
            self._delete(self.users, _EMAIL_PK, old_norm)
        if new_norm:
            self.users.upsert_entity({
                'PartitionKey': _EMAIL_PK,
                'RowKey': new_norm,
                'userId': str(user_id),
            })

    def set_user_password(self, user_id: str, password_hash: str) -> None:
        entity = self.get_user(user_id)
        if not entity:
            return
        entity['passwordHash'] = password_hash
        entity['RowKey'] = str(user_id)
        entity['PartitionKey'] = _USER_PK
        self.users.upsert_entity(entity)

    def get_current_library(self, user_id: str) -> str:
        """The library a fresh sign-in should land the account in.

        Falls back to the account's own library if none was ever recorded, or
        if the recorded one is stale (the account left/was removed from it
        since) -- otherwise a removed member's next plain login would 403 on
        every request instead of quietly landing back in their own library.
        """
        account = self.get_user(user_id)
        stored = str((account or {}).get('currentLibraryId') or '').strip()
        if stored and stored != user_id and not self.is_member(user_id, stored):
            stored = ''
        return stored or self.personal_library_id(user_id)

    def personal_library_id(self, user_id: str) -> str:
        """The library an account falls back to as "its own". Normally the
        user id; an account whose original library was handed to someone else
        (see :meth:`transfer_ownership`) points at a replacement instead."""
        account = self.get_user(user_id)
        return str((account or {}).get('personalLibraryId') or '').strip() or str(user_id)

    def set_current_library(self, user_id: str, library_id: str) -> None:
        """Record the library a fresh sign-in should land the account in next
        time, so accepting an invite / switching libraries survives logout
        (session tokens alone don't: a plain re-login mints a brand new one)."""
        entity = self.get_user(user_id)
        if not entity:
            return
        entity['currentLibraryId'] = str(library_id or user_id)
        entity['RowKey'] = str(user_id)
        entity['PartitionKey'] = _USER_PK
        self.users.upsert_entity(entity)

    def delete_user(self, user_id: str) -> None:
        """Delete an account row and its email lookup (account deletion)."""
        account = self.get_user(user_id)
        if account is not None:
            norm = normalize_email(account.get('emailNorm') or account.get('email'))
            if norm:
                self._delete(self.users, _EMAIL_PK, norm)
        self._delete(self.users, _USER_PK, str(user_id))

    def token_version(self, user_id: str) -> int:
        entity = self.get_user(user_id)
        if not entity:
            return 0
        try:
            return int(entity.get('tokenVersion', 1) or 1)
        except (TypeError, ValueError):
            return 1

    def bump_token_version(self, user_id: str) -> int:
        """Invalidate all of a user's existing session tokens. Returns new ver."""
        entity = self.get_user(user_id)
        if not entity:
            return 0
        current = self.token_version(user_id)
        entity['tokenVersion'] = current + 1
        entity['PartitionKey'] = _USER_PK
        entity['RowKey'] = str(user_id)
        self.users.upsert_entity(entity)
        return current + 1

    # -- per-session revocation (explicit sign-out) --------------------------
    _MAX_REVOKED_SESSIONS = 200

    @staticmethod
    def _revoked_sessions(entity: Dict) -> Dict[str, int]:
        import json
        try:
            raw = json.loads(str((entity or {}).get('revokedSessions') or '{}'))
        except (TypeError, ValueError):
            return {}
        return {str(k): int(v) for k, v in raw.items()} if isinstance(raw, dict) else {}

    def session_revoked(self, entity: Dict, jti) -> bool:
        return bool(jti) and str(jti) in self._revoked_sessions(entity)

    def revoke_session(self, user_id: str, jti: str, expires_at: int) -> bool:
        """Record a session id as signed out until its token's natural expiry."""
        import json
        entity = self.get_user(user_id)
        if not entity or not jti:
            return False
        now = int(time.time())
        live = {k: v for k, v in self._revoked_sessions(entity).items() if v > now}
        live[str(jti)] = int(expires_at)
        if len(live) > self._MAX_REVOKED_SESSIONS:
            # Oldest-expiring entries go first; they are the nearest to lapsing.
            live = dict(sorted(live.items(), key=lambda kv: kv[1])[-self._MAX_REVOKED_SESSIONS:])
        entity['revokedSessions'] = json.dumps(live)
        entity['PartitionKey'] = _USER_PK
        entity['RowKey'] = str(user_id)
        self.users.upsert_entity(entity)
        return True

    # -- password reset (per user, single-use, hashed at rest) ----------------
    def create_reset_token(self, user_id: str, *, ttl_seconds: int = 3600) -> str:
        raw = secrets.token_urlsafe(32)
        self.users.upsert_entity({
            'PartitionKey': _RESET_PK,
            'RowKey': hash_invite_token(raw),
            'userId': str(user_id),
            'expiresAt': _now() + int(ttl_seconds),
        })
        return raw

    def consume_reset_token(self, raw: str) -> Optional[str]:
        """Validate + invalidate a reset token. Returns the user_id or None."""
        if not raw:
            return None
        token_hash = hash_invite_token(raw)
        entity = self._get(self.users, _RESET_PK, token_hash)
        # Always delete on any consume attempt so a token can't be brute-forced.
        self._delete(self.users, _RESET_PK, token_hash)
        if not entity:
            return None
        if int(entity.get('expiresAt', 0) or 0) <= _now():
            return None
        return str(entity.get('userId') or '') or None

    def reset_email_allowed(
        self,
        user_id: str,
        *,
        min_interval_seconds: int = 60,
        max_per_hour: int = 5,
    ) -> bool:
        """Throttle reset emails per user (records the send when allowed)."""
        now = _now()
        entity = self._get(self.users, _RESET_THROTTLE_PK, str(user_id)) or {
            'PartitionKey': _RESET_THROTTLE_PK,
            'RowKey': str(user_id),
        }
        last_sent = int(entity.get('lastSentAt', 0) or 0)
        window_start = int(entity.get('windowStart', 0) or 0)
        window_count = int(entity.get('windowCount', 0) or 0)
        if now - last_sent < int(min_interval_seconds):
            return False
        if now - window_start >= 3600:
            window_start = now
            window_count = 0
        if window_count >= int(max_per_hour):
            return False
        entity['lastSentAt'] = now
        entity['windowStart'] = window_start
        entity['windowCount'] = window_count + 1
        try:
            self.users.upsert_entity(entity)
        except Exception:
            return False
        return True

    # -- libraries ------------------------------------------------------------
    def get_library(self, library_id: str) -> Optional[Dict]:
        if not library_id:
            return None
        return self._get(self.libraries, _LIBRARY_PK, str(library_id))

    def list_all_library_ids(self) -> List[str]:
        """Every library RowKey in the system. Single-partition scan
        (all libraries share PartitionKey=``library``) -- cheap even at
        scale. For background jobs that must sweep every library, not just
        one caller's own (see the ipwork stale-processing sweep)."""
        try:
            rows = self.libraries.query_entities(f"PartitionKey eq '{_LIBRARY_PK}'", select=['RowKey'])
            return [str(row.get('RowKey') or '').strip() for row in rows if row.get('RowKey')]
        except Exception:
            return []

    def create_library(self, library_id: str, *, name: str, owner_user_id: str) -> Dict:
        existing = self._get_checked(self.libraries, _LIBRARY_PK, str(library_id))
        if existing:
            return existing
        if self.before_create is not None:
            self.before_create(str(library_id))
        entity = {
            'PartitionKey': _LIBRARY_PK,
            'RowKey': str(library_id),
            'name': name or '',
            'ownerUserId': str(owner_user_id),
            'createdAt': _now(),
        }
        # Only a genuinely new library has no legacy invitations to backfill.
        self.invites.upsert_entity({'PartitionKey': str(library_id),
                                    'RowKey': _INVITE_INDEX_MARKER, 'version': 1})
        self.libraries.upsert_entity(entity)
        return entity

    def rename_library(self, library_id: str, name: str) -> bool:
        entity = self.get_library(library_id)
        if not entity:
            return False
        entity['name'] = name or ''
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        self.libraries.upsert_entity(entity)
        return True

    def set_suspended(self, library_id: str, *, by_user_id: str, reason: str = '') -> bool:
        """Stop a library: members keep read-only, preview-size access until resumed."""
        entity = self.get_library(library_id)
        if not entity:
            return False
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        entity['suspendedAt'] = _now()
        entity['suspendedBy'] = str(by_user_id)
        entity['suspendedReason'] = str(reason or '')[:500]
        self.libraries.upsert_entity(entity)
        self.audit(library_id, actor=by_user_id, action='library_suspended', target=entity['suspendedReason'])
        return True

    def clear_suspended(self, library_id: str, *, by_user_id: str) -> bool:
        entity = self.get_library(library_id)
        if not entity:
            return False
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        for key in ('suspendedAt', 'suspendedBy', 'suspendedReason'):
            entity.pop(key, None)
        # Replace, not merge: a merge would leave the removed fields behind.
        self.libraries.upsert_entity(entity, mode=UpdateMode.REPLACE)
        self.audit(library_id, actor=by_user_id, action='library_resumed')
        return True

    def library_owner_id(self, library_id: str) -> str:
        entity = self.get_library(library_id)
        return str((entity or {}).get('ownerUserId') or '')

    def set_cleanup_in_progress(self, library_id: str, job_id: str) -> None:
        """Mark a library as having a cleanup job in progress."""
        entity = self.get_library(library_id)
        if not entity:
            return
        entity['lastCleanupJobId'] = str(job_id)
        entity['lastCleanupStatus'] = 'in_progress'
        entity['lastCleanupStartTime'] = _now()
        entity['lastCleanupError'] = ''
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        self.libraries.upsert_entity(entity)

    def set_cleanup_completed(self, library_id: str, photos_deleted: int = 0, blobs_deleted: int = 0) -> None:
        """Mark a library's cleanup as completed."""
        entity = self.get_library(library_id)
        if not entity:
            return
        entity['lastCleanupStatus'] = 'completed'
        entity['lastCleanupTime'] = _now()
        entity['lastCleanupPhotosDeleted'] = photos_deleted
        entity['lastCleanupBlobsDeleted'] = blobs_deleted
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        self.libraries.upsert_entity(entity)

    def set_cleanup_failed(self, library_id: str, error: str = '') -> None:
        """Mark a library's cleanup as failed."""
        entity = self.get_library(library_id)
        if not entity:
            return
        entity['lastCleanupStatus'] = 'failed'
        entity['lastCleanupTime'] = _now()
        entity['lastCleanupError'] = str(error)
        entity['PartitionKey'] = _LIBRARY_PK
        entity['RowKey'] = str(library_id)
        self.libraries.upsert_entity(entity)

    def delete_library(self, library_id: str) -> None:
        self._delete(self.libraries, _LIBRARY_PK, str(library_id))

    # -- memberships ----------------------------------------------------------
    def get_membership(self, user_id: str, library_id: str) -> Optional[Dict]:
        if not user_id or not library_id:
            return None
        return self._get(self.memberships, _MEMBER_LIB_PREFIX + str(library_id), str(user_id))

    def is_member(self, user_id: str, library_id: str) -> bool:
        return self.get_membership(user_id, library_id) is not None

    def is_member_email(self, email: str, library_id: str) -> bool:
        account = self.get_user_by_email(email)
        if not account:
            return False
        return self.is_member(str(account.get('RowKey') or ''), library_id)

    def is_owner(self, user_id: str, library_id: str) -> bool:
        membership = self.get_membership(user_id, library_id)
        return bool(membership and _as_bool(membership.get('isOwner')))

    def add_membership(self, user_id: str, library_id: str, *, is_owner: bool = False) -> None:
        joined_at = _now()
        self.memberships.upsert_entity({
            'PartitionKey': _MEMBER_LIB_PREFIX + str(library_id),
            'RowKey': str(user_id),
            'isOwner': bool(is_owner),
            'joinedAt': joined_at,
        })
        self.memberships.upsert_entity({
            'PartitionKey': _MEMBER_USR_PREFIX + str(user_id),
            'RowKey': str(library_id),
            'isOwner': bool(is_owner),
            'joinedAt': joined_at,
        })

    def remove_membership(self, user_id: str, library_id: str) -> None:
        self._delete(self.memberships, _MEMBER_LIB_PREFIX + str(library_id), str(user_id))
        self._delete(self.memberships, _MEMBER_USR_PREFIX + str(user_id), str(library_id))

    def list_library_members(self, library_id: str) -> List[Dict]:
        rows = self._query(self.memberships, f"PartitionKey eq '{_MEMBER_LIB_PREFIX}{library_id}'")
        members = []
        for row in rows:
            members.append({
                'userId': str(row.get('RowKey') or ''),
                'isOwner': _as_bool(row.get('isOwner')),
                'joinedAt': int(row.get('joinedAt', 0) or 0),
            })
        return members

    def member_count(self, library_id: str) -> int:
        return len(self.list_library_members(library_id))

    def list_user_libraries(self, user_id: str) -> List[Dict]:
        """Libraries this user belongs to, joined with library metadata."""
        rows = self._query(self.memberships, f"PartitionKey eq '{_MEMBER_USR_PREFIX}{user_id}'")
        libraries = []
        for row in rows:
            library_id = str(row.get('RowKey') or '')
            meta = self.get_library(library_id) or {}
            libraries.append({
                'libraryId': library_id,
                'name': str(meta.get('name') or ''),
                'ownerUserId': str(meta.get('ownerUserId') or ''),
                'isOwner': _as_bool(row.get('isOwner')),
            })
        return libraries

    def platform_overview(self) -> List[Dict]:
        """Every library with its owner and members, for the platform admin.

        Three scans (libraries, accounts, library-side memberships) instead of
        per-library lookups. Unlike _query, a storage failure raises: an empty
        list here would read as "there are no libraries"."""
        libraries = list(self.libraries.query_entities(f"PartitionKey eq '{_LIBRARY_PK}'"))
        emails = {
            str(row.get('RowKey') or ''): str(row.get('email') or '')
            for row in self.users.query_entities(f"PartitionKey eq '{_USER_PK}'", select=['RowKey', 'email'])
        }
        members: Dict[str, List[Dict]] = {}
        # Library-side rows are 'lib:<id>'; ';' is the character after ':'.
        member_filter = f"PartitionKey ge '{_MEMBER_LIB_PREFIX}' and PartitionKey lt 'lib;'"
        for row in self.memberships.query_entities(member_filter):
            library_id = str(row.get('PartitionKey') or '')[len(_MEMBER_LIB_PREFIX):]
            user_id = str(row.get('RowKey') or '')
            members.setdefault(library_id, []).append({
                'userId': user_id,
                'email': emails.get(user_id, ''),
                'isOwner': _as_bool(row.get('isOwner')),
                'joinedAt': int(row.get('joinedAt', 0) or 0),
            })
        overview = []
        for meta in libraries:
            library_id = str(meta.get('RowKey') or '')
            owner_id = str(meta.get('ownerUserId') or '')
            overview.append({
                'libraryId': library_id,
                'name': str(meta.get('name') or ''),
                'ownerUserId': owner_id,
                'ownerEmail': emails.get(owner_id, ''),
                'createdAt': int(meta.get('createdAt', 0) or 0),
                'members': sorted(members.get(library_id, []), key=lambda m: (not m['isOwner'], m['joinedAt'])),
                'cleanupInfo': cleanup_snapshot(meta),
                'suspension': suspension_snapshot(meta),
            })
        return overview

    def ensure_personal_library(self, user_id: str, *, name: str = '') -> str:
        """Idempotently create a user's own library + owner membership."""
        library_id = self.personal_library_id(user_id)
        meta = self.get_library(library_id)
        if not meta:
            self.create_library(library_id, name=name, owner_user_id=user_id)
        elif str(meta.get('ownerUserId') or '') != str(user_id):
            # Someone else owns it now (an ownership transfer); never re-add an owner row here.
            return library_id
        if not self.get_membership(user_id, library_id):
            self.add_membership(user_id, library_id, is_owner=True)
        return library_id

    def transfer_ownership(self, library_id: str, from_user_id: str, to_user_id: str) -> str:
        """Hand a library to another member and give the previous owner a fresh
        personal library. Every step is idempotent, so a retry after a partial
        failure converges. Returns the previous owner's new personal library id."""
        library_id, from_user_id, to_user_id = str(library_id), str(from_user_id), str(to_user_id)
        meta = self.get_library(library_id) or {}
        account = self.get_user(from_user_id) or {}
        replacement = ''
        if str(meta.get('ownerUserId') or '') == from_user_id:
            replacement = str(account.get('personalLibraryId') or '').strip()
            if not replacement or replacement == library_id:
                replacement = new_user_id()
        else:
            replacement = self.personal_library_id(from_user_id)
        if replacement != library_id:
            self.create_library(replacement, name=str(account.get('email') or 'My Library'), owner_user_id=from_user_id)
            if not self.get_membership(from_user_id, replacement):
                self.add_membership(from_user_id, replacement, is_owner=True)
            account = self.get_user(from_user_id) or {}
            account['personalLibraryId'] = replacement
            if str(account.get('currentLibraryId') or '').strip() in ('', library_id):
                account['currentLibraryId'] = replacement
            account['RowKey'] = from_user_id
            account['PartitionKey'] = _USER_PK
            self.users.upsert_entity(account)
        meta = self.get_library(library_id) or {}
        meta['ownerUserId'] = to_user_id
        meta['PartitionKey'] = _LIBRARY_PK
        meta['RowKey'] = library_id
        self.libraries.upsert_entity(meta)
        joined = lambda uid: int((self.get_membership(uid, library_id) or {}).get('joinedAt', 0) or 0)
        for uid, owner in ((to_user_id, True), (from_user_id, False)):
            joined_at = joined(uid) or _now()
            for pk, rk in ((_MEMBER_LIB_PREFIX + library_id, uid), (_MEMBER_USR_PREFIX + uid, library_id)):
                self.memberships.upsert_entity({'PartitionKey': pk, 'RowKey': rk, 'isOwner': owner, 'joinedAt': joined_at})
        return replacement

    # -- invites --------------------------------------------------------------
    def pending_invites(self, library_id: str, *, target_type: Optional[str] = None) -> List[Dict]:
        now = _now()
        pk = str(library_id).replace("'", "''")
        marker = self._get_checked(self.invites, str(library_id), _INVITE_INDEX_MARKER)
        if marker and marker.get('version') == 1:
            # Table's PK/RK index skips all expired lookup rows and history.
            lookups = self.invites.query_entities(
                f"PartitionKey eq '{pk}' and RowKey ge 'pending:{now + 1:012d}:' and RowKey lt 'pending;'"
            )
            # Canonical point reads also make concurrent backfills safe: an old
            # lookup cannot resurrect an invitation accepted/revoked meanwhile.
            rows = (self._get_checked(self.invites, str(library_id), str(row['inviteId']))
                    for row in lookups if row.get('status', 'pending') == 'pending')
        elif self.require_invite_index:
            raise InviteIndexNotReady(str(library_id))
        else:
            # Archive compatibility only, until explicit migration completes.
            rows = self.invites.query_entities(f"PartitionKey eq '{pk}' and RowKey ge 'inv' and RowKey lt 'inw'")
        pending = []
        for row in rows:
            if not row:
                continue
            if str(row.get('status') or '') != 'pending':
                continue
            if int(row.get('expiresAt', 0) or 0) <= now:
                continue
            if target_type is not None and str(row.get('targetType') or '') != target_type:
                continue
            pending.append(row)
        return pending

    @staticmethod
    def _invite_lookup(invite: Dict) -> Dict:
        return {
            'PartitionKey': str(invite['PartitionKey']),
            'RowKey': f"pending:{int(invite['expiresAt']):012d}:{invite['RowKey']}",
            'inviteId': str(invite['RowKey']),
            'status': str(invite.get('status') or 'pending'),
        }

    def backfill_invite_index(self, library_id: str) -> int:
        """Explicit, retryable archive/offline migration; never call on core reads.

        Deploy dual-writing invite creation to every writer before running this.
        A failure leaves readiness absent; retrying only upserts the same keys.
        """
        pk = str(library_id).replace("'", "''")
        count = 0
        for invite in self.invites.query_entities(
                f"PartitionKey eq '{pk}' and RowKey ge 'inv' and RowKey lt 'inw'"):
            if invite.get('status') == 'pending' and int(invite.get('expiresAt', 0) or 0) > _now():
                self.invites.upsert_entity(self._invite_lookup(invite))
                count += 1
        self.invites.upsert_entity({'PartitionKey': str(library_id),
                                    'RowKey': _INVITE_INDEX_MARKER, 'version': 1})
        return count

    def pending_invite_count(self, library_id: str, *, target_type: Optional[str] = None) -> int:
        return len(self.pending_invites(library_id, target_type=target_type))

    def effective_member_count(self, library_id: str) -> int:
        """Accepted members + outstanding pending *join* invites (both hold a
        slot). "Fresh" invites create the invitee's own library, so they do not
        consume this library's capacity."""
        return self.member_count(library_id) + self.pending_invite_count(library_id, target_type='join')

    def has_capacity(self, library_id: str) -> bool:
        return self.effective_member_count(library_id) < MAX_LIBRARY_MEMBERS

    def find_pending_invite_for_email(self, library_id: str, email: str) -> Optional[Dict]:
        norm = normalize_email(email)
        for row in self.pending_invites(library_id):
            if normalize_email(row.get('emailNorm')) == norm:
                return row
        return None

    def create_invite(
        self,
        *,
        library_id: str,
        email: str,
        target_type: str,
        invited_by: str,
        ttl_seconds: int = INVITE_TTL_SECONDS,
    ) -> str:
        """Create a pending, email-bound, single-use invite. Returns raw token."""
        raw = generate_invite_token()
        token_hash = hash_invite_token(raw)
        invite_id = new_invite_id()
        norm = normalize_email(email)
        expires_at = _now() + int(ttl_seconds)
        invite = {
            'PartitionKey': str(library_id),
            'RowKey': invite_id,
            'emailNorm': norm,
            'tokenHash': token_hash,
            'targetType': 'join' if target_type == 'join' else 'fresh',
            'status': 'pending',
            'invitedBy': str(invited_by),
            'createdAt': _now(),
            'expiresAt': expires_at,
        }
        # Write the token pointer first: if the same-partition transaction
        # fails, this dangling pointer resolves to no canonical invitation and
        # cannot reserve a seat or validate a link. Retrying is safe.
        self.invites.upsert_entity({
            'PartitionKey': _TOKEN_PK,
            'RowKey': token_hash,
            'inviteId': invite_id,
            'libraryId': str(library_id),
        })
        self.invites.submit_transaction([
            ('upsert', invite), ('upsert', self._invite_lookup(invite)),
        ])
        if invite['targetType'] == 'join':
            # Lets the recipient list their invitations without the emailed link.
            self.invites.upsert_entity({
                'PartitionKey': self._for_email_pk(norm), 'RowKey': invite_id, 'libraryId': str(library_id),
            })
        return raw

    @staticmethod
    def _for_email_pk(email_norm: str) -> str:
        return _FOR_EMAIL_PK + hashlib.sha256(str(email_norm).encode('utf-8')).hexdigest()[:32]

    def invites_for_email(self, email: str) -> List[Dict]:
        """Pending, unexpired join invitations addressed to this email, newest first. Stale index
        rows (accepted, revoked, expired) are skipped; the canonical invite row is the truth."""
        norm = normalize_email(email)
        if not norm:
            return []
        now = _now()
        found = []
        for ptr in self._query(self.invites, f"PartitionKey eq '{self._for_email_pk(norm)}'"):
            invite = self._get(self.invites, str(ptr.get('libraryId') or ''), str(ptr.get('RowKey') or ''))
            if (invite and str(invite.get('status') or '') == 'pending'
                    and str(invite.get('targetType') or '') == 'join'
                    and int(invite.get('expiresAt', 0) or 0) > now
                    and normalize_email(invite.get('emailNorm')) == norm):
                found.append(invite)
        return sorted(found, key=lambda row: int(row.get('createdAt', 0) or 0), reverse=True)

    def get_invite_for_email(self, library_id: str, invite_id: str, email: str) -> Optional[Dict]:
        """One pending invite by id, only if it is addressed to ``email``."""
        for invite in self.invites_for_email(email):
            if str(invite.get('PartitionKey')) == str(library_id) and str(invite.get('RowKey')) == str(invite_id):
                return invite
        return None

    def get_invite_by_token(self, raw_token: str) -> Optional[Dict]:
        """Resolve a raw invite token to its invite row if valid & pending."""
        if not raw_token:
            return None
        token_hash = hash_invite_token(raw_token)
        lookup = self._get(self.invites, _TOKEN_PK, token_hash)
        if not lookup:
            return None
        invite = self._get(self.invites, str(lookup.get('libraryId') or ''), str(lookup.get('inviteId') or ''))
        if not invite:
            return None
        if str(invite.get('status') or '') != 'pending':
            return None
        if int(invite.get('expiresAt', 0) or 0) <= _now():
            return None
        if not hmac.compare_digest(str(invite.get('tokenHash') or ''), token_hash):
            return None
        return invite

    def mark_invite_accepted(self, invite: Dict) -> None:
        invite = dict(invite)
        invite['status'] = 'accepted'
        invite['acceptedAt'] = _now()
        self.invites.submit_transaction([
            ('upsert', invite), ('upsert', self._invite_lookup(invite)),
        ])
        self._delete(self.invites, _TOKEN_PK, str(invite.get('tokenHash') or ''))
        self._delete(self.invites, self._for_email_pk(invite.get('emailNorm')), str(invite.get('RowKey') or ''))

    def delete_all_invites(self, library_id: str) -> None:
        """Delete every invite (and its token lookup) for a library."""
        for row in self._query(self.invites, f"PartitionKey eq '{library_id}'"):
            if row.get('tokenHash'):
                self._delete(self.invites, _TOKEN_PK, str(row['tokenHash']))
            self._delete(self.invites, str(library_id), str(row.get('RowKey') or ''))

    def delete_all_memberships(self, library_id: str) -> None:
        """Delete every membership row (both orientations) for a library."""
        for m in self.list_library_members(library_id):
            self.remove_membership(m['userId'], library_id)

    def revoke_invite(self, library_id: str, invite_id: str) -> bool:
        if not str(invite_id).startswith('inv'):
            return False  # Only canonical IDs, never expiry-index/marker rows.
        invite = self._get(self.invites, str(library_id), str(invite_id))
        if not invite or str(invite.get('status') or '') != 'pending':
            return False
        invite['status'] = 'revoked'
        self.invites.submit_transaction([
            ('upsert', invite), ('upsert', self._invite_lookup(invite)),
        ])
        self._delete(self.invites, _TOKEN_PK, str(invite.get('tokenHash') or ''))
        self._delete(self.invites, self._for_email_pk(invite.get('emailNorm')), str(invite_id))
        return True

    def invite_send_allowed(self, library_id: str) -> bool:
        """Rate-limit invite emails per library. Records the send when allowed.

        Mirrors password_auth.reset_email_allowed: fails closed if the throttle
        row cannot be written, so a storage error never enables a flood.
        """
        now = _now()
        entity = self._get(self.invites, _THROTTLE_PK, str(library_id)) or {
            'PartitionKey': _THROTTLE_PK,
            'RowKey': str(library_id),
        }
        last_sent = int(entity.get('lastSentAt', 0) or 0)
        window_start = int(entity.get('windowStart', 0) or 0)
        window_count = int(entity.get('windowCount', 0) or 0)
        if now - last_sent < _INVITE_MIN_INTERVAL_SECONDS:
            return False
        if now - window_start >= 3600:
            window_start = now
            window_count = 0
        if window_count >= _INVITE_MAX_PER_HOUR:
            return False
        entity['lastSentAt'] = now
        entity['windowStart'] = window_start
        entity['windowCount'] = window_count + 1
        try:
            self.invites.upsert_entity(entity)
        except Exception:
            return False
        return True

    # -- library clean (destructive, multi-party-confirmed content wipe) ------
    def get_active_clean_request(self, library_id: str) -> Optional[Dict]:
        """The library's pending, unexpired clean request, if any (one at a time)."""
        if self.clean_requests is None:
            return None
        now = _now()
        for row in self._query(self.clean_requests, f"PartitionKey eq '{library_id}'"):
            if str(row.get('status') or '') != 'pending':
                continue
            if int(row.get('expiresAt', 0) or 0) <= now:
                continue
            return row
        return None

    def create_clean_request(
        self,
        *,
        library_id: str,
        requested_by: str,
        required_user_ids: List[str],
        ttl_seconds: int = CLEAN_REQUEST_TTL_SECONDS,
    ) -> tuple:
        """Create a pending clean request needing every id in required_user_ids
        to confirm via their own emailed, single-use token. Returns
        ``(request_id, {user_id: raw_token})``."""
        request_id = new_clean_request_id()
        expires_at = _now() + int(ttl_seconds)
        tokens_by_user: Dict[str, str] = {}
        token_hashes = []
        for user_id in required_user_ids:
            raw = generate_invite_token()
            token_hash = hash_invite_token(raw)
            token_hashes.append(token_hash)
            tokens_by_user[str(user_id)] = raw
            self.clean_requests.upsert_entity({
                'PartitionKey': _TOKEN_PK,
                'RowKey': token_hash,
                'requestId': request_id,
                'libraryId': str(library_id),
                'userId': str(user_id),
            })
        self.clean_requests.upsert_entity({
            'PartitionKey': str(library_id),
            'RowKey': request_id,
            'requestedBy': str(requested_by),
            'requiredUserIds': ','.join(str(u) for u in required_user_ids),
            'confirmedUserIds': '',
            'tokenHashes': ','.join(token_hashes),
            'status': 'pending',
            'createdAt': _now(),
            'expiresAt': expires_at,
        })
        return request_id, tokens_by_user

    def confirm_clean_token(self, raw_token: str, *, account_id: str, library_id: str) -> tuple:
        """Record one approval; retain its lookup for authenticated status reads.

        Confirmation stays single-use: a recorded approver cannot approve or
        enqueue again, even though reopening their link can still read status.
        """
        status, request = self.get_clean_confirmation(raw_token, account_id=account_id, library_id=library_id)
        if status == 'mismatch':
            return status, None
        if status != 'pending':
            return 'invalid', None
        confirmed = [u for u in str(request.get('confirmedUserIds') or '').split(',') if u]
        confirmed.append(str(account_id))
        request['confirmedUserIds'] = ','.join(confirmed)
        self.clean_requests.upsert_entity(request)
        return 'ok', request

    def get_clean_confirmation(self, raw_token: str, *, account_id: str, library_id: str) -> tuple:
        """Point-read a link's own request, without approving or starting work."""
        if not raw_token or self.clean_requests is None:
            return 'invalid', None
        token_hash = hash_invite_token(raw_token)
        lookup = self._get_checked(self.clean_requests, _TOKEN_PK, token_hash)
        if not lookup:
            return 'invalid', None
        token_library_id = str(lookup.get('libraryId') or '')
        token_user_id = str(lookup.get('userId') or '')
        request_id = str(lookup.get('requestId') or '')
        if token_library_id != str(library_id) or token_user_id != str(account_id):
            return 'mismatch', None

        request = self._get_checked(self.clean_requests, token_library_id, request_id)
        if not request:
            return 'invalid', None
        if request.get('status') == 'started':
            return 'started', request
        if request.get('status') != 'pending':
            return 'invalid', None
        if int(request.get('expiresAt', 0) or 0) <= _now():
            return 'expired', None
        confirmed = str(request.get('confirmedUserIds') or '').split(',')
        return ('confirmed' if token_user_id in confirmed else 'pending'), request

    def mark_clean_request_started(self, library_id: str, request_id: str, job: Dict) -> None:
        """Keep the link-to-job association after approvals have been consumed."""
        request = self._get_checked(self.clean_requests, str(library_id), str(request_id))
        if not request:
            raise RuntimeError('Cleanup confirmation request is unavailable')
        request['status'] = 'started'
        request['jobId'] = str(job.get('jobId') or '')
        request['jobStatus'] = str(job.get('status') or 'unknown')
        self.clean_requests.upsert_entity(request)

    @staticmethod
    def is_clean_request_fully_confirmed(request: Dict) -> bool:
        required = {u for u in str(request.get('requiredUserIds') or '').split(',') if u}
        confirmed = {u for u in str(request.get('confirmedUserIds') or '').split(',') if u}
        return bool(required) and required <= confirmed

    def cancel_clean_request(self, library_id: str, request_id: Optional[str] = None) -> None:
        """Delete the library's active clean request (and any outstanding
        per-approver tokens for it). If ``request_id`` is omitted, cancels
        whatever is currently active."""
        if self.clean_requests is None:
            return
        request = self._get(self.clean_requests, library_id, request_id) if request_id else self.get_active_clean_request(library_id)
        if not request:
            return
        if request.get('tokenHashes'):
            for token_hash in str(request['tokenHashes']).split(','):
                self._delete(self.clean_requests, _TOKEN_PK, token_hash)
        else:
            # Legacy pending requests did not retain their token hashes.
            for row in self._query(self.clean_requests, f"PartitionKey eq '{_TOKEN_PK}'"):
                if str(row.get('requestId') or '') == str(request.get('RowKey') or ''):
                    self._delete(self.clean_requests, _TOKEN_PK, str(row.get('RowKey') or ''))
        self._delete(self.clean_requests, str(library_id), str(request.get('RowKey') or ''))

    def clean_request_send_allowed(self, library_id: str) -> bool:
        """Rate-limit clean-request emails per library. Records the send when
        allowed. Fails closed if the throttle row can't be written."""
        if self.clean_requests is None:
            return False
        now = _now()
        entity = self._get(self.clean_requests, _THROTTLE_PK, str(library_id)) or {
            'PartitionKey': _THROTTLE_PK,
            'RowKey': str(library_id),
        }
        last_sent = int(entity.get('lastSentAt', 0) or 0)
        window_start = int(entity.get('windowStart', 0) or 0)
        window_count = int(entity.get('windowCount', 0) or 0)
        if now - last_sent < _CLEAN_MIN_INTERVAL_SECONDS:
            return False
        if now - window_start >= 3600:
            window_start = now
            window_count = 0
        if window_count >= _CLEAN_MAX_PER_HOUR:
            return False
        entity['lastSentAt'] = now
        entity['windowStart'] = window_start
        entity['windowCount'] = window_count + 1
        try:
            self.clean_requests.upsert_entity(entity)
        except Exception:
            return False
        return True

    # -- audit ----------------------------------------------------------------
    def audit(self, library_id: str, *, actor: str, action: str, target: str = '') -> None:
        try:
            self.audit_table.upsert_entity({
                'PartitionKey': str(library_id),
                'RowKey': f'{_iso_now()}-{uuid.uuid4().hex}',
                'actor': str(actor),
                'action': str(action),
                'target': str(target),
                'at': _iso_now(),
            })
        except Exception:
            # Audit is best-effort; never fail the operation because logging failed.
            pass


def _invalidating(fn):
    import functools

    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        finally:
            self.invalidate_auth_cache()
    return wrapper


for _name in _AUTH_MUTATORS:
    if hasattr(LibraryStore, _name):
        setattr(LibraryStore, _name, _invalidating(getattr(LibraryStore, _name)))
