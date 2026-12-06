import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';

const DEBOUNCE_MS = 300;
const LAST_MESSAGE_PREVIEW_LEN = 120;

/**
 * Per-user chat/contact cache persisted to `session-<userId>/chats.json`
 * (same file, still a plain array of chat objects) plus `chat-meta.json`
 * for contacts, group subjects and the observed LID<->PN mapping.
 * Writes are debounced and atomic.
 */
export class ChatStore {
  constructor({ userId, sessionFolder, logger }) {
    this.userId = userId;
    this.folder = sessionFolder;
    this.chatsFile = path.join(sessionFolder, 'chats.json');
    this.metaFile = path.join(sessionFolder, 'chat-meta.json');
    this.logger = logger;

    this.chats = new Map(); // jid -> chat record
    this.contacts = new Map(); // pn/lid jid -> display name
    this.groupMeta = new Map(); // group jid -> { subject, size, metadata }
    this.lidToPn = new Map();
    this.pnToLid = new Map();

    this._saveTimer = null;
    this._loaded = false;
  }

  async load() {
    if (this._loaded) return;
    this._loaded = true;
    try {
      const data = JSON.parse(await fsp.readFile(this.chatsFile, 'utf8'));
      if (Array.isArray(data)) {
        for (const c of data) {
          if (c?.id) this.chats.set(c.id, { participants: 0, isGroup: false, ...c });
        }
      }
    } catch { /* no cache yet */ }
    try {
      const meta = JSON.parse(await fsp.readFile(this.metaFile, 'utf8'));
      for (const [k, v] of Object.entries(meta.contacts || {})) this.contacts.set(k, v);
      for (const [k, v] of Object.entries(meta.groupMeta || {})) this.groupMeta.set(k, v);
      for (const [lid, pn] of Object.entries(meta.lidToPn || {})) {
        this.lidToPn.set(lid, pn);
        this.pnToLid.set(pn, lid);
      }
    } catch { /* no meta yet */ }
  }

  scheduleSave() {
    if (this._saveTimer) return;
    this._saveTimer = setTimeout(() => {
      this._saveTimer = null;
      this.save().catch((err) => this.logger?.error({ err, userId: this.userId }, 'chat cache save failed'));
    }, DEBOUNCE_MS);
    this._saveTimer.unref?.();
  }

  async save() {
    try {
      await fsp.mkdir(this.folder, { recursive: true });
      const chats = JSON.stringify(this.list(), null, 2);
      const meta = JSON.stringify({
        contacts: Object.fromEntries(this.contacts),
        groupMeta: Object.fromEntries(this.groupMeta),
        lidToPn: Object.fromEntries(this.lidToPn),
      }, null, 2);
      const tmpC = `${this.chatsFile}.tmp-${process.pid}`;
      await fsp.writeFile(tmpC, chats);
      await fsp.rename(tmpC, this.chatsFile);
      const tmpM = `${this.metaFile}.tmp-${process.pid}`;
      await fsp.writeFile(tmpM, meta);
      await fsp.rename(tmpM, this.metaFile);
    } catch (err) {
      this.logger?.error({ err, userId: this.userId }, 'chat cache persist failed');
    }
  }

  list() {
    return Array.from(this.chats.values());
  }

  /** Merge an incoming chat list into the cache (incoming wins on real values). */
  mergeIncoming(incoming = []) {
    let changed = false;
    for (const c of incoming) {
      if (!c?.id) continue;
      const prev = this.chats.get(c.id);
      if (!prev) {
        this.chats.set(c.id, { participants: 0, isGroup: false, lastMessage: null, lastMessageTimestamp: null, ...c });
        changed = true;
      } else {
        const next = {
          ...prev,
          ...c,
          name: c.name && c.name !== 'Unknown' ? c.name : prev.name,
          participants: typeof c.participants === 'number' && c.participants > 0 ? c.participants : prev.participants,
          lastMessage: c.lastMessage ?? prev.lastMessage,
          lastMessageTimestamp: c.lastMessageTimestamp ?? prev.lastMessageTimestamp,
        };
        this.chats.set(c.id, next);
        changed = true;
      }
      if (c.idAlt) this.recordLidPnPair(c.id, c.idAlt);
    }
    if (changed) this.scheduleSave();
  }

  upsertChat(chat) {
    this.mergeIncoming([chat]);
  }

  updateChatName(jid, name) {
    const prev = this.chats.get(jid);
    if (prev && name) {
      this.chats.set(jid, { ...prev, name });
      this.scheduleSave();
    }
  }

  bumpParticipants(jid, delta) {
    const prev = this.chats.get(jid);
    if (!prev) return;
    this.chats.set(jid, { ...prev, isGroup: true, participants: Math.max(0, (prev.participants || 0) + delta) });
    this.scheduleSave();
  }

  recordMessageSeen({ chatId, chatIdAlt, chatName, isGroup, content, timestampMs }) {
    const prev = this.chats.get(chatId) || {
      id: chatId,
      idAlt: null,
      name: 'Unknown',
      isGroup: false,
      participants: 0,
    };
    const preview = typeof content === 'string' && content ? content.slice(0, LAST_MESSAGE_PREVIEW_LEN) : prev.lastMessage ?? null;
    this.chats.set(chatId, {
      ...prev,
      name: chatName && chatName !== 'Unknown' ? chatName : prev.name,
      isGroup: prev.isGroup || isGroup,
      idAlt: chatIdAlt || prev.idAlt,
      lastMessage: preview,
      lastMessageTimestamp: timestampMs ? new Date(timestampMs).toISOString() : prev.lastMessageTimestamp ?? null,
    });
    if (chatIdAlt) this.recordLidPnPair(chatId, chatIdAlt);
    this.scheduleSave();
  }

  recordContact(jid, name) {
    if (jid && name) {
      this.contacts.set(jid, name);
      this.scheduleSave();
    }
  }

  contactName(jid) {
    return this.contacts.get(jid);
  }

  setGroupMeta(jid, { subject, size, metadata } = {}) {
    this.groupMeta.set(jid, { subject, size, metadata });
    this.scheduleSave();
  }

  groupSubject(jid) {
    return this.groupMeta.get(jid)?.subject;
  }

  /** Real GroupMetadata for Baileys' cachedGroupMetadata hook. */
  cachedGroupMetadata(jid) {
    return this.groupMeta.get(jid)?.metadata;
  }

  recordLidPnPair(a, b) {
    if (!a || !b || a === b) return;
    const lid = a.endsWith('@lid') ? a : b.endsWith('@lid') ? b : null;
    if (!lid) return;
    const pn = lid === a ? b : a;
    if (pn.endsWith('@lid')) return;
    if (this.lidToPn.get(lid) !== pn) {
      this.lidToPn.set(lid, pn);
      this.pnToLid.set(pn, lid);
      this.scheduleSave();
    }
  }

  pnForLid(lid) {
    return this.lidToPn.get(lid) || null;
  }

  lidForPn(pn) {
    return this.pnToLid.get(pn) || null;
  }

  clear() {
    this.chats.clear();
    this.contacts.clear();
    this.groupMeta.clear();
    this.lidToPn.clear();
    this.pnToLid.clear();
    for (const f of [this.chatsFile, this.metaFile]) {
      try { fs.rmSync(f, { force: true }); } catch { /* best effort */ }
    }
  }

  async stop() {
    if (this._saveTimer) {
      clearTimeout(this._saveTimer);
      this._saveTimer = null;
    }
    await this.save().catch(() => {});
  }
}
