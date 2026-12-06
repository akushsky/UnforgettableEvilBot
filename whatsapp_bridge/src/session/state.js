import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';

const DEBOUNCE_MS = 250;

/**
 * Persisted per-user bridge state at `${sessionsRoot}/client_states.json`,
 * top-level shape `{ "<userId>": { ... } }` — same file and shape as before,
 * but writes are debounced and atomic (tmp file + rename) instead of a full
 * rewrite on every state change.
 */
export class StateStore {
  constructor({ sessionsRoot, logger }) {
    this.sessionsRoot = sessionsRoot;
    this.stateFile = path.join(sessionsRoot, 'client_states.json');
    this.logger = logger;
    this.states = new Map();
    this._timer = null;
    this._writeChain = Promise.resolve();
  }

  /** Older builds wrote client_states.json into the working directory. */
  migrateLegacyStateFile() {
    const legacy = path.resolve('./client_states.json');
    if (legacy === this.stateFile) return;
    try {
      if (fs.existsSync(legacy) && !fs.existsSync(this.stateFile)) {
        fs.copyFileSync(legacy, this.stateFile);
        this.logger.info({ legacy, target: this.stateFile }, 'migrated legacy state file');
      }
    } catch (err) {
      this.logger.error({ err }, 'failed to migrate legacy state file');
    }
  }

  async load() {
    this.migrateLegacyStateFile();
    try {
      const data = JSON.parse(await fsp.readFile(this.stateFile, 'utf8'));
      for (const [userId, state] of Object.entries(data)) {
        this.states.set(userId, state);
      }
      this.logger.info({ count: this.states.size }, 'loaded persisted client states');
    } catch {
      this.logger.debug('no persisted client states found');
    }
    return this.states;
  }

  get(userId) {
    return this.states.get(userId) || {};
  }

  update(userId, patch) {
    const next = { ...this.get(userId), ...patch };
    this.states.set(userId, next);
    this.scheduleSave();
    return next;
  }

  delete(userId) {
    const removed = this.states.delete(userId);
    if (removed) this.scheduleSave();
    return removed;
  }

  entries() {
    return this.states.entries();
  }

  keys() {
    return this.states.keys();
  }

  snapshot() {
    return Object.fromEntries(this.states);
  }

  scheduleSave() {
    if (this._timer) return;
    this._timer = setTimeout(() => {
      this._timer = null;
      this.save().catch((err) => this.logger.error({ err }, 'state save failed'));
    }, DEBOUNCE_MS);
    this._timer.unref?.();
  }

  /** Atomic write: serialize to a tmp file in the same dir, then rename. */
  async save() {
    const job = async () => {
      const tmp = `${this.stateFile}.tmp-${process.pid}-${Date.now()}`;
      try {
        await fsp.mkdir(this.sessionsRoot, { recursive: true });
        await fsp.writeFile(tmp, JSON.stringify(this.snapshot(), null, 2));
        await fsp.rename(tmp, this.stateFile);
      } catch (err) {
        await fsp.rm(tmp, { force: true }).catch(() => {});
        throw err;
      }
    };
    // Serialize writes so a rename never races another write.
    this._writeChain = this._writeChain.then(job, job);
    return this._writeChain;
  }

  async flush() {
    if (this._timer) {
      clearTimeout(this._timer);
      this._timer = null;
    }
    return this.save();
  }
}
