import { test, describe, before, after } from 'node:test';
import assert from 'node:assert/strict';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { boot } from '../../src/index.js';
import { makeFakeFactory, writeRegisteredCreds, writeUnregisteredCreds } from '../helpers/fake-socket.js';
import { FakeBackend } from '../helpers/fake-backend.js';
import { tmpSessionsRoot, testEnv, httpJson, AUTH, logger } from '../helpers/ctx.js';

const tick = (ms = 60) => new Promise((r) => setTimeout(r, ms));

// Sockets from other tests (and background restore-all) share the factory —
// always pick the socket bound to this user's session folder.
const sockFor = (factory, userId) =>
  factory.sockets.filter((s) => s.__sessionPath?.endsWith(`session-${userId}`)).at(-1);

async function startBridge({ backend, env = {}, factory } = {}) {
  const sessionsRoot = await tmpSessionsRoot();
  factory = factory || makeFakeFactory();
  const ctx = await boot({
    env: testEnv({
      WHATSAPP_SESSION_PATH: sessionsRoot,
      PYTHON_BACKEND_URL: backend ? backend.url : 'http://127.0.0.1:9',
      ...env,
    }),
    socketFactory: factory,
    logger,
    processHandlers: false,
  });
  const port = ctx.server.address().port;
  return { ctx, factory, sessionsRoot, base: `http://127.0.0.1:${port}` };
}

