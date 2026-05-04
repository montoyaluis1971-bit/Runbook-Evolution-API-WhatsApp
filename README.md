# Evolution API v2.x — WhatsApp Integration Runbook

> A practical guide to integrating **Evolution API v2.x** with WhatsApp in production.  
> Distilled from real debugging experience — covers correct setup, common failures, webhook architecture, and reconnection patterns.

---

## Table of Contents

1. [Choosing the Right Docker Image](#1-choosing-the-right-docker-image)
2. [EasyPanel Setup](#2-easypanel-setup)
3. [Environment Variables](#3-environment-variables)
4. [How QR Code Delivery Works](#4-how-qr-code-delivery-works)
5. [Webhook Configuration](#5-webhook-configuration)
6. [Handling Webhook Events](#6-handling-webhook-events)
7. [Reconnecting WhatsApp](#7-reconnecting-whatsapp)
8. [PostgreSQL Schema Separation](#8-postgresql-schema-separation)
9. [Troubleshooting](#9-troubleshooting)

---

## 1. Choosing the Right Docker Image

Use **`evoapicloud/evolution-api:v2.3.7`** (or later).

| Image | Version | Baileys | Database | Status |
|-------|---------|---------|----------|--------|
| `atendai/evolution-api:v1.8.x` | 1.8.x | 5.x | **MongoDB only** | ❌ Wrong stack |
| `atendai/evolution-api:v2.2.3` | 2.2.3 | 6.x | PostgreSQL | ❌ Baileys v6.x fails WA handshake |
| `evoapicloud/evolution-api:v2.3.7` | 2.3.7 | 7.0.0-rc.9 | PostgreSQL | ✅ Works |

### Why Baileys v6.x fails

Baileys v6.x cannot complete the noise protocol handshake required by WhatsApp Multi-Device (known issue, 2024–2025).

**Symptoms:**
- Evolution logs are completely empty after calling `/instance/connect`
- Instance stays in `connecting` state indefinitely (60+ seconds, no progress)
- `/instance/connect/{name}` returns `{"count": 0}` — no QR
- No `QRCODE_UPDATED` webhook event ever fires

The fix is to use `evoapicloud/evolution-api:v2.3.7`, which ships Baileys 7.0.0-rc.9.

---

## 2. EasyPanel Setup

> **Critical**: Use **Docker Image** mode — do NOT use GitHub source.

Using GitHub source with Evolution API causes an immediate crash loop:
```
/bin/sh: /bin/bash: not found
```
The base image uses `/bin/sh` but the Dockerfile entrypoint requires bash.

**Correct setup:**
1. In EasyPanel, create a new service
2. Source type → **Docker Image**
3. Image → `evoapicloud/evolution-api:v2.3.7`
4. Set environment variables (see section 3)
5. Expose port `8080`

---

## 3. Environment Variables

### Required variables for v2.3.7

```env
SERVER_URL=https://your-evolution-domain.example.com
AUTHENTICATION_API_KEY=your-long-random-api-key
DATABASE_CONNECTION_URI=postgresql://user:password@host:5432/dbname?schema=evolution_api
DATABASE_PROVIDER=postgresql
CACHE_REDIS_ENABLED=false
CACHE_LOCAL_ENABLED=true
DEL_INSTANCE=false
WEBHOOK_GLOBAL_ENABLED=false
```

### Variables to NOT include in v2.x

These belong to v1.x and will cause errors or unexpected behavior in v2.x:

| Variable | Why to avoid |
|----------|-------------|
| `DATABASE_ENABLED` | Does not exist in v2.x |
| `DATABASE_CONNECTION_CLIENT_NAME` | Does not exist in v2.x |

### Important notes

- **`DATABASE_CONNECTION_URI`**: the schema must be `?schema=evolution_api` (not `evolution`, not `public`)
- **Special characters** (`?`, `&`, `/`) in env var values may be dropped by some deployment UIs — verify the full URI was saved correctly
- Double-check the PostgreSQL username — it may differ from the default `postgres`

---

## 4. How QR Code Delivery Works

> **Evolution v2.x does NOT return the QR via REST.**

Calling `GET /instance/connect/{instanceName}` returns `{"count": 0}`. This is correct behavior — not an error.

The QR is delivered **asynchronously via the `QRCODE_UPDATED` webhook event**.

### Full flow

```
Client (Connect WhatsApp button)
  → POST /instance/create  (with webhook config embedded — see section 5)
  → GET /instance/connect/{name}  ← triggers async QR generation

Evolution API (~5–15 seconds later)
  → POST your-webhook-url  { event: "QRCODE_UPDATED", data.qrcode.base64: "data:image/png;base64,..." }

Your backend
  → stores qr_code in database

Frontend (polling every 5s)
  → GET /whatsapp/qr → reads from DB → renders <img src={qr_code} />

User scans QR with WhatsApp app

Evolution API
  → POST your-webhook-url  { event: "CONNECTION_UPDATE", data.instance.state: "open" }

Your backend
  → sets status = "open", clears qr_code from DB
```

---

## 5. Webhook Configuration

### Option A — Embed in `POST /instance/create` (recommended)

Embedding the webhook at creation time eliminates a race condition: if you call `/instance/connect` before setting the webhook separately, `QRCODE_UPDATED` may fire before the webhook is registered, and the event is lost.

```json
POST /instance/create
{
  "instanceName": "my-instance",
  "integration": "WHATSAPP-BAILEYS",
  "webhook": {
    "enabled": true,
    "url": "https://your-backend.example.com/webhooks/whatsapp",
    "events": ["MESSAGES_UPSERT", "QRCODE_UPDATED", "CONNECTION_UPDATE"],
    "webhookByEvents": false,
    "webhookBase64": false,
    "headers": { "x-api-key": "your-webhook-secret" }
  }
}
```

### Option B — Separate `POST /webhook/set/{instanceName}`

Use this when the instance already exists (e.g., created externally, or on reconnect).

```json
POST /webhook/set/{instanceName}
{
  "webhook": {
    "enabled": true,
    "url": "https://your-backend.example.com/webhooks/whatsapp",
    "events": ["MESSAGES_UPSERT", "QRCODE_UPDATED", "CONNECTION_UPDATE"],
    "webhookByEvents": false,
    "webhookBase64": false,
    "headers": { "x-api-key": "your-webhook-secret" }
  }
}
```

### ⚠️ Common gotcha — wrong field names

Evolution API silently accepts payloads with incorrect field names without returning an error — but the webhook won't be configured. Watch out for:

| ❌ Wrong | ✅ Correct |
|---------|-----------|
| `byEvents: [...]` | `events: [...]` |
| `base64: false` | `webhookBase64: false` |
| *(missing)* | `enabled: true` |

If `QRCODE_UPDATED` never arrives at your backend, this is almost always the cause.

---

## 6. Handling Webhook Events

### `QRCODE_UPDATED`

```python
# event_type == "qrcode.updated"
qr_base64 = payload["data"]["qrcode"]["base64"]
# Value is a full data URI: "data:image/png;base64,..."
# Store in DB and serve to frontend as <img src={qr_base64} />
```

### `CONNECTION_UPDATE`

```python
# event_type == "connection.update"
state = payload["data"]["instance"]["state"]  # "open" | "connecting" | "close"
# state == "open"  → WhatsApp connected. Clear QR from DB.
# state == "close" → Disconnected. Mark device as inactive.
```

### `MESSAGES_UPSERT`

```python
# event_type == "messages.upsert"
messages = payload["data"]["messages"]
for msg in messages:
    if msg.get("key", {}).get("fromMe"):
        continue  # skip outbound messages
    sender = msg["key"]["remoteJid"]  # e.g. "521XXXXXXXXXX@s.whatsapp.net"
    body = (
        msg.get("message", {}).get("conversation")
        or msg.get("message", {}).get("extendedTextMessage", {}).get("text", "")
    )
```

See [`examples/python_client.py`](examples/python_client.py) for a full working client.

---

## 7. Reconnecting WhatsApp

WhatsApp sessions expire periodically (phone offline, manual logout, inactivity). Plan for this.

### From your UI

1. Detect disconnection: `CONNECTION_UPDATE` webhook with `state: "close"`, or failed message sends (401/403)
2. User clicks **Disconnect** → call `DELETE /instance/delete/{instanceName}`
3. User clicks **Connect WhatsApp** → create new instance (webhook embedded), trigger connect
4. QR appears in ~10s → user scans → connected

### Programmatically (without deleting the instance)

```
DELETE /instance/logout/{instanceName}   ← logs out without deleting the instance
GET    /instance/connect/{instanceName}  ← generates a new QR
```
Then wait for the `QRCODE_UPDATED` webhook.

---

## 8. PostgreSQL Schema Separation

Evolution v2.x stores its own tables in a dedicated PostgreSQL schema. Configure with:

```
?schema=evolution_api
```

This keeps Evolution's internal tables (`Instance`, `Auth`, `Session`, `Message`, etc.) completely isolated from your application tables — all within the same PostgreSQL database.

---

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---------|-------------|-----|
| Evolution logs empty after connect | Baileys v6.x can't connect to WA | Use `evoapicloud/evolution-api:v2.3.7` |
| `/instance/connect` returns `{"count": 0}` | Expected v2.x behavior | Not an error — wait for `QRCODE_UPDATED` webhook |
| `QRCODE_UPDATED` never arrives | Webhook not configured or wrong field names | Check `events` (not `byEvents`), ensure `enabled: true` |
| QR shows once but not on reconnect | Race condition: webhook configured after connect | Embed webhook in `create_instance` payload |
| `P1000 Authentication failed` | Wrong PostgreSQL user in URI | Verify actual DB username |
| Crash loop in EasyPanel | GitHub source mode active | Switch to Docker Image mode |
| `Cannot read properties of undefined (reading 'db')` | Using v1.8.x image (MongoDB-only) | Switch to `evoapicloud/evolution-api:v2.3.7` |
| Env var with `?` or `&` gets truncated | Deployment UI strips special chars | Set the full URI manually in the UI |

---

## Contributing

Found another gotcha? PRs welcome.

---

## License

MIT
