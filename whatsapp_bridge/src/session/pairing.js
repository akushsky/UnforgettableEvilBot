// Pairing helpers: phone normalization, the anti-abuse attempt budget and
// classification of socket close codes into bridge actions.

export class PairingError extends Error {
  constructor(message, httpStatus) {
    super(message);
    this.name = 'PairingError';
    this.httpStatus = httpStatus;
  }
}

/** Strip to digits (no + / punctuation). */
export function normalizePhoneNumber(phone) {
  return String(phone || '').replace(/\D/g, '');
}

export function assertValidPhone(phone) {
  const digits = normalizePhoneNumber(phone);
  if (!digits || digits.length < 8) {
    throw new PairingError('phone is required (digits, min 8)', 400);
  }
  return digits;
}

/**
 * Per-user budget of QR/pairing socket attempts since the last explicit
 * pairing command. An unauthenticated socket burns a link-device attempt
 * with WhatsApp's anti-abuse, so automatic spawning is forbidden and even
 * explicit starts are capped.
 */
export class PairingBudget {
  constructor(max = 3) {
    this.max = max;
    this.used = 0;
  }

  get exhausted() {
    return this.used >= this.max;
  }

  tryConsume() {
    if (this.exhausted) return false;
    this.used += 1;
    return true;
  }

  reset() {
    this.used = 0;
  }
}

// Disconnect reason codes (mirrors Baileys DisconnectReason + observed 516)
export const CLOSE = {
  loggedOut: 401,
  forbidden: 403,
  timedOut: 408,
  connectionLost: 408,
  multideviceMismatch: 411,
  connectionClosed: 428,
  connectionReplaced: 440,
  badSession: 500,
  unavailableService: 503,
  restartRequired: 515,
  pairingRejected: 516,
};

export const UNAUTHORIZED_CODES = [401, 403, 419];

/**
 * Extract the Boom status code from a lastDisconnect payload.
 * Accepts Boom errors (`error.output.statusCode`) and plain `{output}` shapes.
 */
export function disconnectStatusCode(lastDisconnect) {
  const err = lastDisconnect?.error;
  return err?.output?.statusCode ?? err?.data?.statusCode ?? null;
}

/**
 * Classify a connection close into a bridge action.
 *
 * ctx: { pairingActive, pairSucceeded, registered }
 * -> { action, state, reason }
 *   action: 'reconnect_now' | 'reconnect_backoff' | 'terminal' | 'wait_explicit'
 */
export function classifyClose(statusCode, { pairingActive = false, pairSucceeded = false } = {}) {
  const pairingPhase = pairingActive && !pairSucceeded;

  if (statusCode === CLOSE.restartRequired) {
    return { action: 'reconnect_now', reason: 'restart_required' };
  }
  if (statusCode === CLOSE.pairingRejected && (pairingActive || pairSucceeded)) {
    return { action: 'terminal', state: 'pairing_blocked', reason: 'pairing rejected by WhatsApp after pair-success (516)' };
  }
  if (statusCode === CLOSE.loggedOut) {
    if (pairingPhase || (pairingActive && pairSucceeded)) {
      return { action: 'terminal', state: 'pairing_blocked', reason: 'pairing rejected (401)' };
    }
    return { action: 'terminal', state: 'logged_out', reason: 'logged_out' };
  }
  if ([CLOSE.connectionReplaced, CLOSE.forbidden, CLOSE.multideviceMismatch, CLOSE.badSession].includes(statusCode)) {
    return { action: 'terminal', state: 'degraded', reason: `permanent_disconnect_${statusCode}` };
  }
  if (statusCode === CLOSE.connectionClosed) {
    if (pairingPhase) {
      return { action: 'terminal', state: 'pairing_blocked', reason: 'connection closed during pairing (428) - WhatsApp requires passkey linking' };
    }
    return { action: 'reconnect_backoff', reason: 'connection_closed' };
  }
  if ([CLOSE.timedOut, CLOSE.unavailableService].includes(statusCode)) {
    if (pairingPhase) return { action: 'wait_explicit', reason: 'pairing socket closed before scan' };
    return { action: 'reconnect_backoff', reason: `transient_${statusCode}` };
  }
  // Unknown / missing code: transient for established sessions, stop during pairing.
  if (pairingPhase) return { action: 'wait_explicit', reason: 'pairing socket closed' };
  return { action: 'reconnect_backoff', reason: statusCode ? `transient_${statusCode}` : 'connection_closed' };
}
