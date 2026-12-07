import path from 'node:path';

export class BridgeConfigError extends Error {
  constructor(message) {
    super(message);
    this.name = 'BridgeConfigError';
  }
}

function intEnv(env, name, fallback, { min = 1, max = Number.MAX_SAFE_INTEGER } = {}) {
  const raw = env[name];
  if (raw === undefined || String(raw).trim() === '') return fallback;
  const trimmed = String(raw).trim();
  if (!/^-?\d+$/.test(trimmed)) {
    throw new BridgeConfigError(`${name} must be an integer, got "${raw}"`);
  }
  const value = Number.parseInt(trimmed, 10);
  if (value < min || value > max) {
    throw new BridgeConfigError(`${name} must be between ${min} and ${max}, got ${value}`);
  }
  return value;
}

function boolEnv(env, name, fallback) {
  const raw = env[name];
  if (raw === undefined || String(raw).trim() === '') return fallback;
  const v = String(raw).trim().toLowerCase();
  if (['1', 'true', 'yes', 'on'].includes(v)) return true;
  if (['0', 'false', 'no', 'off'].includes(v)) return false;
  throw new BridgeConfigError(`${name} must be a boolean (1/0/true/false), got "${raw}"`);
}

function strEnv(env, name, fallback) {
  const raw = env[name];
  if (raw === undefined || String(raw).trim() === '') return fallback;
  return String(raw).trim();
}

function urlEnv(env, name, fallback) {
  const value = strEnv(env, name, fallback);
  try {
    const u = new URL(value);
    if (!['http:', 'https:'].includes(u.protocol)) {
      throw new BridgeConfigError(`${name} must be http(s), got "${value}"`);
    }
    return value.replace(/\/+$/, '');
  } catch (e) {
    if (e instanceof BridgeConfigError) throw e;
    throw new BridgeConfigError(`${name} is not a valid URL: "${value}"`);
  }
}

/**
 * Parse and validate every environment variable the bridge uses.
 * Garbage input throws BridgeConfigError so the process fails fast at boot
 * instead of running with half-parsed settings.
 */
export function loadConfig(env = process.env) {
  const webhookSecret = strEnv(env, 'BRIDGE_WEBHOOK_SECRET', '');
  const apiSecret = strEnv(env, 'BRIDGE_API_SECRET', webhookSecret);
  const countryCode = strEnv(env, 'COUNTRY_CODE', 'US');
  if (!/^[A-Za-z]{2}$/.test(countryCode)) {
    throw new BridgeConfigError(`COUNTRY_CODE must be a 2-letter code, got "${countryCode}"`);
  }

  const reconnectBaseMs = intEnv(env, 'RECONNECT_BASE_MS', 30_000, { min: 100 });
  const reconnectMaxMs = intEnv(env, 'RECONNECT_MAX_MS', 600_000, { min: 1000 });
  if (reconnectMaxMs < reconnectBaseMs) {
    throw new BridgeConfigError(
      `RECONNECT_MAX_MS (${reconnectMaxMs}) must be >= RECONNECT_BASE_MS (${reconnectBaseMs})`
    );
  }

  return {
    pythonBackendUrl: urlEnv(env, 'PYTHON_BACKEND_URL', 'http://127.0.0.1:9876'),
    webhookSecret,
    apiSecret,
    sessionPath: path.resolve(strEnv(env, 'WHATSAPP_SESSION_PATH', './sessions')),
    port: intEnv(env, 'PORT', 3000, { min: 0, max: 65535 }),
    bindAddr: strEnv(env, 'BRIDGE_BIND_ADDR', '127.0.0.1'),
    restoreOnStart: boolEnv(env, 'RESTORE_ON_START', true),
    initTimeoutMs: intEnv(env, 'INIT_TIMEOUT_MS', 45_000, { min: 1000 }),
    maxInitRetries: intEnv(env, 'MAX_INIT_RETRIES', 2, { min: 1, max: 10 }),
    restoreDelayMs: intEnv(env, 'RESTORE_DELAY_MS', 8_000, { min: 0 }),
    messagePostAttempts: intEnv(env, 'MESSAGE_POST_ATTEMPTS', 3, { min: 1, max: 10 }),
    messagePostBackoffMs: intEnv(env, 'MESSAGE_POST_BACKOFF_MS', 1_000, { min: 50 }),
    maxPairingQrSessions: intEnv(env, 'MAX_PAIRING_QR_SESSIONS', 3, { min: 1, max: 20 }),
    reconnectBaseMs,
    reconnectMaxMs,
    offlineWindowHours: intEnv(env, 'OFFLINE_WINDOW_HOURS', 12, { min: 1, max: 24 * 14 }),
    forwardConcurrency: intEnv(env, 'FORWARD_CONCURRENCY', 4, { min: 1, max: 32 }),
    maxReconnectsPerHour: intEnv(env, 'MAX_RECONNECTS_PER_HOUR', 20, { min: 1 }),
    socketCreationPerMinute: intEnv(env, 'SOCKET_CREATION_PER_MINUTE', 5, { min: 1 }),
    countryCode: countryCode.toUpperCase(),
    outboxRetentionDays: intEnv(env, 'OUTBOX_RETENTION_DAYS', 7, { min: 1, max: 90 }),
    queueMaxSize: intEnv(env, 'QUEUE_MAX_SIZE', 500, { min: 10 }),
    outboxDrainIntervalMs: intEnv(env, 'OUTBOX_DRAIN_INTERVAL_MS', 60_000, { min: 1000 }),
    forwardTimeoutMs: intEnv(env, 'FORWARD_TIMEOUT_MS', 15_000, { min: 1000 }),
    mediaEnabled: boolEnv(env, 'MEDIA_ENABLED', true),
    mediaMaxBytes: intEnv(env, 'MEDIA_MAX_BYTES', 8_388_608, { min: 1 }),
    mediaTimeoutMs: intEnv(env, 'MEDIA_TIMEOUT_MS', 15_000, { min: 1000 }),
    logLevel: strEnv(env, 'LOG_LEVEL', 'info'),
  };
}
