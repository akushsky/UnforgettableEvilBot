import fsp from 'node:fs/promises';
import path from 'node:path';
import { proto, isJidNewsletter } from '@whiskeysockets/baileys';
import {
  PairingBudget,
  PairingError,
  classifyClose,
  disconnectStatusCode,
  assertValidPhone,
  CLOSE,
} from './pairing.js';
import {
  skipReason,
  shouldForwardUpsert,
  normalizeMessage,
  messageTimestampMs,
  isLidJid,
  jidKind,
  phonePart,
} from '../pipeline/normalize.js';
import { fetchMedia } from '../pipeline/media.js';

export const SessionState = Object.freeze({
  IDLE: 'idle',
  STARTING: 'starting',
  AWAITING_QR: 'awaiting_qr',
  AWAITING_PAIR_CODE: 'awaiting_pair_code',
  CONNECTING: 'connecting',
  OPEN: 'open',
  RECONNECTING: 'reconnecting',
  LOGGED_OUT: 'logged_out',
  PAIRING_BLOCKED: 'pairing_blocked',
  DEGRADED: 'degraded',
  SUSPENDED: 'suspended',
});

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

// Stock Chrome-like browser tuple — custom "WhatsApp Bridge" strings trip WA anti-abuse.
const BAILEYS_BROWSER = ['Chrome (Linux)', 'Chrome', '124.0.0.0'];

/**
 * One user's WhatsApp session: a single Baileys socket plus the state
 * machine around it. Sockets are created with `autoConnect: false` and
 * `reconnect: false` — this class owns reconnection by calling `connect()`
 * on the same socket, and destroys sockets only when a pairing session must
 * be discarded. The session folder is never deleted here; that happens only
 * through `cleanup()` (the /cleanup route).
 */
export class BridgeSession {
  constructor({
    userId,
    sessionPath,
    config,
    logger,
    socketFactory,
    socketGate,        // async acquire() — global socket-creation rate limit
    chats,             // ChatStore
    forwarder,         // Forwarder (may be null in read-only tests)
    metrics,
    hooks = {},        // { onConnected, onDisconnected, onDegraded, onStateChange }
    mediaDownload,     // test seam injected into fetchMedia; real path uses Baileys
  }) {
    this.userId = userId;
    this.sessionPath = sessionPath;
    this.config = config;
    this.logger = logger.child({ userId });
    // Baileys is chatty — its logs go through pino but at warn level.
    this.baileysLogger = logger.child({ component: 'baileys', userId }, { level: 'warn' });
    this.socketFactory = socketFactory;
    this.socketGate = socketGate;
    this.chats = chats;
    this.forwarder = forwarder;
    this.metrics = metrics;
    this.hooks = hooks;
    this.mediaDownload = mediaDownload;

    this.state = SessionState.IDLE;
    this.sock = null;
    this.authState = null;
    this.saveCreds = null;

    this.qr = null;
    this.pairCode = null; // { code, phone, timestamp }
    this.pairingActive = false;
    this.pairSucceededAt = null;
    this.pairingBudget = new PairingBudget(config.maxPairingQrSessions ?? 3);
    this.pairingMethod = null;
    this.pairingBlockReason = null;

    this.reconnectTimer = null;
    this.reconnectAttempt = 0;
    this.reconnectTimestamps = []; // rolling 1h window for the hourly cap
    this.reconnectingNow = false;

    this.registeredCache = false;
    this.lastError = null;
    this.lastSeen = null;
    this.lastConnectedAt = null;
    this.lastDisconnected = null;
    this.lastInitialized = null;
    this.disconnectInfo = { statusCode: null, reason: null };

    this._manualDisconnect = false;
    this._destroyed = false;
    this._connectPromise = null;
    this._groupFetchInflight = new Map();
  }

  /* ------------------------------ state -------------------------------- */

