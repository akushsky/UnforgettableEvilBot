import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import fsp from 'node:fs/promises';
import { Forwarder } from '../../src/pipeline/forwarder.js';
import { Outbox } from '../../src/pipeline/outbox.js';
import { Metrics } from '../../src/metrics.js';
import { tmpSessionsRoot, testConfig, logger } from '../helpers/ctx.js';

const tick = (ms = 50) => new Promise((r) => setTimeout(r, ms));

function makeBackend(behavior) {
  return {
    authFailed: false,
    calls: [],
    async postMessage(payload) {
      this.calls.push(payload);
      return behavior(payload, this.calls.length);
    },
  };
}

async function makeForwarder(backend, config = {}) {
  const root = await tmpSessionsRoot();
  const outbox = new Outbox({ sessionsRoot: root, userId: 'u1', logger });
  const fwd = new Forwarder({
    userId: 'u1',
    backend,
    outbox,
    config: testConfig({
      sessionPath: root,
      messagePostAttempts: 3,
      messagePostBackoffMs: 5,
      forwardConcurrency: 4,
      queueMaxSize: 50,
      ...config,
    }),
    logger,
    metrics: new Metrics(),
  });
  return { fwd, outbox, root };
}

const payload = (id = 'm1') => ({ userId: 'u1', messageId: id, chatId: 'a@s.whatsapp.net', content: 'hi', timestamp: new Date().toISOString() });

describe('Forwarder', () => {
  test('delivers 2xx', async () => {
    const backend = makeBackend(async () => ({ ok: true, status: 200 }));
    const { fwd } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 1);
  });

  test('retries 5xx then outboxes', async () => {
    const backend = makeBackend(async () => ({ ok: false, status: 500, retryable: true }));
    const { fwd, outbox } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 3, 'attempts=3');
    assert.equal(outbox.pendingCount(), 1);
    assert.equal(outbox.records[0].status, 'pending');
  });

  test('retries network error then outboxes', async () => {
    const backend = makeBackend(async () => ({ ok: false, status: null, error: 'ECONNREFUSED', retryable: true }));
    const { fwd, outbox } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 3);
    assert.equal(outbox.pendingCount(), 1);
  });

  test('4xx other than 429/401 -> rejected, no retries', async () => {
    const backend = makeBackend(async () => ({ ok: false, status: 422, retryable: false }));
    const { fwd, outbox } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 1, 'no retries on final 4xx');
    assert.equal(outbox.records[0].status, 'rejected');
    assert.equal(outbox.records[0].httpStatus, 422);
  });

  test('429 is retryable', async () => {
    let n = 0;
    const backend = makeBackend(async () => ({ ok: false, status: 429, retryable: true }));
    const { fwd, outbox } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 3);
    assert.equal(outbox.pendingCount(), 1);
  });

  test('401 latches into outbox pending', async () => {
    const backend = makeBackend(async () => ({ ok: false, status: 401, retryable: false }));
    const { fwd, outbox } = await makeForwarder(backend);
    await fwd.enqueue(payload());
    await fwd.flush(2000);
    assert.equal(backend.calls.length, 1);
    assert.equal(outbox.records[0].reason, 'bridge_auth_failed');
    assert.equal(outbox.records[0].status, 'pending');
  });

  test('queue overflow goes to outbox, never dropped', async () => {
    // concurrency 1, first message hangs -> queue fills
    const backend = makeBackend(async (p, n) => (n === 1 ? new Promise(() => {}) : { ok: true }));
    const { fwd, outbox } = await makeForwarder(backend, { queueMaxSize: 3, forwardConcurrency: 1 });
    await fwd.enqueue(payload('stuck'));
    for (let i = 0; i < 5; i++) await fwd.enqueue(payload(`m${i}`));
    // 3 in queue, 1 in flight -> 2 overflow to outbox
    assert.equal(outbox.pendingCount(), 2);
    await fwd.flush(50);
    // flush pushes the still-queued items to outbox too
    assert.ok(outbox.pendingCount() >= 2);
  });

  test('flush drains remaining queue into outbox on stop', async () => {
    const backend = makeBackend(async () => new Promise(() => {})); // hangs
    const { fwd, outbox } = await makeForwarder(backend, { forwardConcurrency: 1 });
    await fwd.enqueue(payload('a'));
    await fwd.enqueue(payload('b'));
    await fwd.flush(100);
    assert.ok(outbox.pendingCount() >= 1, 'queued item saved to outbox');
  });
});
