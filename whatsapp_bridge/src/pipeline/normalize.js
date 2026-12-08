// Pure message normalisation: Baileys WAMessage -> webhook payload.
// No I/O here — JID/LID resolution and chat names are injected so the
// functions stay deterministic and unit-testable.

import { NO_MESSAGE_FOUND_ERROR_TEXT, proto } from '@whiskeysockets/baileys';

const CIPHERTEXT_STUB = proto.WebMessageInfo.StubType.CIPHERTEXT;

const WRAPPER_KEYS = [
  'ephemeralMessage',
  'viewOnceMessage',
  'viewOnceMessageV2',
  'viewOnceMessageV2Extension',
  'documentWithCaptionMessage',
  'editedMessage',
];

/** Unwrap ephemeral / view-once / caption / edit wrappers down to real content. */
export function unwrapMessage(payload) {
  let inner = payload || {};
  for (;;) {
    let next = null;
    for (const key of WRAPPER_KEYS) {
      if (inner[key]?.message) {
        next = inner[key].message;
        break;
      }
    }
    // Message edits arrive wrapped in protocolMessage.editedMessage
    if (!next && inner.protocolMessage?.editedMessage) {
      next = inner.protocolMessage.editedMessage;
    }
    if (!next) return inner;
    inner = next;
  }
}

/** Text carried by a message, including media captions. */
export function extractMessageContent(message) {
  const payload = message?.message || {};
  const inner = unwrapMessage(payload);
  return (
    inner.conversation
    || inner.extendedTextMessage?.text
    || inner.imageMessage?.caption
    || inner.videoMessage?.caption
    || inner.documentMessage?.caption
    || ''
  );
}

const MEDIA_KEYS = [
  'imageMessage',
  'videoMessage',
  'audioMessage',
  'documentMessage',
  'stickerMessage',
  'ptvMessage',
];

export function hasMedia(message) {
  const inner = unwrapMessage(message?.message || {});
  return MEDIA_KEYS.some((k) => Boolean(inner[k]));
}

/** Protocol/reaction/poll updates are not user content — never forwarded. */
export function isProtocolMessage(msg) {
  const payload = msg?.message || {};
  return Boolean(payload.protocolMessage || payload.reactionMessage || payload.pollUpdateMessage);
}

/**
 * Why a message is not forwarded, or null when it is.
 *
 * A message without a payload is one of two things, and they must not share
 * a counter:
 *   - "undecryptable" — Baileys tried and Signal refused. The ciphertext stub
 *     carries the Signal error text in messageStubParameters[0].
 *   - "no_payload" — there was nothing to decrypt (unencrypted or unavailable
 *     stanza, view-once). Signal was never called, so there is no error.
 */
export function skipReason(msg) {
  if (!msg?.key) return 'no_key';
  if (msg.key.fromMe) return 'own';
  if (!msg.message) {
    // Baileys sets a CIPHERTEXT stub in exactly two cases: a failed decrypt
    // (the stub text is the error) and nothing to decrypt (the stub text is
    // NO_MESSAGE_FOUND_ERROR_TEXT).
    const stubText = msg.messageStubType === CIPHERTEXT_STUB
      ? msg.messageStubParameters?.[0]
      : undefined;
    const signalFailed = typeof stubText === 'string' && stubText !== NO_MESSAGE_FOUND_ERROR_TEXT;
    return signalFailed ? 'undecryptable' : 'no_payload';
  }
  if (isProtocolMessage(msg)) return 'protocol';
  return null;
}

export function isSkippable(msg) {
  return skipReason(msg) !== null;
}

export function jidKind(jid) {
  if (!jid || typeof jid !== 'string') return 'unknown';
  if (jid === 'status@broadcast') return 'broadcast';
  const server = jid.includes('@') ? jid.split('@')[1] : '';
  switch (server) {
    case 'g.us': return 'group';
    case 'broadcast': return 'broadcast';
    case 'newsletter': return 'newsletter';
    case 's.whatsapp.net':
    case 'c.us':
    case 'lid':
      return 'private';
    default:
      return 'unknown';
  }
}

export function isLidJid(jid) {
  return typeof jid === 'string' && jid.endsWith('@lid');
}

export function phonePart(jid) {
  return typeof jid === 'string' ? jid.split('@')[0] : '';
}

/** messageTimestamp can be a number, numeric string or a Long-like object. */
export function messageTimestampMs(msg) {
  const raw = msg?.messageTimestamp;
  if (raw === undefined || raw === null) return null;
  const n = typeof raw === 'object' && typeof raw.toNumber === 'function' ? raw.toNumber() : Number(raw);
  if (!Number.isFinite(n)) return null;
  return n * 1000;
}

/**
 * History filter: 'notify' is live traffic and always forwards; 'append'
 * (offline backlog) only inside the offline window; everything else is
 * history sync — counted and dropped.
 */
export function shouldForwardUpsert({ type, timestampMs, nowMs, offlineWindowHours }) {
  if (type === 'notify') return true;
  if (type === 'append') {
    if (timestampMs === null) return true; // no timestamp — do not risk dropping
    return nowMs - timestampMs <= offlineWindowHours * 3600_000;
  }
  return false;
}

/**
 * Resolve the PN/LID pair for a jid using observed *Alt fields plus the
 * injected mapping lookup. Returns { pn, lid } — either may be null.
 */
export function resolveJidPair(jid, alt, lookup) {
  let pn = null;
  let lid = null;
  if (isLidJid(jid)) lid = jid;
  else if (jid) pn = jid;
  if (alt) {
    if (isLidJid(alt)) lid = lid || alt;
    else pn = pn || alt;
  }
  if (lookup) {
    if (lid && !pn) pn = lookup.pnForLid?.(lid) || null;
    if (pn && !lid) lid = lookup.lidForPn?.(pn) || null;
  }
  return { pn, lid };
}

/**
 * Build the webhook payload for one WAMessage.
 *
 * opts:
 *   userId           — bridge user id
 *   lookup           — { pnForLid(lid), lidForPn(pn) } sync resolvers
 *   getGroupSubject  — (jid) => string | undefined
 *   getContactName   — (jid) => string | undefined
 */
export function normalizeMessage(msg, { userId, lookup = {}, getGroupSubject, getContactName } = {}) {
  const key = msg.key;
  const chat = resolveJidPair(key.remoteJid, key.remoteJidAlt, lookup);
  const senderJid = key.participant || key.remoteJid;
  const senderAlt = key.participantAlt || key.remoteJidAlt || null;
  const sender = resolveJidPair(senderJid, senderAlt, lookup);

  const chatId = chat.pn || chat.lid || key.remoteJid;
  const chatType = jidKind(chatId);

  let chatName;
  if (chatType === 'group') {
    chatName = getGroupSubject?.(key.remoteJid) || 'Group';
  } else {
    chatName = getContactName?.(chatId) || msg.pushName || phonePart(chatId) || 'Unknown';
  }

  const ts = messageTimestampMs(msg);

  const payload = {
    userId,
    messageId: key.id,
    chatId,
    chatName,
    chatType,
    sender: sender.pn || sender.lid || senderJid,
    content: extractMessageContent(msg),
    timestamp: ts !== null ? new Date(ts).toISOString() : new Date().toISOString(),
    importance: 1,
    hasMedia: hasMedia(msg),
  };

  const chatAltValue = chat.pn && chat.lid ? chat.lid : null;
  if (chatAltValue) payload.chatIdAlt = chatAltValue;
  if (sender.pn) payload.senderPn = sender.pn;
  if (sender.pn && sender.lid) payload.senderAlt = sender.lid;

  return payload;
}
