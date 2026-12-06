const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

/**
 * HTTP client for the Python backend webhooks. Uses global fetch with
 * AbortSignal timeouts; returns structured results instead of throwing so
 * callers can apply retry policy without try/catch noise.
 *
 * A 401 means the shared secret is wrong — retrying cannot fix that, so the
 * client latches `authFailed` and the bridge reports unhealthy until restart.
 */
export class BackendClient {
  constructor({ baseUrl, secret = '', logger, onAuthFailed } = {}) {
    this.baseUrl = (baseUrl || 'http://127.0.0.1:9876').replace(/\/+$/, '');
    this.secret = secret;
    this.logger = logger;
    this.onAuthFailed = onAuthFailed || (() => {});
    this.authFailed = false;
  }

  headers(extra = {}) {
    const headers = { 'User-Agent': 'WhatsApp-Bridge/1.0', ...extra };
    if (this.secret) headers['X-Bridge-Secret'] = this.secret;
    return headers;
  }

  /**
   * One HTTP attempt. Result: { ok, status, data, error, retryable }.
   * `ok` is any 2xx. `retryable` = network error / 429 / 5xx (except 401).
   */
  async request(method, urlPath, { body, timeoutMs = 10_000 } = {}) {
    const url = `${this.baseUrl}${urlPath}`;
    let response;
    try {
      response = await fetch(url, {
        method,
        headers: this.headers(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
        body: body !== undefined ? JSON.stringify(body) : undefined,
        signal: AbortSignal.timeout(timeoutMs),
      });
    } catch (err) {
      return { ok: false, status: null, data: null, error: err.name === 'TimeoutError' ? 'timeout' : (err.code || err.message), retryable: true };
    }

    let data = null;
    try {
      data = await response.json();
    } catch { /* non-JSON body is fine */ }

    if (response.status === 401) {
      if (!this.authFailed) {
        this.authFailed = true;
        this.logger.error(
          'backend rejected X-Bridge-Secret (HTTP 401) - BRIDGE_WEBHOOK_SECRET is missing or does not match; message forwarding disabled until restart'
        );
        this.onAuthFailed();
      }
      return { ok: false, status: 401, data, error: 'unauthorized', retryable: false };
    }

    const retryable = response.status === 429 || response.status >= 500;
    return { ok: response.ok, status: response.status, data, error: response.ok ? null : `HTTP ${response.status}`, retryable };
  }

  /** request with retries on retryable results. */
  async requestWithRetry(method, urlPath, { body, timeoutMs = 10_000, attempts = 3, backoffMs = 1000 } = {}) {
    let last;
    for (let attempt = 1; attempt <= attempts; attempt += 1) {
      last = await this.request(method, urlPath, { body, timeoutMs });
      if (last.ok || !last.retryable || attempt === attempts) return last;
      await sleep(backoffMs * attempt);
    }
    return last;
  }

  async health() {
    return this.request('GET', '/webhook/whatsapp/health', { timeoutMs: 5000 });
  }

  /** -> { ok, userIds: string[] | null } — null when the roster is unusable. */
  async activeUsers({ attempts = 5, timeoutMs = 10_000 } = {}) {
    for (let attempt = 1; attempt <= attempts; attempt += 1) {
      const res = await this.request('GET', '/webhook/whatsapp/active-users', { timeoutMs });
      if (res.ok && Array.isArray(res.data?.active_users)) {
        return { ok: true, userIds: res.data.active_users.map((u) => u.id.toString()) };
      }
      if (attempt < attempts) await sleep(attempt * 3000);
    }
    return { ok: false, userIds: null };
  }

  notifyConnected({ userId, clientInfo }) {
    return this.requestWithRetry('POST', '/webhook/whatsapp/connected', {
      body: { userId, timestamp: new Date().toISOString(), clientInfo },
      timeoutMs: 10_000,
      attempts: 3,
    });
  }

  notifyDisconnected({ userId, clientInfo }) {
    return this.requestWithRetry('POST', '/webhook/whatsapp/disconnected', {
      body: { userId, timestamp: new Date().toISOString(), clientInfo },
      timeoutMs: 10_000,
      attempts: 3,
    });
  }

  postMessage(payload, { timeoutMs = 15_000 } = {}) {
    return this.request('POST', '/webhook/whatsapp/message', { body: payload, timeoutMs });
  }
}
