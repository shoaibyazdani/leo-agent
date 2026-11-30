#!/usr/bin/env node
/**
 * LEO WhatsApp Web device-link bridge (reimplementation from observed behavior).
 *
 * This is a standalone, opt-in local process. It is NOT started by LEO unless a
 * caller explicitly enables it (see manager.py). It speaks a small, token-gated
 * JSON control protocol over loopback HTTP and emits sanitized NDJSON lifecycle
 * events on stdout. It never prints the owner token, the raw Baileys QR string,
 * or the QR image to stdout/stderr.
 *
 * Runtime contract (all values are supplied by the parent as environment):
 *   LEO_WHATSAPP_BRIDGE_TOKEN   required, 32..256 chars, [A-Za-z0-9_-]
 *   LEO_WHATSAPP_ACTOR          required, [A-Za-z0-9][A-Za-z0-9_-]{0,63}
 *   LEO_WHATSAPP_SESSION_ROOT   absolute .leo/whatsapp root
 *   LEO_WHATSAPP_SESSION_DIR    absolute session directory inside the root
 *   LEO_WHATSAPP_BRIDGE_FD      inherited listening TCP socket (bound by the parent)
 *   LEO_WHATSAPP_BRIDGE_PORT    loopback TCP port (informational; FD is authoritative)
 * Optional: LEO_WHATSAPP_QR_TTL_MS, LEO_WHATSAPP_QR_MAX_CHARS,
 *           LEO_WHATSAPP_PASSKEY_MODE=report|exit (exit uses upstream code 78).
 *
 * npm install is an explicit operator step; see README.md. No network access
 * happens on startup beyond Baileys' own version lookup and socket connection.
 */

import crypto from 'node:crypto';
import fs from 'node:fs';
import fsp from 'node:fs/promises';
import path from 'node:path';

import express from 'express';
import QRCode from 'qrcode';

const PROTOCOL = 'whatsapp-bridge/1';
const TOKEN_RE = /^[A-Za-z0-9_-]{32,256}$/;
const ACTOR_RE = /^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$/;
const HOST_ALLOWLIST = new Set(['localhost', '127.0.0.1', '[::1]', '::1']);
const MAX_BODY_BYTES = '8kb';
const MAX_JSON_NUMBER = 2 ** 31 - 1;
const DEFAULT_QR_TTL_MS = 30_000;
const MIN_QR_TTL_MS = 5_000;
const MAX_QR_TTL_MS = 120_000;
const DEFAULT_QR_MAX_CHARS = 2048;
const QR_URI_LIMIT = 65_536;
const QR_WAIT_TIMEOUT_MS = 120_000;
const RECONNECT_FAST_MS = 1_000;   // Baileys reason 515 (restart after pairing)
const RECONNECT_SLOW_MS = 3_000;
const MAX_RECONNECTS = 10;
const PASSKEY_REQUIRED_EXIT = 78;
const CREDS_DRAIN_LIMIT = 64;
// Message transport bounds. Text is capped so one JSON body (and one response
// batch) stays well under MAX_BODY_BYTES / the manager's response cap.
const MAX_MESSAGE_TEXT_CHARS = 2_000;
const MAX_QUEUED_MESSAGES = 200;
const MAX_MESSAGE_BATCH = 10;
const MAX_MESSAGE_DEDUPE = 500;
// Inbound media. A message carries only a descriptor; bytes are fetched once
// through /media so the message queue stays small. Bounded in size, count and
// lifetime so a media-heavy chat cannot grow the bridge without limit.
const MAX_MEDIA_BYTES = 8 * 1024 * 1024;
const MAX_MEDIA_ITEMS = 32;
const MAX_MEDIA_TTL_MS = 10 * 60_000;
const MEDIA_KINDS = new Set(['image', 'video', 'audio', 'document']);
// WhatsApp JIDs are opaque provider ids: an account/device/group identifier
// followed by "@domain". Accept any non-whitespace, non-control string; the
// old strict alphabet rejected legitimate modern ids (e.g. LID/device forms).
const JID_RE = /^[^\s\x00-\x1f]{3,128}$/;
const MESSAGE_WAIT_MAX_MS = 30_000;

function isJid(value) {
  return typeof value === 'string' && value.includes('@') && JID_RE.test(value);
}

function jidShape(value) {
  if (typeof value !== 'string') return { type: typeof value };
  const at = value.lastIndexOf('@');
  const bad = [];
  for (const char of value) {
    if (/[\s\x00-\x1f]/.test(char) && bad.length < 5) bad.push(char.codePointAt(0));
  }
  return {
    len: value.length,
    domain: safeCode(at >= 0 ? value.slice(at + 1) : '', 'none'),
    has_at: at >= 0,
    bad,
  };
}

const ERR = {
  config: 2,
  bind: 3,
  generic: 1,
};

function fatal(message, code) {
  // Deliberately generic: no environment values, error messages or stack traces.
  process.stderr.write(`bridge fatal: ${message}\n`);
  process.exit(code);
}

function intEnv(name, fallback, min, max) {
  const raw = process.env[name];
  if (raw === undefined || raw === '') return fallback;
  if (!/^\d+$/.test(raw)) fatal(`invalid ${name}`, ERR.config);
  const value = Number(raw);
  if (!Number.isSafeInteger(value) || value < min || value > max) fatal(`invalid ${name}`, ERR.config);
  return value;
}

const token = process.env.LEO_WHATSAPP_BRIDGE_TOKEN || '';
const actor = process.env.LEO_WHATSAPP_ACTOR || '';
const sessionRootRaw = process.env.LEO_WHATSAPP_SESSION_ROOT || '';
const sessionDirRaw = process.env.LEO_WHATSAPP_SESSION_DIR || '';
const port = intEnv('LEO_WHATSAPP_BRIDGE_PORT', 0, 1, 65535);
const bridgeFd = intEnv('LEO_WHATSAPP_BRIDGE_FD', 0, 3, 65535);
const qrTtlMs = intEnv('LEO_WHATSAPP_QR_TTL_MS', DEFAULT_QR_TTL_MS, MIN_QR_TTL_MS, MAX_QR_TTL_MS);
const qrMaxChars = intEnv('LEO_WHATSAPP_QR_MAX_CHARS', DEFAULT_QR_MAX_CHARS, 256, 4096);
const passkeyMode = process.env.LEO_WHATSAPP_PASSKEY_MODE === 'exit' ? 'exit' : 'report';

if (!TOKEN_RE.test(token)) fatal('missing or invalid owner token', ERR.config);
if (!ACTOR_RE.test(actor)) fatal('invalid actor', ERR.config);
if (!sessionRootRaw || !path.isAbsolute(sessionRootRaw) || !sessionDirRaw || !path.isAbsolute(sessionDirRaw)) {
  fatal('invalid session paths', ERR.config);
}
const sessionRoot = path.resolve(sessionRootRaw);
const sessionDir = path.resolve(sessionDirRaw);
if (path.relative(sessionRoot, sessionDir).startsWith('..') || path.relative(sessionRoot, sessionDir) === '') {
  fatal('session directory escapes its root', ERR.config);
}
if (sessionDir !== path.join(sessionRoot, actor)) fatal('session directory does not match actor', ERR.config);
if (!bridgeFd) fatal('missing inherited listener', ERR.config);

// --- Sanitized introspection ------------------------------------------------

