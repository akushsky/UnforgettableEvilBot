import fsp from 'node:fs/promises';
import path from 'node:path';
import { BridgeSession, SessionState } from './session.js';
import { ChatStore } from '../store/chats.js';
import { Outbox } from '../pipeline/outbox.js';
import { Forwarder } from '../pipeline/forwarder.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Owns every per-user resource: session, chat store, forwarder, outbox —
 * plus the global socket-creation rate limit and a serialized command queue
 * per user (init / pair / disconnect / cleanup / reconnect never run
 * concurrently for the same user).
 */
export class SessionManager {
  constructor({ config, logger, backend, stateStore, metrics, socketFactory }) {
    this.config = config;
    this.logger = logger;
    this.backend = backend;
    this.stateStore = stateStore;
    this.metrics = metrics;
    this.socketFactory = socketFactory;
    this.sessionsRoot = config.sessionPath;

    this.bundles = new Map();   // userId -> { session, chats, forwarder, outbox }
    this._bundlePromises = new Map();
    this.queues = new Map();    // userId -> promise chain
    this.inflight = new Set();  // userId with a command running
    this.restorePromise = null;
    this._socketCreates = [];
    this._shuttingDown = false;
  }

  /* -------------------------- helpers ---------------------------------- */

  sessionFolderFor(userId) {
    return path.join(this.sessionsRoot, `session-${userId}`);
  }

  async hasRegisteredSession(userId) {
    try {
      const raw = await fsp.readFile(path.join(this.sessionFolderFor(userId), 'creds.json'), 'utf8');
      const creds = JSON.parse(raw);
      return Boolean(creds?.me?.id && (creds.registered === true || creds.account));
    } catch {
      return false;
    }
  }

  async checkSessionExists(userId) {
    try {
      const files = await fsp.readdir(this.sessionFolderFor(userId));
      return Array.isArray(files) && files.length >= 2;
    } catch {
      return false;
    }
  }

  async listLocalSessionUserIds() {
    const dirs = await fsp.readdir(this.sessionsRoot).catch(() => []);
    return dirs.filter((d) => d.startsWith('session-')).map((d) => d.replace(/^session-/, ''));
  }

  /** Global socket-creation rate limit (awaited, not rejected). */
  async acquireSocketSlot() {
    const limit = this.config.socketCreationPerMinute ?? 5;
    for (;;) {
      const cutoff = Date.now() - 60_000;
      this._socketCreates = this._socketCreates.filter((t) => t > cutoff);
      if (this._socketCreates.length < limit) {
        this._socketCreates.push(Date.now());
        return;
      }
      await sleep(this._socketCreates[0] + 60_000 - Date.now() + 10);
    }
  }

  /** Serialized per-user command queue. */
  enqueue(userId, fn) {
    const prev = this.queues.get(userId) || Promise.resolve();
    const next = prev.then(async () => {
      this.inflight.add(userId);
      try {
        return await fn();
      } finally {
        this.inflight.delete(userId);
      }
    });
    this.queues.set(userId, next.catch(() => {}));
    return next;
  }

  sessionOf(userId) {
    return this.bundles.get(userId)?.session || null;
  }

  bundleFor(userId) {
    let p = this._bundlePromises.get(userId);
    if (p) return p;
    p = this._createBundle(userId);
    this._bundlePromises.set(userId, p);
    return p;
  }

