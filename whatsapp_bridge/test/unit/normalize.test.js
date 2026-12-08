import { test, describe } from 'node:test';
import assert from 'node:assert/strict';
import { NO_MESSAGE_FOUND_ERROR_TEXT, proto } from '@whiskeysockets/baileys';
import {
  unwrapMessage,
  extractMessageContent,
  hasMedia,
  isProtocolMessage,
  isSkippable,
  skipReason,
  jidKind,
  isLidJid,
  messageTimestampMs,
  shouldForwardUpsert,
  resolveJidPair,
  normalizeMessage,
} from '../../src/pipeline/normalize.js';

const baseMsg = (over = {}) => ({
  key: { id: 'MID1', remoteJid: '972501111111@s.whatsapp.net', fromMe: false, ...over.key },
  message: { conversation: 'hello' },
  messageTimestamp: 1700000000,
  ...over,
});

describe('unwrapMessage / extractMessageContent', () => {
  test('plain conversation', () => {
    assert.equal(extractMessageContent(baseMsg()), 'hello');
  });

  test('extendedTextMessage', () => {
    const m = baseMsg({ message: { extendedTextMessage: { text: 'link http://x' } } });
    assert.equal(extractMessageContent(m), 'link http://x');
  });

  test('ephemeral wrapper', () => {
    const m = baseMsg({ message: { ephemeralMessage: { message: { conversation: 'secret' } } } });
    assert.equal(extractMessageContent(m), 'secret');
  });

  test('viewOnce V2 wrapper with caption', () => {
    const m = baseMsg({ message: { viewOnceMessageV2: { message: { imageMessage: { caption: 'cap' } } } } });
    assert.equal(extractMessageContent(m), 'cap');
  });

  test('documentWithCaption wrapper', () => {
    const m = baseMsg({ message: { documentWithCaptionMessage: { message: { documentMessage: { caption: 'doc cap' } } } } });
    assert.equal(extractMessageContent(m), 'doc cap');
  });

  test('editedMessage wrapper', () => {
    const m = baseMsg({ message: { editedMessage: { message: { conversation: 'edited' } } } });
    assert.equal(extractMessageContent(m), 'edited');
  });

  test('protocolMessage.editedMessage unwraps', () => {
    const m = baseMsg({ message: { protocolMessage: { editedMessage: { conversation: 'fixed' } } } });
    assert.equal(extractMessageContent(m), 'fixed');
  });

  test('no content returns empty string', () => {
    const m = baseMsg({ message: { imageMessage: {} } });
    assert.equal(extractMessageContent(m), '');
  });
});

describe('hasMedia', () => {
  test('image counts', () => {
    assert.equal(hasMedia(baseMsg({ message: { imageMessage: { caption: 'c' } } })), true);
  });
  test('text does not', () => {
    assert.equal(hasMedia(baseMsg()), false);
  });
  test('media inside viewOnce counts', () => {
    const m = baseMsg({ message: { viewOnceMessage: { message: { videoMessage: {} } } } });
    assert.equal(hasMedia(m), true);
  });
});

describe('isProtocolMessage / isSkippable', () => {
  test('protocolMessage skipped', () => {
    assert.equal(isSkippable(baseMsg({ message: { protocolMessage: { type: 0 } } })), true);
  });
  test('reactionMessage skipped', () => {
    assert.equal(isSkippable(baseMsg({ message: { reactionMessage: { text: 'x' } } })), true);
  });
  test('pollUpdateMessage skipped', () => {
    assert.equal(isSkippable(baseMsg({ message: { pollUpdateMessage: {} } })), true);
  });
  test('fromMe skipped', () => {
    assert.equal(isSkippable(baseMsg({ key: { id: 'm', remoteJid: 'a@s.whatsapp.net', fromMe: true } })), true);
  });
  test('empty message skipped', () => {
    assert.equal(isSkippable({ key: { id: 'm', remoteJid: 'a@s.whatsapp.net' } }), true);
  });
});