const state = {
  phase: 'idle',          // idle|starting|waiting_for_qr|waiting_for_scan|connected|logged_out|passkey_required|error|cancelled
  linked: false,
  errorCode: null,        // generic code only, never a raw error message
  user: null,             // {id, name} from Baileys; display metadata only
  passkeyRequired: null,  // {has_signer}
  qr: null,               // {data_uri, expires_at, rotation, sequence}
  rotation: 0,
  sequence: 0,
  reconnectAttempt: 0,
  startedAt: new Date().toISOString(),
  stopping: false,
};

const waiters = new Set();
// Inbound direct/group messages, bounded in count and text length. Content is
// never written to NDJSON logs; only an authenticated /messages caller reads it.
const messageQueue = [];
const messageWaiters = new Set();
const messageIdOrder = [];
const messageIds = new Set();
// Polls this device sent (approval cards), keyed by poll message id. Only
// votes for a poll in this map are forwarded as poll_vote events, so a poll
// the operator sent themself is never mistaken for an approval decision.
// Each entry also keeps the poll's messageSecret: Baileys never emits poll
// votes as messages.update (its handler is commented out), so the bridge
// decrypts the vote itself, and the secret is the key that makes that
// possible. The secret never leaves this process.
const sentPolls = new Map();
const MAX_SENT_POLLS = 50;
// Bounded media descriptors awaiting a /media fetch, keyed by an opaque id.
// The raw Baileys message is held in memory only, never logged or queued.
const mediaStore = new Map();
let mediaSequence = 0;
let messageSequence = 0;
let tokenBytes = Buffer.from(token, 'utf8');
let socket = null;
// Imported once and reused: downloadMediaMessage lives here, and a dynamic
// import per photo would re-resolve the whole package on every media message.
let baileysPromise = null;
const baileysModule = () => {
  if (!baileysPromise) baileysPromise = import('@whiskeysockets/baileys');
  return baileysPromise;
};
let attempt = 0;
let qrTimer = null;
let qrWatchdog = null;
let reconnectTimer = null;
let credsChain = Promise.resolve();
// Credential writes are frozen synchronously whenever a socket is torn down;
// only a freshly installed socket handler re-enables them. This prevents a
// delayed `creds.update` save from recreating creds.json after a forget.
let credsWritesBlocked = false;
let credsEpoch = 0;
// The active write handler is replaceable: fencing a runaway chain drops it so
// no captured listener can enqueue another save after a failed drain.
let credsWriteHandler = null;

class CredsDrainError extends Error {
  constructor() {
    super('creds_drain_limit');
    this.name = 'CredsDrainError';
    this.bridgeErrorCode = 'creds_drain_failed';
  }
}
let shutdownCode = 0;
// QR renders are serialized and generation-checked. A render that finishes
// after cancel/re-pair or after a newer QR was issued is dropped, never published.
let qrRenderGeneration = 0;
let qrRenderChain = Promise.resolve();

function safeCode(raw, fallback = 'unspecified_error') {
  if (typeof raw !== 'string' || !/^[a-z0-9_]{1,40}$/.test(raw)) return fallback;
  return raw;
}

// A MIME type is not a code: it always contains a '/', which safeCode rejects.
// Sanitizing one with safeCode flattened every photo to application/octet-stream,
// and the attachment store on the Python side refuses that type - so each
// inbound image failed as AttachmentError. Validate a real MIME shape instead.
const MIME_PATTERN = /^[a-z0-9][a-z0-9.+-]{0,63}\/[a-z0-9][a-z0-9.+-]{0,63}$/;
function safeMime(raw, fallback = 'application/octet-stream') {
  const value = typeof raw === 'string' ? raw.split(';')[0].trim().toLowerCase() : '';
  return MIME_PATTERN.test(value) ? value : fallback;
}

function emit(event, fields = {}) {
  // Allowlist: unknown fields from Baileys or callers can never reach stdout.
  const line = JSON.stringify({
    ts: Date.now(),
    event: safeCode(event, 'event'),
    actor,
    sequence: state.sequence,
    phase: state.phase,
    ...fields,
  });
  process.stdout.write(`${line}\n`);
}

function snapshot(extra = {}) {
  return {
    protocol: PROTOCOL,
    actor,
    phase: state.phase,
    state: state.phase,
    linked: state.linked,
    error: state.errorCode,
    passkey_required: state.passkeyRequired,
    user: state.user,
    qr: state.qr,
    rotation: state.rotation,
    sequence: state.sequence,
    reconnect_attempt: state.reconnectAttempt,
    started_at: state.startedAt,
    uptime_ms: Date.now() - Date.parse(state.startedAt),
    ...extra,
  };
}

function setPhase(phase, errorCode = null) {
  state.phase = phase;
  state.errorCode = safeCode(errorCode);
  state.sequence += 1;
  emit('state', { phase, error: state.errorCode });
  for (const waiter of [...waiters]) {
    if (waiter.after !== state.sequence) {
      clearTimeout(waiter.timer);
      waiters.delete(waiter);
      waiter.resolve(snapshot());
    }
  }
}

// --- Inbound message queue --------------------------------------------------

function rememberMessageId(id) {
  // Bounded FIFO dedupe: Baileys may re-deliver after a reconnect.
  if (messageIds.has(id)) return false;
  messageIds.add(id);
  messageIdOrder.push(id);
  while (messageIdOrder.length > MAX_MESSAGE_DEDUPE) {
    messageIds.delete(messageIdOrder.shift());
  }
  return true;
}

function unwrapMessage(message) {
  let current = message;
  for (let depth = 0; depth < 3 && current; depth += 1) {
    const wrapped = current.ephemeralMessage?.message
      || current.viewOnceMessage?.message
      || current.viewOnceMessageV2?.message
      || current.documentWithCaptionMessage?.message;
    if (!wrapped) break;
    current = wrapped;
  }
  return current;
}

function extractMessageText(message) {
  const content = unwrapMessage(message);
  if (!content || typeof content !== 'object') return '';
  const text = content.conversation
    ?? content.extendedTextMessage?.text
    ?? content.imageMessage?.caption
    ?? content.videoMessage?.caption
    ?? content.documentMessage?.caption
    ?? content.buttonsResponseMessage?.selectedDisplayText
    ?? content.listResponseMessage?.title
    ?? '';
  return typeof text === 'string' ? text.slice(0, MAX_MESSAGE_TEXT_CHARS) : '';
}

// A media message carries no text of its own, so it used to be dropped as
// 'no_text' and the operator saw a silently dead bot. Describe it instead: the
// kind and size are enough to fetch the bytes through /media later, and the
// caption (already folded into extractMessageText) remains the message text.
function extractMediaDescriptor(message) {
  const content = unwrapMessage(message);
  if (!content || typeof content !== 'object') return null;
  const candidates = [
    ['image', content.imageMessage],
    ['video', content.videoMessage],
    ['audio', content.audioMessage],
    ['document', content.documentMessage],
  ];
  for (const [kind, node] of candidates) {
    if (!node || typeof node !== 'object') continue;
    const mime = typeof node.mimetype === 'string' ? node.mimetype : '';
    const fileLength = Number(node.fileLength);
    return {
      kind,
      mime: safeMime(mime, 'application/octet-stream'),
      // fileLength is advisory only; the downloader enforces its own cap.
      size: Number.isFinite(fileLength) && fileLength > 0
        ? Math.min(Math.floor(fileLength), MAX_MEDIA_BYTES) : 0,
      name: typeof node.fileName === 'string' && node.fileName.trim()
        ? safeCode(node.fileName.trim().slice(0, 128), 'file') : '',
      voice: kind === 'audio' && node.ptt === true,
    };
  }
  return null;
}

