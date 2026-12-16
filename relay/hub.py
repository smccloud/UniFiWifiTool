"""In-memory frame router for the outbound-only relay.

The relay never sees plaintext: every frame payload is opaque AES-GCM
ciphertext produced by the phone and opened only by the home instance. This
module therefore only deals with:

* routing ``{"id", "payload"}`` frames between one client and that instance's
  outbound agent connection,
* enforcing size, concurrency and rate limits,
* reporting delivery failures without inspecting or logging payloads.

State is process-local. Run exactly one relay replica until the routing table
moves to Redis (or sticky connections are guaranteed by the proxy).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket

logger = logging.getLogger("unifi_relay")

FRAME_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
DEFAULT_MAX_FRAME_CHARS = 384 * 1024  # ~256 KiB of ciphertext after base64
MAX_PENDING_PER_CLIENT = 16
CLIENT_FRAMES_PER_MINUTE = 120
AGENT_FRAMES_PER_MINUTE = 600


@dataclass
class _Client:
    client_id: str
    instance_id: str
    websocket: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending: set[str] = field(default_factory=set)
    sent_at: deque[float] = field(default_factory=deque)


@dataclass
class _Instance:
    instance_id: str
    agent: WebSocket | None = None
    agent_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    agent_sent_at: deque[float] = field(default_factory=deque)
    clients: dict[str, _Client] = field(default_factory=dict)
    routes: dict[str, _Client] = field(default_factory=dict)


class RelayHub:
    def __init__(
        self,
        instance_tokens: dict[str, str],
        *,
        max_frame_chars: int = DEFAULT_MAX_FRAME_CHARS,
        max_pending_per_client: int = MAX_PENDING_PER_CLIENT,
        client_frames_per_minute: int = CLIENT_FRAMES_PER_MINUTE,
        agent_frames_per_minute: int = AGENT_FRAMES_PER_MINUTE,
    ) -> None:
        self._tokens = dict(instance_tokens)
        self._max_frame_chars = max_frame_chars
        self._max_pending = max_pending_per_client
        self._client_limit = client_frames_per_minute
        self._agent_limit = agent_frames_per_minute
        self._instances: dict[str, _Instance] = {}
        self._lock = asyncio.Lock()

    # -- authentication ---------------------------------------------------
    def instance_known(self, instance_id: str) -> bool:
        return instance_id in self._tokens

    def authenticate(self, instance_id: str, authorization: str | None) -> bool:
        expected = self._tokens.get(instance_id)
        if not expected or not authorization:
            return False
        scheme, _, supplied = authorization.partition(" ")
        if scheme.lower() != "bearer" or not supplied:
            return False
        return hmac.compare_digest(supplied.strip(), expected)

    # -- connections ------------------------------------------------------
    async def register_agent(self, instance_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            instance = self._instances.setdefault(instance_id, _Instance(instance_id))
            previous = instance.agent
            instance.agent = websocket
            instance.agent_sent_at.clear()
        if previous is not None and previous is not websocket:
            await _safe_close(previous, code=4001, reason="replaced by a newer agent")
        logger.info("agent connected for instance %s", instance_id)

    async def unregister_agent(self, instance_id: str, websocket: WebSocket) -> None:
        async with self._lock:
            instance = self._instances.get(instance_id)
            if instance is None or instance.agent is not websocket:
                return
            instance.agent = None
            routes = instance.routes
            instance.routes = {}
        logger.info("agent disconnected for instance %s", instance_id)
        await self._fail_routes(routes, "instance_offline")

    async def register_client(self, instance_id: str, websocket: WebSocket) -> _Client:
        client = _Client(
            client_id=f"{id(websocket):x}",
            instance_id=instance_id,
            websocket=websocket,
        )
        async with self._lock:
            instance = self._instances.setdefault(instance_id, _Instance(instance_id))
            instance.clients[client.client_id] = client
        logger.info("client connected for instance %s", instance_id)
        return client

    async def unregister_client(self, client: _Client) -> None:
        async with self._lock:
            instance = self._instances.get(client.instance_id)
            if instance is None:
                return
            instance.clients.pop(client.client_id, None)
            for frame_id in list(client.pending):
                instance.routes.pop(frame_id, None)
            client.pending.clear()
        logger.info("client disconnected for instance %s", client.instance_id)

    # -- frame handling ---------------------------------------------------
    async def from_client(self, client: _Client, raw: str) -> None:
        frame_id, payload, error = _parse_frame(raw, self._max_frame_chars)
        if error is not None or frame_id is None:
            await self._send_error(client.websocket, _lock_for_client(client), frame_id, error)
            return
        assert payload is not None

        now = time.monotonic()
        if not _allow(client.sent_at, now, self._client_limit):
            await self._send_error(
                client.websocket, client.send_lock, frame_id, "rate_limited"
            )
            return
        if len(client.pending) >= self._max_pending:
            await self._send_error(
                client.websocket, client.send_lock, frame_id, "too_many_pending"
            )
            return

        async with self._lock:
            instance = self._instances.get(client.instance_id)
            agent = instance.agent if instance else None
            if instance is None or agent is None:
                agent = None
            else:
                instance.routes[frame_id] = client
                client.pending.add(frame_id)
                agent_lock = instance.agent_lock

        if agent is None:
            await self._send_error(
                client.websocket, client.send_lock, frame_id, "instance_offline"
            )
            return

        sent = await _safe_send(agent, agent_lock, _frame_text(frame_id, payload))
        if not sent:
            async with self._lock:
                current = self._instances.get(client.instance_id)
                if current is not None:
                    current.routes.pop(frame_id, None)
                client.pending.discard(frame_id)
            await self._send_error(
                client.websocket, client.send_lock, frame_id, "instance_offline"
            )

    async def from_agent(self, instance_id: str, raw: str) -> None:
        try:
            frame = json.loads(raw)
        except (TypeError, ValueError):
            logger.warning("dropping malformed agent frame for %s", instance_id)
            return
        if not isinstance(frame, dict):
            logger.warning("dropping non-object agent frame for %s", instance_id)
            return

        frame_id = frame.get("id")
        if not isinstance(frame_id, str) or not FRAME_ID_RE.fullmatch(frame_id):
            logger.warning("dropping agent frame with invalid id for %s", instance_id)
            return

        async with self._lock:
            instance = self._instances.get(instance_id)
            if instance is None:
                return
            if not _allow(instance.agent_sent_at, time.monotonic(), self._agent_limit):
                logger.warning("rate limiting agent replies for %s", instance_id)
                return
            client = instance.routes.pop(frame_id, None)
            if client is not None:
                client.pending.discard(frame_id)

        if client is None:
            # Late reply after a client gave up; harmless.
            return

        error = frame.get("error")
        if isinstance(error, str) and "payload" not in frame:
            await self._send_error(client.websocket, client.send_lock, frame_id, error)
            return

        payload = frame.get("payload")
        if not isinstance(payload, str) or len(payload) > self._max_frame_chars:
            await self._send_error(
                client.websocket, client.send_lock, frame_id, "invalid_frame"
            )
            return

        await _safe_send(
            client.websocket, client.send_lock, _frame_text(frame_id, payload)
        )

    async def _fail_routes(self, routes: dict[str, _Client], code: str) -> None:
        for frame_id, client in routes.items():
            client.pending.discard(frame_id)
            await self._send_error(client.websocket, client.send_lock, frame_id, code)

    async def _send_error(
        self,
        websocket: WebSocket,
        lock: asyncio.Lock,
        frame_id: str | None,
        code: str | None,
    ) -> None:
        if code is None:
            return
        body: dict[str, Any] = {"error": code}
        if frame_id:
            body["id"] = frame_id
        await _safe_send(websocket, lock, json.dumps(body, separators=(",", ":")))

    # -- introspection ----------------------------------------------------
    def snapshot(self) -> dict[str, int]:
        return {
            "instances": len(self._instances),
            "instances_online": sum(
                1 for item in self._instances.values() if item.agent is not None
            ),
            "clients": sum(len(item.clients) for item in self._instances.values()),
            "pending": sum(len(item.routes) for item in self._instances.values()),
        }


def _parse_frame(raw: str, max_chars: int) -> tuple[str | None, str | None, str | None]:
    if len(raw) > max_chars:
        return None, None, "frame_too_large"
    try:
        frame = json.loads(raw)
    except (TypeError, ValueError):
        return None, None, "invalid_frame"
    if not isinstance(frame, dict):
        return None, None, "invalid_frame"
    frame_id = frame.get("id")
    if not isinstance(frame_id, str) or not FRAME_ID_RE.fullmatch(frame_id):
        return None, None, "invalid_frame"
    payload = frame.get("payload")
    if not isinstance(payload, str) or not payload:
        return None, frame_id, "invalid_frame"
    if len(payload) > max_chars:
        return None, frame_id, "frame_too_large"
    return frame_id, payload, None


def _frame_text(frame_id: str, payload: str) -> str:
    return json.dumps({"id": frame_id, "payload": payload}, separators=(",", ":"))


def _allow(bucket: deque[float], now: float, limit: int) -> bool:
    while bucket and bucket[0] < now - 60:
        bucket.popleft()
    if len(bucket) >= limit:
        return False
    bucket.append(now)
    return True


def _lock_for_client(client: _Client) -> asyncio.Lock:
    return client.send_lock


async def _safe_send(websocket: WebSocket, lock: asyncio.Lock, text: str) -> bool:
    try:
        async with lock:
            await websocket.send_text(text)
        return True
    except Exception:  # noqa: BLE001 - peer went away; caller reports offline
        return False


async def _safe_close(websocket: WebSocket, code: int, reason: str) -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:  # noqa: BLE001 - already closed
        pass
