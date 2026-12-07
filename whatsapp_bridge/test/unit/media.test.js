import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { fetchMedia } from '../../src/pipeline/media.js';
import { BridgeSession } from '../../src/session/session.js';
import { ChatStore } from '../../src/store/chats.js';
import { Metrics } from '../../src/metrics.js';
import { makeFakeFactory } from '../helpers/fake-socket.js';
import { tmpSessionsRoot, testConfig, logger } from '../helpers/ctx.js';

const imgMsg = (mimetype = 'image/jpeg') => ({
  key: { id: 'M1', remoteJid: '972501111111@s.whatsapp.net', fromMe: false },
  message: { imageMessage: { mimetype, caption: 'pic' } },
  messageTimestamp: 1700000000,
});

const audioMsg = (mimetype = 'audio/ogg; codecs=opus') => ({
  key: { id: 'A1', remoteJid: '972501111111@s.whatsapp.net', fromMe: false },
  message: { audioMessage: { mimetype, ptt: true, seconds: 3 } },
  messageTimestamp: 1700000000,
});

const textMsg = () => ({
  key: { id: 'T1', remoteJid: '972501111111@s.whatsapp.net', fromMe: false },
  message: { conversation: 'plain text' },
  messageTimestamp: 1700000000,
});

class FakeMetrics {
  constructor() { this.calls = []; }
  inc(name, labels) { this.calls.push({ name, labels }); }
  reasons() { return this.calls.map((c) => c.labels?.reason); }
}

describe('fetchMedia', () => {
  test('image happy path: base64, mimeType, size', async () => {
    const bytes = Buffer.from('jpeg-bytes');
    const res = await fetchMedia(imgMsg(), {
      maxBytes: 1024,
      timeoutMs: 1000,
      download: async () => bytes,
    });
    assert.deepEqual(res, {
      kind: 'image',
      mimeType: 'image/jpeg',
      base64: bytes.toString('base64'),
      size: bytes.length,
    });
    assert.deepEqual(Buffer.from(res.base64, 'base64'), bytes);
  });

  test('png and webp images are supported', async () => {
    const bytes = Buffer.from('img');
    for (const mimetype of ['image/png', 'image/webp']) {
      const res = await fetchMedia(imgMsg(mimetype), { download: async () => bytes });
      assert.equal(res.kind, 'image');
      assert.equal(res.mimeType, mimetype);
    }
  });

  test('audio happy path: voice note (ptt) with codec params', async () => {
    const bytes = Buffer.from('opus-bytes');
    const res = await fetchMedia(audioMsg(), {
      maxBytes: 1024,
      timeoutMs: 1000,
      download: async () => bytes,
    });
    assert.deepEqual(res, {
      kind: 'audio',
      mimeType: 'audio/ogg',
      base64: bytes.toString('base64'),
      size: bytes.length,
    });
  });

  test('unsupported kinds return null without calling download', async () => {
    let called = 0;
    const download = async () => { called += 1; return Buffer.from('x'); };
    const unsupported = [
      { message: { videoMessage: { mimetype: 'video/mp4' } } },
      { message: { documentMessage: { mimetype: 'application/pdf' } } },
      { message: { stickerMessage: { mimetype: 'image/webp' } } },
      { message: { ptvMessage: {} } },
      imgMsg('image/gif'),           // image kind but unsupported mime
      audioMsg('video/mp4'),         // audio kind but non-audio mime
      { message: { conversation: 'hi' } },
      { message: {} },
      null,
      {},
    ];
    for (const msg of unsupported) {
      assert.equal(await fetchMedia(msg, { download }), null, JSON.stringify(msg));
    }
    assert.equal(called, 0);
  });

  test('buffer larger than maxBytes -> null + too_large metric', async () => {
    const metrics = new FakeMetrics();
    const res = await fetchMedia(imgMsg(), {
      maxBytes: 4,
      timeoutMs: 1000,
      download: async () => Buffer.from('12345'),
      metrics,
      userId: 'u1',
    });
    assert.equal(res, null);
    assert.deepEqual(metrics.calls, [
      { name: 'bridge_media_skipped_total', labels: { user_id: 'u1', reason: 'too_large' } },
    ]);
  });

  test('download throwing -> null + error metric + warn log with no text/JIDs', async () => {
    const metrics = new FakeMetrics();
    const warnings = [];
    const log = { warn: (obj, msg) => warnings.push({ obj, msg }), child: () => log };
    const res = await fetchMedia(imgMsg(), {
      maxBytes: 1024,
      timeoutMs: 1000,
      download: async () => { throw new Error('download blew up for 972501111111@s.whatsapp.net caption pic'); },
      metrics,
      userId: 'u1',
      logger: log,
    });
    assert.equal(res, null);
    assert.equal(metrics.reasons()[0], 'error');
    assert.equal(warnings.length, 1);
    const line = JSON.stringify(warnings[0]);
    assert.ok(!line.includes('972501111111'), 'no JID in warn log');
    assert.ok(!line.includes('pic'), 'no message text in warn log');
  });

  test('timeout -> null + timeout metric', async () => {
    const metrics = new FakeMetrics();
    const res = await fetchMedia(imgMsg(), {
      maxBytes: 1024,
      timeoutMs: 20,
      download: () => new Promise(() => {}), // never resolves
      metrics,
      userId: 'u1',
    });
    assert.equal(res, null);
    assert.equal(metrics.reasons()[0], 'timeout');
  });

  test('never throws: odd input and sync-throwing download', async () => {
    assert.equal(await fetchMedia(null, {}), null);
    assert.equal(await fetchMedia(undefined), null);
    assert.equal(await fetchMedia(imgMsg(), {
      download: () => { throw new Error('sync throw'); },
    }), null);
  });
});

