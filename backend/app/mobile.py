"""Paired mobile devices: token issuance, bearer auth, and scopes.

The Android app (see docs/ANDROID_APP_DESIGN.md) never uses the browser session
cookie. It pairs with a short-lived, single-use secret from the Web UI and then
authenticates every request with ``Authorization: Bearer <device token>``.

Only a SHA-256 hash of the device token is stored. The plaintext token is
returned exactly once, from the pairing exchange, and is never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, Request, status
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import MobileDevice, Setting, User
from app.timeutil import utcnow

TOKEN_BYTES = 32
TOKEN_PREFIX = "uwm_"
TOKEN_PREFIX_LENGTH = 12
TOKEN_HASH_LENGTH = 64

SCOPES = ("read", "access", "discipline", "audit")
DEFAULT_SCOPES = SCOPES

PAIRING_SECRET_BYTES = 32
PAIRING_SECRET_TTL_SECONDS = 5 * 60
PAIRING_HASH_KEY = "mobile.pairing_secret_hash"
PAIRING_EXPIRES_KEY = "mobile.pairing_expires_at"
PAIRING_USER_KEY = "mobile.pairing_user_id"

LAST_SEEN_WRITE_INTERVAL_SECONDS = 60


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def generate_token() -> tuple[str, str, str]:
    """Return ``(token, prefix, token_hash)`` for a new device token."""
    token = f"{TOKEN_PREFIX}{secrets.token_urlsafe(TOKEN_BYTES)}"
    return token, token[:TOKEN_PREFIX_LENGTH], hash_token(token)


def normalise_scopes(scopes: list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    requested = {scope.strip().lower() for scope in (scopes or []) if scope.strip()}
    valid = [scope for scope in SCOPES if scope in requested]
    return tuple(valid)


def scopes_for(device: MobileDevice) -> tuple[str, ...]:
    return normalise_scopes((device.scopes or "").split(","))


def issue_pairing_secret(
    db: Session, user_id: int | None = None
) -> tuple[str, datetime]:
    """Create a new single-use pairing secret and store only its hash."""
    secret = secrets.token_urlsafe(PAIRING_SECRET_BYTES)
    expires_at = utcnow() + timedelta(seconds=PAIRING_SECRET_TTL_SECONDS)
    _set_setting(db, PAIRING_HASH_KEY, hash_token(secret))
    _set_setting(db, PAIRING_EXPIRES_KEY, expires_at.isoformat())
    if user_id:
        _set_setting(db, PAIRING_USER_KEY, str(user_id))
    else:
        _delete_setting(db, PAIRING_USER_KEY)
    return secret, expires_at


def consume_pairing_secret(db: Session, supplied: str) -> int | None:
    """Validate and burn the active pairing secret.

    Returns the user id that created the secret, or raises 401.
    """
    stored_hash = _get_setting(db, PAIRING_HASH_KEY)
    expires_raw = _get_setting(db, PAIRING_EXPIRES_KEY)
    supplied = supplied.strip()
    if not stored_hash or not expires_raw or not supplied:
        raise _pairing_error()

    try:
        expires_at = _parse_expiry(expires_raw)
    except ValueError:
        _clear_pairing(db)
        raise _pairing_error() from None
    if expires_at <= utcnow():
        _clear_pairing(db)
        raise _pairing_error()

    if not hmac.compare_digest(hash_token(supplied), stored_hash):
        raise _pairing_error()

    owner_raw = _get_setting(db, PAIRING_USER_KEY)
    try:
        owner_id = int(owner_raw) if owner_raw else None
    except ValueError:
        owner_id = None

    # Single use: burn the secret before the device row is created.
    _clear_pairing(db)
    return owner_id


def _pairing_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Invalid or expired pairing secret",
    )


def _parse_expiry(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def _get_setting(db: Session, key: str) -> str | None:
    row = db.get(Setting, key)
    return row.value if row is not None else None


def _set_setting(db: Session, key: str, value: str) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=value))
    else:
        row.value = value


def _delete_setting(db: Session, key: str) -> None:
    row = db.get(Setting, key)
    if row is not None:
        db.delete(row)


def _clear_pairing(db: Session) -> None:
    for key in (PAIRING_HASH_KEY, PAIRING_EXPIRES_KEY, PAIRING_USER_KEY):
        _delete_setting(db, key)


@dataclass
class MobilePrincipal:
    """A device-scoped stand-in for ``User``.

    Routes treat it like a logged-in admin (so the audit trail carries a user
    id), but ``audit_name`` marks every action as coming from a paired phone and
    the scope guard limits which routes it may call.
    """

    id: int | None
    username: str
    display_name: str
    role: str = "admin"
    disabled: bool = False
    mobile_device_id: int | None = None
    scopes: tuple[str, ...] = ()

    @property
    def audit_name(self) -> str:
        return f"mobile: {self.display_name}"[:64]


def resolve_bearer(request: Request, db: Session, raw_header: str) -> MobilePrincipal:
    """Authenticate a bearer token and enforce its route scopes."""
    token = raw_header.split(" ", 1)[1].strip() if " " in raw_header else ""
    if not token:
        raise _unauthorized("Missing device token")

    device = (
        db.query(MobileDevice)
        .filter(MobileDevice.token_hash == hash_token(token))
        .one_or_none()
    )
    if device is None or device.revoked_at is not None:
        raise _unauthorized("Invalid or revoked device token")

    owner = db.get(User, device.user_id) if device.user_id else None
    if device.user_id and (owner is None or owner.disabled):
        raise _unauthorized("Invalid or revoked device token")

    now = utcnow()
    if device.last_seen_at is None or (
        now - device.last_seen_at
    ).total_seconds() >= LAST_SEEN_WRITE_INTERVAL_SECONDS:
        device.last_seen_at = now
        db.commit()

    scopes = scopes_for(device)
    required = required_scope(request.method, request.url.path)
    if required is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This endpoint is not available to paired devices",
        )
    if required not in scopes:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Device token lacks the '{required}' scope",
        )

    principal = MobilePrincipal(
        id=device.user_id if device.user_id else None,
        username=str(device.user_id or "mobile"),
        display_name=device.name,
        mobile_device_id=device.id,
        scopes=scopes,
    )
    request.state.mobile_device = device
    request.state.current_user = principal
    return principal


def required_scope(method: str, path: str) -> str | None:
    """Map a request to the scope it needs, or None if phones may not call it.

    Returns ``None`` for endpoints that only the Web UI (cookie session) may
    use, such as user management, setup, and paired-device management itself.
    """
    read = method in {"GET", "HEAD", "OPTIONS"}

    if path.startswith("/api/mobile"):
        return None
    if path.startswith(("/api/users", "/api/setup")):
        return None
    if path.startswith("/api/auth"):
        return "read" if read and path.rstrip("/").endswith("/me") else None
    if path.startswith("/api/system"):
        if read and path.rstrip("/").endswith("/status"):
            return "read"
        if method == "POST" and path.rstrip("/").endswith("/sync"):
            return "access"
        return None
    if path.startswith("/api/audit"):
        return "read" if read else None
    if path.startswith("/api/clients"):
        return "read" if read else None
    if path.startswith("/api/devices"):
        if read:
            return "read"
        if "/discipline" in path:
            return "discipline"
        return "access"
    return None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def capabilities() -> list[str]:
    return list(SCOPES)


def instance_name() -> str:
    return get_settings().app_name