  _setState(state, extra = {}) {
    this.state = state;
    if (extra.lastError !== undefined) this.lastError = extra.lastError;
    this.hooks.onStateChange?.(this.snapshot());
    this.metrics?.setSessionState(this.userId, state);
  }

  snapshot() {
    return {
      state: this.state,
      connected: this.state === SessionState.OPEN,
      hasSession: this.registeredCache,
      lastSeen: this.lastSeen,
      lastConnectedAt: this.lastConnectedAt,
      lastDisconnected: this.lastDisconnected,
      lastInitialized: this.lastInitialized,
      awaitingPairing: this.state === SessionState.AWAITING_QR
        || this.state === SessionState.AWAITING_PAIR_CODE
        || (this.pairingActive && this.state !== SessionState.OPEN),
      pairingStopped: this.pairingBudget.exhausted || this.state === SessionState.PAIRING_BLOCKED,
      pairingStopReason: this.pairingBlockReason
        || (this.pairingBudget.exhausted ? `pairing budget exhausted (${this.pairingBudget.max})` : null),
      pairingMethod: this.pairingMethod,
      pairingBlocked: this.state === SessionState.PAIRING_BLOCKED,
      pairingBlockReason: this.pairingBlockReason,
      disconnectStatusCode: this.disconnectInfo.statusCode,
      disconnectReason: this.disconnectInfo.reason,
      lastError: this.lastError,
    };
  }

  /** Registered = creds.json has me.id AND (registered === true OR account). */
  async hasRegisteredSession() {
    try {
      const raw = await fsp.readFile(path.join(this.sessionPath, 'creds.json'), 'utf8');
      const creds = JSON.parse(raw);
      return Boolean(creds?.me?.id && (creds.registered === true || creds.account));
    } catch {
      return false;
    }
  }

  registeredCreds() {
    const creds = this.authState?.creds;
    return Boolean(creds?.me?.id && (creds.registered === true || creds.account));
  }

  async sessionFolderExists() {
    try {
      await fsp.access(this.sessionPath);
      const files = await fsp.readdir(this.sessionPath);
      return files.length >= 1;
    } catch {
      return false;
    }
  }

  /* ------------------------------ socket ------------------------------- */

  _socketConfig() {
    return {
      logger: this.baileysLogger || this.logger,
      browser: BAILEYS_BROWSER,
      connectTimeoutMs: this.config.initTimeoutMs,
      defaultQueryTimeoutMs: 60_000,
      emitOwnEvents: false,
      autoConnect: false,
      reconnect: false,
      markOnlineOnConnect: false,
      enableRecentMessageCache: false,
      enableAutoSessionRecreation: false,
      countryCode: this.config.countryCode,
      syncFullHistory: false,
      // Limit history volume the same way the library default does — FULL
      // sync carries bulk message history we never forward.
      shouldSyncHistoryMessage: (msg) => msg.syncType !== proto.HistorySync.HistorySyncType.FULL,
      shouldIgnoreJid: (jid) => jid === 'status@broadcast' || isJidNewsletter(jid),
      cachedGroupMetadata: async (jid) => this.chats.cachedGroupMetadata(jid),
      // No outgoing store: a fabricated body would be re-sent on WA retries.
      getMessage: async () => undefined,
    };
  }

  async _createSocket() {
    await this.socketGate?.acquire();
    const { socket, saveCreds, authState } = await this.socketFactory({
      sessionPath: this.sessionPath,
      socketConfig: this._socketConfig(),
      logger: this.baileysLogger || this.logger,
    });
    this.sock = socket;
    this.saveCreds = saveCreds;
    this.authState = authState;
    this.metrics?.inc('bridge_sockets_created_total', { user_id: this.userId });
    this._attach(socket);
    return socket;
  }