function pruneMedia() {
  const now = Date.now();
  for (const [id, item] of mediaStore) {
    if (now - item.createdAt > MAX_MEDIA_TTL_MS) mediaStore.delete(id);
  }
  while (mediaStore.size > MAX_MEDIA_ITEMS) {
    const oldest = mediaStore.keys().next().value;
    if (oldest === undefined) break;
    mediaStore.delete(oldest);
  }
}

// Download the media a descriptor names. Bounded by MAX_MEDIA_BYTES both on the
// declared length and on the actual bytes, and re-downloaded from the socket on
// every request rather than trusted from the caller.
async function downloadMedia(mediaKey, messageId) {
  const item = mediaStore.get(mediaKey);
  if (!item || item.id !== messageId) throw new Error('media_unknown');
  if (Date.now() - item.createdAt > MAX_MEDIA_TTL_MS) {
    mediaStore.delete(mediaKey);
    throw new Error('media_expired');
  }
  // The bytes come from WhatsApp's CDN with the media key already in the
  // message: no round trip to the phone. `updateMediaMessage` is NOT a
  // downloader - it asks the sender to re-upload, which is why using it here
  // returned a message object instead of bytes and every fetch came back empty.
  // It is passed as `reuploadRequest` instead, so Baileys only asks for a fresh
  // copy when the CDN URL has actually expired (404), then downloads again.
  if (!socket) throw new Error('media_unavailable');
  const baileys = await baileysModule();
  const raw = await withTimeout(
    baileys.downloadMediaMessage(
      { key: item.key, message: item.message },
      'buffer',
      {},
      {
        logger: { info() {}, debug() {}, warn() {}, error() {} },
        reuploadRequest: (message) => socket.updateMediaMessage(message),
      },
    ),
    45_000,
  );
  const buffer = Buffer.isBuffer(raw) ? raw : Buffer.from(raw ?? []);
  if (!buffer.length) throw new Error('media_empty');
  if (buffer.length > MAX_MEDIA_BYTES) throw new Error('media_too_large');
  return { buffer, mime: item.mime };
}

function drainMessages(after, limit) {
  const pending = [];
  for (const message of messageQueue) {
    if (message.sequence > after) pending.push(message);
    if (pending.length >= limit) break;
  }
  return pending;
}

function resolveMessageWaiters() {
  for (const waiter of [...messageWaiters]) {
    const messages = drainMessages(waiter.after, waiter.limit);
    if (!messages.length) continue;
    clearTimeout(waiter.timer);
    messageWaiters.delete(waiter);
    waiter.resolve({
      messages,
      sequence: messageSequence,
      timed_out: false,
    });
  }
}

function pushMessage(message) {
  if (!rememberMessageId(message.id)) return;
  messageSequence += 1;
  message.sequence = messageSequence;
  messageQueue.push(message);
  while (messageQueue.length > MAX_QUEUED_MESSAGES) messageQueue.shift();
  // Never log the content, sender or chat id: only that a message arrived.
  emit('message_received', { sequence: messageSequence });
  resolveMessageWaiters();
}

// WhatsApp turns the sender's ticks blue only once this device sends a read
// receipt. Baileys' automatic receipts stay off (markOnlineOnConnect is false,
// which forces every inbound receipt to type 'inactive'), so each accepted
// message is acknowledged explicitly here. readMessages() already downgrades to
// 'read-self' when the account hides read receipts. Cosmetic: never fatal.
async function markRead(key) {
  const sock = socket;
  if (!sock || typeof sock.readMessages !== 'function') return;
  if (state.phase !== 'connected' || !state.linked) return;
  try {
    await withTimeout(sock.readMessages([key]), 5_000);
  } catch {
    // A failed receipt must never disturb message delivery.
  }
}

function handleMessagesUpsert(payload) {
  if (!payload || !Array.isArray(payload.messages)) return;
  // 'notify' is a live message; 'append' is history/offline. Both are safe to
  // surface, but restricted delivery receipts and protocol stubs are skipped.
  const kind = typeof payload.type === 'string' ? payload.type : '';
  if (kind && kind !== 'notify' && kind !== 'append') return;
  if (!payload.messages.length) return;
  // Sanitized counters only: never a JID, sender, or message text.
  const stats = {
    total: payload.messages.length,
    accepted: 0, from_me: 0, bad_jid: 0, stub: 0, protocol: 0, no_text: 0, bad_id: 0, error: 0,
  };
  for (const raw of payload.messages) {
    try {
      const key = raw?.key;
      if (!key) { stats.bad_jid += 1; stats.chat_shape = jidShape(undefined); continue; }
      if (key.fromMe === true) { stats.from_me += 1; continue; }
      const chat = isJid(key.remoteJid) ? key.remoteJid : '';
      if (!chat) {
        stats.bad_jid += 1;
        stats.chat_shape = jidShape(key.remoteJid);
        continue;
      }
      if (chat === 'status@broadcast' || chat.endsWith('@broadcast')) { stats.bad_jid += 1; continue; }
      // In group messages participant is the sender; in direct chats it may be
      // absent or a device-qualified id, so the chat JID is the safe fallback.
      const sender = isJid(key.participant) ? key.participant : chat;
      if (raw?.messageStubType !== undefined && raw?.messageStubType !== null) { stats.stub += 1; continue; }
      if (raw?.message?.protocolMessage) { stats.protocol += 1; continue; }
      // A vote on a poll this device sent is a decision, not a chat message:
      // Baileys never surfaces it as messages.update, so decrypt and forward
      // it here. Async and fire-and-forget — a bad vote must not hold up the
      // message loop.
      if (raw?.message?.pollUpdateMessage) {
        void handlePollVote(raw).catch((err) => {
          // A thrown handler used to vanish; name it instead.
          emit('poll_vote_dropped', { reason: 'handler_error' });
          void err;
        });
        stats.poll_vote = (stats.poll_vote || 0) + 1;
        continue;
      }
      const id = typeof key.id === 'string' && key.id.length <= 128 ? key.id : '';
      if (!id) { stats.bad_id += 1; continue; }
      const text = extractMessageText(raw.message);
      const media = extractMediaDescriptor(raw.message);
      if (!text.trim() && !media) { stats.no_text += 1; continue; }
      const seconds = Number(raw.messageTimestamp);
      const timestamp = Number.isFinite(seconds) && seconds >= 0 && seconds <= MAX_JSON_NUMBER
        ? Math.floor(seconds) : Math.floor(Date.now() / 1000);
      // WhatsApp increasingly addresses direct chats by LID. Baileys supplies
      // the phone-number alternative in *_Alt/senderPn; surface it so the
      // caller can match its allowlist and reply to the PN JID when present.
      const chatAlt = isJid(key.remoteJidAlt) ? key.remoteJidAlt : '';
      const senderAlt = isJid(key.participantAlt) ? key.participantAlt
        : (isJid(key.senderPn) ? key.senderPn : '');
      // Register the descriptor before publishing the message so the caller can
      // never see a media reference it cannot fetch.
      let mediaId = '';
      if (media) {
        mediaSequence += 1;
        mediaId = `m${mediaSequence}`;
        mediaStore.set(mediaId, {
          id,
          key,
          message: raw.message,
          mime: media.mime,
          createdAt: Date.now(),
        });
        pruneMedia();
      }
      pushMessage({
        id,
        chat,
        sender,
        chat_alt: chatAlt,
        sender_alt: senderAlt,
        text,
        ...(media ? { media: { id: mediaId, ...media } } : {}),
        timestamp,
        is_group: chat.endsWith('@g.us'),
      });
      stats.accepted += 1;
      // Fire-and-forget: a receipt must not delay handing the message on.
      void markRead({
        remoteJid: chat,
        id,
        fromMe: false,
        ...(isJid(key.participant) ? { participant: key.participant } : {}),
      });
    } catch {
      // One malformed message must never break the socket or the stream.
      stats.error += 1;
    }
  }
  emit('upsert_summary', { kind: safeCode(kind, 'unknown'), ...stats });
}

