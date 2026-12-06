import fs from 'node:fs';
import { loadConfig } from './config.js';
import { createLogger } from './log.js';
import { Metrics } from './metrics.js';
import { StateStore } from './session/state.js';
import { SessionManager } from './session/manager.js';
import { baileysSocketFactory } from './session/socket-factory.js';
import { BackendClient } from './http/backend-client.js';
import { createServer } from './http/server.js';

export async function boot({
  env = process.env,
  socketFactory = baileysSocketFactory,
  logger,
  processHandlers = true,
} = {}) {
  const config = loadConfig(env);
  logger = logger || createLogger(config.logLevel);

  if (!config.webhookSecret) {
    logger.warn('BRIDGE_WEBHOOK_SECRET is not set - backend webhooks will be rejected unless the backend runs in DEBUG mode');
  }
  if (!config.apiSecret) {
    logger.warn('BRIDGE_API_SECRET/BRIDGE_WEBHOOK_SECRET unset - bridge HTTP API is unauthenticated (loopback only is strongly advised)');
  }

  fs.mkdirSync(config.sessionPath, { recursive: true });

  const metrics = new Metrics();
  const stateStore = new StateStore({ sessionsRoot: config.sessionPath, logger });
  await stateStore.load();

  const backend = new BackendClient({
    baseUrl: config.pythonBackendUrl,
    secret: config.webhookSecret,
    logger,
  });

  const manager = new SessionManager({
    config,
    logger,
    backend,
    stateStore,
    metrics,
    socketFactory,
  });

  const app = createServer({ config, logger, manager, backend, metrics });
  const server = app.listen(config.port, config.bindAddr);
  await new Promise((resolve, reject) => {
    server.once('listening', resolve);
    server.once('error', reject);
  });
  logger.info({ port: server.address()?.port, bind: config.bindAddr }, 'Baileys WhatsApp Bridge listening');

  let restoreTimer = null;
  if (config.restoreOnStart) {
    restoreTimer = setTimeout(() => {
      manager.restoreAll().catch((err) => logger.error({ err }, 'auto-restore failed'));
    }, config.restoreDelayMs);
  } else {
    logger.info('RESTORE_ON_START is disabled - waiting for an explicit POST /restore-all');
  }

  let shuttingDown = false;
  const shutdown = async (signal) => {
    if (shuttingDown) return;
    shuttingDown = true;
    logger.info({ signal }, 'graceful shutdown');
    if (restoreTimer) clearTimeout(restoreTimer);
    try {
      await manager.shutdown();
    } catch (err) {
      logger.error({ err }, 'manager shutdown failed');
    }
    await new Promise((resolve) => server.close(resolve));
    logger.info('shutdown complete');
  };

  if (processHandlers) {
    process.on('SIGTERM', () => shutdown('SIGTERM').then(() => process.exit(0)));
    process.on('SIGINT', () => shutdown('SIGINT').then(() => process.exit(0)));

    // Stanza-handler crashes inside the socket stack escape as unhandled
    // rejections (GHSA-mpch-h3qj-2v56). Flush state and exit cleanly so the
    // container restart policy brings the process back instead of a hard crash.
    const fatal = (kind) => async (err) => {
      logger.fatal({ err, kind }, 'fatal process error - shutting down');
      try {
        await Promise.race([
          manager.shutdown(),
          new Promise((resolve) => setTimeout(resolve, 10_000)),
        ]);
      } catch { /* best effort */ }
      process.exit(1);
    };
    process.on('unhandledRejection', fatal('unhandledRejection'));
    process.on('uncaughtException', fatal('uncaughtException'));
  }

  return { config, logger, metrics, backend, manager, app, server, shutdown };
}

// bridge.js is a thin entry that just imports this module — boot only when
// `node bridge.js` (or `node src/index.js`) was the invocation, so importing
// this module from tests has no side effects.
import { pathToFileURL } from 'node:url';
const invokedAsEntry = Boolean(process.argv[1])
  && /\/bridge\.js$|\/src\/index\.js$/.test(pathToFileURL(process.argv[1]).pathname);
if (invokedAsEntry) {
  boot().catch((err) => {
    console.error('bridge failed to start:', err);
    process.exit(1);
  });
}
