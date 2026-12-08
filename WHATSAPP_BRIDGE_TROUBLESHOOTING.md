# WhatsApp Bridge Troubleshooting Guide

All bridge API routes except `GET /health` require the `X-Bridge-Secret`
header. The examples below use `$SECRET` — the value of `BRIDGE_API_SECRET`
(or `BRIDGE_WEBHOOK_SECRET` when `BRIDGE_API_SECRET` is unset):

```bash
SECRET=<bridge secret>
curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/status/1
```

## Issue: Client State Mismatch

### Problem Description
The WhatsApp bridge shows as healthy but fails to retrieve chats, e.g.
`GET /chats/:userId` returns `404 {"error": ..., "chats": []}` or the backend
times out waiting for the bridge.

### Root Cause
This issue occurs when there's a mismatch between:
1. **Persisted bridge state**: `client_states.json` contains stale user IDs
2. **Actual active users**: the backend database only knows different user IDs

### Symptoms
- Bridge health endpoint returns
  `{"status":"ok","clients":1,"clientInfo":{"1":{"connected":true,"liveState":"CONNECTED","state":"open","lastSeen":null,"initializing":false}},"restoreRunning":false}`
- Chat retrieval fails with `404` or a timeout
- Bridge logs show attempts to restore clients that don't exist in the backend
- Bridge tries to reconnect the same client repeatedly (state `reconnecting`
  in `GET /status`)

### Example Scenario
```
Bridge persisted state: User 3 (stale)
Backend active users: User 1 (actual)
Result: Bridge tries to restore client 3, but backend only knows about user 1
```

## Solutions

### 1. Immediate Fix (Manual)
Ask the bridge to reconcile its persisted state against the backend:
```bash
curl -X POST -H "X-Bridge-Secret: $SECRET" http://localhost:3000/cleanup-stale-state
```

This will:
- Fetch the active (non-suspended) user ids from the backend
- Drop client states in `client_states.json` that no active user owns
- Remove the corresponding stale session directories

If the backend is unreachable the bridge refuses to wipe anything (HTTP 500),
so make sure the API is up first (`curl http://localhost:9876/health`).

### 2. Automatic Prevention
The bridge validates its persisted state during `POST /restore-all`, so a
normal restart is usually enough:

- `validateAndCleanupPersistedState()` — validates persisted state against active users
- `POST /cleanup-stale-state` — manual cleanup trigger
- `POST /restore-all` — runs the same validation before re-opening sockets

### 3. Verifying the Fix
```bash
curl http://localhost:3000/health                                # client ids should match active users
curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/chats/1 # should return chats, not an error
```

## Session states and what they mean

`GET /status/:userId` returns a `state` field from the session state machine:

| State | Meaning | What to do |
|---|---|---|
| `open` | connected and forwarding | nothing |
| `connecting` / `starting` | socket coming up | wait |
| `awaiting_qr` | QR issued, waiting for the user to scan | show `GET /qr/:userId` |
| `awaiting_pair_code` | pair-code flow in progress | user enters the code from `GET /pair-code` |
| `reconnecting` | transient drop, backing off before `connect()` | wait; check `lastError` / `disconnectStatusCode` |
| `degraded` | terminal socket error (`440/403/411/500`) or reconnect budget exhausted — session preserved | inspect `disconnectStatusCode`, `disconnectReason`, `lastError`; `POST /reconnect` or re-init |
| `pairing_blocked` | WhatsApp rejected the link (`428`/`516`/`401` during pairing) — pairing budget frozen | see `pairingBlockReason`; fix the cause, then `POST /initialize` again or `POST /cleanup` |
| `logged_out` | `401 loggedOut` — creds are dead | user must re-pair (`/initialize` or `/pair-code`) |
| `suspended` | closed via `disconnect` with `reason=user_suspended` — creds kept on disk | `POST /reconnect` when the user is re-activated |
| `idle` | no socket | `POST /initialize` if a session exists on disk |

## Pairing failures