  /**
   * Drop the current socket before replacing it: detach listeners so a late
   * 'close' cannot drive the state machine, then destroy best effort so the
   * WebSocket and its timers do not leak.
   */
  async _discardSocket() {
    const stale = this.sock;
    this.sock = null;
    this.authState = null;
    this.saveCreds = null;
    if (!stale) return;
    try {
      stale.ev?.removeAllListeners?.();
    } catch { /* best effort */ }
    try {
      await stale.destroy?.();
    } catch { /* best effort */ }
  }

  _attach(sock) {
    sock.ev.on('connection.update', (update) => {
      this._onConnectionUpdate(update).catch((err) =>
        this.logger.error({ err }, 'connection.update handler failed'));
    });
    sock.ev.on('creds.update', () => {
      this._onCredsUpdate().catch((err) =>
        this.logger.error({ err }, 'creds.update handler failed'));
    });
    sock.ev.on('messages.upsert', (m) => {
      this._onUpsert(m).catch((err) =>
        this.logger.error({ err }, 'messages.upsert handler failed'));
    });
    sock.ev.on('messaging-history.set', (h) => this._onHistorySet(h));
    sock.ev.on('chats.set', ({ chats }) => this._mergeChatEvents(chats));
    sock.ev.on('chats.upsert', (chats) => this._mergeChatEvents(chats));
    sock.ev.on('chats.update', (updates) => {
      for (const u of updates || []) {
        const id = u.id || u.jid;
        if (id) this.chats.updateChatName(id, u.name || u.subject);
      }
    });
    sock.ev.on('groups.update', (updates) => {
      for (const u of updates || []) {
        if (!u.id) continue;
        if (u.subject) this.chats.updateChatName(u.id, u.subject);
        if (u.subject || u.participants) {
          this.chats.setGroupMeta(u.id, {
            subject: u.subject || this.chats.groupSubject(u.id),
            size: Array.isArray(u.participants) ? u.participants.length : undefined,
            metadata: this.chats.cachedGroupMetadata(u.id)
              ? { ...this.chats.cachedGroupMetadata(u.id), subject: u.subject || undefined }
              : undefined,
          });
        }
      }
    });
    sock.ev.on('group-participants.update', (ev) => {
      const delta = ev.action === 'add' ? (ev.participants?.length || 0)
        : ev.action === 'remove' ? -(ev.participants?.length || 0) : 0;
      if (ev.id && delta) this.chats.bumpParticipants(ev.id, delta);
    });
    sock.ev.on('contacts.upsert', (contacts) => this._mergeContacts(contacts));
    sock.ev.on('contacts.update', (contacts) => this._mergeContacts(contacts));
  }

  _startConnect() {
    // connect() resolves on 'open' and rejects on close — the close is already
    // handled through connection.update, so the rejection is intentionally
    // swallowed here to keep it off unhandledRejection.
    this._connectPromise = this.sock.connect();
    this._connectPromise.catch(() => {});
    return this._connectPromise;
  }

  /* --------------------------- lifecycle ------------------------------- */