// A vote on a poll this device sent, arriving as a pollUpdateMessage in
// messages.upsert. Baileys 7.0.0-rc13 never emits poll votes as
// messages.update — the branch that decrypts them and emits the update is
// commented out in its process-message (\"TODO: make standalone, remove
// getMessage reference\"), so handleMessagesUpdate below can never fire.
// The bridge decrypts the vote itself, using the messageSecret captured
// when the poll was sent: that secret is the pollEncKey, and without it a
// vote is unreadable. Only polls in sentPolls are forwarded, and only the
// latest selection per voter — changing a vote sends another update, which
// supersedes the earlier one.
async function handlePollVote(raw) {
  const update = raw?.message?.pollUpdateMessage;
  if (!update) return false;
  const creationKey = update.pollCreationMessageKey;
  const pollId = typeof creationKey?.id === 'string' && creationKey.id.length <= 128
    ? creationKey.id : '';
  // Every rejection below names its cause in a poll_vote_dropped event. A
  // silent drop is what made #110 undiagnosable: the tap reached WhatsApp,
  // the bridge threw the vote away, and no line said why.
  if (!pollId) return dropPollVote('no_poll_id');
  if (!sentPolls.has(pollId)) return dropPollVote('unknown_poll');
  const secret = sentPolls.get(pollId)?.secret;
  if (!secret) return dropPollVote('no_poll_secret');
  const vote = update.vote;
  if (!vote || !vote.encPayload || !vote.encIv) return dropPollVote('no_vote_payload');
  const chat = isJid(raw?.key?.remoteJid) ? raw.key.remoteJid : '';
  if (!chat) return dropPollVote('no_chat');
  const baileys = await baileysModule();
  const meId = normalizeOwnJid(socket?.user?.id);
  const voterJid = baileys.getKeyAuthor(raw.key, meId);
  const creatorJid = baileys.getKeyAuthor(creationKey, meId);
  if (!voterJid || !creatorJid) return dropPollVote('no_author');
  // A vote is encrypted with the creator's and voter's JIDs as the phone
  // knows them, and WhatsApp's LID migration means those can be the
  // phone-number JID or the LID (remoteJidAlt/participantAlt), with or
  // without the sender's device suffix. A single guess fails whenever the
  // phone used the other form — that is what dropped the first live vote
  // after #115 even though the secret itself was right. Try the plausible
  // forms and use the one that decrypts; each attempt is one AES-GCM op.
  // The phone identifies the poll creator by the account's LID after the
  // LID migration - a number unrelated to the phone number, which the bridge
  // only learns from its own auth creds (socket.user.lid, from creds.me).
  // The live vote of 30 Nov 13:56 failed every earlier form even though the
  // secret was right; the own LID was the one form never tried. Try it bare
  // and with the device suffix: the phone may use either.
  const ownLid = socket?.user?.lid || '';
  const ownLidBare = normalizeOwnJid(ownLid);
  const creatorForms = [...new Set([
    creatorJid,
    meId,
    socket?.user?.id || '',
    ownLid,
    ownLidBare,
    creationKey?.participant || '',
    creationKey?.remoteJid || '',
  ].filter(Boolean))];
  const voterForms = [...new Set([
    voterJid,
    raw?.key?.remoteJid || '',
    raw?.key?.participant || '',
    raw?.key?.remoteJidAlt || '',
    raw?.key?.participantAlt || '',
  ].filter(Boolean))];
  let decrypted;
  let matched = false;
  for (const creator of creatorForms) {
    for (const voter of voterForms) {
      try {
        decrypted = baileys.decryptPollVote(
          { encPayload: vote.encPayload, encIv: vote.encIv },
          { pollCreatorJid: creator, pollMsgId: pollId, pollEncKey: secret, voterJid: voter },
        );
        matched = true;
        break;
      } catch { /* try the next JID form */ }
    }
    if (matched) break;
  }
  if (!matched) {
    // Diagnostic: the live vote still fails after trying every JID form we
    // could think of. Dump the exact key fields so the next fix uses the
    // forms the phone actually sends instead of guessing. No secret, no
    // ciphertext — only the JID forms and the candidate lists.
    emit('poll_vote_decrypt_debug', {
      poll_id: pollId,
      vote_key: {
        remoteJid: raw?.key?.remoteJid || '',
        participant: raw?.key?.participant || '',
        remoteJidAlt: raw?.key?.remoteJidAlt || '',
        participantAlt: raw?.key?.participantAlt || '',
        fromMe: !!raw?.key?.fromMe,
        id: raw?.key?.id || '',
      },
      creation_key: {
        remoteJid: creationKey?.remoteJid || '',
        participant: creationKey?.participant || '',
        remoteJidAlt: creationKey?.remoteJidAlt || '',
        participantAlt: creationKey?.participantAlt || '',
        fromMe: !!creationKey?.fromMe,
        id: creationKey?.id || '',
      },
      voter_jid: voterJid,
      creator_jid: creatorJid,
      me_id: meId,
      socket_user_id: socket?.user?.id || '',
      own_lid: ownLid,
      creator_forms: creatorForms,
      voter_forms: voterForms,
      secret_present: !!secret,
      enc_payload_len: vote.encPayload?.length ?? 0,
      enc_iv_len: vote.encIv?.length ?? 0,
    });
    return dropPollVote('decrypt_failed');
  }
  const selected = decrypted?.selectedOptions;
  if (!Array.isArray(selected) || !selected.length) return dropPollVote('no_selection');
  // A decrypted poll vote carries SHA-256 hashes of the option names, not the
  // names: proto PollVoteMessage.selectedOptions is `bytes`. Comparing the
  // hash directly against "Approve" never matched, so every tap was thrown
  // away as an unknown option even though the decrypt had succeeded.
  const option = resolvePollOption(sentPolls.get(pollId), selected[0]);
  if (!option) return dropPollVote('unknown_option');
  // The vote message's own key id dedupes re-deliveries; a changed vote
  // arrives as a new message, so it is never mistaken for a duplicate.
  const voteId = typeof raw?.key?.id === 'string' && raw.key.id.length <= 128
    ? raw.key.id : '';
  pushMessage({
    id: voteId || `poll_vote:${pollId}:${voterJid}`,
    type: 'poll_vote',
    poll_id: pollId,
    chat,
    sender: voterJid,
    option,
    timestamp: Math.floor(Date.now() / 1000),
    is_group: chat.endsWith('@g.us'),
  });
  return true;
}

// A vote we could not use is still evidence: name the cause so the operator
// can tell "the tap never arrived" from "it arrived and failed". Never echo a
// JID, poll id, secret or option text.
function dropPollVote(reason) {
  emit('poll_vote_dropped', { reason: safeCode(reason, 'unspecified_error') });
  return false;
}

// The decrypted vote lists SHA-256 hashes of the option names, so map a hash
// back to the option the poll was sent with. A plain option name is accepted
// too: older Baileys builds returned the name itself, and a group poll can
// echo it back.
function resolvePollOption(entry, raw) {
  const names = Array.isArray(entry?.options) ? entry.options : [];
  let value = '';
  if (typeof raw === 'string') value = raw;
  else if (raw && typeof raw === 'object' && ArrayBuffer.isView(raw)) {
    value = Buffer.from(raw.buffer, raw.byteOffset, raw.byteLength).toString('hex');
  }
  if (!value) return '';
  const direct = names.find((name) => name === value);
  if (direct) return direct;
  const wanted = value.toLowerCase();
  return names.find(
    (name) => crypto.createHash('sha256').update(name, 'utf8').digest('hex') === wanted,
  ) || '';
}

