import { downloadMediaMessage } from '@whiskeysockets/baileys';
import { unwrapMessage } from './normalize.js';

const IMAGE_MIME_TYPES = new Set(['image/jpeg', 'image/png', 'image/webp']);

class MediaTimeoutError extends Error {
  constructor() {
    super('media download timed out');
    this.name = 'MediaTimeoutError';
  }
}

/** Strip MIME parameters: 'audio/ogg; codecs=opus' -> 'audio/ogg'. */
function baseMimeType(mimetype) {
  return String(mimetype || '').split(';', 1)[0].trim().toLowerCase();
}

/**
 * The downloadable media inside a message, or null. Only jpeg/png/webp
 * images and audio/* messages (voice notes are audioMessage with ptt=true)
 * qualify; video, documents, stickers and unknown types return null so no
 * download is ever attempted for them.
 */
function mediaDescriptor(msg) {
  const inner = unwrapMessage(msg?.message || {});
  if (inner.imageMessage) {
    const mime = baseMimeType(inner.imageMessage.mimetype);
    return IMAGE_MIME_TYPES.has(mime) ? { kind: 'image', mimeType: mime } : null;
  }
  if (inner.audioMessage) {
    const mime = baseMimeType(inner.audioMessage.mimetype);
    return mime.startsWith('audio/') ? { kind: 'audio', mimeType: mime } : null;
  }
  return null;
}

function withTimeout(promise, timeoutMs) {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new MediaTimeoutError()), timeoutMs);
    Promise.resolve(promise).then(
      (value) => { clearTimeout(timer); resolve(value); },
      (err) => { clearTimeout(timer); reject(err); },
    );
  });
}

/**
 * Download the media attached to a Baileys message and return it as
 * { kind, mimeType, base64, size } for the webhook payload — or null when
 * the message has no supported media or the bytes are unusable. Never
 * throws: a failed download must not block message forwarding.
 *
 * opts:
 *   sock      — Baileys socket (passed as downloadMediaMessage ctx)
 *   maxBytes  — drop buffers larger than this (metric: too_large)
 *   timeoutMs — bound the whole download (metric: timeout)
 *   logger    — pino logger for the warn on 'error'; never logs text or JIDs
 *   metrics   — bridge metrics registry (bridge_media_skipped_total)
 *   userId    — user_id label on the skip counter
 *   download  — test seam; defaults to Baileys downloadMediaMessage
 */
export async function fetchMedia(
  msg,
  { sock, maxBytes = 8_388_608, timeoutMs = 15_000, logger, metrics, userId, download } = {}
) {
  const skip = (reason) => {
    try {
      metrics?.inc('bridge_media_skipped_total', { user_id: userId, reason });
    } catch { /* metrics must never break forwarding */ }
    return null;
  };
  try {
    const desc = mediaDescriptor(msg);
    if (!desc) return null;
    const downloadFn = download || ((m) => downloadMediaMessage(m, 'buffer', {}, sock));
    const buffer = await withTimeout(downloadFn(msg), timeoutMs);
    if (!buffer || buffer.length === 0) return null;
    if (buffer.length > maxBytes) return skip('too_large');
    return { kind: desc.kind, mimeType: desc.mimeType, base64: buffer.toString('base64'), size: buffer.length };
  } catch (err) {
    if (err?.name === 'MediaTimeoutError') return skip('timeout');
    // Error objects may embed message keys and JIDs — log the name only.
    logger?.warn({ error: err?.name || 'Error' }, 'media download failed');
    return skip('error');
  }
}