  /**
   * Explicit start (POST /initialize). Restores a registered session or
   * begins QR pairing for an unregistered one — pairing consumes one
   * budget slot and never retries by itself.
   */
  async start() {
    this._manualDisconnect = false;
    this._destroyed = false;
    const registered = await this.hasRegisteredSession();
    this.registeredCache = registered;
    this.lastInitialized = new Date().toISOString();

    if (this.sock && this.registeredCreds() && this.state === SessionState.OPEN) {
      return { message: 'Client already connected', userId: this.userId, connected: true, state: this.state };
    }

    if (!registered) {
      if (this.state === SessionState.PAIRING_BLOCKED) {
        return {
          message: this.pairingBlockReason || 'Pairing blocked - cleanup the session to retry',
          userId: this.userId, hasSession: false, state: this.state, pairingStopped: true,
        };
      }
      if (!this.pairingBudget.tryConsume()) {
        this.pairingBlockReason = `pairing budget exhausted (${this.pairingBudget.max})`;
        this._setState(SessionState.PAIRING_BLOCKED);
        this.metrics?.inc('bridge_pairing_attempts_total', { user_id: this.userId, result: 'budget_exhausted' });
        return {
          message: 'Pairing stopped - too many QR sessions without successful link',
          userId: this.userId, hasSession: false, state: this.state, pairingStopped: true,
        };
      }
      this.metrics?.inc('bridge_pairing_attempts_total', { user_id: this.userId, result: 'started' });
      this.pairingActive = true;
      this.pairSucceededAt = null;
      this.pairingMethod = 'qr';
    }

    this._setState(registered ? SessionState.CONNECTING : SessionState.STARTING);
    // A live socket whose in-memory creds are still registered cannot pair —
    // WhatsApp answers 401 before it ever emits a QR. Pairing always gets a
    // clean socket; registered sessions keep reusing a live one.
    const usableSock = this.sock
      && this.sock.getStatus?.() !== 'destroyed'
      && (registered || !this.registeredCreds());
    if (!usableSock) {
      await this._discardSocket();
      await this._createSocket();
    }
    this._startConnect();
    // Wait for the first meaningful signal (QR / open / close) so callers get
    // a deterministic "started" without blocking on full pairing.
    await this._waitFirstSignal();
    return {
      message: 'Client initialization started',
      userId: this.userId,
      hasSession: registered,
      state: this.state,
    };
  }

  /** Restore / lazy start for already-registered sessions only. */
  async ensureStarted() {
    if (this.state === SessionState.OPEN || this.state === SessionState.CONNECTING) return;
    if (!(await this.hasRegisteredSession())) return;
    this.registeredCache = true;
    this._manualDisconnect = false;
    await this._attemptReconnect();
  }

  async _waitFirstSignal() {
    const timeout = Math.min(this.config.initTimeoutMs, 15_000);
    try {
      await this.sock.waitForConnectionUpdate(
        (u) => Boolean(u.qr) || u.connection === 'open' || u.connection === 'close',
        timeout
      );
    } catch {
      // timeout / close before signal — state machine already reflects it
    }
  }

  /**
   * Reconnect attempt on the current socket (or a fresh one for registered
   * sessions). Never blocks on connect() — 'open'/'close' events drive the
   * state machine; a connect() rejection just triggers the next attempt.
   */
  async _attemptReconnect() {
    if (this._manualDisconnect || this._destroyed) return;
    if (!(await this.hasRegisteredSession())) {
      this.pairingActive = false;
      this._setState(SessionState.IDLE);
      return;
    }
    this.registeredCache = true;
    if (!this.sock || this.sock.getStatus?.() === 'destroyed') {
      await this._createSocket();
    }
    this._setState(SessionState.RECONNECTING);
    try {
      this.sock.connect().then(
        () => { /* 'open' already handled by the event */ },
        (err) => {
          this.lastError = String(err?.message || err);
          if (!this._manualDisconnect && !this._destroyed && this.state === SessionState.RECONNECTING) {
            this._scheduleReconnect();
          }
        }
      );
    } catch (err) {
      this.lastError = String(err?.message || err);
      this._scheduleReconnect();
    }
  }

  _nextReconnectDelay() {
    const base = this.config.reconnectBaseMs;
    const cap = this.config.reconnectMaxMs;
    const expo = Math.min(cap, base * 2 ** this.reconnectAttempt);
    // jitter: +/-20%
    return Math.min(cap, Math.round(expo * (0.8 + Math.random() * 0.4)));
  }

  _withinHourlyBudget() {
    const cutoff = Date.now() - 3600_000;
    this.reconnectTimestamps = this.reconnectTimestamps.filter((t) => t > cutoff);
    return this.reconnectTimestamps.length < this.config.maxReconnectsPerHour;
  }