// The socket's own user id carries a device suffix (\"971...:12@s.whatsapp.net\");
// the poll-vote key derivation needs the bare account JID.
function normalizeOwnJid(id) {
  if (typeof id !== 'string' || !id.includes('@')) return '';
  const at = id.lastIndexOf('@');
  const user = id.slice(0, at).split(':')[0];
  return user ? `${user}${id.slice(at)}` : '';
}

// Fallback for a future Baileys that re-enables poll votes as
// messages.update. In 7.0.0-rc13 that branch is commented out, so votes
// arrive only as pollUpdateMessage in messages.upsert and are handled by
// handlePollVote above. Kept so a library upgrade that restores the update
// path still forwards votes instead of dropping them.
function handleMessagesUpdate(updates) {
  if (!Array.isArray(updates)) return;
  for (const item of updates) {
    try {
      const key = item?.key;
      const pollId = typeof key?.id === 'string' && key.id.length <= 128 ? key.id : '';
      if (!pollId || !sentPolls.has(pollId)) continue;
      const pollUpdates = item?.update?.pollUpdates;
      if (!Array.isArray(pollUpdates)) continue;
      const chat = isJid(key.remoteJid) ? key.remoteJid : '';
      if (!chat) continue;
      for (const pollUpdate of pollUpdates) {
        const voteKey = pollUpdate?.pollUpdateMessageKey;
        const voter = isJid(voteKey?.participant) ? voteKey.participant
          : (isJid(voteKey?.remoteJid) ? voteKey.remoteJid : '');
        if (!voter) continue;
        const selected = pollUpdate?.vote?.selectedOptions;
        if (!Array.isArray(selected) || !selected.length) {
          dropPollVote('no_selection');
          continue;
        }
        // Same as handlePollVote: the selection is a hash of the option name.
        const option = resolvePollOption(sentPolls.get(pollId), selected[0]);
        if (!option) {
          dropPollVote('unknown_option');
          continue;
        }
        const seconds = Number(pollUpdate?.senderTimestampMs);
        const timestamp = Number.isFinite(seconds) && seconds >= 0
          ? Math.floor(seconds / 1000) : Math.floor(Date.now() / 1000);
        pushMessage({
          type: 'poll_vote',
          poll_id: pollId,
          chat,
          sender: voter,
          option,
          timestamp,
          is_group: chat.endsWith('@g.us'),
        });
      }
    } catch {
      // One malformed update must never break the socket or the stream.
    }
  }
}

function clearMessageQueue() {
  messageQueue.length = 0;
  for (const waiter of [...messageWaiters]) {
    clearTimeout(waiter.timer);
    messageWaiters.delete(waiter);
    waiter.resolve({ messages: [], sequence: messageSequence, timed_out: true });
  }
}

function clearTimers() {
  for (const timer of [qrTimer, qrWatchdog, reconnectTimer]) {
    if (timer) clearTimeout(timer);
  }
  qrTimer = null;
  qrWatchdog = null;
  reconnectTimer = null;
}

function clearQr(reason = 'qr_expired') {
  const had = state.qr !== null;
  state.qr = null;
  if (had) emit(reason, { rotation: state.rotation });
}

function scheduleQrExpiry(rotation) {
  if (qrTimer) clearTimeout(qrTimer);
  qrTimer = setTimeout(() => {
    qrTimer = null;
    if (state.qr && state.qr.rotation === rotation) {
      clearQr('qr_expired');
      state.sequence += 1;
    }
  }, qrTtlMs);
  qrTimer.unref?.();
}

function armQrWatchdog(thisAttempt) {
  if (qrWatchdog) clearTimeout(qrWatchdog);
  qrWatchdog = setTimeout(() => {
    qrWatchdog = null;
    if (thisAttempt === attempt && state.phase === 'waiting_for_qr' && !state.qr) {
      setPhase('error', 'qr_timeout');
    }
  }, QR_WAIT_TIMEOUT_MS);
  qrWatchdog.unref?.();
}

// --- Baileys lifecycle ------------------------------------------------------

// Silent logger: Baileys log records can include QR strings and device names.
// All diagnostics from this process go through emit()/fatal() above.
const silentLogger = {
  level: 'silent',
  trace() {}, debug() {}, info() {}, warn() {}, error() {}, child() { return silentLogger; },
};

function disconnectStatus(update) {
  const error = update?.lastDisconnect?.error;
  const direct = error?.output?.statusCode ?? error?.statusCode;
  return Number.isInteger(direct) ? direct : 0;
}

function fenceCredsWrites() {
  // Replace (not merely disable) the handler and detach from the runaway
  // chain. Queued saves still check the blocked flag and their captured epoch,
  // so none of them can write after this point.
  credsWritesBlocked = true;
  credsEpoch += 1;
  credsWriteHandler = null;
  credsChain = Promise.resolve();
  const current = socket;
  try {
    current?.ev?.removeAllListeners?.('creds.update');
  } catch {
    // A half-open Baileys socket can throw; never leak the error text.
  }
}

async function drainCredsChain() {
  // A queued save can schedule another one; drain until the chain is stable.
  for (let i = 0; i < CREDS_DRAIN_LIMIT; i++) {
    const pending = credsChain;
    await pending.catch(() => {});
    if (credsChain === pending) return;
  }
  // Fail closed: a self-requeuing chain can never be proven drained, so the
  // caller must NOT delete credentials and report a successful forget.
  fenceCredsWrites();
  throw new CredsDrainError();
}

async function closeSocket() {
  // Freeze writes BEFORE the first await. A creds.update callback that fires
  // mid-teardown can no longer enqueue a save that outlives a forget.
  credsWritesBlocked = true;
  credsWriteHandler = null;
  const current = socket;
  socket = null;
  if (current) {
    try {
      current.ev?.removeAllListeners?.('connection.update');
      current.ev?.removeAllListeners?.('creds.update');
    } catch {
      // A half-open Baileys socket can throw; never leak the error text.
    }
  }
  // Wait for every already queued save to settle before the caller is allowed
  // to delete the credential files. A chain that never settles is fenced and
  // reported, never treated as a successful drain.
  let drainFailure = null;
  try {
    await drainCredsChain();
  } catch (err) {
    drainFailure = err;
  }
  if (!current) {
    if (drainFailure) throw drainFailure;
    return;
  }
  try {
    current.end?.(undefined);
  } catch {
    // Closing a half-open Baileys socket can throw; never leak the error text.
  }
  if (drainFailure) throw drainFailure;
}

