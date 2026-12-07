# WhatsApp Bridge

Node.js service that keeps WhatsApp Web sessions open with
[Baileys](https://github.com/WhiskeySockets/Baileys) 7.1.x and forwards inbound
messages to the Python backend (FastAPI) over HTTP webhooks. The bridge is
**inbound only** — it never sends a WhatsApp message.

## Layout

```
bridge.js               # thin ESM entry: import './src/index.js'
src/
  index.js              # boot + graceful shutdown + fatal process handlers
  config.js             # env parsing with validation (fails fast on garbage)
  log.js                # pino logger (secrets, phones, message text redacted)
  metrics.js            # Prometheus counters/gauges for GET /metrics
  session/
    manager.js          # per-user lifecycle, command queue, restore-all,
                        # socket-creation rate limit
    session.js          # one socket; the session state machine
    pairing.js          # QR / pair-code flows, attempt budget, terminal reasons
    socket-factory.js   # real factory: makeWASocket + useMultiFileAuthState
    state.js            # persisted client_states.json (debounced atomic writes)
  pipeline/
    normalize.js        # Baileys message -> webhook payload (pure functions)
    media.js            # media download -> base64 payload field
    queue.js            # bounded per-session queue
    forwarder.js        # retries, timeout, outbox hand-off
    outbox.js           # durable JSONL outbox on the session volume + drain
  store/chats.js        # chat/contact cache, LID<->PN map, group metadata cache
  http/
    server.js           # express routes + X-Bridge-Secret auth
    backend-client.js   # webhook calls to the Python backend
test/                   # npm test -> node --test test/ (runs fully offline)
```

## Install / run / test

```bash
npm ci
npm start        # node bridge.js
npm test         # unit + contract tests, no network needed
```

Requires Node >= 20 (the Baileys 7.x engine requirement).

## HTTP API

All routes except `GET /health` require the `X-Bridge-Secret` header matching
`BRIDGE_API_SECRET` (which defaults to `BRIDGE_WEBHOOK_SECRET`). `GET /health`
without the secret returns only `{status, clients}`.

| Route | Behaviour |
|---|---|
| `GET /health` | `200 {status:"ok", clients, clientInfo, restoreRunning}`; `503` while the backend-401 latch (`bridge_auth_failed`) is set |
| `POST /initialize/:userId` | starts pairing/connect asynchronously; `200 {message, userId, hasSession, state}` |
| `POST /pair-code/:userId` `{phone}` | `200 {success:true, code, phone, timestamp, userId}`; `400` bad phone, `409` already linked/session on disk, `429` budget exhausted, `503` pairing blocked |
| `GET /pair-code/:userId` | last issued code or `404` |
| `GET /status/:userId` | `connected, info, state, lastSeen, hasSession, initializing, sessionPath, awaitingPairing, pairingStopped, pairingStopReason, pairingBlocked, pairingBlockReason, disconnectStatusCode, disconnectReason, lastError, lastConnectedAt, outboxPending` |
| `GET /chats/:userId` | `{chats:[{id, idAlt, name, isGroup, participants, lastMessage, lastMessageTimestamp}]}` served from cache immediately; `404` when no registered session |
| `GET /qr/:userId` | `{success:true, qrCode:"data:image/png;base64,...", timestamp}` or `404` |
| `POST /disconnect/:userId` `{reason}` | `{success, message, reason}`; `reason=user_suspended` suspends but **keeps** the session folder |
| `POST /reconnect/:userId` `{reason}` | reconnects the existing session; `409` when no session on disk |
| `POST /cleanup/:userId` | the **only** route that deletes the session folder |
| `POST /restart/:userId` | disconnect + start |
| `POST /restore-all` | accepts an **empty** body; `{message:"Restoration initiated", results:[...]}` |
| `POST /cleanup-stale-state` | reconciles persisted state with the backend roster; `500` when the backend is unreachable |
| `GET /metrics` | Prometheus text exposition |

## Session state machine

`idle -> starting -> awaiting_qr | awaiting_pair_code -> connecting -> open`
plus `reconnecting`, `degraded`, `pairing_blocked`, `logged_out`, `suspended`.

Sockets are created with `autoConnect: false`, `reconnect: false` — the manager
owns reconnect policy:

- `515 restartRequired` -> reconnect immediately (expected after a QR scan).
- `408/503` -> reconnect with exponential backoff + jitter (30s..10min), at most
  `MAX_RECONNECTS_PER_HOUR` attempts, then `degraded` (session preserved).
- `428` on an established session -> transient `reconnecting`; during pairing ->
  terminal `pairing_blocked` (WhatsApp passkey requirement).
- `401` -> `logged_out`, no retries; `440/403/411/500` -> `degraded`, no retries.
- `516` right after pair-success, or `401` on freshly saved creds ->
  `pairing_blocked` — never retried, never auto-respawns a QR socket.

A new QR socket is created **only** by an explicit `POST /initialize` or
`POST /pair-code`. `/disconnect`, `/reconnect` and `/restore-all` never delete
the session folder; only `POST /cleanup/:userId` does.

## Message pipeline

`messages.upsert` -> filter (`fromMe`, empty, protocol/reaction/pollUpdate,
`status@broadcast`/`@newsletter` via `shouldIgnoreJid`, `append` older than
`OFFLINE_WINDOW_HOURS`) -> normalize (LID<->PN resolution, chat name/type,
text+caption extraction across ephemeral/viewOnce/documentWithCaption/edited
wrappers) -> bounded per-session queue (500) -> forwarder (concurrency 4,
15s timeout, retries on network/429/5xx with 1,2,4,8,16s backoff) -> durable
outbox (`${WHATSAPP_SESSION_PATH}/outbox/`, drain every 60s, 7-day retention).
Overflow goes to the outbox — messages are never dropped.

4xx other than 429 is stored in the outbox as `rejected` (no retries). `401`
latches `bridge_auth_failed` globally and `GET /health` returns `503`.

## Backend webhooks

`PYTHON_BACKEND_URL` + `X-Bridge-Secret` when configured, `User-Agent:
WhatsApp-Bridge/1.0`:

- `GET /webhook/whatsapp/health`, `GET /webhook/whatsapp/active-users`
- `POST /webhook/whatsapp/connected` / `disconnected` (10s timeout, 3 attempts)
- `POST /webhook/whatsapp/message` `{userId, messageId, chatId, chatIdAlt,
  chatName, chatType, sender, senderPn, senderAlt, content, timestamp,
  importance:1, hasMedia, media?}` where `media`, when present, is
  `{kind:"image"|"audio", mimeType, base64, size}` — the downloaded bytes of a
  jpeg/png/webp image or any `audio/*` message (voice notes included). Media
  posts get a 60s forward timeout floor instead of `FORWARD_TIMEOUT_MS`.

## Environment variables

| Var | Default | Purpose |
|---|---|---|
| `PYTHON_BACKEND_URL` | `http://127.0.0.1:9876` | backend base URL |
| `BRIDGE_WEBHOOK_SECRET` | — | secret sent to backend webhooks |
| `BRIDGE_API_SECRET` | `BRIDGE_WEBHOOK_SECRET` | required `X-Bridge-Secret` on API routes |
| `WHATSAPP_SESSION_PATH` | `./sessions` | session + state + outbox root |
| `PORT` / `BRIDGE_BIND_ADDR` | `3000` / `127.0.0.1` | HTTP listener |
| `RESTORE_ON_START` | `1` | auto-restore sessions on boot |
| `INIT_TIMEOUT_MS` | `45000` | per-session connect timeout |
| `MAX_INIT_RETRIES` | `2` | start attempts before giving up |
| `RESTORE_DELAY_MS` | `8000` | delay before auto restore kicks in |
| `MESSAGE_POST_ATTEMPTS` | `3` | forward attempts before outbox |
| `MESSAGE_POST_BACKOFF_MS` | `1000` | forward retry base backoff |
| `MAX_PAIRING_QR_SESSIONS` | `3` | QR socket budget per user |
| `RECONNECT_BASE_MS` / `RECONNECT_MAX_MS` | `30000` / `600000` | backoff window |
| `MAX_RECONNECTS_PER_HOUR` | `20` | reconnect budget before `degraded` |
| `SOCKET_CREATION_PER_MINUTE` | `5` | global socket-creation rate limit |
| `OFFLINE_WINDOW_HOURS` | `12` | max age for `append` history messages |
| `FORWARD_CONCURRENCY` | `4` | parallel webhook posts per session |
| `QUEUE_MAX_SIZE` | `500` | per-session queue bound |
| `OUTBOX_DRAIN_INTERVAL_MS` | `60000` | outbox replay cadence |
| `OUTBOX_RETENTION_DAYS` | `7` | outbox record lifetime |
| `FORWARD_TIMEOUT_MS` | `15000` | per-attempt webhook timeout |
| `MEDIA_ENABLED` | `1` | download image/audio media into `payload.media` |
| `MEDIA_MAX_BYTES` | `8388608` | drop downloaded media larger than this |
| `MEDIA_TIMEOUT_MS` | `15000` | media download timeout |
| `COUNTRY_CODE` | `US` | Baileys country hint |
| `LOG_LEVEL` | `info` | pino level |

## Persisted files

- `${WHATSAPP_SESSION_PATH}/session-<userId>/` — Baileys multi-file auth state
- `${WHATSAPP_SESSION_PATH}/client_states.json` — `{"<userId>": {...}}`, debounced atomic writes
- `${WHATSAPP_SESSION_PATH}/session-<userId>/chats.json` — chat cache
- `${WHATSAPP_SESSION_PATH}/outbox/user-<userId>.jsonl` — durable pending/rejected forwards

## Operational notes

- `unhandledRejection` / `uncaughtException` flush state and shut down cleanly
  (Baileys stanza-handler crashes escape as rejections — the container restart
  policy then brings the process back).
- SIGTERM/SIGINT: stop accepting commands, drain the queue (bounded), save
  state, close sockets, close the HTTP server.
- Logs are pino JSON with message text, phone numbers, pairing codes and
  secrets redacted; `LOG_LEVEL` controls verbosity.