- The bridge will **never** spawn a new QR socket by itself. Pairing starts
  only on explicit `POST /initialize/:userId` or `POST /pair-code/:userId`.
- `MAX_PAIRING_QR_SESSIONS` (default 3) caps QR sockets per user; when the
  budget is exhausted the session is `pairing_blocked` and the API returns
  `429` / `503` with the reason in `pairingBlockReason` / `pairingStopReason`.
- A `428` close *during* pairing is terminal (WhatsApp's passkey requirement),
  not a transient drop — the user must re-initiate pairing explicitly.
- `user_suspended` disconnects **keep** the session folder, so a resumed user
  does not need a new QR scan. To wipe a session completely use
  `POST /cleanup/:userId`.

## Message delivery problems

Messages are never silently dropped — they flow through a per-session queue
into a durable outbox:

- `GET /status/:userId` -> `outboxPending` shows undelivered messages.
- `GET /metrics` exposes `bridge_messages_forwarded_total`,
  `bridge_messages_rejected_total`, outbox gauges and the last disconnect
  status code per session.
- Outbox files live at `${WHATSAPP_SESSION_PATH}/outbox/user-<id>.jsonl` and
  are replayed every 60 s (retention 7 days). 4xx responses other than 429 are
  recorded as `rejected` and never retried.
- `GET /health` returning `503 {"status":"unhealthy","error":"bridge_auth_failed"}`
  means the backend answered `401` to a webhook — check that
  `BRIDGE_WEBHOOK_SECRET` matches the backend's expected secret. The latch
  clears on restart.

## Debugging Commands

### Check Bridge Health
```bash
curl http://localhost:3000/health
```

### Check Client Status
```bash
curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/status/1
```

### Manual Cleanup
```bash
curl -X POST -H "X-Bridge-Secret: $SECRET" http://localhost:3000/cleanup-stale-state
```

### Force Restoration
```bash
curl -X POST -H "X-Bridge-Secret: $SECRET" http://localhost:3000/restore-all
```

### Test Chat Retrieval
```bash
curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/chats/1
```

### Prometheus Metrics
```bash
curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/metrics
```

## File Locations

### Bridge State Files
- **Client states**: `${WHATSAPP_SESSION_PATH}/client_states.json` (i.e. `whatsapp_sessions/client_states.json`)
- **Baileys credentials**: `whatsapp_sessions/session-{user_id}/` (written by `useMultiFileAuthState`)
- **Chat cache**: `whatsapp_sessions/session-{user_id}/chats.json`
- **Outbox**: `whatsapp_sessions/outbox/user-{user_id}.jsonl`

Baileys keeps no browser cache — there is no `.wwebjs_cache/` to clear.

### Log Files
- **Bridge logs**: `logs/bridge.log` (pino JSON; message text, phone numbers
  and secrets are redacted — only ids and states appear)
- **Application logs**: `logs/app.log`
- **Error logs**: `logs/errors.log`

## Recovery Steps

1. **Make sure the backend is up**: `curl http://localhost:9876/health`
2. **Clean up stale state**: `curl -X POST -H "X-Bridge-Secret: $SECRET" http://localhost:3000/cleanup-stale-state`
3. **Re-restore**: `curl -X POST -H "X-Bridge-Secret: $SECRET" http://localhost:3000/restore-all`
4. **Test connectivity**: `curl -H "X-Bridge-Secret: $SECRET" http://localhost:3000/chats/{user_id}`
5. **Monitor logs** (`logs/bridge.log`) for successful restoration

## Common Issues

### Issue: API calls return `401 {"error":"unauthorized"}`
**Solution**: Send the `X-Bridge-Secret` header. It must match
`BRIDGE_API_SECRET` (or `BRIDGE_WEBHOOK_SECRET` when the former is unset).

### Issue: `GET /health` returns `503` with `bridge_auth_failed`
**Solution**: The backend answered `401` to a bridge webhook. Align
`BRIDGE_WEBHOOK_SECRET` on both sides and restart the bridge.

### Issue: Bridge won't start after cleanup
**Solution**: Check if session directories exist and have proper permissions.
Config garbage also fails fast at boot — read the first log line; a
`BridgeConfigError` names the offending variable.

### Issue: Users need to re-authenticate
**Solution**: Expected only after `/cleanup` or `logged_out` — `disconnect`
and suspend keep creds. If users re-scan QR on every restart, the session
volume (`whatsapp_sessions/`) is not persisted across deploys.

### Issue: `/cleanup-stale-state` reports it cleaned nothing
**Solution**: The bridge only removes state for user ids the backend does not
list as active. If the backend is unreachable or returns an empty user list, the
bridge deliberately keeps everything. Fix backend connectivity and retry.

### Issue: Session stuck in `degraded` or `reconnecting`
**Solution**: Read `disconnectStatusCode` / `disconnectReason` / `lastError`
from `GET /status`. `440 connectionReplaced` means another WhatsApp Web
session took over — log the other session out or re-pair. Reconnect budget is
`MAX_RECONNECTS_PER_HOUR` (default 20) per hour before the session goes
`degraded`.

### Issue: inbound messages are silently dropped (`unknown prekey`, `no sender key record`)
**Symptoms**: `bridge_messages_skipped_total{reason="undecryptable"}` grows; `bridge.log`
shows `failed to decrypt message` with `SignalError: decryptPreKey failed: unknown prekey`
(`messageType: pkmsg`) or `SignalError: no sender key record` (`messageType: skmsg`).
Senders retry 2-4 times and every attempt fails. Chats look busy on the phone while the
digest stays thin. The bridge alert monitor reports undecryptable drops on Telegram
once `BRIDGE_ALERT_UNDECRYPTABLE_DELTA` (default 10) of them land inside
`BRIDGE_ALERT_UNDECRYPTABLE_WINDOW_SECONDS` (default 3600); single drops stay silent.

`bridge_messages_skipped_total{reason="no_payload"}` is a different thing: the stanza
carried nothing to decrypt (unencrypted or unavailable message, view-once), Signal was
never called and the alert monitor ignores it. Only `reason="undecryptable"` means a
Signal session problem.

**Root cause seen on 2026-12-07**: a "reset Signal state" run (deleting `session-*`,
`sender-key-*`, `pre-key-*` while keeping `creds.json`) removed the local private halves
of one-time pre-keys that the WhatsApp server still hands out to senders. The server keeps
its own pre-key set per device; Baileys re-uploads only when the server count is low
(`uploadPreKeysToServerIfRequired`), and `digestKeyBundle` only checks that the server
answered. Fresh uploads do not evict the stale keys, so every new session keeps failing.
122 messages were lost in 24 hours, 55 of them in monitored chats.

**Do not** reset Signal state without re-pairing. It does not clear the server-side keys and
it creates this failure.

**Fix**: re-pair the device.
1. Unlink the linked device in WhatsApp on the phone (Settings -> Linked devices -> Log out).
2. Back up the session folder:
   `docker exec "$CID" tar -C /app -czf - whatsapp_sessions > "$B/whatsapp_sessions.tgz"`.
3. `POST /disconnect/<userId>`, move the session folder aside, `POST /cleanup/<userId>`,
   then `POST /initialize/<userId>` and scan the QR from the admin UI.
   `/cleanup` resets the pairing budget and the `pairing_blocked` state. Since `32905c0`
   `start()` no longer reuses a socket that still holds old creds in memory, but a real
   `pairing_blocked` (for example 428 or 516 from WhatsApp) still needs it.
4. After pairing, watch `bridge_messages_skipped_total{reason="undecryptable"}` for an hour.
   A few `no sender key record` failures in group chats right after re-pairing are expected
   while sender keys are redistributed.

## Support

If issues persist after following this guide:
1. Check the bridge logs for specific error messages
2. Verify backend connectivity and user data
3. Ensure proper file permissions on `whatsapp_sessions/`
4. Consider restarting the entire system
