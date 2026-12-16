"""Mobile pairing and paired-device management.

``POST /api/mobile/pair`` is the only unauthenticated endpoint: it exchanges a
single-use, short-lived secret (shown as a QR code by the Web UI) for a device
token. Listing and revoking paired devices stays on the cookie session so a
stolen phone token cannot mint or restore another device.
"""

from __future__ import annotations

import base64
import re
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from app import __version__, audit, mobile, relay as relay_transport
from app.auth import LoginRateLimiter, csrf_guard, get_current_user, login_key
from app.config import get_settings
from app.db import get_db
from app.deps import get_request_id
from app.models import MobileDevice, User
from app.schemas import (
    MobileDeviceList,
    MobilePairRequest,
    MobilePairResponse,
    MobilePairingResponse,
    mobile_device_out,
)
from app.timeutil import utcnow

router = APIRouter(prefix="/api/mobile", tags=["mobile"])

_limiter: LoginRateLimiter | None = None

_NAME_STRIP_RE = re.compile(r"[\x00-\x1f\x7f]")


def _get_limiter() -> LoginRateLimiter:
    global _limiter
    if _limiter is None:
        settings = get_settings()
        _limiter = LoginRateLimiter(
            max_attempts=settings.login_max_attempts,
            window_seconds=settings.login_window_seconds,
            lockout_seconds=settings.login_lockout_seconds,
        )
    return _limiter


def require_web_admin(
    request: Request, current: User = Depends(get_current_user)
) -> User:
    """Administrator using the Web UI, not a paired phone."""
    if getattr(request.state, "mobile_device", None) is not None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Manage paired devices from the Web UI",
        )
    if current.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator role required",
        )
    return current


def _clean_device_name(raw: str) -> str:
    name = _NAME_STRIP_RE.sub("", raw).strip()
    return name[:64] or "Phone"


@router.post("/pair", response_model=MobilePairResponse)
def pair_device(
    payload: MobilePairRequest,
    request: Request,
    db: Session = Depends(get_db),
):
    limiter = _get_limiter()
    key = login_key(request)
    request_id = get_request_id(request)
    limiter.check(key)

    try:
        owner_id = mobile.consume_pairing_secret(db, payload.pairing_secret)
    except HTTPException:
        limiter.fail(key)
        audit.record(
            db,
            actor="mobile-pairing",
            action="mobile_pair",
            result="failure",
            detail={"reason": "invalid or expired pairing secret"},
            request_id=request_id,
        )
        db.commit()
        raise

    name = _clean_device_name(payload.device_name)
    token, prefix, token_hash = mobile.generate_token()
    # AUTH_DISABLED uses a synthetic user with id 0 that has no row.
    if owner_id == 0:
        owner_id = None

    session_key = relay_transport.new_session_key()

    device = MobileDevice(
        name=name,
        token_hash=token_hash,
        token_prefix=prefix,
        scopes=",".join(mobile.DEFAULT_SCOPES),
        relay_key_sealed=relay_transport.seal_session_key(session_key, get_settings()),
        user_id=owner_id,
        created_at=utcnow(),
    )
    db.add(device)
    db.flush()

    limiter.reset(key)
    audit.record(
        db,
        actor=f"mobile: {name}"[:64],
        user_id=owner_id,
        action="mobile_pair",
        result="success",
        detail={"deviceId": device.id, "tokenPrefix": prefix},
        request_id=request_id,
    )
    db.commit()

    return MobilePairResponse(
        device_id=str(device.id),
        device_token=token,
        token_prefix=prefix,
        relay_session_key=base64.b64encode(session_key).decode("ascii"),
        instance_name=mobile.instance_name(),
        instance_version=__version__,
        paired_at=device.created_at,
        capabilities=mobile.capabilities(),
    )


@router.post(
    "/pairing",
    response_model=MobilePairingResponse,
    dependencies=[Depends(csrf_guard)],
)
def create_pairing_secret(
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_web_admin),
):
    secret, expires_at = mobile.issue_pairing_secret(db, admin.id)
    base = str(request.base_url).rstrip("/")
    qr_params = {"instance": base, "secret": secret}
    qr_params.update(relay_transport.qr_relay_params(get_settings()))
    qr_uri = "unifiwifi://pair?" + urlencode(qr_params)
    audit.record(
        db,
        actor=admin.audit_name,
        user_id=admin.id,
        action="mobile_pairing_created",
        detail={"expiresAt": expires_at.isoformat()},
        request_id=get_request_id(request),
    )
    db.commit()
    return MobilePairingResponse(secret=secret, expires_at=expires_at, qr_uri=qr_uri)


@router.get("/devices", response_model=MobileDeviceList)
def list_paired_devices(
    db: Session = Depends(get_db),
    _admin: User = Depends(require_web_admin),
):
    devices = db.query(MobileDevice).order_by(MobileDevice.created_at.desc()).all()
    return MobileDeviceList(items=[mobile_device_out(device) for device in devices])


@router.delete(
    "/devices/{device_id}",
    response_model=MobileDeviceList,
    dependencies=[Depends(csrf_guard)],
)
def revoke_paired_device(
    device_id: int,
    request: Request,
    db: Session = Depends(get_db),
    admin: User = Depends(require_web_admin),
):
    device = db.get(MobileDevice, device_id)
    if device is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Paired device not found"
        )
    if device.revoked_at is None:
        device.revoked_at = utcnow()
        audit.record(
            db,
            actor=admin.audit_name,
            user_id=admin.id,
            action="mobile_revoke",
            detail={"deviceId": device.id, "tokenPrefix": device.token_prefix},
            request_id=get_request_id(request),
        )
        db.commit()
    devices = db.query(MobileDevice).order_by(MobileDevice.created_at.desc()).all()
    return MobileDeviceList(items=[mobile_device_out(item) for item in devices])
