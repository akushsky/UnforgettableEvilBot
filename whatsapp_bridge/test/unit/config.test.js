import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { loadConfig, BridgeConfigError } from '../../src/config.js';

describe('loadConfig', () => {
  test('defaults', () => {
    const c = loadConfig({});
    assert.equal(c.port, 3000);
    assert.equal(c.bindAddr, '127.0.0.1');
    assert.equal(c.pythonBackendUrl, 'http://127.0.0.1:9876');
    assert.equal(c.offlineWindowHours, 12);
    assert.equal(c.forwardConcurrency, 4);
    assert.equal(c.maxReconnectsPerHour, 20);
    assert.equal(c.socketCreationPerMinute, 5);
    assert.equal(c.countryCode, 'US');
    assert.equal(c.outboxRetentionDays, 7);
    assert.equal(c.restoreOnStart, true);
  });

  test('BRIDGE_API_SECRET defaults to BRIDGE_WEBHOOK_SECRET', () => {
    const c = loadConfig({ BRIDGE_WEBHOOK_SECRET: 's3cr3t' });
    assert.equal(c.apiSecret, 's3cr3t');
    const c2 = loadConfig({ BRIDGE_WEBHOOK_SECRET: 'a', BRIDGE_API_SECRET: 'b' });
    assert.equal(c2.apiSecret, 'b');
  });

  test('RESTORE_ON_START parsing', () => {
    assert.equal(loadConfig({ RESTORE_ON_START: '0' }).restoreOnStart, false);
    assert.equal(loadConfig({ RESTORE_ON_START: 'false' }).restoreOnStart, false);
    assert.equal(loadConfig({ RESTORE_ON_START: '1' }).restoreOnStart, true);
  });

  test('garbage int fails fast', () => {
    assert.throws(() => loadConfig({ PORT: 'abc' }), BridgeConfigError);
    assert.throws(() => loadConfig({ MAX_PAIRING_QR_SESSIONS: 'lots' }), BridgeConfigError);
  });

  test('out-of-range values rejected', () => {
    assert.throws(() => loadConfig({ PORT: '70000' }), BridgeConfigError);
    assert.throws(() => loadConfig({ RECONNECT_MAX_MS: '10', RECONNECT_BASE_MS: '30000' }), BridgeConfigError);
  });

  test('garbage bool fails fast', () => {
    assert.throws(() => loadConfig({ RESTORE_ON_START: 'maybe' }), BridgeConfigError);
  });

  test('bad backend URL fails fast', () => {
    assert.throws(() => loadConfig({ PYTHON_BACKEND_URL: 'not a url' }), BridgeConfigError);
    assert.throws(() => loadConfig({ PYTHON_BACKEND_URL: 'ftp://x' }), BridgeConfigError);
  });

  test('trailing slash stripped from backend URL', () => {
    assert.equal(loadConfig({ PYTHON_BACKEND_URL: 'http://127.0.0.1:9876/' }).pythonBackendUrl, 'http://127.0.0.1:9876');
  });
});