describe('skipReason', () => {
  const { CIPHERTEXT, REVOKE } = proto.WebMessageInfo.StubType;
  const stub = (over = {}) => ({
    key: { id: 'm', remoteJid: 'a@s.whatsapp.net', fromMe: false },
    messageStubType: CIPHERTEXT,
    ...over,
  });

  test('no key', () => assert.equal(skipReason({}), 'no_key'));
  test('own message', () => {
    assert.equal(skipReason(baseMsg({ key: { id: 'm', remoteJid: 'a@s.whatsapp.net', fromMe: true } })), 'own');
  });
  test('protocol message', () => {
    assert.equal(skipReason(baseMsg({ message: { protocolMessage: { type: 0 } } })), 'protocol');
  });
  test('forwarded message has no reason', () => assert.equal(skipReason(baseMsg()), null));

  test('Signal error on the stub is undecryptable', () => {
    assert.equal(skipReason(stub({ messageStubParameters: ['no sender key record'] })), 'undecryptable');
  });
  test('unknown prekey on the stub is undecryptable', () => {
    assert.equal(skipReason(stub({ messageStubParameters: ['decryptPreKey failed: unknown prekey'] })), 'undecryptable');
  });
  test('nothing to decrypt is no_payload', () => {
    assert.equal(skipReason(stub({ messageStubParameters: [NO_MESSAGE_FOUND_ERROR_TEXT] })), 'no_payload');
  });
  test('payload-less message without a stub is no_payload', () => {
    assert.equal(skipReason({ key: { id: 'm', remoteJid: 'a@s.whatsapp.net' } }), 'no_payload');
  });
  test('non-ciphertext stub without payload is no_payload', () => {
    assert.equal(skipReason(stub({ messageStubType: REVOKE, messageStubParameters: ['x'] })), 'no_payload');
  });
});

describe('jidKind', () => {
  test('g.us is group', () => assert.equal(jidKind('12345@g.us'), 'group'));
  test('newsletter', () => assert.equal(jidKind('123@newsletter'), 'newsletter'));
  test('status broadcast', () => assert.equal(jidKind('status@broadcast'), 'broadcast'));
  test('s.whatsapp.net is private', () => assert.equal(jidKind('972@s.whatsapp.net'), 'private'));
  test('lid is private', () => assert.equal(jidKind('12345@lid'), 'private'));
  test('empty is unknown', () => assert.equal(jidKind(''), 'unknown'));
  test('weird is unknown', () => assert.equal(jidKind('x@weird'), 'unknown'));
});

describe('messageTimestampMs', () => {
  test('number seconds', () => assert.equal(messageTimestampMs({ messageTimestamp: 1700000000 }), 1700000000000));
  test('Long-like object', () => assert.equal(messageTimestampMs({ messageTimestamp: { toNumber: () => 1700000000 } }), 1700000000000));
  test('numeric string', () => assert.equal(messageTimestampMs({ messageTimestamp: '1700000000' }), 1700000000000));
  test('missing', () => assert.equal(messageTimestampMs({}), null));
});

describe('shouldForwardUpsert', () => {
  const now = 1_700_000_000_000;
  const hour = 3600_000;
  test('notify always forwards', () => {
    assert.equal(shouldForwardUpsert({ type: 'notify', timestampMs: now - 50 * hour, nowMs: now, offlineWindowHours: 12 }), true);
  });
  test('append inside window forwards', () => {
    assert.equal(shouldForwardUpsert({ type: 'append', timestampMs: now - 2 * hour, nowMs: now, offlineWindowHours: 12 }), true);
  });
  test('append outside window dropped', () => {
    assert.equal(shouldForwardUpsert({ type: 'append', timestampMs: now - 20 * hour, nowMs: now, offlineWindowHours: 12 }), false);
  });
  test('append without timestamp forwards', () => {
    assert.equal(shouldForwardUpsert({ type: 'append', timestampMs: null, nowMs: now, offlineWindowHours: 12 }), true);
  });
  test('prepend dropped', () => {
    assert.equal(shouldForwardUpsert({ type: 'prepend', timestampMs: now, nowMs: now, offlineWindowHours: 12 }), false);
  });
});