  async _createBundle(userId) {
    let b = this.bundles.get(userId);
    if (b) return b;
    const sessionFolder = this.sessionFolderFor(userId);
    const chats = new ChatStore({ userId, sessionFolder, logger: this.logger });
    await chats.load();
    const outbox = new Outbox({
      sessionsRoot: this.sessionsRoot,
      userId,
      retentionDays: this.config.outboxRetentionDays,
      logger: this.logger,
      metrics: this.metrics,
    });
    await outbox.load();
    const forwarder = new Forwarder({
      userId,
      backend: this.backend,
      outbox,
      config: this.config,
      logger: this.logger,
      metrics: this.metrics,
    });
    outbox.sender = (message) => forwarder.sendOnce(message);
    const session = new BridgeSession({
      userId,
      sessionPath: sessionFolder,
      config: this.config,
      logger: this.logger,
      socketFactory: this.socketFactory,
      socketGate: { acquire: () => this.acquireSocketSlot() },
      chats,
      forwarder,
      metrics: this.metrics,
      hooks: {
        onStateChange: (snap) => this.stateStore.update(userId, snap),
        onConnected: (_s, clientInfo) => this._notifyConnected(userId, clientInfo),
        onDisconnected: (_s, info) => this._notifyDisconnected(userId, info),
        onDegraded: (_s, reason) => this._notifyDisconnected(userId, {
          connected: false, loggedOut: false, reason, statusCode: null,
        }),
      },
    });
    outbox.startDrainLoop(this.config.outboxDrainIntervalMs);
    b = { session, chats, forwarder, outbox };
    this.bundles.set(userId, b);
    return b;
  }

  _notifyConnected(userId, clientInfo) {
    this.backend.notifyConnected({ userId, clientInfo })
      .catch((err) => this.logger.error({ err, userId }, 'notify connected failed'));
  }

  _notifyDisconnected(userId, info) {
    this.backend.notifyDisconnected({ userId, clientInfo: info })
      .catch((err) => this.logger.error({ err, userId }, 'notify disconnected failed'));
  }

  /* --------------------------- route ops -------------------------------- */

  /** POST /initialize — starts asynchronously; progress via /status and /qr. */
  async initialize(userId) {
    const { session } = await this.bundleFor(userId);
    const hasSession = await session.hasRegisteredSession();
    this.enqueue(userId, async () => {
      try {
        await session.start();
      } catch (err) {
        session.lastError = String(err?.message || err);
        this.logger.error({ err, userId }, 'initialize failed');
        session._setState(SessionState.IDLE, { lastError: session.lastError });
      }
    }).catch(() => {});
    return {
      message: 'Client initialization started',
      userId,
      hasSession,
      state: session.state,
    };
  }

  /** POST /pair-code — serialized; may take a while (socket + WA round trip). */
  pairCode(userId, phone) {
    return this.enqueue(userId, async () => {
      const { session } = await this.bundleFor(userId);
      return session.requestPairingCode(phone);
    });
  }

  pairCodeStatus(userId) {
    const stored = this.sessionOf(userId)?.pairCode;
    return stored ? { success: true, code: stored.code, phone: stored.phone, timestamp: stored.timestamp } : null;
  }

  qrFor(userId) {
    return this.sessionOf(userId)?.qr || null;
  }

  disconnect(userId, reason) {
    return this.enqueue(userId, async () => {
      const session = this.sessionOf(userId);
      if (!session) {
        if (reason === 'user_suspended') {
          this.stateStore.update(userId, { state: SessionState.SUSPENDED, connected: false });
        }
        return {
          success: true,
          message: `User ${userId} disconnected (no active session; session preserved)`,
          reason,
        };
      }
      return session.disconnect(reason);
    });
  }

  reconnect(userId, reason) {
    return this.enqueue(userId, async () => {
      const { session } = await this.bundleFor(userId);
      if (!(await session.hasRegisteredSession())) {
        const err = new Error('No registered session to reconnect — initialize or pair first');
        err.httpStatus = 409;
        throw err;
      }
      const result = await session.reconnect();
      return {
        success: true,
        message: `User ${userId} reconnection initiated`,
        reason,
        result,
      };
    });
  }

  cleanup(userId) {
    return this.enqueue(userId, async () => {
      const b = this.bundles.get(userId);
      if (b) {
        await b.forwarder.flush(2000).catch(() => {});
        await b.outbox.stop();
        await b.chats.stop().catch(() => {});
        await b.session.cleanup();
        this.bundles.delete(userId);
        this._bundlePromises.delete(userId);
      } else {
        // No live bundle — still delete the folder.
        await fsp.rm(this.sessionFolderFor(userId), { recursive: true, force: true });
      }
      this.stateStore.delete(userId);
      return { message: 'Client cleaned up successfully', userId };
    });
  }