function handleConnection(update, thisAttempt) {
  if (thisAttempt !== attempt || state.stopping) return;

  if (typeof update.qr === 'string' && update.qr) {
    const rawQr = update.qr;
    if (rawQr.length > qrMaxChars) {
      setPhase('error', 'qr_too_large');
      void cancelAttempt().catch(() => setPhase('error', 'creds_drain_failed'));
      return;
    }
    const thisAttempt = attempt;
    const renderGen = ++qrRenderGeneration;
    // Serialize renders: the last requested QR wins, and only if its
    // generation is still current when the render finishes.
    qrRenderChain = qrRenderChain
      .then(() => publishQr(rawQr, thisAttempt, renderGen))
      .catch(() => {
        if (thisAttempt === attempt && renderGen === qrRenderGeneration &&
            !state.stopping && !state.linked && state.phase !== 'connected') {
          setPhase('error', 'qr_render_failed');
        }
      });
    return;
  }

  if (update.passkeyRequired && state.phase !== 'connected') {
    const hasSigner = Boolean(update.passkeyRequired.hasSigner ?? update.passkeyRequired);
    state.passkeyRequired = { has_signer: hasSigner };
    setPhase('passkey_required');
    emit('passkey_required', { has_signer: hasSigner });
    if (passkeyMode === 'exit') {
      state.stopping = true;
      shutdownCode = PASSKEY_REQUIRED_EXIT;
      void shutdown();
    }
    return;
  }
  if (update.passkeyError) {
    state.passkeyRequired = null;
    setPhase('error', 'passkey_error');
    return;
  }

  if (update.connection === 'open') {
    clearQr('qr_consumed');
    if (qrWatchdog) clearTimeout(qrWatchdog);
    qrWatchdog = null;
    state.linked = true;
    state.reconnectAttempt = 0;
    state.passkeyRequired = null;
    const user = socket?.user || {};
    const id = typeof user.id === 'string' ? user.id.slice(0, 128) : null;
    const name = typeof user.name === 'string' ? user.name.slice(0, 128) : null;
    state.user = id ? { id, name: name || null } : null;
    setPhase('connected');
    emit('connected', { linked: true });
    return;
  }

  if (update.connection === 'close') {
    const code = disconnectStatus(update);
    state.linked = false;
    state.user = null;
    clearQr('qr_consumed');
    emit('disconnected', { code });
    if (code === 401) {
      // Logged out is terminal: reconnecting with dead creds would spin forever.
      clearTimers();
      setPhase('logged_out');
      return;
    }
    const delay = code === 515 ? RECONNECT_FAST_MS : RECONNECT_SLOW_MS;
    if (state.reconnectAttempt >= MAX_RECONNECTS) {
      setPhase('error', 'reconnect_exhausted');
      return;
    }
    setPhase('waiting_for_qr', 'reconnecting');
    state.reconnectAttempt += 1;
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (thisAttempt === attempt && !state.stopping) {
        void openSocket(true).catch(() => setPhase('error', 'creds_drain_failed'));
      }
    }, delay);
    reconnectTimer.unref?.();
  }
}

async function publishQr(rawQr, thisAttempt, renderGen) {
  if (thisAttempt !== attempt || renderGen !== qrRenderGeneration || state.stopping || state.linked) return;
  const dataUri = await withTimeout(QRCode.toDataURL(rawQr, {
    type: 'image/png',
    errorCorrectionLevel: 'M',
    margin: 2,
    width: 360,
  }), 5000);
  // Check AGAIN after the await: cancel/re-pair, a newer QR or a completed
  // connection invalidates this render. Publishing it would resurrect a
  // stale pairing credential.
  if (thisAttempt !== attempt || renderGen !== qrRenderGeneration || state.stopping ||
      state.linked || state.phase === 'connected') return;
  if (typeof dataUri !== 'string' || !dataUri.startsWith('data:image/png;base64,') || dataUri.length > QR_URI_LIMIT) {
    throw new Error('qr_render_failed');
  }
  if (qrWatchdog) clearTimeout(qrWatchdog);
  qrWatchdog = null;
  state.rotation += 1;
  const rotation = state.rotation;
  state.qr = {
    data_uri: dataUri,
    expires_at: Date.now() + qrTtlMs,
    rotation,
    sequence: state.sequence,
  };
  setPhase('waiting_for_scan');
  // QR content is intentionally absent from the event and from every log.
  emit('qr', { rotation, expires_at: state.qr.expires_at });
  scheduleQrExpiry(rotation);
}

async function withTimeout(promise, ms) {
  let handle;
  const timeout = new Promise((_, reject) => {
    handle = setTimeout(() => reject(new Error('timeout')), ms);
    handle.unref?.();
  });
  try {
    return await Promise.race([promise, timeout]);
  } finally {
    if (handle) clearTimeout(handle);
  }
}

async function openSocket(reconnect = false) {
  await closeSocket();
  clearTimers();
  clearQr('qr_consumed');
  const thisAttempt = ++attempt;
  qrRenderGeneration += 1;
  // A new socket is never a linked session until 'open' is observed again.
  state.linked = false;
  state.user = null;
  state.passkeyRequired = null;
  state.reconnectAttempt = reconnect ? state.reconnectAttempt : 0;
  setPhase('starting');

  try {
    // Dynamic import: a missing npm install yields a clean, reportable error
    // instead of preventing the control API from starting.
    const baileys = await import('@whiskeysockets/baileys');
    if (thisAttempt !== attempt || state.stopping) return;

    await fsp.mkdir(sessionDir, { recursive: true, mode: 0o700 });
    await hardenSessionFiles();
    const authState = await baileys.useMultiFileAuthState(sessionDir);
    let version;
    try {
      const latest = await withTimeout(baileys.fetchLatestBaileysVersion(), 3000);
      if (Array.isArray(latest?.version)) version = latest.version;
    } catch {
      // Offline operation: Baileys can use its bundled version.
    }
    if (thisAttempt !== attempt || state.stopping) return;

    const sock = baileys.makeWASocket({
      ...(version ? { version } : {}),
      auth: authState.state,
      logger: silentLogger,
      printQRInTerminal: false,
      browser: ['LEO Bridge', 'Chrome', '120.0'],
      syncFullHistory: false,
      markOnlineOnConnect: false,
      // Baileys 7 requires this for E2EE retry handshakes during pairing.
      getMessage: async () => ({ conversation: '' }),
    });
    socket = sock;
    credsEpoch += 1;
    credsChain = Promise.resolve();
    // Only this socket's handler may write now. Writes from a previous attempt
    // are permanently fenced by their captured epoch and the blocked flag.
    credsWritesBlocked = false;
    const writeEpoch = credsEpoch;
    const rawSaveCreds = typeof authState.saveCreds === 'function'
      ? authState.saveCreds.bind(authState)
      : async () => {};
    // Even a captured saveCreds callback cannot write after this attempt has
    // been fenced: every write goes through a guard bound to this epoch.
    authState.saveCreds = async () => {
      if (credsWritesBlocked || writeEpoch !== credsEpoch || credsWriteHandler === null) return;
      await rawSaveCreds();
      await hardenSessionFiles();
    };
    credsWriteHandler = () => {
      if (credsWritesBlocked || thisAttempt !== attempt || credsWriteHandler === null) return;
      credsChain = credsChain
        .then(() => {
          if (credsWritesBlocked || writeEpoch !== credsEpoch || credsWriteHandler === null) return;
          return authState.saveCreds();
        })
        .catch(() => {});
    };
    sock.ev.on('creds.update', credsWriteHandler);
    sock.ev.on('connection.update', (update) => {
      try {
        handleConnection(update, thisAttempt);
      } catch {
        setPhase('error', 'connection_handler_failed');
      }
    });
    sock.ev.on('messages.upsert', (payload) => {
      try {
        handleMessagesUpsert(payload);
      } catch {
        emit('message_handler_failed', {});
      }
    });
    sock.ev.on('messages.update', (updates) => {
      try {
        handleMessagesUpdate(updates);
      } catch {
        emit('message_handler_failed', {});
      }
    });
    setPhase('waiting_for_qr');
    armQrWatchdog(thisAttempt);
  } catch (err) {
    // A fenced credential chain is a hard failure: a re-pair must never
    // report success with credentials still writable.
    if (err instanceof CredsDrainError) throw err;
    if (thisAttempt === attempt && !state.stopping) setPhase('error', 'socket_failed');
  }
}

