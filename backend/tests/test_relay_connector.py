from __future__ import annotations

import asyncio
import base64
import json

import pytest
from fastapi import FastAPI, Header

from app import config, relay
from app.db import dispose_engine, get_session_factory
from app.models import MobileDevice
from app.timeutil import utcnow


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'relay.db'}")
    monkeypatch.setenv("SECRET_KEY", "relay-test-secret-key-that-is-long-enough")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    config.get_settings.cache_clear()
    dispose_engine()
    from app.db import init_db

    init_db()
    yield config.get_settings()
    dispose_engine()
    config.get_settings.cache_clear()


def add_device(secret_key: str, name: str = "Pixel") -> bytes:
    key = relay.new_session_key()
    with get_session_factory()() as session:
        session.add(
            MobileDevice(
                name=name,
                token_hash=f"hash-{name}"[:64],
                token_prefix="uwm_test",
                scopes="read",
                relay_key_sealed=relay.seal_session_key(key, config.get_settings()),
            )
        )
        session.commit()
    return key


def test_session_key_sealing_round_trip(settings):
    key = relay.new_session_key()
    sealed = relay.seal_session_key(key, settings)
    assert key not in sealed.encode()
    assert relay.open_session_key(sealed, settings) == key


def test_open_frame_selects_the_matching_device(settings):
    first = add_device(settings.secret_key, "First")
    second = add_device(settings.secret_key, "Second")

    iv = b"\x01" * relay.IV_LENGTH
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    plaintext = b'{"method":"GET","path":"/api/devices","token":"uwm_x"}'
    sealed = iv + AESGCM(second).encrypt(iv, plaintext, None)

    with get_session_factory()() as session:
        opened = relay.open_frame(session, sealed, settings)

    assert opened is not None
    inner, device, key = opened
    assert inner["path"] == "/api/devices"
    assert device.name == "Second"
    assert key == second
    assert key != first


def test_open_frame_rejects_tampering(settings):
    key = add_device(settings.secret_key)
    iv = b"\x02" * relay.IV_LENGTH
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    sealed = bytearray(iv + AESGCM(key).encrypt(iv, b"{}", None))
    sealed[-1] ^= 0xFF

    with get_session_factory()() as session:
        assert relay.open_frame(session, bytes(sealed), settings) is None


def test_agent_url_normalises_scheme_and_path(settings):
    settings.relay_url = "https://relay.example.com/v1/"
    settings.relay_instance_id = "home-a"
    assert (
        relay.agent_url(settings)
        == "wss://relay.example.com/v1/ws/agent?instance_id=home-a"
    )
    settings.relay_url = "wss://relay.example.com/ws/agent"
    assert (
        relay.agent_url(settings)
        == "wss://relay.example.com/ws/agent?instance_id=home-a"
    )


def test_execute_forwards_method_path_and_bearer(settings):
    api = FastAPI()

    @api.get("/api/whoami")
    def whoami(authorization: str = Header(default="")):
        return {"auth": authorization}

    @api.post("/api/echo")
    def echo(payload: dict):
        return {"seen": payload}

    tunnel = relay.RelayTunnel(api, settings)

    status, body = asyncio.run(
        tunnel._execute(
            {"method": "GET", "path": "/api/whoami", "token": "uwm_device_token"}
        )
    )
    assert status == 200
    assert "Bearer uwm_device_token" in body

    status, body = asyncio.run(
        tunnel._execute({"method": "POST", "path": "/api/echo", "body": '{"a": 1}'})
    )
    assert status == 200
    assert '"seen"' in body


def test_handle_message_executes_and_seals_the_reply(settings):
    key = add_device(settings.secret_key)
    api = FastAPI()

    @api.get("/api/whoami")
    def whoami(authorization: str = Header(default="")):
        return {"auth": authorization}

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    inner = json.dumps(
        {"method": "GET", "path": "/api/whoami", "token": "uwm_frame_token"}
    ).encode()
    iv = b"\x03" * relay.IV_LENGTH
    frame = {
        "id": "frame-1",
        "payload": base64.b64encode(iv + AESGCM(key).encrypt(iv, inner, None)).decode(),
    }

    class FakeSocket:
        def __init__(self) -> None:
            self.sent: list[str] = []

        async def send(self, text: str) -> None:
            self.sent.append(text)

    socket = FakeSocket()
    tunnel = relay.RelayTunnel(api, settings)
    asyncio.run(tunnel._handle_message(socket, json.dumps(frame)))

    assert len(socket.sent) == 1
    reply = json.loads(socket.sent[0])
    assert reply["id"] == "frame-1"
    sealed = base64.b64decode(reply["payload"])
    plaintext = json.loads(
        AESGCM(key).decrypt(sealed[: relay.IV_LENGTH], sealed[relay.IV_LENGTH:], None)
    )
    assert plaintext["status"] == 200
    assert "Bearer uwm_frame_token" in plaintext["body"]


@pytest.mark.parametrize(
    "inner",
    [
        {"method": "GET", "path": "/admin"},
        {"method": "TRACE", "path": "/api/devices"},
        {"method": "GET", "path": "/api/../users"},
        {"method": "GET", "path": "/api//users"},
    ],
)
def test_execute_rejects_unexpected_requests(settings, inner):
    tunnel = relay.RelayTunnel(FastAPI(), settings)
    status, _body = asyncio.run(tunnel._execute(inner))
    assert status == 400
