import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import {
  PairingBudget,
  PairingError,
  normalizePhoneNumber,
  assertValidPhone,
  classifyClose,
  disconnectStatusCode,
  CLOSE,
} from '../../src/session/pairing.js';

describe('normalizePhoneNumber / assertValidPhone', () => {
  test('strips punctuation', () => {
    assert.equal(normalizePhoneNumber('+972-50-123-4567'), '972501234567');
  });
  test('rejects short', () => {
    assert.throws(() => assertValidPhone('+1234'), (e) => e instanceof PairingError && e.httpStatus === 400);
  });
  test('rejects empty', () => {
    assert.throws(() => assertValidPhone(''), PairingError);
  });
  test('accepts 8+ digits', () => {
    assert.equal(assertValidPhone('12345678'), '12345678');
  });
});

describe('PairingBudget', () => {
  test('consumes up to max then refuses', () => {
    const b = new PairingBudget(2);
    assert.equal(b.tryConsume(), true);
    assert.equal(b.tryConsume(), true);
    assert.equal(b.tryConsume(), false);
    assert.equal(b.exhausted, true);
  });
  test('reset restores', () => {
    const b = new PairingBudget(1);
    b.tryConsume();
    b.reset();
    assert.equal(b.tryConsume(), true);
  });
});

describe('disconnectStatusCode', () => {
  test('Boom shape', () => {
    assert.equal(disconnectStatusCode({ error: { output: { statusCode: 428 } } }), 428);
  });
  test('missing', () => {
    assert.equal(disconnectStatusCode({}), null);
    assert.equal(disconnectStatusCode(undefined), null);
  });
});

describe('classifyClose', () => {
  test('515 -> reconnect_now always', () => {
    assert.equal(classifyClose(CLOSE.restartRequired, {}).action, 'reconnect_now');
    assert.equal(classifyClose(CLOSE.restartRequired, { pairingActive: true }).action, 'reconnect_now');
  });
  test('428 during pairing -> terminal pairing_blocked', () => {
    const v = classifyClose(428, { pairingActive: true, pairSucceeded: false });
    assert.equal(v.action, 'terminal');
    assert.equal(v.state, 'pairing_blocked');
  });
  test('428 on established -> backoff reconnect', () => {
    const v = classifyClose(428, { pairingActive: false });
    assert.equal(v.action, 'reconnect_backoff');
  });
  test('428 after pair-success -> backoff (link already done)', () => {
    const v = classifyClose(428, { pairingActive: true, pairSucceeded: true });
    assert.equal(v.action, 'reconnect_backoff');
  });
  test('401 established -> logged_out', () => {
    const v = classifyClose(401, {});
    assert.equal(v.action, 'terminal');
    assert.equal(v.state, 'logged_out');
  });
  test('401 during pairing -> pairing_blocked', () => {
    const v = classifyClose(401, { pairingActive: true, pairSucceeded: true });
    assert.equal(v.state, 'pairing_blocked');
  });
  test('516 after pair-success -> pairing_blocked', () => {
    const v = classifyClose(516, { pairingActive: true, pairSucceeded: true });
    assert.equal(v.state, 'pairing_blocked');
  });
  test('440/403/411/500 -> degraded', () => {
    for (const code of [440, 403, 411, 500]) {
      const v = classifyClose(code, {});
      assert.equal(v.state, 'degraded', `code ${code}`);
    }
  });
  test('408/503 established -> backoff', () => {
    for (const code of [408, 503]) {
      assert.equal(classifyClose(code, {}).action, 'reconnect_backoff');
    }
  });
  test('408 during pairing -> wait_explicit', () => {
    assert.equal(classifyClose(408, { pairingActive: true }).action, 'wait_explicit');
  });
  test('unknown code established -> backoff', () => {
    assert.equal(classifyClose(999, {}).action, 'reconnect_backoff');
  });
});
