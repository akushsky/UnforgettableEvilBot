/**
 * Tiny Prometheus-style metrics registry — no dependency. Counters are
 * process-lifetime; gauges (session states, last disconnect code) are set.
 * Rendered by GET /metrics as text exposition.
 */
export class Metrics {
  constructor() {
    this.counters = new Map(); // "name{l1="v"}" -> {name, labels, value}
    this.gauges = new Map();
    this.defs = new Map(); // name -> help/type
  }

  _key(name, labels) {
    const parts = Object.entries(labels || {})
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([k, v]) => `${k}="${String(v).replace(/"/g, '\\"')}"`)
      .join(',');
    return parts ? `${name}{${parts}}` : name;
  }

  _store(map, name, labels, value, type, help) {
    const key = this._key(name, labels);
    const entry = map.get(key) || { name, labels, value: 0 };
    entry.value = value;
    map.set(key, entry);
    if (!this.defs.has(name)) this.defs.set(name, { type, help });
  }

  inc(name, labels = {}, n = 1) {
    const key = this._key(name, labels);
    const entry = this.counters.get(key) || { name, labels, value: 0 };
    entry.value += n;
    this.counters.set(key, entry);
    if (!this.defs.has(name)) this.defs.set(name, { type: 'counter', help: name });
  }

  set(name, labels = {}, value) {
    this._store(this.gauges, name, labels, value, 'gauge', name);
  }

  setSessionState(userId, state) {
    // one-hot per state value for a compact per-session state view
    for (const s of ['idle', 'starting', 'awaiting_qr', 'awaiting_pair_code', 'connecting', 'open', 'reconnecting', 'logged_out', 'pairing_blocked', 'degraded', 'suspended']) {
      this._store(this.gauges, 'bridge_session_state', { user_id: userId, state: s }, s === state ? 1 : 0, 'gauge', 'Session state machine value (1 = current)');
    }
    this._store(this.gauges, 'bridge_session_state_current', { user_id: userId }, ['idle', 'starting', 'awaiting_qr', 'awaiting_pair_code', 'connecting', 'open', 'reconnecting', 'logged_out', 'pairing_blocked', 'degraded', 'suspended'].indexOf(state), 'gauge', 'Session state as enum ordinal');
  }

  setLastDisconnectCode(userId, code) {
    this._store(this.gauges, 'bridge_last_disconnect_status_code', { user_id: userId }, code ?? -1, 'gauge', 'Last disconnect status code (-1 = none)');
  }

  setOutboxPending(userId, n) {
    this._store(this.gauges, 'bridge_outbox_pending', { user_id: userId }, n, 'gauge', 'Pending outbox messages');
  }

  render() {
    const lines = [];
    const seen = new Set();
    for (const map of [this.counters, this.gauges]) {
      for (const entry of map.values()) {
        if (!seen.has(entry.name)) {
          const def = this.defs.get(entry.name) || { type: 'gauge', help: entry.name };
          lines.push(`# HELP ${entry.name} ${def.help}`);
          lines.push(`# TYPE ${entry.name} ${def.type}`);
          seen.add(entry.name);
        }
        lines.push(`${this._key(entry.name, entry.labels)} ${entry.value}`);
      }
    }
    return `${lines.join('\n')}\n`;
  }
}
