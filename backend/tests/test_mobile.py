from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app import config, mobile
from app.db import dispose_engine, get_engine, get_session_factory
from app.main import create_app
from app.models import MobileDevice, Setting
from app.timeutil import utcnow

ADMIN = {"username": "admin", "display_name": "Admin", "password": "correct horse battery"}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'test.db'}")
    monkeypatch.setenv("APP_PASSWORD", "")
    monkeypatch.setenv("APP_PASSWORD_HASH", "")
    monkeypatch.setenv("APP_USERNAME", "admin")
    monkeypatch.setenv("AUTH_DISABLED", "false")
    monkeypatch.setenv("SCHEDULER_ENABLED", "false")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-that-is-long-enough-123")
    from app.routes import mobile as mobile_routes

    mobile_routes._limiter = None
    config.get_settings.cache_clear()
    dispose_engine()
    yield config.get_settings()
    dispose_engine()
    config.get_settings.cache_clear()


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app):
    with TestClient(app) as test_client:
        yield test_client


def csrf(client: TestClient) -> str:
    return client.get("/api/setup/status").json()["csrf_token"]


def complete_setup(client: TestClient) -> None:
    response = client.post("/api/setup", json=ADMIN, headers={"X-CSRF-Token": csrf(client)})
    assert response.status_code == 200, response.text


def create_pairing(client: TestClient) -> dict:
    response = client.post(
        "/api/mobile/pairing", headers={"X-CSRF-Token": csrf(client)}
    )
    assert response.status_code == 200, response.text
    return response.json()


def pair(client: TestClient, secret: str, name: str = "Pixel 9"):
    return client.post(
        "/api/mobile/pair", json={"pairing_secret": secret, "device_name": name}
    )


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_pairing_exchange_and_bearer_session(client: TestClient):
    complete_setup(client)
    pairing = create_pairing(client)
    assert pairing["secret"]
    assert pairing["qr_uri"].startswith("unifiwifi://pair?")

    response = pair(client, pairing["secret"])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["device_token"].startswith(mobile.TOKEN_PREFIX)
    assert body["token_prefix"] == body["device_token"][: mobile.TOKEN_PREFIX_LENGTH]
    assert body["device_id"].isdigit()
    assert "read" in body["capabilities"]
    relay_key = base64.b64decode(body["relay_session_key"])
    assert len(relay_key) == 32
    assert body["relay_session_key"] != ""

    # Only the hash is stored; the plaintext token never touches the database.
    with get_engine().connect() as connection:
        row = connection.execute(
            text("SELECT token_hash, token_prefix, name, relay_key_sealed FROM mobile_devices")
        ).one()
    assert row.token_hash == mobile.hash_token(body["device_token"])
    assert row.token_hash != body["device_token"]
    assert row.token_prefix == body["token_prefix"]
    assert row.name == "Pixel 9"
    # The relay session key is sealed at rest; the plaintext is only handed out
    # once, in the pairing response.
    assert row.relay_key_sealed
    assert body["relay_session_key"] not in row.relay_key_sealed

    # The token authenticates read calls without a cookie or CSRF header.
    devices = client.get("/api/devices", headers=bearer(body["device_token"]))
    assert devices.status_code == 200, devices.text

    status = client.get("/api/system/status", headers=bearer(body["device_token"]))
    assert status.status_code == 200, status.text

    audit = client.get("/api/audit", headers=bearer(body["device_token"])).json()
    actions = {(item["action"], item["actor"]) for item in audit["items"]}
    assert ("mobile_pair", "mobile: Pixel 9") in actions

    # The pairing secret is single use.
    replay = pair(client, pairing["secret"], "Second phone")
    assert replay.status_code == 401


def test_paired_devices_listed_and_revoked_from_web_ui(client: TestClient):
    complete_setup(client)
    pairing = create_pairing(client)
    token = pair(client, pairing["secret"], "Shaun's Pixel").json()["device_token"]
    device_id = client.get("/api/mobile/devices").json()["items"][0]["device_id"]

    listing = client.get("/api/mobile/devices").json()["items"]
    assert listing[0]["name"] == "Shaun's Pixel"
    assert listing[0]["active"] is True
    assert listing[0]["token_prefix"] == token[: mobile.TOKEN_PREFIX_LENGTH]

    revoked = client.delete(
        f"/api/mobile/devices/{device_id}", headers={"X-CSRF-Token": csrf(client)}
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["items"][0]["active"] is False

    # The token stops working on the very next request.
    denied = client.get("/api/devices", headers=bearer(token))
    assert denied.status_code == 401

    audit = client.get("/api/audit").json()["items"]
    assert any(item["action"] == "mobile_revoke" for item in audit)


def test_pairing_secret_expires(client: TestClient):
    complete_setup(client)
    pairing = create_pairing(client)
    with get_session_factory()() as session:
        row = session.get(Setting, mobile.PAIRING_EXPIRES_KEY)
        row.value = (utcnow().replace(year=2000)).isoformat()
        session.commit()

    response = pair(client, pairing["secret"])
    assert response.status_code == 401


def test_device_token_scopes_and_web_only_endpoints(client: TestClient):
    complete_setup(client)

    token, prefix, token_hash = mobile.generate_token()
    with get_session_factory()() as session:
        session.add(
            MobileDevice(
                name="Read only",
                token_hash=token_hash,
                token_prefix=prefix,
                scopes="read",
            )
        )
        session.commit()

    headers = bearer(token)
    assert client.get("/api/devices", headers=headers).status_code == 200
    # Mutating access needs the access scope.
    denied = client.patch(
        "/api/devices/1", json={"access_mode": "blocked"}, headers=headers
    )
    assert denied.status_code == 403
    assert "scope" in denied.json()["detail"]

    # Paired devices may not manage users or other phones.
    for path in ("/api/users", "/api/mobile/devices"):
        response = client.get(path, headers=headers)
        assert response.status_code == 403, (path, response.text)

    # A garbage token is rejected and asks for Bearer auth.
    invalid = client.get("/api/devices", headers=bearer("uwm_not-a-real-token"))
    assert invalid.status_code == 401
    assert invalid.headers["WWW-Authenticate"] == "Bearer"
