"""Outbound relay connector for the home instance.

The connector keeps a single outbound WebSocket open to the relay service. Phones
send frames whose payload is AES-256-GCM ciphertext; the relay forwards them
opaquely, and this module opens them with the per-device session key issued at
pairing time. Requests are then executed in-process through the ASGI app, so no
inbound port, loopback listener, or public hostname is required.

The relay can see connection metadata (instance id, timing, frame sizes) but not
the method, path, bearer token, or bodies.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import random
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit, urlunsplit

import httpx
import websockets
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy.orm import Session

from app.config import Settings
from app.models import MobileDevice

logger = logging.getLogger("unifi_wifi_tool")

IV_LENGTH = 12
SESSION_KEY_LENGTH = 32
ALLOWED_METHODS = {"GET", "POST", "PATCH", "DELETE", "PUT", "HEAD"}
MAX_REQUEST_BODY = 512 * 1024

_HKDF_SALT = b"unifi-wifi-tool/relay-session/v1"
_HKDF_INFO_AT_REST = b"relay-session-key-at-rest"


def _storage_key(settings: Settings) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_HKDF_SALT,
        info=_HKDF_INFO_AT_REST,
    ).derive(settings.secret_key.encode("utf-8"))


def seal_session_key(key: bytes, settings: Settings) -> str:
    """Encrypt a session key for storage in SQLite."""
    iv = os.urandom(IV_LENGTH)
    ciphertext = AESGCM(_storage_key(settings)).encrypt(iv, key, None)
    return base64.b64encode(iv + ciphertext).decode("ascii")


def open_session_key(sealed: str, settings: Settings) -> bytes:
    blob = base64.b64decode(sealed)
    if len(blob) <= IV_LENGTH:
        raise ValueError("sealed relay key is too short")
    return AESGCM(_storage_key(settings)).decrypt(
        blob[:IV_LENGTH], blob[IV_LENGTH:], None
    )


def new_session_key() -> bytes:
    return os.urandom(SESSION_KEY_LENGTH)


def open_frame(
    db: Session, sealed: bytes, settings: Settings
) -> tuple[dict[str, Any], MobileDevice, bytes] | None:
    """Return ``(payload, device, key)`` for the first device that can open it.

    AES-GCM authentication makes the correct key self-identifying, so the
    connector can try every active paired phone (typically a handful).
    """
    if len(sealed) <= IV_LENGTH:
        return None
    devices = (
        db.query(MobileDevice)
        .filter(
            MobileDevice.revoked_at.is_(None),
            MobileDevice.relay_key_sealed.isnot(None),
        )
        .all()
    )
    for device in devices:
        try:
            key = open_session_key(device.relay_key_sealed or "", settings)
        except (ValueError, InvalidTag):
            continue
        try:
            plaintext = AESGCM(key).decrypt(sealed[:IV_LENGTH], sealed[IV_LENGTH:], None)
        except InvalidTag:
            continue
        try:
            inner = json.loads(plaintext)
        except ValueError:
            return None
        if not isinstance(inner, dict):
            return None
        return inner, device, key
    return None


def seal_response(key: bytes, status: int, body: str) -> str:
    iv = os.urandom(IV_LENGTH)
    plaintext = json.dumps(
        {"status": status, "body": body}, separators=(",", ":")
    ).encode("utf-8")
    sealed = AESGCM(key).encrypt(iv, plaintext, None)
    return base64.b64encode(iv + sealed).decode("ascii")


def agent_url(settings: Settings) -> str:
    parts = urlsplit(settings.relay_url.strip())
    scheme = {"https": "wss", "http": "ws"}.get(parts.scheme, parts.scheme)
    path = parts.path.rstrip("/")
    if not path.endswith("/ws/agent"):
        path = f"{path}/ws/agent"
    query = urlencode({"instance_id": settings.relay_instance_id})
    return urlunsplit((scheme, parts.netloc, path, query, ""))


class RelayTunnel:
    """Maintains the outbound agent connection and executes tunnelled calls."""

    def __init__(self, app: Any, settings: Settings) -> None:
        self._app = app
        self._settings = settings
        self._stop = asyncio.Event()

    async def run(self) -> None:
        backoff = 1.0
        url = agent_url(self._settings)
        logger.info("relay connector starting for instance %s", self._settings.relay_instance_id)
        while not self._stop.is_set():
            try:
                async with websockets.connect(
                    url,
                    additional_headers={
                        "Authorization": f"Bearer {self._settings.relay_instance_token}"
                    },
                    ping_interval=30,
                    ping_timeout=30,
                    max_size=2 * 1024 * 1024,
                ) as socket:
                    logger.info("relay agent connected")
                    backoff = 1.0
                    async for message in socket:
                        await self._handle_message(socket, message)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - reconnect on any transport error
                logger.warning("relay connection failed: %s", exc)

            if self._stop.is_set():
                break
            delay = min(
                backoff * (1 + random.random() * 0.2),
                self._settings.relay_reconnect_max_seconds,
            )
            logger.info("relay reconnect in %.1fs", delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            backoff = min(backoff * 2, self._settings.relay_reconnect_max_seconds)

    def stop(self) -> None:
        self._stop.set()

    async def _handle_message(self, socket: Any, message: str | bytes) -> None:
        try:
            raw = message.decode("utf-8") if isinstance(message, bytes) else message
            frame = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("relay: dropping malformed frame")
            return
        if not isinstance(frame, dict):
            return
        frame_id = frame.get("id")
        payload = frame.get("payload")
        if not isinstance(frame_id, str) or not isinstance(payload, str):
            return
        try:
            sealed = base64.b64decode(payload, validate=True)
        except (ValueError, TypeError):
            await self._reply(socket, {"id": frame_id, "error": "invalid_frame"})
            return

        session = self._session()
        try:
            opened = open_frame(session, sealed, self._settings)
            if opened is None:
                logger.warning("relay: no paired device could open frame %s", frame_id)
                await self._reply(socket, {"id": frame_id, "error": "decrypt_failed"})
                return
            inner, _device, key = opened
            status_code, body = await self._execute(inner)
            await self._reply(
                socket,
                {"id": frame_id, "payload": seal_response(key, status_code, body)},
            )
        finally:
            session.close()

    async def _execute(self, inner: dict[str, Any]) -> tuple[int, str]:
        method = str(inner.get("method", "")).upper()
        path = str(inner.get("path", ""))
        body = inner.get("body")
        token = inner.get("token")
        if method not in ALLOWED_METHODS or not path.startswith("/api/"):
            return 400, json.dumps({"detail": "Unsupported relayed request"})
        decoded_path = unquote(path)
        if ".." in decoded_path or "//" in decoded_path or "\\" in decoded_path:
            return 400, json.dumps({"detail": "Unsupported relayed request"})
        if body is not None and not isinstance(body, str):
            return 400, json.dumps({"detail": "Invalid relayed body"})
        if body is not None and len(body.encode("utf-8")) > MAX_REQUEST_BODY:
            return 413, json.dumps({"detail": "Relayed body is too large"})

        headers = {}
        if isinstance(token, str) and token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"

        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self._app),
                base_url="http://instance.internal",
                timeout=self._settings.relay_request_timeout_seconds,
            ) as client:
                response = await client.request(
                    method,
                    path,
                    content=body.encode("utf-8") if body is not None else None,
                    headers=headers,
                )
        except httpx.TimeoutException:
            return 504, json.dumps({"detail": "Home instance timed out"})
        except Exception:  # noqa: BLE001 - never leak internals to the phone
            logger.exception("relay: in-process request failed")
            return 502, json.dumps({"detail": "Home instance is unavailable"})

        return response.status_code, response.content.decode("utf-8", "replace")

    async def _reply(self, socket: Any, frame: dict[str, Any]) -> None:
        await socket.send(json.dumps(frame, separators=(",", ":")))

    def _session(self) -> Session:
        from app.db import get_session_factory

        return get_session_factory()()


def qr_relay_params(settings: Settings) -> dict[str, str]:
    """Extra QR fields so a phone can reach this instance through the relay."""
    if not (settings.relay_enabled and settings.relay_url and settings.relay_instance_id):
        return {}
    return {
        "relay": settings.relay_url,
        "instance_id": settings.relay_instance_id,
    }
