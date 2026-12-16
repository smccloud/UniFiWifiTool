# UniFi WiFi Access Manager relay

A small outbound-only relay so the Android app can reach a home instance that
keeps **zero inbound ports open**. The home instance dials *out* to the relay and
holds a WebSocket open; phones dial the relay too, and the relay forwards opaque
frames between them.

Status: first working slice (issue #10). See "Limitations" before exposing it.

## Threat model

- The phone and home instance share a per-device AES-256-GCM session key issued
  during pairing. Every frame payload is sealed with it.
- The relay can see: instance id, connection timing, frame ids, frame sizes.
  It cannot see: HTTP method, path, headers, bearer token, request/response
  bodies, device names, MAC addresses, or SSIDs.
- The relay stores nothing at rest. It logs only connection lifecycle,
  instance ids, and error codes - never payloads.
- Agent connections authenticate with a per-instance bearer token
  (`RELAY_INSTANCES`). A stolen agent token lets an attacker occupy the
  instance's agent slot, but not decrypt past or future phone frames.

## Quick start

```bash
cd relay
docker compose up -d --build
```

Put it behind TLS before use; phones must connect over `wss://`. Example Caddy
site:

```caddyfile
relay.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Generate credentials (run twice: one id, one token):

```bash
python -c "import secrets; print('home-' + secrets.token_hex(6))"
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

Configure the relay:

```yaml
environment:
  RELAY_INSTANCES: '{"home-abc123":"<token>"}'
```

Configure the home instance (`.env`):

```dotenv
RELAY_ENABLED=true
RELAY_URL=wss://relay.example.com
RELAY_INSTANCE_ID=home-abc123
RELAY_INSTANCE_TOKEN=<token>
```

The instance connects out on startup and reconnects with exponential backoff.
Nothing new listens on the home network.

## Protocol (v1)

| Endpoint | Purpose |
| :--- | :--- |
| `GET /healthz` | Liveness and connection counts |
| `WS /ws/agent?instance_id=…` | Home instance connector; requires `Authorization: Bearer <instance token>` |
| `WS /ws/client?instance_id=…` | Phone tunnel |

Client → relay → agent:

```json
{"id":"req-1","payload":"<base64(iv||AES-GCM ciphertext)>"}
```

Agent → relay → the originating client:

```json
{"id":"req-1","payload":"<base64(iv||AES-GCM ciphertext)>"}
```

Relay-generated failures are unsealed and carry no payload:

```json
{"id":"req-1","error":"instance_offline"}
```

Error codes: `instance_offline`, `rate_limited`, `too_many_pending`,
`frame_too_large`, `invalid_frame`.

Inside the sealed payload the instance expects the Android app's
`RelayPayloadRequest` shape:

```json
{"method":"GET","path":"/api/devices","body":null,"token":"uwm_…"}
```

and seals back `{"status":200,"body":"…"}`. The connector executes these calls
in-process through the ASGI app (no loopback listener) and only allows
`/api/` paths with normal HTTP methods.

## Limits

- 256 KiB per frame (configurable with `RELAY_MAX_FRAME_BYTES`).
- 16 in-flight frames per phone; 120 client frames/minute; 600 agent replies/minute.
- One agent connection per instance; a new agent replaces the old one (code 4001).
- Pending requests fail immediately if the instance disconnects.

## Data stored on the home instance

Pairing issues a random 32-byte relay session key and returns it once. The
instance stores it sealed with AES-256-GCM under a key derived from `SECRET_KEY`;
only ciphertext reaches SQLite. Rotating `SECRET_KEY` makes existing relay keys
unreadable, so paired phones must pair again for relay access.

## Limitations (tracked in issue #10)

- **Pair over LAN first.** The QR pairing exchange still needs a path to the
  instance, because the phone has no session key until it has paired. Pairing
  entirely through the relay needs a secret-derived bootstrap key and is the
  next step.
- **No relay-side client auth yet.** Phones are accepted by instance id and
  rate-limited by connection; the real authorisation happens end-to-end via the
  bearer token inside the sealed payload. Per-device relay credentials are next.
- **Single replica.** Routing state is in memory. Scale vertically or add Redis
  with sticky sessions before running more than one relay instance.
- **No push notifications or wake-on-LAN.** Offline instances report
  `instance_offline`; the phone shows cached state.
- The Android app still needs the final pairing UI and an instance-id setting;
  today the tunnel URL must include `?instance_id=…`.

## Tests

```bash
python -m pytest relay/tests -q            # relay routing and limits
cd ../backend && python -m pytest tests/test_relay_connector.py -q
```

## Files

```
relay/
  app.py            FastAPI app and WebSocket endpoints
  hub.py            In-memory routing, limits, error frames
  Dockerfile        Non-root image (uvicorn)
  docker-compose.yml
  tests/
```
