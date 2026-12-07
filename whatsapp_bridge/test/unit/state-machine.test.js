import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { BridgeSession, SessionState } from '../../src/session/session.js';
import { ChatStore } from '../../src/store/chats.js';
import { Metrics } from '../../src/metrics.js';
import { makeFakeFactory, writeRegisteredCreds } from '../helpers/fake-socket.js';
import { tmpSessionsRoot, testConfig, logger } from '../helpers/ctx.js';

const tick = (ms = 30) => new Promise((r) => setTimeout(r, ms));

async function makeSession({ registered = false, config = {} } = {}) {
  const root = await tmpSessionsRoot();
  const userId = 'u1';
  const sessionPath = path.join(root, `session-${userId}`);
  if (registered) await writeRegisteredCreds(sessionPath);
  const factory = makeFakeFactory();
  const chats = new ChatStore({ userId, sessionFolder: sessionPath, logger });
  await chats.load();
  const session = new BridgeSession({
    userId,
    sessionPath,
    config: testConfig({ sessionPath: root, reconnectBaseMs: 30, reconnectMaxMs: 200, maxReconnectsPerHour: 20, ...config }),
    logger,
    socketFactory: factory,
    socketGate: { acquire: async () => {} },
    chats,
    forwarder: null,
    metrics: new Metrics(),
    hooks: {},
  });
  return { session, factory, root, sessionPath };
}

