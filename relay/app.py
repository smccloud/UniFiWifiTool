"""UniFi WiFi Access Manager relay service.

Deploy this behind TLS (wss://). It keeps one outbound-hosted agent connection
per home instance and routes opaque frames between that agent and phones. It
stores nothing at rest and logs no payloads.

Environment:
    RELAY_INSTANCES    JSON object mapping instance id to agent bearer token,
                       e.g. '{"home-abc123":"<64-char random secret>"}'
    RELAY_MAX_FRAME_BYTES  Maximum ciphertext frame size (default 262144).
    RELAY_LOG_LEVEL    Python log level (default INFO).
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from starlette.responses import JSONResponse

from relay.hub import RelayHub

logger = logging.getLogger("unifi_relay")


def _load_instances(raw: str) -> dict[str, str]:
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ValueError("RELAY_INSTANCES must be a JSON object") from exc
    if not isinstance(parsed, dict):
        raise ValueError("RELAY_INSTANCES must be a JSON object")
    instances: dict[str, str] = {}
    for instance_id, token in parsed.items():
        if not isinstance(instance_id, str) or not instance_id.strip():
            raise ValueError("Instance ids must be non-empty strings")
        if not isinstance(token, str) or len(token) < 24:
            raise ValueError(
                f"Token for {instance_id!r} must be at least 24 characters"
            )
        instances[instance_id.strip()] = token
    return instances


def create_app(instance_tokens: dict[str, str] | None = None) -> FastAPI:
    if instance_tokens is None:
        instance_tokens = _load_instances(os.getenv("RELAY_INSTANCES", ""))

    max_frame_bytes = int(os.getenv("RELAY_MAX_FRAME_BYTES", "262144"))
    hub = RelayHub(
        instance_tokens,
        max_frame_chars=int(max_frame_bytes * 4 / 3) + 16,
    )

    app = FastAPI(
        title="UniFi WiFi Access Manager Relay",
        version="0.1.0",
        docs_url=None,
        openapi_url=None,
        redoc_url=None,
    )
    app.state.hub = hub

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"status": "ok", **hub.snapshot()}

    @app.get("/")
    def index() -> JSONResponse:
        return JSONResponse(
            {
                "service": "unifi-wifi-tool-relay",
                "status": "ok",
                **hub.snapshot(),
            }
        )

    @app.websocket("/ws/agent")
    async def agent_socket(websocket: WebSocket) -> None:
        instance_id = (websocket.query_params.get("instance_id") or "").strip()
        if not instance_id or not hub.authenticate(
            instance_id, websocket.headers.get("authorization")
        ):
            # Accept then close so clients see a policy code instead of a 403
            # without context. No payload is ever written.
            await websocket.accept()
            await websocket.close(code=4401, reason="invalid instance credentials")
            return

        await websocket.accept()
        await hub.register_agent(instance_id, websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                await hub.from_agent(instance_id, raw)
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unregister_agent(instance_id, websocket)

    @app.websocket("/ws/client")
    async def client_socket(websocket: WebSocket) -> None:
        instance_id = (websocket.query_params.get("instance_id") or "").strip()
        if not hub.instance_known(instance_id):
            await websocket.accept()
            await websocket.close(code=4404, reason="unknown instance")
            return

        await websocket.accept()
        client = await hub.register_client(instance_id, websocket)
        try:
            while True:
                raw = await websocket.receive_text()
                await hub.from_client(client, raw)
        except WebSocketDisconnect:
            pass
        finally:
            await hub.unregister_client(client)

    return app


logging.basicConfig(
    level=getattr(logging, os.getenv("RELAY_LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)

app = create_app()
