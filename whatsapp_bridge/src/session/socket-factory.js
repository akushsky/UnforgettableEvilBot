import makeWASocket, {
  useMultiFileAuthState,
  makeCacheableSignalKeyStore,
} from '@whiskeysockets/baileys';

/**
 * Production socket factory: multi-file auth state + makeWASocket.
 * The protocol version is baked into the library — no fetchLatestBaileysVersion.
 */
export async function baileysSocketFactory({ sessionPath, socketConfig, logger }) {
  const { state, saveCreds } = await useMultiFileAuthState(sessionPath);
  const socket = makeWASocket({
    ...socketConfig,
    auth: {
      creds: state.creds,
      keys: makeCacheableSignalKeyStore(state.keys, logger),
    },
  });
  return { socket, saveCreds, authState: state };
}
