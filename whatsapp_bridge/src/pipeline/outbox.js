import fsp from 'node:fs/promises';
import path from 'node:path';

/**
 * Durable outbox: one JSONL file per user on the session volume
 * (`${sessionsRoot}/outbox/user-<id>.jsonl`). Records are replayed by a
 * drain loop instead of vanishing like the old failed_forwards files.
 *
 * Record: { recordedAt, messageId, status, reason, httpStatus, attempts, message }
 *   status 'pending'  — will be retried by the drain loop
 *   status 'rejected' — backend returned a final 4xx; kept for inspection
 *                       until retention expires, never resent
 */
export class Outbox {
  constructor({ sessionsRoot, userId, retentionDays = 7, logger, sender, metrics }) {
    this.userId = userId;
    this.dir = path.join(sessionsRoot, 'outbox');
    this.file = path.join(this.dir, `user-${userId}.jsonl`);
    this.retentionMs = retentionDays * 24 * 3600_000;
    this.logger = logger;
    this.sender = sender; // async (message) => { ok: boolean }
    this.metrics = metrics;
    this.records = [];
    this.pendingIds = new Set();
    this._drainTimer = null;
    this._draining = null;
    this._loaded = false;
  }

  async load() {
    if (this._loaded) return;
    this._loaded = true;
    try {
      const raw = await fsp.readFile(this.file, 'utf8');
      for (const line of raw.split('\n')) {
        if (!line.trim()) continue;
        try {
          const rec = JSON.parse(line);
          this.records.push(rec);
          if (rec.status === 'pending' && rec.messageId) this.pendingIds.add(rec.messageId);
        } catch {
          this.logger.warn({ userId: this.userId }, 'skipping corrupt outbox line');
        }
      }
    } catch (err) {
      if (err.code !== 'ENOENT') this.logger.error({ err, userId: this.userId }, 'outbox load failed');
    }
  }

  /** Append a message; pending entries are idempotent by messageId. */
  async append(message, { reason = 'forward_failed', status = 'pending', httpStatus = null } = {}) {
    await this.load();
    if (status === 'pending' && message?.messageId && this.pendingIds.has(message.messageId)) {
      return { deduped: true };
    }
    const rec = {
      recordedAt: new Date().toISOString(),
      messageId: message?.messageId || null,
      status,
      reason,
      httpStatus,
      attempts: 0,
      message,
    };
    this.records.push(rec);
    if (status === 'pending' && rec.messageId) this.pendingIds.add(rec.messageId);
    await this._persist();
    this.metrics?.inc('bridge_outbox_appended_total', { user_id: this.userId });
    return { deduped: false };
  }

  isExpired(rec, nowMs = Date.now()) {
    const t = Date.parse(rec.recordedAt || '');
    return !Number.isFinite(t) || nowMs - t > this.retentionMs;
  }

  pendingCount() {
    return this.records.filter((r) => r.status === 'pending').length;
  }

  /**
   * Try to deliver every pending, unexpired record via `sender`. Delivered
   * and expired records are dropped; the file is rewritten once at the end.
   */
  async drain() {
    if (this._draining) return this._draining;
    this._draining = (async () => {
      await this.load();
      const now = Date.now();
      const kept = [];
      let delivered = 0;
      let expired = 0;
      for (const rec of this.records) {
        if (this.isExpired(rec, now)) {
          expired += 1;
          if (rec.messageId) this.pendingIds.delete(rec.messageId);
          this.metrics?.inc('bridge_outbox_expired_total', { user_id: this.userId });
          continue;
        }
        if (rec.status === 'rejected') {
          kept.push(rec);
          continue;
        }
        // pending
        try {
          const res = await this.sender(rec.message);
          if (res?.ok) {
            delivered += 1;
            if (rec.messageId) this.pendingIds.delete(rec.messageId);
            continue;
          }
        } catch (err) {
          this.logger.debug({ err, userId: this.userId, messageId: rec.messageId }, 'outbox send error');
        }
        rec.attempts = (rec.attempts || 0) + 1;
        kept.push(rec);
      }
      this.records = kept;
      await this._persist();
      if (delivered || expired) {
        this.logger.info({ userId: this.userId, delivered, expired, pending: this.pendingCount() }, 'outbox drained');
      }
      return { delivered, expired, pending: this.pendingCount() };
    })();
    try {
      return await this._draining;
    } finally {
      this._draining = null;
    }
  }

  async _persist() {
    try {
      await fsp.mkdir(this.dir, { recursive: true });
      const tmp = `${this.file}.tmp-${process.pid}`;
      const body = this.records.map((r) => JSON.stringify(r)).join('\n');
      await fsp.writeFile(tmp, body ? `${body}\n` : '');
      await fsp.rename(tmp, this.file);
    } catch (err) {
      this.logger.error({ err, userId: this.userId }, 'outbox persist failed');
    }
  }

  startDrainLoop(intervalMs = 60_000) {
    if (this._drainTimer) return;
    this._drainTimer = setInterval(() => {
      this.drain().catch((err) => this.logger.error({ err, userId: this.userId }, 'outbox drain failed'));
    }, intervalMs);
  }

  async stop() {
    if (this._drainTimer) {
      clearInterval(this._drainTimer);
      this._drainTimer = null;
    }
    await this._persist().catch(() => {});
  }
}
