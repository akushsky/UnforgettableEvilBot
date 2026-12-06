import { EventEmitter } from 'node:events';
import fsp from 'node:fs/promises';
import path from 'node:path';

/**
 * Fake Baileys socket with the surface the bridge uses:
 * ev.on, connect, disconnect, destroy, end, logout, getStatus,
 * waitForSocketOpen, waitForConnectionUpdate, requestPairingCode,
 * groupMetadata, groupFetchAllParticipating, signalRepository, user.
 * No network — tests drive connection.update events by hand.
 */
export class FakeSocket {
  constructor() {
    this.ev = new EventEmitter();
    this.ev.setMaxListeners(50);
    this.user = undefined;
    this.status = 'idle';
    this.wsOpen = false;

    this.connectCalls = 0;
    this.disconnectCalls = 0;
    this.destroyCalls = 0;
    this.endCalls = 0;
    this.requestedPairingCodes = [];
    this.pairingCodeResult = 'ABCD-EFGH';
    this.groupMetadataMap = new Map();
    this.groupsParticipating = {};
    this.connectBehavior = 'pend'; // 'pend' | 'reject' | 'resolve'

    this.signalRepository = {
      lidMapping: {
        store: new Map(),
        async getPNForLID(lid) { return this.store.get(lid) || null; },
        async getLIDForPN(pn) {
          for (const [lid, p] of this.store) if (p === pn) return lid;
          return null;
        },
        async storeLIDPNMappings(pairs) {
          for (const { lid, pn } of pairs || []) this.store.set(lid, pn);
        },
      },
    };

    this._pendingConnect = null;
    this._wsWaiters = [];
  }

  getStatus() {
    return this.status;
  }

  connect() {
    this.connectCalls += 1;
    this.status = 'connecting';
    queueMicrotask(() => {
      this.wsOpen = true;
      for (const w of this._wsWaiters.splice(0)) w();
      this.ev.emit('connection.update', { connection: 'connecting' });
    });
    if (this.connectBehavior === 'resolve') return Promise.resolve();
    if (this.connectBehavior === 'reject') return Promise.reject(new Error('connect failed'));
    return new Promise((resolve, reject) => {
      this._pendingConnect = { resolve, reject };
    });
  }

  async disconnect() {
    this.disconnectCalls += 1;
    this.wsOpen = false;
    this.status = 'closed';
    this.ev.emit('connection.update', {
      connection: 'close',
      lastDisconnect: { error: undefined, date: new Date(), initiatedBy: 'local' },
    });
    this._settlePendingConnect(new Error('disconnected'));
  }

  async destroy() {
    this.destroyCalls += 1;
    this.wsOpen = false;
    this.status = 'destroyed';
    this._settlePendingConnect(new Error('destroyed'));
  }

  async end() {
    this.endCalls += 1;
    return this.disconnect();
  }

  async logout() {
    return this.disconnect();
  }

  waitForSocketOpen() {
    if (this.wsOpen) return Promise.resolve();
    return new Promise((resolve) => this._wsWaiters.push(resolve));
  }

  waitForConnectionUpdate(check, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.ev.off('connection.update', onUpdate);
        reject(new Error('waitForConnectionUpdate timed out'));
      }, timeoutMs);
      const onUpdate = async (u) => {
        try {
          if (await check(u)) {
            clearTimeout(timer);
            this.ev.off('connection.update', onUpdate);
            resolve();
          }
        } catch (err) {
          clearTimeout(timer);
          this.ev.off('connection.update', onUpdate);
          reject(err);
        }
      };
      this.ev.on('connection.update', onUpdate);
    });
  }

  async requestPairingCode(phone) {
    this.requestedPairingCodes.push(phone);
    return this.pairingCodeResult;
  }

  async groupMetadata(jid) {
    const md = this.groupMetadataMap.get(jid);
    if (!md) throw new Error('not found');
    return md;
  }

  async groupFetchAllParticipating() {
    return this.groupsParticipating;
  }

  /* --------------------------- test drivers ----------------------------- */

  _settlePendingConnect(err) {
    if (this._pendingConnect) {
      const { reject } = this._pendingConnect;
      this._pendingConnect = null;
      reject(err);
    }
  }

  emitQr(qr = 'fake-qr-payload') {
    this.ev.emit('connection.update', { qr });
  }

  emitOpen(user = { id: '972500000000:1@s.whatsapp.net', name: 'Test User' }) {
    this.user = user;
    this.status = 'open';
    this.ev.emit('connection.update', { connection: 'open' });
    if (this._pendingConnect) {
      const { resolve } = this._pendingConnect;
      this._pendingConnect = null;
      resolve();
    }
  }

  emitClose(statusCode, message = `close ${statusCode}`) {
    this.wsOpen = false;
    this.status = 'closed';
    this.ev.emit('connection.update', {
      connection: 'close',
      lastDisconnect: {
        error: { output: { statusCode }, message },
        date: new Date(),
        initiatedBy: 'remote',
      },
    });
    this._settlePendingConnect(new Error(message));
  }

  emitNewLogin() {
    this.ev.emit('connection.update', { isNewLogin: true });
  }

  emitCredsUpdate(creds) {
    this.ev.emit('creds.update', creds);
  }

  emitUpsert(payload) {
    this.ev.emit('messages.upsert', payload);
  }
}

/** Write a registered creds.json into a session folder. */
export async function writeRegisteredCreds(sessionPath, { registered = true } = {}) {
  await fsp.mkdir(sessionPath, { recursive: true });
  await fsp.writeFile(
    path.join(sessionPath, 'creds.json'),
    JSON.stringify({
      noiseKey: { private: 'x', public: 'y' },
      signedIdentityKey: { private: 'x', public: 'y' },
      signedPreKey: { keyId: 1, keyPair: { private: 'x', public: 'y' }, signature: 'z' },
      registrationId: 1,
      advSecretKey: 'a',
      me: { id: '972500000000:1@s.whatsapp.net', name: 'Test' },
      account: { details: 'x', accountSignature: 'y' },
      registered,
      signalIdentities: [],
      platform: 'linux',
    })
  );
}

/** Write an unregistered (half-pairing) creds.json. */
export async function writeUnregisteredCreds(sessionPath) {
  await fsp.mkdir(sessionPath, { recursive: true });
  await fsp.writeFile(
    path.join(sessionPath, 'creds.json'),
    JSON.stringify({ noiseKey: { private: 'x', public: 'y' }, registered: false })
  );
}

/**
 * Fake socketFactory matching the real signature. `sockets` collects every
 * created FakeSocket; pass `auth` to control the reported creds object.
 */
export function makeFakeFactory({ creds = {} } = {}) {
  const sockets = [];
  const authStates = [];
  const factory = async ({ sessionPath }) => {
    const socket = new FakeSocket();
    const authState = { creds: { ...creds }, keys: {} };
    const saveCreds = async () => {
      await fsp.mkdir(sessionPath, { recursive: true });
      await fsp.writeFile(path.join(sessionPath, 'creds.json'), JSON.stringify(authState.creds));
    };
    socket.__authState = authState;
    socket.__sessionPath = sessionPath;
    sockets.push(socket);
    authStates.push(authState);
    return { socket, saveCreds, authState };
  };
  factory.sockets = sockets;
  factory.authStates = authStates;
  return factory;
}