async function cancelAttempt() {
  attempt += 1;
  qrRenderGeneration += 1;
  clearMessageQueue();
  // Cancelling ends the linked session claim, not just the QR. Callers may
  // not keep reporting `linked` after cancel or re-pair.
  state.linked = false;
  state.user = null;
  state.passkeyRequired = null;
  clearTimers();
  clearQr('qr_consumed');
  // Awaited by every caller: no credential deletion or new socket may start
  // until the old socket's queued saves have fully drained.
  await closeSocket();
}

// Linked-device credentials are account bearer tokens: never leave them
// group/world readable, and never follow a symlink planted in the session dir.
async function hardenSessionFiles() {
  let entries;
  try {
    entries = await fsp.readdir(sessionDir, { withFileTypes: true });
  } catch {
    return;
  }
  await Promise.all(entries.map(async (entry) => {
    if (entry.name === 'owner.json') return;
    const target = path.join(sessionDir, entry.name);
    if (entry.isDirectory()) {
      try { await fsp.chmod(target, 0o700); } catch {}
    } else if (entry.isFile()) {
      try { await fsp.chmod(target, 0o600); } catch {}
    }
    // Symlinks and other entry types are left untouched and never followed.
  }));
}

async function clearAuthFiles() {
  await fsp.mkdir(sessionDir, { recursive: true, mode: 0o700 });
  const entries = await fsp.readdir(sessionDir);
  await Promise.all(entries
    .filter((name) => name !== 'owner.json')
    .map((name) => fsp.rm(path.join(sessionDir, name), { recursive: true, force: true })));
}

// Fail closed if a late save recreated the credential file during a forget.
async function assertNoCredsFile() {
  try {
    await fsp.access(path.join(sessionDir, 'creds.json'), fs.constants.F_OK);
  } catch {
    return;
  }
  throw new Error('creds_survived_forget');
}

// --- HTTP control plane -----------------------------------------------------

const app = express();
app.disable('x-powered-by');
app.disable('etag');

app.use((req, res, next) => {
  // The QR image is a pairing bearer credential. Every response on this
  // control plane (especially /qr and /status, which embeds it) is private
  // to the authenticated process and must never be cached by a proxy.
  res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, private');
  res.setHeader('Pragma', 'no-cache');
  res.setHeader('Expires', '0');
  res.setHeader('Vary', 'Authorization');
  res.setHeader('X-Content-Type-Options', 'nosniff');
  const rawHost = String(req.headers.host || '');
  const host = rawHost.startsWith('[') ? rawHost.slice(0, rawHost.indexOf(']') + 1) : rawHost.split(':')[0];
  if (!HOST_ALLOWLIST.has(host.toLowerCase())) {
    res.status(400).json({ error: 'invalid_host' });
    return;
  }
  const header = String(req.headers.authorization || '');
  const match = /^Bearer ([A-Za-z0-9_-]{32,256})$/.exec(header);
  const supplied = match ? Buffer.from(match[1], 'utf8') : Buffer.alloc(0);
  // Length check avoids a timing side channel in timingSafeEqual.
  if (supplied.length !== tokenBytes.length || !crypto.timingSafeEqual(supplied, tokenBytes)) {
    res.status(401).json({ error: 'unauthorized' });
    return;
  }
  next();
});

const jsonBody = express.json({ limit: MAX_BODY_BYTES, strict: true });

app.get('/health', (_req, res) => {
  res.json({
    status: 'ok',
    protocol: PROTOCOL,
    actor,
    phase: state.phase,
    linked: state.linked,
    uptime_ms: Date.now() - Date.parse(state.startedAt),
  });
});

app.get('/status', (_req, res) => res.json(snapshot()));

app.get('/qr', (_req, res) => {
  if (!state.qr) {
    res.status(404).json({ error: 'no_qr' });
    return;
  }
  const expiresInMs = Math.max(0, state.qr.expires_at - Date.now());
  res.json({
    data_uri: state.qr.data_uri,
    expires_at: state.qr.expires_at,
    expires_in_ms: expiresInMs,
    rotation: state.qr.rotation,
  });
});

app.post('/wait', jsonBody, (req, res) => {
  const body = req.body && typeof req.body === 'object' ? req.body : {};
  const after = body.after;
  const timeoutMs = body.timeout_ms ?? 1000;
  if (!Number.isInteger(after) || after < 0 || after > MAX_JSON_NUMBER ||
      !Number.isInteger(timeoutMs) || timeoutMs < 100 || timeoutMs > 30_000) {
    res.status(400).json({ error: 'invalid_request' });
    return;
  }
  if (state.sequence !== after) {
    res.json({ ...snapshot(), timed_out: false });
    return;
  }
  const waiter = { after, resolve: null, timer: null };
  const done = (result) => {
    clearTimeout(waiter.timer);
    waiters.delete(waiter);
    res.json(result);
  };
  waiter.resolve = done;
  waiters.add(waiter);
  waiter.timer = setTimeout(() => done({ ...snapshot(), timed_out: true }), timeoutMs);
  waiter.timer.unref?.();
});

app.post('/messages', jsonBody, (req, res) => {
  const body = req.body && typeof req.body === 'object' ? req.body : {};
  const after = body.after;
  const timeoutMs = body.timeout_ms ?? 1000;
  const limit = body.limit ?? MAX_MESSAGE_BATCH;
  if (!Number.isInteger(after) || after < 0 || after > MAX_JSON_NUMBER ||
      !Number.isInteger(timeoutMs) || timeoutMs < 100 || timeoutMs > MESSAGE_WAIT_MAX_MS ||
      !Number.isInteger(limit) || limit < 1 || limit > MAX_MESSAGE_BATCH) {
    res.status(400).json({ error: 'invalid_request' });
    return;
  }
  const pending = drainMessages(after, limit);
  if (pending.length || state.stopping) {
    res.json({ messages: pending, sequence: messageSequence, timed_out: false });
    return;
  }
  const waiter = { after, limit, resolve: null, timer: null };
  const done = (result) => {
    clearTimeout(waiter.timer);
    messageWaiters.delete(waiter);
    res.json(result);
  };
  waiter.resolve = done;
  messageWaiters.add(waiter);
  waiter.timer = setTimeout(
    () => done({ messages: [], sequence: messageSequence, timed_out: true }),
    timeoutMs,
  );
  waiter.timer.unref?.();
});

app.post('/media', jsonBody, async (req, res, next) => {
  try {
    const body = req.body && typeof req.body === 'object' ? req.body : {};
    const mediaId = body.media_id;
    const messageId = body.message_id;
    if (typeof mediaId !== 'string' || !/^m[0-9]{1,9}$/.test(mediaId) ||
        typeof messageId !== 'string' || !messageId || messageId.length > 128) {
      res.status(400).json({ error: 'invalid_request' });
      return;
    }
    const { buffer, mime } = await downloadMedia(mediaId, messageId);
    res.setHeader('Content-Type', 'application/octet-stream');
    res.setHeader('X-Media-Type', safeMime(mime, 'application/octet-stream'));
    res.setHeader('Content-Length', String(buffer.length));
    res.send(buffer);
  } catch (error) {
    // Generic codes only: never echo a caller value or a raw provider error.
    const code = safeCode(error?.message, 'media_failed');
    const status = code === 'media_too_large' ? 413
      : code === 'media_unknown' || code === 'media_expired' ? 404 : 409;
    res.status(status).json({ error: code });
  }
});