async function makeSession({ mediaDownload, config = {} } = {}) {
  const root = await tmpSessionsRoot();
  const sessionPath = path.join(root, 'session-u1');
  const chats = new ChatStore({ userId: 'u1', sessionFolder: sessionPath, logger });
  await chats.load();
  const forwarder = {
    calls: [],
    enqueue(p) { this.calls.push(p); return Promise.resolve({ queued: true }); },
  };
  const session = new BridgeSession({
    userId: 'u1',
    sessionPath,
    config: testConfig(config),
    logger,
    socketFactory: makeFakeFactory(),
    chats,
    forwarder,
    metrics: new Metrics(),
    mediaDownload,
  });
  session.sock = {}; // fetchMedia only needs it for the real downloader
  return { session, forwarder };
}

describe('session media attach', () => {
  test('image message is forwarded with payload.media attached', async () => {
    const bytes = Buffer.from('image-bytes');
    const { session, forwarder } = await makeSession({ mediaDownload: async () => bytes });
    await session._onUpsert({ type: 'notify', messages: [imgMsg()] });
    assert.equal(forwarder.calls.length, 1);
    const p = forwarder.calls[0];
    assert.equal(p.hasMedia, true);
    assert.equal(p.content, 'pic', 'caption stays in content');
    assert.deepEqual(p.media, {
      kind: 'image',
      mimeType: 'image/jpeg',
      base64: bytes.toString('base64'),
      size: bytes.length,
    });
  });

  test('message without media is forwarded unchanged', async () => {
    let called = 0;
    const { session, forwarder } = await makeSession({
      mediaDownload: async () => { called += 1; return Buffer.from('x'); },
    });
    await session._onUpsert({ type: 'notify', messages: [textMsg()] });
    assert.equal(forwarder.calls.length, 1);
    const p = forwarder.calls[0];
    assert.equal(p.media, undefined);
    assert.equal(p.content, 'plain text');
    assert.equal(p.hasMedia, false);
    assert.equal(called, 0);
  });

  test('media disabled -> forwarded without media, download untouched', async () => {
    let called = 0;
    const { session, forwarder } = await makeSession({
      mediaDownload: async () => { called += 1; return Buffer.from('x'); },
      config: { mediaEnabled: false },
    });
    await session._onUpsert({ type: 'notify', messages: [imgMsg()] });
    assert.equal(forwarder.calls.length, 1);
    assert.equal(forwarder.calls[0].media, undefined);
    assert.equal(called, 0);
  });

  test('failed download still forwards the message without media', async () => {
    const { session, forwarder } = await makeSession({
      mediaDownload: async () => { throw new Error('cannot fetch'); },
    });
    await session._onUpsert({ type: 'notify', messages: [imgMsg()] });
    assert.equal(forwarder.calls.length, 1);
    assert.equal(forwarder.calls[0].media, undefined);
  });
});