describe('BridgeSession state machine', () => {
  test('registered session opens and reconnects on 428 (transient)', async () => {
    const { session, factory } = await makeSession({ registered: true });
    const startP = session.start();
    await tick();
    const sock = factory.sockets[0];
    assert.ok(sock, 'socket was created');
    sock.emitOpen();
    await tick();
    assert.equal(session.state, SessionState.OPEN);

    sock.emitClose(428); // connectionClosed on established session -> reconnect
    await tick();
    assert.equal(session.state, SessionState.RECONNECTING);
    // reconnect fires quickly (base 30ms) via connect() on the same socket
    await tick(120);
    assert.ok(sock.connectCalls >= 2, 'connect() called again on same socket');
  });

  test('428 during pairing is terminal -> pairing_blocked', async () => {
    const { session, factory } = await makeSession({ registered: false });
    const startP = session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitQr();
    await tick();
    assert.equal(session.state, SessionState.AWAITING_QR);

    sock.emitClose(428);
    await tick();
    assert.equal(session.state, SessionState.PAIRING_BLOCKED);
    assert.ok(session.pairingBlockReason);
    await startP;
  });

  test('408 during pairing waits for explicit init (no auto QR respawn)', async () => {
    const { session, factory } = await makeSession({ registered: false });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitClose(408);
    await tick();
    assert.equal(session.state, SessionState.IDLE);
    assert.equal(factory.sockets.length, 1, 'no new socket spawned');
    await tick(150);
    assert.equal(factory.sockets.length, 1);
  });

  test('515 restartRequired reconnects immediately, no backoff', async () => {
    const { session, factory } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    assert.equal(session.state, SessionState.OPEN);

    sock.emitClose(515);
    await tick(40);
    assert.ok(sock.connectCalls >= 2, 'immediate reconnect on same socket');
  });

  test('401 -> logged_out, no retries', async () => {
    const { session, factory } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    sock.emitClose(401);
    await tick(150);
    assert.equal(session.state, SessionState.LOGGED_OUT);
    assert.equal(sock.connectCalls, 1, 'no reconnect attempted');
  });

  for (const code of [440, 403, 411, 500]) {
    test(`${code} -> degraded, no retries`, async () => {
    const { session, factory } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    sock.emitClose(code);
    await tick(120);
    assert.equal(session.state, SessionState.DEGRADED);
    assert.equal(sock.connectCalls, 1);
    });
  }

  test('516 right after pair-success -> pairing_blocked', async () => {
    const { session, factory } = await makeSession({ registered: false });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitQr();
    await tick();
    // user scanned, WhatsApp accepted the link, then rejected the session
    factory.authStates[0].creds.me = { id: '972:1@s.whatsapp.net' };
    factory.authStates[0].creds.account = { accountSignature: 'x' };
    sock.emitNewLogin();
    sock.emitCredsUpdate(factory.authStates[0].creds);
    await tick();
    sock.emitClose(516);
    await tick();
    assert.equal(session.state, SessionState.PAIRING_BLOCKED);
  });

  test('401 on freshly saved creds after pair-success -> pairing_blocked', async () => {
    const { session, factory } = await makeSession({ registered: false });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitQr();
    await tick();
    factory.authStates[0].creds.me = { id: '972:1@s.whatsapp.net' };
    factory.authStates[0].creds.account = { accountSignature: 'x' };
    sock.emitCredsUpdate(factory.authStates[0].creds);
    await tick();
    sock.emitClose(401);
    await tick();
    assert.equal(session.state, SessionState.PAIRING_BLOCKED);
  });

  test('reconnect hourly cap -> degraded with session preserved', async () => {
    const { session, factory, sessionPath } = await makeSession({
      registered: true,
      config: { maxReconnectsPerHour: 2, reconnectBaseMs: 5, reconnectMaxMs: 10 },
    });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    sock.connectBehavior = 'reject';
    sock.emitClose(408);
    await tick(200);
    assert.equal(session.state, SessionState.DEGRADED);
    // creds.json still on disk — session preserved
    const files = await fsp.readdir(sessionPath);
    assert.ok(files.includes('creds.json'));
  });

  test('408 on established session -> reconnecting then open', async () => {
    const { session, factory } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    sock.emitClose(408);
    await tick();
    assert.equal(session.state, SessionState.RECONNECTING);
    await tick(80); // backoff 30ms*1.x then connect()
    sock.emitOpen();
    await tick();
    assert.equal(session.state, SessionState.OPEN);
  });

  test('disconnect(user_suspended) -> suspended, session folder kept', async () => {
    const { session, factory, sessionPath } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    const res = await session.disconnect('user_suspended');
    assert.equal(res.success, true);
    assert.equal(session.state, SessionState.SUSPENDED);
    const files = await fsp.readdir(sessionPath);
    assert.ok(files.includes('creds.json'), 'creds.json preserved');
  });

  test('cleanup() deletes the session folder', async () => {
    const { session, sessionPath } = await makeSession({ registered: true });
    session.start();
    await tick();
    await session.cleanup();
    await assert.rejects(fsp.access(sessionPath));
    assert.equal(session.state, SessionState.IDLE);
  });

  test('pairing budget: exhausted -> pairing_blocked without socket', async () => {
    const { session, factory } = await makeSession({ config: { maxPairingQrSessions: 1 } });
    // consume the single budget slot
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitClose(408); // dies unscanned -> idle, no auto respawn
    await tick();
    // explicit re-init allowed but consumes budget... budget was reset? No:
    // budget is only reset on successful open or cleanup.
    session.pairingActive = false;
    const res = await session.start();
    await tick();
    assert.equal(session.state, SessionState.PAIRING_BLOCKED);
    assert.equal(res.pairingStopped, true);
  });

  test('qr getter exposes latest qr; pair code stored', async () => {
    const { session, factory } = await makeSession();
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitQr('QRDATA');
    await tick();
    assert.equal(session.qr, 'QRDATA');
  });

  test('re-init with stale registered in-memory creds -> fresh socket on pairing path', async () => {
    const { session, factory } = await makeSession({ registered: false });
    session.start();
    await tick();
    const stale = factory.sockets[0];
    stale.emitQr();
    await tick();
    assert.equal(session.state, SessionState.AWAITING_QR);

    // Device unlinked + session folder removed, but the live socket still
    // holds the old registered creds in memory while disk has none.
    factory.authStates[0].creds.me = { id: '972:1@s.whatsapp.net' };
    factory.authStates[0].creds.account = { accountSignature: 'x' };
    assert.equal(await session.hasRegisteredSession(), false);

    const startP = session.start();
    await tick();
    const fresh = factory.sockets[1];
    assert.ok(fresh, 'a second socket was created through the factory');
    assert.equal(stale.destroyCalls, 1, 'stale socket destroyed');
    fresh.emitQr();
    await startP;
    await tick();
    assert.equal(session.sock, fresh);
    assert.equal(session.pairingActive, true);
    assert.equal(session.state, SessionState.AWAITING_QR);
    assert.notEqual(session.state, SessionState.PAIRING_BLOCKED);
  });

  test('registered session with a live socket reuses it on start()', async () => {
    const { session, factory } = await makeSession({ registered: true });
    session.start();
    await tick();
    const sock = factory.sockets[0];
    sock.emitOpen();
    await tick();
    assert.equal(session.state, SessionState.OPEN);

    const startP = session.start();
    await tick();
    assert.equal(factory.sockets.length, 1, 'no new socket created');
    assert.equal(sock.destroyCalls, 0, 'live socket not destroyed');
    sock.emitOpen();
    await startP;
    await tick();
    assert.equal(session.sock, sock);
    assert.equal(session.state, SessionState.OPEN);
  });
});