app.post('/send', jsonBody, async (req, res, next) => {
  try {
    const body = req.body && typeof req.body === 'object' ? req.body : {};
    const to = body.to;
    const text = body.text;
    if (!isJid(to) ||
        typeof text !== 'string' || !text.trim() || text.length > MAX_MESSAGE_TEXT_CHARS) {
      res.status(400).json({ error: 'invalid_request' });
      return;
    }
    if (state.phase !== 'connected' || !state.linked || !socket) {
      res.status(409).json({ error: 'not_connected' });
      return;
    }
    const sent = await withTimeout(socket.sendMessage(to, { text }), 15_000);
    const messageId = sent?.key?.id;
    res.json({
      ok: true,
      id: typeof messageId === 'string' ? messageId.slice(0, 128) : null,
      to,
    });
  } catch (err) {
    // The generic error handler returns a code only; never echo text or JIDs.
    next(err);
  }
});

// A poll is the tappable approval card on a personal account: no business
// account, no interactive buttons — the operator taps an option instead of
// typing APPROVE <id>. One selectable option, so a vote is a decision.
const MAX_POLL_QUESTION_CHARS = 255;
const MAX_POLL_OPTIONS = 12;
const MAX_POLL_OPTION_CHARS = 100;

app.post('/send-poll', jsonBody, async (req, res, next) => {
  try {
    const body = req.body && typeof req.body === 'object' ? req.body : {};
    const to = body.to;
    const question = body.question;
    const options = body.options;
    if (!isJid(to) || typeof question !== 'string' || !question.trim() ||
        question.length > MAX_POLL_QUESTION_CHARS ||
        !Array.isArray(options) || options.length < 2 || options.length > MAX_POLL_OPTIONS ||
        options.some((o) => typeof o !== 'string' || !o.trim() || o.length > MAX_POLL_OPTION_CHARS)) {
      res.status(400).json({ error: 'invalid_request' });
      return;
    }
    if (state.phase !== 'connected' || !state.linked || !socket) {
      res.status(409).json({ error: 'not_connected' });
      return;
    }
    // The poll's messageSecret is the key that decrypts votes: Baileys never
    // emits poll votes as messages.update, so the bridge decrypts the
    // pollUpdateMessage itself, and without the secret a vote is unreadable.
    // The bridge mints the key and hands it to Baileys instead of reading it
    // back off the sent message: sendMessage resolves to a WebMessageInfo, so
    // the secret lives at sent.message.messageContextInfo, and reading the
    // wrong depth quietly gave undefined for every poll (#110). Owning the key
    // removes that whole class of mistake. Kept in memory only.
    const secret = crypto.randomBytes(32);
    const sent = await withTimeout(
      socket.sendMessage(to, {
        poll: {
          name: question,
          values: options,
          selectableCount: 1,
          messageSecret: secret,
        },
      }), 15_000,
    );
    const messageId = sent?.key?.id;
    const id = typeof messageId === 'string' ? messageId.slice(0, 128) : null;
    if (id) {
      sentPolls.set(id, {
        question, options, createdAt: Date.now(), secret,
      });
      while (sentPolls.size > MAX_SENT_POLLS) {
        sentPolls.delete(sentPolls.keys().next().value);
      }
    }
    res.json({ ok: true, id, to });
  } catch (err) {
    // The generic error handler returns a code only; never echo text or JIDs.
    next(err);
  }
});

// Chat-state presence ("typing…" / paused) for one target chat. WhatsApp drops
// a composing state after a few seconds, so the caller re-sends while working.
const PRESENCE_STATES = new Set(['composing', 'paused']);

app.post('/typing', jsonBody, async (req, res, next) => {
  try {
    const body = req.body && typeof req.body === 'object' ? req.body : {};
    const to = body.to;
    const presence = body.state;
    if (!isJid(to) || typeof presence !== 'string' || !PRESENCE_STATES.has(presence)) {
      res.status(400).json({ error: 'invalid_request' });
      return;
    }
    if (state.phase !== 'connected' || !state.linked || !socket) {
      res.status(409).json({ error: 'not_connected' });
      return;
    }
    await withTimeout(socket.sendPresenceUpdate(presence, to), 5_000);
    res.json({ ok: true });
  } catch (err) {
    // The generic error handler returns a code only; never echo text or JIDs.
    next(err);
  }
});

app.post('/start', jsonBody, (_req, res) => {
  if (state.stopping) {
    res.status(409).json({ error: 'stopping' });
    return;
  }
  if (state.phase === 'connected') {
    res.json(snapshot());
    return;
  }
  void openSocket(false).catch(() => setPhase('error', 'creds_drain_failed'));
  res.status(202).json(snapshot());
});

app.post('/cancel', jsonBody, async (_req, res, next) => {
  try {
    await cancelAttempt();
    setPhase('cancelled');
    res.json(snapshot());
  } catch (err) {
    next(err);
  }
});

app.post('/re-pair', jsonBody, async (req, res, next) => {
  try {
    const body = req.body && typeof req.body === 'object' ? req.body : {};
    if (body.forget !== undefined && typeof body.forget !== 'boolean') {
      res.status(400).json({ error: 'invalid_request' });
      return;
    }
    if (state.stopping) {
      res.status(409).json({ error: 'stopping' });
      return;
    }
    // The whole shutdown (socket + queued credential saves) must finish
    // before deletion; otherwise a delayed save resurrects the bearer creds.
    await cancelAttempt();
    if (body.forget === true) {
      await clearAuthFiles();
      await assertNoCredsFile();
    }
    await openSocket(false);
    if (body.forget === true) {
      // A late save could have recreated credentials while the fresh socket
      // was opening. Verify again so a forget can never report false success.
      try {
        await assertNoCredsFile();
      } catch (err) {
        await cancelAttempt().catch(() => {});
        throw err;
      }
    }
    res.json(snapshot());
  } catch (err) {
    next(err);
  }
});

app.use((err, _req, res, _next) => {
  // Never echo the rejected body or error message: it may contain a QR. A
  // fenced credential chain gets an explicit, non-success result instead.
  const busy = err?.bridgeErrorCode === 'creds_drain_failed';
  const status = err?.type === 'entity.too.large' ? 413 : busy ? 409 : 400;
  res.status(status).json({
    error: busy ? 'creds_drain_failed' : status === 413 ? 'payload_too_large' : 'invalid_request',
  });
});

app.use((_req, res) => res.status(404).json({ error: 'not_found' }));

// --- Process lifecycle ------------------------------------------------------

let server = null;

async function shutdown() {
  if (state.stopping && server === null) return;
  state.stopping = true;
  try {
    await cancelAttempt();
  } catch {
    // A fenced credential chain is already safe; still finish the shutdown.
  }
  for (const waiter of [...waiters]) {
    clearTimeout(waiter.timer);
    waiters.delete(waiter);
    waiter.resolve(snapshot({ timed_out: true }));
  }
  await new Promise((resolve) => {
    if (!server) return resolve();
    server.close(() => resolve());
    setTimeout(resolve, 2000).unref?.();
  });
  await credsChain.catch(() => {});
  process.exit(shutdownCode);
}

process.on('SIGTERM', () => void shutdown());
process.on('SIGINT', () => void shutdown());
process.on('uncaughtException', () => fatal('uncaught_error', ERR.generic));
process.on('unhandledRejection', () => fatal('unhandled_error', ERR.generic));

try {
  // The parent binds and KEEPS the listening socket, then passes its FD here.
  // No other local process can claim the port or intercept the owner token.
  server = app.listen({ fd: bridgeFd }, () => {
    emit('started', { port, session: actor });
  });
  server.on('error', () => fatal('bind_failed', ERR.bind));
} catch {
  fatal('bind_failed', ERR.bind);
}

// Keep the process alive for the HTTP API; Baileys starts only on POST /start.