  _scheduleReconnect({ immediate = false } = {}) {
    if (this._manualDisconnect || this._destroyed) return;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (!this._withinHourlyBudget()) {
      const reason = `reconnect budget exhausted (${this.config.maxReconnectsPerHour}/hour)`;
      this.logger.warn(reason);
      this._setState(SessionState.DEGRADED, { lastError: reason });
      this.hooks.onDegraded?.(this, reason);
      return;
    }
    this.reconnectTimestamps.push(Date.now());
    const delay = immediate ? 0 : this._nextReconnectDelay();
    this._setState(SessionState.RECONNECTING);
    this.logger.info({ attempt: this.reconnectAttempt + 1, delayMs: delay }, 'scheduled reconnect');
    this.metrics?.inc('bridge_reconnects_total', { user_id: this.userId });
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.reconnectAttempt += 1;
      this._attemptReconnect().catch((err) =>
        this.logger.error({ err }, 'reconnect attempt crashed'));
    }, delay);
  }

  /* --------------------------- pairing API ------------------------------ */

  async requestPairingCode(phone) {
    const digits = assertValidPhone(phone); // 400
    if (this.state === SessionState.OPEN || (this.sock && this.sock.user)) {
      throw new PairingError('WhatsApp already linked for this user — disconnect/suspend before requesting a pairing code', 409);
    }
    if (await this.hasRegisteredSession()) {
      throw new PairingError('Registered WhatsApp session exists on disk — cleanup before re-pairing', 409);
    }
    if (this.state === SessionState.PAIRING_BLOCKED) {
      throw new PairingError(this.pairingBlockReason || 'Pairing blocked', 503);
    }
    if (!this.pairingBudget.tryConsume()) {
      this.pairingBlockReason = `pairing budget exhausted (${this.pairingBudget.max})`;
      this._setState(SessionState.PAIRING_BLOCKED);
      throw new PairingError('Pairing budget exhausted', 429);
    }
    this.metrics?.inc('bridge_pairing_attempts_total', { user_id: this.userId, result: 'pair_code' });

    this._manualDisconnect = false;
    this.pairingActive = true;
    this.pairSucceededAt = null;
    this.pairingMethod = 'phone';

    // Reuse an unregistered socket if we have one; otherwise create it.
    if (!this.sock || this.sock.getStatus?.() === 'destroyed' || this.registeredCreds()) {
      await this._discardSocket();
      await this._createSocket();
    }
    this._setState(SessionState.CONNECTING);
    this._startConnect();

    // requestPairingCode sends an iq — needs the WS up but not a full login.
    if (typeof this.sock.waitForSocketOpen === 'function') {
      await Promise.race([
        this.sock.waitForSocketOpen(),
        sleep(20_000).then(() => { throw new Error('Timed out waiting for WhatsApp socket before pairing code'); }),
      ]);
    }
    const code = await this.sock.requestPairingCode(digits);
    const payload = { code, phone: digits, timestamp: new Date().toISOString(), userId: this.userId };
    this.pairCode = payload;
    this.qr = null;
    this._setState(SessionState.AWAITING_PAIR_CODE);
    // Never log the code — bridge stdout is collected by the container platform.
    this.logger.info('pairing code issued');
    return { success: true, ...payload };
  }

  /* -------------------------- event handlers ---------------------------- */

  async _onConnectionUpdate(update) {
    if (update.isNewLogin) {
      this.pairSucceededAt = Date.now();
    }
    if (update.qr) {
      this.qr = update.qr;
      if (this.pairingActive && this.state !== SessionState.OPEN) {
        this._setState(SessionState.AWAITING_QR);
      }
    }
    if (update.connection === 'open') return this._onOpen();
    if (update.connection === 'close') return this._onClose(update.lastDisconnect);
    return undefined;
  }

  async _onOpen() {
    this.pairingActive = false;
    this.pairingBudget.reset();
    this.reconnectAttempt = 0;
    this.reconnectTimestamps = [];
    this.pairingBlockReason = null;
    this.qr = null;
    this.pairCode = null;
    this.registeredCache = true;
    this.lastSeen = new Date().toISOString();
    this.lastConnectedAt = this.lastSeen;
    this.lastError = null;
    this._setState(SessionState.OPEN);
    this.logger.info('session connected');
    this.hooks.onConnected?.(this, this.sock?.user || { connected: true });
    this._refreshGroups().catch((err) => this.logger.debug({ err }, 'group refresh failed'));
  }

  async _onClose(lastDisconnect) {
    const statusCode = disconnectStatusCode(lastDisconnect);
    const reason = lastDisconnect?.error?.message || 'unknown';
    const loggedOut = statusCode === CLOSE.loggedOut;
    this.lastDisconnected = new Date().toISOString();
    this.disconnectInfo = { statusCode, reason };
    this.qr = null;
    this.metrics?.setLastDisconnectCode(this.userId, statusCode);
    this.logger.info({ statusCode, pairingActive: this.pairingActive }, 'connection closed');
    this.hooks.onStateChange?.(this.snapshot());
    this.hooks.onDisconnected?.(this, { connected: false, loggedOut, reason, statusCode });

    if (this._manualDisconnect || this._destroyed) return;

    const verdict = classifyClose(statusCode, {
      pairingActive: this.pairingActive,
      pairSucceeded: Boolean(this.pairSucceededAt) || this.registeredCreds(),
    });
    this.lastError = verdict.reason;

    switch (verdict.action) {
      case 'reconnect_now':
        this.reconnectAttempt = 0;
        this._scheduleReconnect({ immediate: true });
        return;
      case 'reconnect_backoff':
        this._scheduleReconnect();
        return;
      case 'terminal':
        this.pairingActive = false;
        if (verdict.state === SessionState.PAIRING_BLOCKED) {
          this.pairingBlockReason = verdict.reason;
        }
        this._setState(verdict.state, { lastError: verdict.reason });
        if (verdict.state === SessionState.DEGRADED) this.hooks.onDegraded?.(this, verdict.reason);
        return;
      case 'wait_explicit':
      default:
        // Unpaired socket died — no automatic QR respawn, explicit re-init only.
        this.pairingActive = false;
        this._setState(SessionState.IDLE, { lastError: verdict.reason });
    }
  }

  async _onCredsUpdate() {
    try {
      await this.saveCreds?.();
    } catch (err) {
      this.logger.error({ err }, 'saveCreds failed');
    }
    if (this.pairingActive && !this.pairSucceededAt && this.registeredCreds()) {
      this.pairSucceededAt = Date.now();
    }
  }

  async _onUpsert(m) {
    const now = Date.now();
    for (const msg of m.messages || []) {
      const reason = skipReason(msg);
      if (reason) {
        this.metrics?.inc('bridge_messages_skipped_total', { user_id: this.userId, reason });
        if (reason === 'undecryptable') {
          this.logger.warn('message could not be decrypted');
        } else if (reason === 'no_payload') {
          this.logger.warn('message arrived without an encrypted payload');
        }
        continue;
      }
      const ts = messageTimestampMs(msg);
      if (!shouldForwardUpsert({
        type: m.type,
        timestampMs: ts,
        nowMs: now,
        offlineWindowHours: this.config.offlineWindowHours,
      })) {
        this.metrics?.inc('bridge_messages_skipped_total', { user_id: this.userId, reason: 'history' });
        continue;
      }

      await this._resolveLids(msg);
      this._maybeFetchGroupMeta(msg);

      const payload = normalizeMessage(msg, {
        userId: this.userId,
        lookup: {
          pnForLid: (lid) => this.chats.pnForLid(lid),
          lidForPn: (pn) => this.chats.lidForPn(pn),
        },
        getGroupSubject: (jid) => this.chats.groupSubject(jid),
        getContactName: (jid) => this.chats.contactName(jid),
      });

      // fetchMedia never throws — a missing/failed download still forwards.
      if (this.config.mediaEnabled) {
        const media = await fetchMedia(msg, {
          sock: this.sock,
          maxBytes: this.config.mediaMaxBytes,
          timeoutMs: this.config.mediaTimeoutMs,
          logger: this.logger,
          metrics: this.metrics,
          userId: this.userId,
          download: this.mediaDownload,
        });
        if (media) payload.media = media;
      }

      this.metrics?.inc('bridge_messages_received_total', { user_id: this.userId });
      if (this.forwarder) {
        await this.forwarder.enqueue(payload);
      }
      this.chats.recordMessageSeen({
        chatId: payload.chatId,
        chatIdAlt: payload.chatIdAlt,
        chatName: payload.chatName,
        isGroup: payload.chatType === 'group',
        content: payload.content,
        timestampMs: ts,
      });
    }
  }

  /** Seed the LID<->PN map from *Alt fields; ask lidMapping for the rest. */
  async _resolveLids(msg) {
    const key = msg.key || {};
    const store = this.chats;
    store.recordLidPnPair(key.remoteJid, key.remoteJidAlt);
    store.recordLidPnPair(key.participant, key.participantAlt);
    const lidMapping = this.sock?.signalRepository?.lidMapping;
    if (!lidMapping) return;
    const unresolved = [];
    if (isLidJid(key.remoteJid) && !key.remoteJidAlt && !store.pnForLid(key.remoteJid)) unresolved.push(key.remoteJid);
    if (isLidJid(key.participant) && !key.participantAlt && !store.pnForLid(key.participant)) unresolved.push(key.participant);
    for (const lid of unresolved) {
      try {
        const pn = await lidMapping.getPNForLID(lid);
        if (pn) store.recordLidPnPair(lid, pn);
      } catch { /* leave unresolved */ }
    }
  }

  /** One groupMetadata fetch per unknown group — not one per message. */
  _maybeFetchGroupMeta(msg) {
    const jid = msg?.key?.remoteJid;
    if (!jid || jidKind(jid) !== 'group') return;
    if (this.chats.groupSubject(jid) || this._groupFetchInflight.has(jid)) return;
    if (!this.sock?.groupMetadata) return;
    const p = (async () => {
      try {
        const md = await this.sock.groupMetadata(jid);
        if (md) {
          this.chats.setGroupMeta(jid, {
            subject: md.subject,
            size: md.participants?.length,
            metadata: md,
          });
          this.chats.updateChatName(jid, md.subject);
        }
      } catch { /* metadata is best-effort */ }
      finally {
        this._groupFetchInflight.delete(jid);
      }
    })();
    this._groupFetchInflight.set(jid, p);
  }

  async _refreshGroups() {
    if (!this.sock?.groupFetchAllParticipating) return;
    const groups = await this.sock.groupFetchAllParticipating().catch(() => null);
    if (!groups) return;
    const records = Object.values(groups).map((g) => {
      this.chats.setGroupMeta(g.id, {
        subject: g.subject,
        size: Array.isArray(g.participants) ? g.participants.length : (g.size || 0),
        metadata: g,
      });
      return {
        id: g.id,
        name: g.subject || phonePart(g.id) || 'Group',
        isGroup: true,
        participants: Array.isArray(g.participants) ? g.participants.length : (g.size || 0),
      };
    });
    this.chats.mergeIncoming(records);
  }

  _mergeChatEvents(chats) {
    const records = (chats || [])
      .map((c) => this._chatRecordFromEvent(c))
      .filter(Boolean);
    this.chats.mergeIncoming(records);
  }

  _chatRecordFromEvent(c) {
    const id = typeof c === 'string' ? c : (c.id || c.jid);
    if (!id || id === 'status@broadcast') return null;
    const kind = jidKind(id);
    if (kind === 'newsletter' || kind === 'broadcast') return null;
    const tsSec = typeof c === 'object' ? (c.conversationTimestamp ?? c.lastMessageRecvTimestamp) : null;
    const ts = tsSec ? Number(tsSec) * 1000 : null;
    return {
      id,
      idAlt: typeof c === 'object' ? (c.lid || null) : null,
      name: (typeof c === 'object' && (c.name || c.subject || c.pushName)) || phonePart(id) || 'Unknown',
      isGroup: kind === 'group',
      participants: typeof c === 'object' && Array.isArray(c.participants) ? c.participants.length : 0,
      lastMessage: null,
      lastMessageTimestamp: ts ? new Date(ts).toISOString() : null,
    };
  }

  _mergeContacts(contacts) {
    for (const c of contacts || []) {
      const jid = c.id || c.jid;
      const name = c.name || c.notify || c.verifiedName;
      if (jid && name) this.chats.recordContact(jid, name);
      if (c.lid) this.chats.recordLidPnPair(jid, c.lid);
    }
  }

  _onHistorySet({ chats, contacts, messages }) {
    this._mergeChatEvents(chats);
    this._mergeContacts(contacts);
    this.metrics?.set('bridge_history_batch_size', { user_id: this.userId }, (messages || []).length);
  }

  /* ---------------------------- admin ops ------------------------------- */

  /** Admin disconnect. 'user_suspended' -> suspended; others -> idle. Creds stay. */
  async disconnect(reason = 'admin_request') {
    this._manualDisconnect = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    this.pairingActive = false;
    const target = reason === 'user_suspended' ? SessionState.SUSPENDED : SessionState.IDLE;
    try {
      if (this.sock) await this.sock.disconnect();
    } catch (err) {
      this.logger.debug({ err }, 'socket disconnect failed');
    }
    this.qr = null;
    this._setState(target);
    return {
      success: true,
      message: `User ${this.userId} disconnected (${reason}; session preserved)`,
      reason,
    };
  }

  /** Admin reconnect: reuse the socket if possible, never wipes the session. */
  async reconnect() {
    if (!(await this.hasRegisteredSession())) {
      return { success: false, message: 'No registered session to reconnect', statusCode: 409 };
    }
    this.registeredCache = true;
    this._manualDisconnect = false;
    this.pairingActive = false;
    this.reconnectAttempt = 0;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    const result = { success: true, message: `User ${this.userId} reconnection initiated` };
    this._attemptReconnect().catch((err) => {
      this.logger.error({ err }, 'manual reconnect failed');
    });
    return result;
  }

  /** The ONLY place the session folder is deleted (POST /cleanup). */
  async cleanup() {
    this._manualDisconnect = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    try {
      this.sock?.destroy?.();
    } catch { /* best effort */ }
    this.sock = null;
    this.authState = null;
    this.saveCreds = null;
    this.pairingActive = false;
    this.pairingBudget.reset();
    this.qr = null;
    this.pairCode = null;
    this.pairingBlockReason = null;
    this.registeredCache = false;
    this.reconnectTimestamps = [];
    try {
      this.chats?.clear();
    } catch { /* best effort */ }
    try {
      await fsp.rm(this.sessionPath, { recursive: true, force: true });
    } catch (err) {
      this.logger.error({ err }, 'session folder delete failed');
      throw err;
    }
    this._setState(SessionState.IDLE);
    return { message: 'Client cleaned up successfully', userId: this.userId };
  }

  /** Graceful shutdown — close the socket, keep everything on disk. */
  async shutdown() {
    this._manualDisconnect = true;
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    try {
      if (this.sock) await this.sock.disconnect();
    } catch { /* best effort */ }
    if (this.state === SessionState.OPEN || this.state === SessionState.RECONNECTING || this.state === SessionState.CONNECTING) {
      this._setState(SessionState.IDLE);
    }
  }
}