  restart(userId) {
    return this.enqueue(userId, async () => {
      const { session } = await this.bundleFor(userId);
      await session.disconnect('restart').catch(() => {});
      await sleep(1200);
      const result = await session.start();
      return { message: 'Client restarted successfully', ...result };
    });
  }

  /** Lazy start used by /status, /chats — registered sessions only. */
  ensureStartedLazy(userId) {
    if (this.inflight.has(userId)) return;
    this.enqueue(userId, async () => {
      const { session } = await this.bundleFor(userId);
      await session.ensureStarted();
    }).catch((err) => this.logger.error({ err, userId }, 'lazy start failed'));
  }

  async chatsFor(userId) {
    if (!(await this.hasRegisteredSession(userId))) return null;
    const b = await this.bundleFor(userId);
    if (b.session.state === SessionState.OPEN) {
      b.session._refreshGroups().catch(() => {});
    } else {
      this.ensureStartedLazy(userId);
    }
    return b.chats.list();
  }

  async statusFor(userId) {
    const b = this.bundles.get(userId);
    const snap = this.stateStore.get(userId);
    const hasSession = await this.hasRegisteredSession(userId);
    const session = b?.session || null;
    const sock = session?.sock || null;
    const connected = Boolean(sock?.user) && session?.state === SessionState.OPEN;

    if (!session && hasSession && !this.inflight.has(userId) && !this._shuttingDown) {
      this.ensureStartedLazy(userId);
    }

    const state = session?.state || snap.state || SessionState.IDLE;
    return {
      connected,
      info: sock?.user ? { id: sock.user.id, name: sock.user.name } : null,
      state,
      liveState: connected ? 'CONNECTED' : 'DISCONNECTED',
      lastSeen: snap.lastSeen || session?.lastSeen || null,
      hasSession,
      initializing: this.inflight.has(userId)
        || state === SessionState.STARTING
        || state === SessionState.CONNECTING,
      sessionPath: this.sessionFolderFor(userId),
      awaitingPairing: snap.awaitingPairing ?? session?.snapshot().awaitingPairing ?? false,
      pairingStopped: snap.pairingStopped ?? session?.snapshot().pairingStopped ?? false,
      pairingStopReason: snap.pairingStopReason ?? session?.pairingBlockReason ?? null,
      disconnectStatusCode: snap.disconnectStatusCode ?? null,
      disconnectReason: snap.disconnectReason ?? null,
      pairingBlocked: state === SessionState.PAIRING_BLOCKED,
      pairingBlockReason: session?.pairingBlockReason ?? snap.pairingBlockReason ?? null,
      lastError: session?.lastError ?? snap.lastError ?? null,
      lastConnectedAt: session?.lastConnectedAt ?? snap.lastConnectedAt ?? null,
      outboxPending: b?.outbox.pendingCount() ?? 0,
    };
  }

  /* --------------------------- bulk restore ----------------------------- */

  hasUsableActiveUserList(activeUserIds) {
    return Array.isArray(activeUserIds) && activeUserIds.length > 0;
  }

  /**
   * Drop client-state entries and live sockets for users missing from a
   * known-good roster. Session FOLDERS are never deleted here — a user
   * absent from one roster read may just be suspended.
   */
  async validateAndCleanupPersistedState(activeUserIds) {
    if (!this.hasUsableActiveUserList(activeUserIds)) {
      this.logger.warn('skipping stale-state cleanup: empty or unavailable roster');
      return { skipped: true, reason: 'empty_active_user_list' };
    }
    const stale = Array.from(this.stateStore.keys()).filter((id) => !activeUserIds.includes(id));
    for (const userId of stale) {
      this.stateStore.delete(userId);
      const b = this.bundles.get(userId);
      if (b) {
        try {
          b.session._manualDisconnect = true;
          await b.session.sock?.disconnect?.();
        } catch { /* best effort */ }
        await b.outbox.stop().catch(() => {});
        this.bundles.delete(userId);
        this._bundlePromises.delete(userId);
      }
    }
    await this.stateStore.flush().catch(() => {});
    return { skipped: false, removed: stale };
  }

