import os from 'node:os';
import fsp from 'node:fs/promises';
import path from 'node:path';
import { silentLogger } from '../../src/log.js';
import { loadConfig } from '../../src/config.js';

export async function tmpSessionsRoot() {
  return fsp.mkdtemp(path.join(os.tmpdir(), 'ueb-bridge-test-'));
}

export function testEnv(overrides = {}) {
  return {
    PORT: '0',
    BRIDGE_BIND_ADDR: '127.0.0.1',
    PYTHON_BACKEND_URL: 'http://127.0.0.1:9', // unroutable by default
    BRIDGE_WEBHOOK_SECRET: 'test-secret',
    BRIDGE_API_SECRET: 'test-secret',
    RESTORE_ON_START: '0',
    INIT_TIMEOUT_MS: '2000',
    RECONNECT_BASE_MS: '100',
    RECONNECT_MAX_MS: '1000',
    MESSAGE_POST_ATTEMPTS: '2',
    MESSAGE_POST_BACKOFF_MS: '50',
    FORWARD_TIMEOUT_MS: '3000',
    OUTBOX_DRAIN_INTERVAL_MS: '600000',
    SOCKET_CREATION_PER_MINUTE: '100',
    RESTORE_DELAY_MS: '10',
    OFFLINE_WINDOW_HOURS: '12',
    ...overrides,
  };
}

export function testConfig(overrides = {}) {
  const env = testEnv(overrides.env || {});
  const cfg = loadConfig(env);
  return { ...cfg, ...overrides };
}

export const logger = silentLogger();

export async function httpJson(url, { method = 'GET', body, headers = {} } = {}) {
  const res = await fetch(url, {
    method,
    headers: { 'Content-Type': 'application/json', ...headers },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  let data = null;
  const text = await res.text();
  try { data = JSON.parse(text); } catch { data = text; }
  return { status: res.status, data, headers: res.headers };
}

export const AUTH = { 'X-Bridge-Secret': 'test-secret' };
