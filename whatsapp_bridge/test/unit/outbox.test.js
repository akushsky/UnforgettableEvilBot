import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import fsp from 'node:fs/promises';
import { Outbox } from '../../src/pipeline/outbox.js';
import { tmpSessionsRoot, logger } from '../helpers/ctx.js';

const msg = (id) => ({ messageId: id, chatId: 'a@s.whatsapp.net', content: 'x', userId: 'u1' });

describe('Outbox', () => {
  test('append persists pending record', async () => {
    const root = await tmpSessionsRoot();
    const box = new Outbox({ sessionsRoot: root, userId: 'u1', retentionDays: 7, logger, sender: async () => ({ ok: true }) });
    await box.append(msg('m1'), { reason: 'forward_failed' });
    assert.equal(box.pendingCount(), 1);
    const raw = await fsp.readFile(box.file, 'utf8');
    const rec = JSON.parse(raw.trim());
    assert.equal(rec.messageId, 'm1');
    assert.equal(rec.status, 'pending');
    assert.equal(rec.reason, 'forward_failed');
  });

  test('dedupes pending by messageId', async () => {
    const root = await tmpSessionsRoot();
    const box = new Outbox({ sessionsRoot: root, userId: 'u1', logger, sender: async () => ({ ok: true }) });
    await box.append(msg('m1'), {});
    const res = await box.append(msg('m1'), {});
    assert.equal(res.deduped, true);
    assert.equal(box.pendingCount(), 1);
  });

  test('drain delivers pending and removes them', async () => {
    const root = await tmpSessionsRoot();
    const sent = [];
    const box = new Outbox({
      sessionsRoot: root, userId: 'u1', logger,
      sender: async (m) => { sent.push(m); return { ok: true }; },
    });
    await box.append(msg('m1'), {});
    await box.append(msg('m2'), {});
    const res = await box.drain();
    assert.equal(res.delivered, 2);
    assert.equal(box.pendingCount(), 0);
    assert.deepEqual(sent.map((m) => m.messageId), ['m1', 'm2']);
  });

  test('drain keeps failures for next round', async () => {
    const root = await tmpSessionsRoot();
    let calls = 0;
    const box = new Outbox({
      sessionsRoot: root, userId: 'u1', logger,
      sender: async () => { calls += 1; return { ok: false }; },
    });
    await box.append(msg('m1'), {});
    await box.drain();
    assert.equal(calls, 1);
    assert.equal(box.pendingCount(), 1);
  });

  test('rejected records are kept but never resent', async () => {
    const root = await tmpSessionsRoot();
    let calls = 0;
    const box = new Outbox({
      sessionsRoot: root, userId: 'u1', logger,
      sender: async () => { calls += 1; return { ok: true }; },
    });
    await box.append(msg('m1'), { status: 'rejected', reason: 'rejected_by_backend', httpStatus: 422 });
    const res = await box.drain();
    assert.equal(calls, 0);
    assert.equal(res.delivered, 0);
    assert.equal(box.records.length, 1);
  });

  test('expired records are dropped on drain', async () => {
    const root = await tmpSessionsRoot();
    const box = new Outbox({ sessionsRoot: root, userId: 'u1', retentionDays: 1, logger, sender: async () => ({ ok: true }) });
    await box.append(msg('old'), {});
    box.records[0].recordedAt = new Date(Date.now() - 3 * 24 * 3600_000).toISOString();
    const res = await box.drain();
    assert.equal(res.expired, 1);
    assert.equal(box.pendingCount(), 0);
  });

  test('reload from disk preserves records', async () => {
    const root = await tmpSessionsRoot();
    const box1 = new Outbox({ sessionsRoot: root, userId: 'u1', logger, sender: async () => ({ ok: false }) });
    await box1.append(msg('m1'), {});
    const box2 = new Outbox({ sessionsRoot: root, userId: 'u1', logger, sender: async () => ({ ok: false }) });
    await box2.load();
    assert.equal(box2.pendingCount(), 1);
    assert.equal(box2.records[0].messageId, 'm1');
  });
});