describe('resolveJidPair', () => {
  test('pn + lid alt', () => {
    assert.deepEqual(
      resolveJidPair('972@s.whatsapp.net', '111@lid', {}),
      { pn: '972@s.whatsapp.net', lid: '111@lid' }
    );
  });
  test('lid with lookup', () => {
    assert.deepEqual(
      resolveJidPair('111@lid', null, { pnForLid: (l) => (l === '111@lid' ? '972@s.whatsapp.net' : null) }),
      { pn: '972@s.whatsapp.net', lid: '111@lid' }
    );
  });
  test('lid unresolved stays lid', () => {
    assert.deepEqual(resolveJidPair('111@lid', null, {}), { pn: null, lid: '111@lid' });
  });
});

describe('normalizeMessage', () => {
  test('basic private message', () => {
    const p = normalizeMessage(baseMsg(), { userId: 'u1' });
    assert.equal(p.userId, 'u1');
    assert.equal(p.messageId, 'MID1');
    assert.equal(p.chatId, '972501111111@s.whatsapp.net');
    assert.equal(p.chatType, 'private');
    assert.equal(p.sender, '972501111111@s.whatsapp.net');
    assert.equal(p.content, 'hello');
    assert.equal(p.importance, 1);
    assert.equal(p.hasMedia, false);
    assert.equal(p.timestamp, new Date(1700000000000).toISOString());
  });

  test('LID chat prefers PN via remoteJidAlt', () => {
    const m = baseMsg({ key: { id: 'm', remoteJid: '999@lid', remoteJidAlt: '972501111111@s.whatsapp.net', fromMe: false } });
    const p = normalizeMessage(m, { userId: 'u1' });
    assert.equal(p.chatId, '972501111111@s.whatsapp.net');
    assert.equal(p.chatIdAlt, '999@lid');
    assert.equal(p.senderPn, '972501111111@s.whatsapp.net');
  });

  test('LID chat unresolved keeps LID', () => {
    const m = baseMsg({ key: { id: 'm', remoteJid: '999@lid', fromMe: false } });
    const p = normalizeMessage(m, { userId: 'u1' });
    assert.equal(p.chatId, '999@lid');
    assert.equal(p.chatIdAlt, undefined);
  });

  test('group message: subject from resolver, participant PN preferred', () => {
    const m = baseMsg({
      key: {
        id: 'g1', remoteJid: '120@g.us', participant: '777@lid', participantAlt: '972507777777@s.whatsapp.net', fromMe: false,
      },
    });
    const p = normalizeMessage(m, {
      userId: 'u1',
      getGroupSubject: (jid) => (jid === '120@g.us' ? 'My Group' : undefined),
    });
    assert.equal(p.chatType, 'group');
    assert.equal(p.chatName, 'My Group');
    assert.equal(p.sender, '972507777777@s.whatsapp.net');
    assert.equal(p.senderPn, '972507777777@s.whatsapp.net');
    assert.equal(p.senderAlt, '777@lid');
  });

  test('group without subject falls back to Group', () => {
    const m = baseMsg({ key: { id: 'g1', remoteJid: '120@g.us', participant: '972@s.whatsapp.net', fromMe: false } });
    const p = normalizeMessage(m, { userId: 'u1' });
    assert.equal(p.chatName, 'Group');
  });

  test('private chatName: contact > pushName > phone part', () => {
    const m = baseMsg();
    m.pushName = 'Pushy';
    assert.equal(normalizeMessage(m, { userId: 'u1', getContactName: () => 'Contacto' }).chatName, 'Contacto');
    assert.equal(normalizeMessage(m, { userId: 'u1' }).chatName, 'Pushy');
    const m2 = baseMsg();
    delete m2.pushName;
    assert.equal(normalizeMessage(m2, { userId: 'u1' }).chatName, '972501111111');
  });
});
