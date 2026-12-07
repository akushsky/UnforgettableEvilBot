import { BoundedQueue } from './queue.js';

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * Per-session forwarding pipeline:
 * bounded queue -> concurrent workers -> backend webhook -> outbox.
 *
 * Delivery semantics:
 *  - 2xx (any status)        -> delivered
 *  - network / 429 / 5xx     -> retry with doubling backoff, then outbox 'pending'
 *  - other 4xx               -> outbox 'rejected' with status+reason, no retries
 *  - 401                     -> backend latches bridge_auth_failed; outbox 'pending'
 *  - queue overflow          -> straight to outbox 'pending' — never dropped
 */
export class Forwarder {
  constructor({ userId, backend, outbox, config, logger, metrics }) {
    this.userId = userId;
    this.backend = backend;
    this.outbox = outbox;
    this.config = config;
    this.logger = logger;
    this.metrics = metrics;
    this.queue = new BoundedQueue(config.queueMaxSize ?? 500);
    this.inflight = 0;
    this.concurrency = config.forwardConcurrency ?? 4;
    this.attempts = config.messagePostAttempts ?? 3;
    this.backoffMs = config.messagePostBackoffMs ?? 1000;
    this.timeoutMs = config.forwardTimeoutMs ?? 15_000;
    // Media payloads reach ~11 MB of base64 JSON — more headroom than text.
    this.mediaTimeoutMs = Math.max(this.timeoutMs, 60_000);
    this._stopped = false;
    this._idle = Promise.resolve();
    this._idleResolve = null;
  }

  enqueue(payload) {
    if (this._stopped) {
      return this.outbox.append(payload, { reason: 'bridge_stopping' });
    }
    if (this.backend.authFailed) {
      return this.outbox.append(payload, { reason: 'bridge_auth_failed' });
    }
    if (!this.queue.push(payload)) {
      this.metrics?.inc('bridge_queue_overflow_total', { user_id: this.userId });
      return this.outbox.append(payload, { reason: 'queue_overflow' });
    }
    this._pump();
    return Promise.resolve({ queued: true });
  }

  _track() {
    if (!this._idleResolve) {
      this._idle = new Promise((resolve) => { this._idleResolve = resolve; });
    }
  }

  _untrack() {
    if (this.inflight === 0 && this.queue.size === 0 && this._idleResolve) {
      this._idleResolve();
      this._idleResolve = null;
    }
  }

  _pump() {
    while (this.inflight < this.concurrency && this.queue.size > 0) {
      const payload = this.queue.shift();
      this.inflight += 1;
      this._track();
      this._deliver(payload)
        .catch((err) => this.logger.error({ err, userId: this.userId }, 'deliver failed unexpectedly'))
        .finally(() => {
          this.inflight -= 1;
          this._untrack();
          this._pump();
        });
    }
  }

  async _deliver(payload) {
    const timeoutMs = payload?.media ? this.mediaTimeoutMs : this.timeoutMs;
    for (let attempt = 1; attempt <= this.attempts; attempt += 1) {
      const res = await this.backend.postMessage(payload, { timeoutMs });
      if (res.ok) {
        this.metrics?.inc('bridge_messages_forwarded_total', { user_id: this.userId });
        return true;
      }
      if (res.status === 401) {
        await this.outbox.append(payload, { reason: 'bridge_auth_failed' });
        return false;
      }
      if (res.status && !res.retryable) {
        await this.outbox.append(payload, {
          status: 'rejected',
          reason: `rejected_by_backend`,
          httpStatus: res.status,
        });
        this.metrics?.inc('bridge_messages_rejected_total', { user_id: this.userId });
        this.logger.warn(
          { userId: this.userId, messageId: payload.messageId, status: res.status },
          'backend rejected message - stored in outbox'
        );
        return false;
      }
      if (attempt < this.attempts) {
        const delay = this.backoffMs * 2 ** (attempt - 1);
        await sleep(delay);
      }
    }
    await this.outbox.append(payload, { reason: 'forward_failed' });
    this.logger.warn({ userId: this.userId, messageId: payload.messageId }, 'forward failed - moved to outbox');
    return false;
  }

  /** Direct one-shot send used by the outbox drain loop. */
  sendOnce(payload) {
    return this.backend.postMessage(payload, {
      timeoutMs: payload?.media ? this.mediaTimeoutMs : this.timeoutMs,
    });
  }

  get pending() {
    return this.queue.size + this.inflight;
  }

  /** Graceful drain: stop accepting, wait for in-flight work up to timeoutMs. */
  async flush(timeoutMs = 10_000) {
    this._stopped = true;
    this._pump();
    const deadline = Date.now() + timeoutMs;
    while (this.pending > 0 && Date.now() < deadline) {
      await Promise.race([this._idle, sleep(200)]);
    }
    // Anything still queued goes to the outbox so nothing is lost.
    let item;
    while ((item = this.queue.shift()) !== undefined) {
      await this.outbox.append(item, { reason: 'bridge_stopping' });
    }
    return this.pending;
  }
}
