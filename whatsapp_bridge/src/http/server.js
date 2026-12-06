import crypto from 'node:crypto';
import express from 'express';
import QRCode from 'qrcode';
import { normalizePhoneNumber } from '../session/pairing.js';

function secretsEqual(a, b) {
  const ba = Buffer.from(String(a || ''));
  const bb = Buffer.from(String(b || ''));
  return ba.length === bb.length && ba.length > 0 && crypto.timingSafeEqual(ba, bb);
}

/**
 * Express app for the bridge HTTP API. All routes except GET /health require
 * `X-Bridge-Secret` matching BRIDGE_API_SECRET (default: BRIDGE_WEBHOOK_SECRET)
 * when a secret is configured. GET /health without the secret returns only
 * `{status, clients}`.
 */
export function createServer({ config, logger, manager, backend, metrics }) {
  const app = express();
  app.disable('x-powered-by');
  // These routes must accept an EMPTY body even when a caller sends
  // Content-Type: application/json — skip the parser for them entirely.
  const jsonParser = express.json({ limit: '256kb' });
  app.use((req, res, next) => {
    if (req.method === 'POST' && (req.path === '/restore-all' || req.path === '/cleanup-stale-state')) return next();
    return jsonParser(req, res, next);
  });

  const secretConfigured = Boolean(config.apiSecret);

  app.use((req, res, next) => {
    if (req.path === '/health') return next();
    if (!secretConfigured) return next();
    if (!secretsEqual(req.get('X-Bridge-Secret'), config.apiSecret)) {
      return res.status(401).json({ error: 'unauthorized' });
    }
    return next();
  });

  const wrap = (fn) => async (req, res) => {
    try {
      await fn(req, res);
    } catch (err) {
      const status = err?.httpStatus || err?.statusCode || 500;
      logger.error({ err, path: req.path }, 'route error');
      res.status(status).json({ error: err.message || 'internal error', success: false });
    }
  };

  /* ------------------------------- health -------------------------------- */

  app.get('/health', async (req, res) => {
    const authed = !secretConfigured || secretsEqual(req.get('X-Bridge-Secret'), config.apiSecret);
    const body = { clients: manager.clientCount };
    if (authed) {
      body.clientInfo = manager.clientInfo();
      body.restoreRunning = Boolean(manager.restorePromise);
    }
    if (backend.authFailed) {
      return res.status(503).json({
        status: 'unhealthy',
        error: 'bridge_auth_failed',
        message: 'Backend rejected X-Bridge-Secret - BRIDGE_WEBHOOK_SECRET is misconfigured; message forwarding is disabled',
        ...body,
      });
    }
    return res.json({ status: 'ok', ...body });
  });

  /* ------------------------------ metrics -------------------------------- */

  app.get('/metrics', (req, res) => {
    for (const [userId, b] of manager.bundles) {
      metrics.setOutboxPending(userId, b.outbox.pendingCount());
    }
    res.type('text/plain; version=0.0.4').send(metrics.render());
  });

  /* ------------------------------ sessions -------------------------------- */

  app.post('/initialize/:userId', wrap(async (req, res) => {
    const result = await manager.initialize(req.params.userId);
    res.json(result);
  }));

  app.post('/pair-code/:userId', wrap(async (req, res) => {
    const phone = normalizePhoneNumber(req.body?.phone);
    if (!phone || phone.length < 8) {
      return res.status(400).json({ error: 'phone is required (digits, min 8)', success: false });
    }
    const result = await manager.pairCode(req.params.userId, phone);
    res.json(result);
  }));

  app.get('/pair-code/:userId', (req, res) => {
    const stored = manager.pairCodeStatus(req.params.userId);
    if (!stored) return res.status(404).json({ error: 'Pairing code not available' });
    res.json(stored);
  });

  app.get('/qr/:userId', wrap(async (req, res) => {
    const qr = manager.qrFor(req.params.userId);
    if (!qr) return res.status(404).json({ error: 'QR code not available' });
    const qrImage = await QRCode.toDataURL(qr, {
      errorCorrectionLevel: 'M',
      type: 'image/png',
      width: 256,
    });
    res.json({ success: true, qrCode: qrImage, timestamp: new Date().toISOString() });
  }));

  app.get('/status/:userId', wrap(async (req, res) => {
    res.json(await manager.statusFor(req.params.userId));
  }));

  app.get('/chats/:userId', wrap(async (req, res) => {
    const chats = await manager.chatsFor(req.params.userId);
    if (chats === null) {
      return res.status(404).json({ error: 'Client not found', chats: [] });
    }
    res.json({ chats });
  }));

  app.post('/disconnect/:userId', wrap(async (req, res) => {
    const reason = req.body?.reason || 'admin_request';
    const result = await manager.disconnect(req.params.userId, reason);
    res.status(result.success ? 200 : 400).json(result);
  }));

  app.post('/reconnect/:userId', wrap(async (req, res) => {
    const reason = req.body?.reason || 'admin_request';
    const result = await manager.reconnect(req.params.userId, reason);
    res.status(result.success ? 200 : 400).json(result);
  }));

  app.post('/cleanup/:userId', wrap(async (req, res) => {
    res.json(await manager.cleanup(req.params.userId));
  }));

  app.post('/restart/:userId', wrap(async (req, res) => {
    res.json(await manager.restart(req.params.userId));
  }));

  app.post('/restore-all', wrap(async (_req, res) => {
    const results = await manager.restoreAll();
    res.json({ message: 'Restoration initiated', results });
  }));

  app.post('/cleanup-stale-state', wrap(async (_req, res) => {
    res.json(await manager.cleanupStaleState());
  }));

  /* --------------------------- error handler ------------------------------ */

  // JSON error handler (body-parser failures land here).
  // eslint-disable-next-line no-unused-vars
  app.use((err, _req, res, _next) => {
    logger.error({ err }, 'unhandled route error');
    res.status(err?.status || 500).json({ error: err?.message || 'internal error', success: false });
  });

  return app;
}
