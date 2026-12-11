from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from relay.app import create_app

TOKENS = {"home-a": "a" * 48, "home-b": "b" * 48}
AUTH = {"Authorization": f"Bearer {TOKENS['home-a']}"}


@pytest.fixture
def app():
    return create_app(TOKENS)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def frame(frame_id: str, payload: str = "cGF5bG9hZA==") -> str:
    return json.dumps({"id": frame_id, "payload": payload})


def test_frame_round_trip(client: TestClient):
    with client.websocket_connect("/ws/agent?instance_id=home-a", headers=AUTH) as agent:
        with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
            phone.send_text(frame("req-1"))
            forwarded = json.loads(agent.receive_text())
            assert forwarded == {"id": "req-1", "payload": "cGF5bG9hZA=="}

            agent.send_text(frame("req-1", "cmVzcG9uc2U="))
            reply = json.loads(phone.receive_text())
            assert reply == {"id": "req-1", "payload": "cmVzcG9uc2U="}


def test_client_gets_error_when_instance_offline(client: TestClient):
    with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
        phone.send_text(frame("req-2"))
        reply = json.loads(phone.receive_text())
        assert reply == {"id": "req-2", "error": "instance_offline"}


def test_pending_requests_fail_when_agent_disconnects(client: TestClient):
    agent = client.websocket_connect("/ws/agent?instance_id=home-a", headers=AUTH)
    with agent:
        with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
            phone.send_text(frame("req-3"))
            assert json.loads(agent.receive_text())["id"] == "req-3"
    with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
        phone.send_text(frame("req-4"))
        assert json.loads(phone.receive_text())["error"] == "instance_offline"


def test_instances_are_isolated(client: TestClient):
    with client.websocket_connect("/ws/agent?instance_id=home-b", headers={
        "Authorization": f"Bearer {TOKENS['home-b']}"
    }):
        with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
            phone.send_text(frame("req-5"))
            assert json.loads(phone.receive_text())["error"] == "instance_offline"


def test_agent_authentication_is_required(client: TestClient):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            "/ws/agent?instance_id=home-a", headers={"Authorization": "Bearer wrong"}
        ) as agent:
            agent.receive_text()
    assert exc.value.code == 4401


def test_unknown_instance_is_rejected(client: TestClient):
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/client?instance_id=nope") as phone:
            phone.receive_text()
    assert exc.value.code == 4404


def test_invalid_and_oversized_frames_are_rejected(client: TestClient, app):
    app.state.hub._max_frame_chars = 64
    with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
        phone.send_text("not json")
        assert json.loads(phone.receive_text())["error"] == "invalid_frame"
        phone.send_text(frame("req-6", "x" * 200))
        assert json.loads(phone.receive_text())["error"] == "frame_too_large"


def test_pending_limit_and_rate_limit(client: TestClient, app):
    app.state.hub._max_pending = 1
    with client.websocket_connect("/ws/agent?instance_id=home-a", headers=AUTH) as agent:
        with client.websocket_connect("/ws/client?instance_id=home-a") as phone:
            phone.send_text(frame("req-7"))
            assert json.loads(agent.receive_text())["id"] == "req-7"
            phone.send_text(frame("req-8"))
            assert json.loads(phone.receive_text())["error"] == "too_many_pending"

            app.state.hub._client_limit = 0
            phone.send_text(frame("req-9"))
            assert json.loads(phone.receive_text())["error"] == "rate_limited"


def test_health_reports_connections(client: TestClient):
    with client.websocket_connect("/ws/agent?instance_id=home-a", headers=AUTH):
        with client.websocket_connect("/ws/client?instance_id=home-a"):
            body = client.get("/healthz").json()
            assert body["status"] == "ok"
            assert body["instances_online"] == 1
            assert body["clients"] == 1
