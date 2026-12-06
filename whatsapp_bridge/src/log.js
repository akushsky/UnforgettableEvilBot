import pino from 'pino';

/**
 * Pino logger with defensive redaction. Bridge stdout is collected by the
 * container platform, so message text, phone numbers, pairing codes, QR
 * payloads and secrets must never reach a log line — ids and states only.
 */
const REDACT_PATHS = [
  'content',
  'message',
  'messageText',
  'body',
  'phone',
  'phoneNumber',
  'pairingCode',
  'code',
  'qr',
  'qrCode',
  'secret',
  'apiSecret',
  'webhookSecret',
  'clientInfo',
  'pushName',
  '*.content',
  '*.message',
  '*.phone',
  '*.phoneNumber',
  '*.pairingCode',
  '*.code',
  '*.qr',
  '*.qrCode',
  '*.secret',
  '*.clientInfo',
  '*.pushName',
  // JIDs carry phone numbers: the Baileys error context includes message keys.
  'key.remoteJid',
  'key.participant',
  '*.key.remoteJid',
  '*.key.participant',
  'remoteJid',
  'participant',
  'jid',
  '*.remoteJid',
  '*.participant',
  '*.jid',
  'req.headers["x-bridge-secret"]',
  'res.headers["x-bridge-secret"]',
];

export function createLogger(level = 'info') {
  return pino({
    level,
    base: { service: 'whatsapp-bridge' },
    redact: { paths: REDACT_PATHS, censor: '[redacted]' },
    timestamp: pino.stdTimeFunctions.isoTime,
    formatters: {
      level(label) {
        return { level: label };
      },
    },
  });
}

/** Silent logger for tests and for handing to Baileys internals. */
export function silentLogger() {
  return pino({ level: 'silent' });
}