  restoreAll() {
    if (this.restorePromise) return this.restorePromise;
    this.restorePromise = this._restoreAll();
    const p = this.restorePromise;
    p.finally(() => { if (this.restorePromise === p) this.restorePromise = null; });
    return p;
  }

  async _restoreAll() {
    this.logger.info('starting client restoration');
    const results = [];
    try {
      const health = await this.backend.health().catch(() => null);
      if (!health?.ok) this.logger.warn('backend health check failed - restoring local sessions anyway');

      const { ok, userIds } = await this.backend.activeUsers({ attempts: 5 });
      const rosterKnown = this.hasUsableActiveUserList(userIds);
      if (!ok || !rosterKnown) {
        this.logger.warn('active user roster unavailable or empty - restoring all local sessions, no cleanup');
      } else {
        await this.validateAndCleanupPersistedState(userIds);
      }

      const diskIds = await this.listLocalSessionUserIds();
      const stateIds = Array.from(this.stateStore.keys());
      const all = [...new Set([...diskIds, ...stateIds])];

      for (const userId of all) {
        if (!(await this.hasRegisteredSession(userId))) {
          continue; // half-written pairing folders never spawn sockets on boot
        }
        if (rosterKnown && !userIds.includes(userId)) {
          try {
            await this.disconnect(userId, 'not_in_active_roster');
            results.push({ userId, status: 'skipped_suspended', message: 'User is not active - session preserved' });
          } catch (err) {
            results.push({ userId, status: 'error', error: String(err?.message || err) });
          }
          continue;
        }
        try {
          this.stateStore.update(userId, { hasSession: true });
          const result = await this.enqueue(userId, async () => {
            const { session } = await this.bundleFor(userId);
            await session.ensureStarted();
            return { userId, status: 'success', state: session.state };
          });
          results.push(result);
        } catch (err) {
          results.push({ userId, status: 'error', error: String(err?.message || err) });
        }
      }
    } catch (err) {
      this.logger.error({ err }, 'client restoration failed');
    }
    return results;
  }

  /** POST /cleanup-stale-state */
  async cleanupStaleState() {
    const { ok, userIds } = await this.backend.activeUsers({ attempts: 1 });
    if (!ok) {
      const err = new Error('Failed to get active users from backend');
      err.httpStatus = 500;
      throw err;
    }
    const outcome = await this.validateAndCleanupPersistedState(userIds);
    if (outcome?.skipped) {
      return {
        message: 'Stale state cleanup skipped - backend reported no active users',
        skipped: true,
        reason: outcome.reason,
        activeUsers: userIds,
      };
    }
    return { message: 'Stale state cleanup completed', activeUsers: userIds };
  }

  /* ---------------------------- shutdown -------------------------------- */

  async shutdown() {
    this._shuttingDown = true;
    const bundles = [...this.bundles.values()];
    await Promise.all(bundles.map(async (b) => {
      await b.forwarder.flush(5000).catch(() => {});
      await b.session.shutdown().catch(() => {});
      await b.outbox.stop().catch(() => {});
      await b.chats.stop().catch(() => {});
    }));
    // Wait (bounded) for queued commands to settle.
    const pending = [...this.queues.values()];
    if (pending.length) await Promise.race([Promise.allSettled(pending), sleep(3000)]);
    await this.stateStore.flush().catch(() => {});
  }

  clientInfo() {
    const info = {};
    for (const [userId, b] of this.bundles) {
      const sock = b.session.sock;
      const snap = this.stateStore.get(userId);
      info[userId] = {
        connected: Boolean(sock?.user) && b.session.state === SessionState.OPEN,
        liveState: sock?.user ? 'CONNECTED' : 'DISCONNECTED',
        state: b.session.state,
        lastSeen: snap.lastSeen || null,
        initializing: this.inflight.has(userId),
      };
    }
    return info;
  }

  get clientCount() {
    return this.bundles.size;
  }
}
