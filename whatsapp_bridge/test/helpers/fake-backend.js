import http from 'node:http';

/**
 * Fake Python backend: real HTTP server recording every webhook call so
 * contract tests can assert payloads, and controllable per-route behavior.
 */
export class FakeBackend {
  constructor() {
    this.calls = []; // { method, path, body, headers }
    this.messageStatus = 200;   // status code for POST /webhook/whatsapp/message
    this.activeUsers = [];      // [{id, ...}]
    this.activeUsersStatus = 200;
    this.healthStatus = 200;
    this.failMessages = 0;      // N first message posts to fail with messageStatus
    this._msgAttempts = 0;
  }

  async start() {
    this.server = http.createServer((req, res) => this._handle(req, res));
    await new Promise((resolve) => this.server.listen(0, '127.0.0.1', resolve));
    this.port = this.server.address().port;
    this.url = `http://127.0.0.1:${this.port}`;
    return this;
  }

  async stop() {
    if (this.server) await new Promise((resolve) => this.server.close(resolve));
  }

  _handle(req, res) {
    let body = '';
    req.on('data', (c) => { body += c; });
    req.on('end', () => {
      let json = null;
      try { json = body ? JSON.parse(body) : null; } catch { /* ignore */ }
      this.calls.push({ method: req.method, path: req.url, body: json, headers: req.headers });
      const send = (status, obj) => {
        res.writeHead(status, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify(obj));
      };

      if (req.url === '/webhook/whatsapp/health') return send(this.healthStatus, { ok: this.healthStatus === 200 });
      if (req.url === '/webhook/whatsapp/active-users') {
        return send(this.activeUsersStatus, { active_users: this.activeUsers });
      }
      if (req.url === '/webhook/whatsapp/message') {
        this._msgAttempts += 1;
        if (this._msgAttempts <= this.failMessages) return send(this.messageStatus, { error: 'injected failure' });
        return send(this.messageStatus, { ok: true });
      }
      if (req.url === '/webhook/whatsapp/connected') return send(200, { ok: true });
      if (req.url === '/webhook/whatsapp/disconnected') return send(200, { ok: true });
      return send(404, { error: 'unknown route' });
    });
  }

  callsTo(path) {
    return this.calls.filter((c) => c.path === path);
  }

  get messageCalls() {
    return this.callsTo('/webhook/whatsapp/message');
  }
}