describe('bridge HTTP contract', () => {
  let backend;
  let h; // { ctx, factory, sessionsRoot, base }
  before(async () => {
    backend = await new FakeBackend().start();
    h = await startBridge({ backend });
  });
  after(async () => {
    await h.ctx.shutdown('test');
    await backend.stop();
  });

  test('GET /health returns {status, clients} without secret', async () => {
    const res = await httpJson(`${h.base}/health`);
    assert.equal(res.status, 200);
    assert.equal(res.data.status, 'ok');
    assert.equal(typeof res.data.clients, 'number');
    assert.equal(res.data.clientInfo, undefined, 'no clientInfo without secret');
  });

  test('GET /health with secret returns clientInfo + restoreRunning', async () => {
    const res = await httpJson(`${h.base}/health`, { headers: AUTH });
    assert.equal(res.status, 200);
    assert.equal(res.data.status, 'ok');
    assert.notEqual(res.data.clientInfo, undefined);
    assert.equal(typeof res.data.restoreRunning, 'boolean');
  });

  test('routes require X-Bridge-Secret -> 401 without it', async () => {
    for (const [method, path_] of [
      ['GET', '/status/u1'], ['GET', '/chats/u1'], ['GET', '/qr/u1'], ['GET', '/pair-code/u1'],
      ['POST', '/initialize/u1'], ['POST', '/pair-code/u1'], ['POST', '/disconnect/u1'],
      ['POST', '/reconnect/u1'], ['POST', '/cleanup/u1'], ['POST', '/restart/u1'],
      ['POST', '/restore-all'], ['POST', '/cleanup-stale-state'], ['GET', '/metrics'],
    ]) {
      const res = await httpJson(`${h.base}${path_}`, { method });
      assert.equal(res.status, 401, `${method} ${path_}`);
      assert.equal(res.data.error, 'unauthorized');
    }
    // wrong secret too
    const bad = await httpJson(`${h.base}/status/u1`, { headers: { 'X-Bridge-Secret': 'nope' } });
    assert.equal(bad.status, 401);
  });

  test('GET /status returns contract keys for unknown user', async () => {
    const res = await httpJson(`${h.base}/status/nobody`, { headers: AUTH });
    assert.equal(res.status, 200);
    const d = res.data;
    for (const k of [
      'connected', 'info', 'state', 'lastSeen', 'hasSession', 'initializing',
      'sessionPath', 'awaitingPairing', 'pairingStopped', 'pairingStopReason',
      'disconnectStatusCode', 'disconnectReason', 'pairingBlocked',
      'pairingBlockReason', 'lastError', 'lastConnectedAt', 'outboxPending',
    ]) {
      assert.ok(k in d, `missing key ${k}`);
    }
    assert.equal(d.connected, false);
    assert.equal(d.hasSession, false);
  });

  test('GET /qr 404 when no pairing running', async () => {
    const res = await httpJson(`${h.base}/qr/nobody`, { headers: AUTH });
    assert.equal(res.status, 404);
  });

  test('GET /pair-code 404 when none issued', async () => {
    const res = await httpJson(`${h.base}/pair-code/nobody`, { headers: AUTH });
    assert.equal(res.status, 404);
  });

  test('GET /chats 404 without registered session', async () => {
    const res = await httpJson(`${h.base}/chats/nobody`, { headers: AUTH });
    assert.equal(res.status, 404);
    assert.deepEqual(res.data.chats, []);
  });

  test('POST /pair-code validates phone (400)', async () => {
    const res = await httpJson(`${h.base}/pair-code/u1`, {
      method: 'POST', headers: AUTH, body: { phone: '123' },
    });
    assert.equal(res.status, 400);
    assert.equal(res.data.success, false);
  });

  test('POST /pair-code issues a code', async () => {
    const res = await httpJson(`${h.base}/pair-code/u2`, {
      method: 'POST', headers: AUTH, body: { phone: '+972-50-555-1234' },
    });
    assert.equal(res.status, 200);
    assert.equal(res.data.success, true);
    assert.equal(res.data.code, 'ABCD-EFGH');
    assert.equal(res.data.phone, '972505551234');
    assert.equal(res.data.userId, 'u2');
    const stored = await httpJson(`${h.base}/pair-code/u2`, { headers: AUTH });
    assert.equal(stored.status, 200);
    assert.equal(stored.data.code, 'ABCD-EFGH');
  });

  test('POST /pair-code 409 when registered session exists', async () => {
    const userId = 'u-reg';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    const res = await httpJson(`${h.base}/pair-code/${userId}`, {
      method: 'POST', headers: AUTH, body: { phone: '972501111111' },
    });
    assert.equal(res.status, 409);
    assert.equal(res.data.success, false);
  });

  test('POST /initialize returns within contract shape', async () => {
    const res = await httpJson(`${h.base}/initialize/u3`, { method: 'POST', headers: AUTH });
    assert.equal(res.status, 200);
    for (const k of ['message', 'userId', 'hasSession', 'state']) assert.ok(k in res.data, k);
    // wait for QR emission on the fake socket
    await tick(150);
    const sock = sockFor(h.factory, 'u3');
    sock.emitQr('QR-CONTENT');
    await tick();
    const qr = await httpJson(`${h.base}/qr/u3`, { headers: AUTH });
    assert.equal(qr.status, 200);
    assert.equal(qr.data.success, true);
    assert.ok(qr.data.qrCode.startsWith('data:image/png;base64,'));
    const st = await httpJson(`${h.base}/status/u3`, { headers: AUTH });
    assert.equal(st.status, 200);
    assert.equal(st.data.state, 'awaiting_qr');
    assert.equal(st.data.awaitingPairing, true);
  });

  test('POST /disconnect keeps session folder (user_suspended included)', async () => {
    const userId = 'u4';
    const sessDir = path.join(h.sessionsRoot, `session-${userId}`);
    await writeRegisteredCreds(sessDir);
    // start the session
    await httpJson(`${h.base}/initialize/${userId}`, { method: 'POST', headers: AUTH });
    await tick(100);
    const sock = sockFor(h.factory, userId);
    sock.emitOpen();
    await tick();

    const res = await httpJson(`${h.base}/disconnect/${userId}`, {
      method: 'POST', headers: AUTH, body: { reason: 'user_suspended' },
    });
    assert.equal(res.status, 200);
    assert.equal(res.data.success, true);
    assert.equal(res.data.reason, 'user_suspended');
    const files = await fsp.readdir(sessDir);
    assert.ok(files.includes('creds.json'), 'session folder must survive suspend');
    const st = await httpJson(`${h.base}/status/${userId}`, { headers: AUTH });
    assert.equal(st.data.state, 'suspended');
  });

  test('POST /disconnect returns {success, message, reason}', async () => {
    const res = await httpJson(`${h.base}/disconnect/u-none`, {
      method: 'POST', headers: AUTH, body: { reason: 'admin_request' },
    });
    assert.equal(res.status, 200);
    assert.equal(res.data.success, true);
    assert.ok(res.data.message);
    assert.equal(res.data.reason, 'admin_request');
  });

  test('POST /reconnect 409 when no session; keeps folder on success', async () => {
    const res = await httpJson(`${h.base}/reconnect/u-none`, {
      method: 'POST', headers: AUTH, body: { reason: 'admin_request' },
    });
    assert.equal(res.status, 409);
    assert.equal(res.data.success, false);

    const userId = 'u5';
    const sessDir = path.join(h.sessionsRoot, `session-${userId}`);
    await writeRegisteredCreds(sessDir);
    const ok = await httpJson(`${h.base}/reconnect/${userId}`, {
      method: 'POST', headers: AUTH, body: { reason: 'user_resumed' },
    });
    assert.equal(ok.status, 200);
    assert.equal(ok.data.success, true);
    assert.equal(ok.data.reason, 'user_resumed');
    const files = await fsp.readdir(sessDir);
    assert.ok(files.includes('creds.json'), 'reconnect must not wipe the session');
  });

  test('POST /cleanup deletes the session folder', async () => {
    const userId = 'u6';
    const sessDir = path.join(h.sessionsRoot, `session-${userId}`);
    await writeRegisteredCreds(sessDir);
    const res = await httpJson(`${h.base}/cleanup/${userId}`, { method: 'POST', headers: AUTH });
    assert.equal(res.status, 200);
    assert.equal(res.data.userId, userId);
    await assert.rejects(fsp.access(sessDir));
  });

  test('POST /restart returns message', async () => {
    const userId = 'u7';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    const res = await httpJson(`${h.base}/restart/${userId}`, { method: 'POST', headers: AUTH });
    assert.equal(res.status, 200);
    assert.ok(res.data.message);
  });

  test('POST /restore-all accepts empty body', async () => {
    const res = await fetch(`${h.base}/restore-all`, {
      method: 'POST',
      headers: { ...AUTH },
    });
    assert.equal(res.status, 200);
    const data = await res.json();
    assert.equal(data.message, 'Restoration initiated');
    assert.ok(Array.isArray(data.results));
  });

  test('POST /restore-all with Content-Type json and empty body', async () => {
    const res = await fetch(`${h.base}/restore-all`, {
      method: 'POST',
      headers: { ...AUTH, 'Content-Type': 'application/json' },
    });
    assert.equal(res.status, 200);
    const data = await res.json();
    assert.equal(data.message, 'Restoration initiated');
  });

  test('POST /cleanup-stale-state works against fake backend', async () => {
    backend.activeUsers = [{ id: 1, username: 'x', whatsapp_connected: true, is_active: true }];
    const res = await httpJson(`${h.base}/cleanup-stale-state`, { method: 'POST', headers: AUTH });
    assert.equal(res.status, 200);
    assert.deepEqual(res.data.activeUsers, ['1']);
  });

  test('GET /chats served from cache for registered session', async () => {
    const userId = 'u8';
    const sessDir = path.join(h.sessionsRoot, `session-${userId}`);
    await writeRegisteredCreds(sessDir);
    // seed chats.json cache directly
    await fsp.writeFile(path.join(sessDir, 'chats.json'), JSON.stringify([
      { id: '120@g.us', idAlt: null, name: 'Cached Group', isGroup: true, participants: 5, lastMessage: null, lastMessageTimestamp: null },
      { id: '97250@s.whatsapp.net', idAlt: null, name: 'Cached DM', isGroup: false, participants: 0, lastMessage: null, lastMessageTimestamp: null },
    ]));
    const t0 = Date.now();
    const res = await httpJson(`${h.base}/chats/${userId}`, { headers: AUTH });
    const elapsed = Date.now() - t0;
    assert.equal(res.status, 200);
    assert.equal(res.data.chats.length, 2);
    assert.equal(res.data.chats[0].name, 'Cached Group');
    assert.equal(res.data.chats[0].id, '120@g.us');
    assert.equal(res.data.chats[0].isGroup, true);
    assert.ok('participants' in res.data.chats[0]);
    assert.ok('lastMessage' in res.data.chats[0]);
    assert.ok('lastMessageTimestamp' in res.data.chats[0]);
    assert.ok(elapsed < 1000, `served from cache in ${elapsed}ms`);
  });

  test('GET /metrics is prometheus text with session/counter series', async () => {
    const res = await fetch(`${h.base}/metrics`, { headers: AUTH });
    assert.equal(res.status, 200);
    const text = await res.text();
    assert.ok(text.includes('bridge_session_state'));
    assert.ok(text.includes('# TYPE'));
  });

  test('message forwarding: upsert -> backend webhook', async () => {
    const userId = 'u9';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    await httpJson(`${h.base}/initialize/${userId}`, { method: 'POST', headers: AUTH });
    await tick(100);
    const sock = sockFor(h.factory, userId);
    sock.emitOpen();
    await tick();

    backend.calls.length = 0;
    sock.emitUpsert({
      type: 'notify',
      messages: [{
        key: { id: 'MM1', remoteJid: '972501111111@s.whatsapp.net', fromMe: false },
        message: { conversation: 'hello backend' },
        messageTimestamp: Math.floor(Date.now() / 1000),
      }],
    });
    await tick(150);
    const msgs = backend.messageCalls;
    assert.equal(msgs.length, 1);
    const body = msgs[0].body;
    assert.equal(body.userId, userId);
    assert.equal(body.messageId, 'MM1');
    assert.equal(body.chatId, '972501111111@s.whatsapp.net');
    assert.equal(body.content, 'hello backend');
    assert.equal(body.chatType, 'private');
    assert.equal(body.importance, 1);
    assert.equal(body.hasMedia, false);
    assert.equal(msgs[0].headers['x-bridge-secret'], 'test-secret');
    assert.equal(msgs[0].headers['user-agent'], 'WhatsApp-Bridge/1.0');
  });

  test('fromMe / protocol / old-append messages are not forwarded', async () => {
    const userId = 'u9';
    backend.calls.length = 0;
    const sock = sockFor(h.factory, userId);
    const nowSec = Math.floor(Date.now() / 1000);
    sock.emitUpsert({
      type: 'notify',
      messages: [
        { key: { id: 'own', remoteJid: 'a@s.whatsapp.net', fromMe: true }, message: { conversation: 'mine' }, messageTimestamp: nowSec },
        { key: { id: 'proto', remoteJid: 'a@s.whatsapp.net' }, message: { protocolMessage: { type: 14 } }, messageTimestamp: nowSec },
        { key: { id: 'react', remoteJid: 'a@s.whatsapp.net' }, message: { reactionMessage: {} }, messageTimestamp: nowSec },
      ],
    });
    sock.emitUpsert({
      type: 'append',
      messages: [{
        key: { id: 'old', remoteJid: 'a@s.whatsapp.net' },
        message: { conversation: 'too old' },
        messageTimestamp: nowSec - 24 * 3600, // > OFFLINE_WINDOW_HOURS=12
      }],
    });
    sock.emitUpsert({
      type: 'append',
      messages: [{
        key: { id: 'recent', remoteJid: 'a@s.whatsapp.net' },
        message: { conversation: 'recent offline' },
        messageTimestamp: nowSec - 3600,
      }],
    });
    await tick(200);
    const msgs = backend.messageCalls;
    assert.equal(msgs.length, 1, `only the recent append forwards, got ${msgs.map((c) => c.body.messageId)}`);
    assert.equal(msgs[0].body.messageId, 'recent');
  });

  test('backend down -> outbox -> replayed once backend answers', async () => {
    const userId = 'u10';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    await httpJson(`${h.base}/initialize/${userId}`, { method: 'POST', headers: AUTH });
    await tick(100);
    const sock = sockFor(h.factory, userId);
    sock.emitOpen();
    await tick();

    backend.calls.length = 0;
    backend.messageStatus = 500;
    sock.emitUpsert({
      type: 'notify',
      messages: [{
        key: { id: 'F1', remoteJid: 'a@s.whatsapp.net' },
        message: { conversation: 'will fail' },
        messageTimestamp: Math.floor(Date.now() / 1000),
      }],
    });
    await tick(300);
    const bundle = h.ctx.manager.bundles.get(userId);
    assert.ok(bundle.outbox.pendingCount() >= 1, 'message landed in outbox');

    backend.messageStatus = 200;
    backend.calls.length = 0;
    await bundle.outbox.drain();
    const msgs = backend.messageCalls;
    assert.equal(msgs.length, 1);
    assert.equal(msgs[0].body.messageId, 'F1');
    assert.equal(bundle.outbox.pendingCount(), 0);
  });

  test('backend 401 -> health 503 bridge_auth_failed', async () => {
    const userId = 'u11';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    await httpJson(`${h.base}/initialize/${userId}`, { method: 'POST', headers: AUTH });
    await tick(100);
    const sock = sockFor(h.factory, userId);
    sock.emitOpen();
    await tick();

    backend.messageStatus = 401;
    backend.calls.length = 0;
    sock.emitUpsert({
      type: 'notify',
      messages: [{
        key: { id: 'A1', remoteJid: 'a@s.whatsapp.net' },
        message: { conversation: 'auth fail' },
        messageTimestamp: Math.floor(Date.now() / 1000),
      }],
    });
    await tick(300);
    assert.equal(h.ctx.backend.authFailed, true);
    const res = await httpJson(`${h.base}/health`);
    assert.equal(res.status, 503);
    assert.equal(res.data.status, 'unhealthy');
    assert.equal(res.data.error, 'bridge_auth_failed');
    backend.messageStatus = 200;
  });

  test('connected/disconnected webhooks are called on open/close', async () => {
    const userId = 'u12';
    await writeRegisteredCreds(path.join(h.sessionsRoot, `session-${userId}`));
    backend.calls.length = 0;
    await httpJson(`${h.base}/initialize/${userId}`, { method: 'POST', headers: AUTH });
    await tick(100);
    const sock = sockFor(h.factory, userId);
    sock.emitOpen();
    await tick(150);
    const conns = backend.callsTo('/webhook/whatsapp/connected');
    assert.ok(conns.length >= 1);
    assert.equal(conns[0].body.userId, userId);
    assert.ok('clientInfo' in conns[0].body);
    assert.ok('timestamp' in conns[0].body);
    assert.equal(conns[0].headers['x-bridge-secret'], 'test-secret');

    sock.emitClose(401); // logged out
    await tick(150);
    const dis = backend.callsTo('/webhook/whatsapp/disconnected');
    assert.ok(dis.length >= 1);
    const ci = dis[0].body.clientInfo;
    assert.equal(ci.connected, false);
    assert.equal(ci.loggedOut, true);
    assert.equal(ci.statusCode, 401);
    const st = await httpJson(`${h.base}/status/${userId}`, { headers: AUTH });
    assert.equal(st.data.state, 'logged_out');
  });

  test('reconnect after logged_out requires registered session still on disk', async () => {
    const userId = 'u12';
    // logged out above; creds.json still on disk -> reconnect allowed
    const res = await httpJson(`${h.base}/reconnect/${userId}`, {
      method: 'POST', headers: AUTH, body: { reason: 'user_resumed' },
    });
    assert.equal(res.status, 200);
    assert.equal(res.data.success, true);
  });
});
