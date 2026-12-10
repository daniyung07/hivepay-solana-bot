/**
 * worker.mjs
 * Lightweight per-merchant WhatsApp Web protocol worker (Solabort Cloud Bridge).
 * Bridges QR / 8-digit pairing events, inbound text & receipt media messages,
 * ElevenLabs audio receipts, and confirmed Pollar notifications to FastAPI over loopback HTTP.
 */

import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";
import baileysPkg, {
  Browsers,
  DisconnectReason,
  areJidsSameUser,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  fetchLatestWaWebVersion,
  jidNormalizedUser,
  makeCacheableSignalKeyStore,
  useMultiFileAuthState,
} from "@whiskeysockets/baileys";
import pino from "pino";
import QRCode from "qrcode";

const makeWASocket =
  typeof baileysPkg === "function" ? baileysPkg : baileysPkg.default;

function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const arg = argv[i];
    if (arg.startsWith("--") && i + 1 < argv.length && !argv[i + 1].startsWith("--")) {
      out[arg.slice(2)] = argv[i + 1];
      i++;
    }
  }
  return out;
}

const args = parseArgs(process.argv.slice(2));

const MERCHANT_ID = Number(args["merchant-id"] || process.env.SESSION_MERCHANT_ID || "1");
const MERCHANT_EMAIL = String(args["merchant-email"] || process.env.SESSION_MERCHANT_EMAIL || "").trim().toLowerCase();
const AUTH_DIR = path.resolve(args["auth-dir"] || process.env.BAILEYS_AUTH_DIR || "./sessions/merchant_1/baileys_auth");
const STATE_FILE = path.resolve(args["state-file"] || process.env.SESSION_STATE_FILE || "./sessions/merchant_1/session_state.json");
const QR_FILE = path.resolve(args["qr-file"] || process.env.WHATSAPP_QR_FILE || "./sessions/merchant_1/whatsapp_qr.png");
const API_BASE = String(args["api-base"] || process.env.INTERNAL_API_BASE || "http://127.0.0.1:8000").replace(/\/+$/, "");
const INTERNAL_SECRET = String(args["internal-secret"] || process.env.BAILEYS_INTERNAL_SECRET || "").trim();
function normalizeWaPairPhone(rawPhone) {
  let digits = String(rawPhone || "").replace(/\D/g, "");
  if (!digits) return "";
  if (digits.startsWith("00") && digits.length > 4) {
    digits = digits.slice(2);
  }
  if (digits.length === 11 && digits.startsWith("0") && "789".includes(digits[1])) {
    digits = "234" + digits.slice(1);
  } else if (digits.length === 10 && "789".includes(digits[0])) {
    digits = "234" + digits;
  } else if (digits.length === 14 && digits.startsWith("2340")) {
    digits = "234" + digits.slice(4);
  }
  if (digits.startsWith("0") || digits.length < 10 || digits.length > 15) {
    return "";
  }
  return digits;
}

const RAW_PAIR_PHONE = String(args["pair-phone"] || process.env.BAILEYS_PAIR_PHONE || "").trim();
const PAIR_PHONE = normalizeWaPairPhone(RAW_PAIR_PHONE);
const LOGIN_TIMEOUT_SECONDS = Math.max(30, Number(args["login-timeout"] || process.env.LOGIN_TIMEOUT_SECONDS || "300") || 300);
const POLLAR_POLL_MS = Math.max(2000, Number(process.env.POLLAR_TX_POLL_INTERVAL || "5") * 1000 || 5000);
const BASE_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

fs.mkdirSync(AUTH_DIR, { recursive: true });
fs.mkdirSync(path.dirname(STATE_FILE), { recursive: true });
fs.mkdirSync(path.dirname(QR_FILE), { recursive: true });

const VERBOSE_WA_LOGS = process.env.VERBOSE_WA_LOGS === "1";
const logger = pino({ level: process.env.BAILEYS_LOG_LEVEL || "silent" });

function log(msg, ...rest) {
  const ts = new Date().toTimeString().slice(0, 8);
  console.log(`${ts} [INFO] [Bridge#${MERCHANT_ID}] ${msg}`, ...rest);
}

function logDebug(msg, ...rest) {
  if (!VERBOSE_WA_LOGS) return;
  const ts = new Date().toTimeString().slice(0, 8);
  console.log(`${ts} [DEBUG] [Bridge#${MERCHANT_ID}] ${msg}`, ...rest);
}

function logWarn(msg, ...rest) {
  const ts = new Date().toTimeString().slice(0, 8);
  console.warn(`${ts} [WARN] [Bridge#${MERCHANT_ID}] ${msg}`, ...rest);
}

function unlinkSafe(filePath) {
  try {
    if (filePath && fs.existsSync(filePath)) {
      fs.unlinkSync(filePath);
    }
  } catch {
    // Ignore cleanup race
  }
}

function wipeDirContents(dirPath) {
  try {
    fs.rmSync(dirPath, { recursive: true, force: true });
  } catch {
    // Ignore
  }
  try {
    fs.mkdirSync(dirPath, { recursive: true });
  } catch {
    // Ignore
  }
}

async function postInternal(endpoint, payload, timeoutMs = 15000) {
  if (!API_BASE) return null;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const headers = { "Content-Type": "application/json" };
    if (INTERNAL_SECRET) headers["X-Baileys-Secret"] = INTERNAL_SECRET;
    const res = await fetch(`${API_BASE}${endpoint}`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
      signal: ctrl.signal,
    });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

async function getInternal(endpoint, timeoutMs = 10000) {
  if (!API_BASE) return null;
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const headers = {};
    if (INTERNAL_SECRET) headers["X-Baileys-Secret"] = INTERNAL_SECRET;
    const res = await fetch(`${API_BASE}${endpoint}`, { headers, signal: ctrl.signal });
    if (!res.ok) return null;
    return await res.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

let healthPort = 0;
let wsConnectionState = "starting";

let lastState = {
  status: "STARTING",
  connected: false,
  engine: "baileys",
  headless: true,
  qr_available: false,
  qr_data: "",
  pairing_code: "",
  pairing_error: "",
  ws_open: false,
  ws_ready_state: null,
  connection_state: wsConnectionState,
  heartbeat_at: new Date().toISOString(),
  health_url: "",
  message: "Connecting via Solabort Cloud Bridge...",
};

function getSocketHealth() {
  const wsOpen = Boolean(activeSock?.ws?.isOpen === true);
  const wsReadyState = activeSock?.ws?.socket?.readyState ?? null;
  return {
    ws_open: wsOpen && wsReadyState === 1,
    ws_ready_state: wsReadyState,
    connection_state: wsConnectionState,
  };
}

function writeSessionState(status, message, opts = {}) {
  const clearQr = ["ONLINE", "STOPPED", "DISCONNECTED", "OFFLINE", "RECONNECTING"].includes(status);
  const clearLine = ["DISCONNECTED", "STOPPED"].includes(status);
  const health = getSocketHealth();
  const wsOpen = opts.wsOpen !== undefined ? Boolean(opts.wsOpen) : (status === "ONLINE" ? health.ws_open : false);
  const wsReadyState = opts.wsReadyState !== undefined ? opts.wsReadyState : health.ws_ready_state;
  const heartbeatAt = new Date().toISOString();
  const healthUrl = healthPort ? `http://127.0.0.1:${healthPort}` : "";
  const rawJid = opts.phoneJid !== undefined ? opts.phoneJid : (clearLine ? "" : (activeSock?.user?.id || ""));
  const fallbackPhone = clearLine
    ? ""
    : (jidToPhone(activeSock?.user?.phoneNumber || "") || (status === "ONLINE" && PAIR_PHONE ? `+${PAIR_PHONE}` : ""));
  const connectedPhone = clearLine ? "" : (jidToPhone(rawJid) || fallbackPhone);
  const payload = {
    status,
    connected: status === "ONLINE" && wsOpen,
    engine: "baileys",
    headless: true,
    qr_available: clearQr ? false : Boolean(opts.qrAvailable ?? lastState.qr_available),
    qr_data: clearQr ? "" : String(opts.qrData ?? lastState.qr_data ?? ""),
    pairing_code: clearQr ? "" : String(opts.pairingCode ?? lastState.pairing_code ?? ""),
    pairing_error: opts.pairingError !== undefined
      ? String(opts.pairingError || "")
      : (clearQr ? "" : String(lastState.pairing_error ?? "")),
    connected_phone: connectedPhone,
    bot_phone: connectedPhone,
    message: String(message || ""),
    pid: ["STOPPED", "OFFLINE", "DISCONNECTED"].includes(status) ? null : process.pid,
    merchant_id: MERCHANT_ID,
    merchant_email: MERCHANT_EMAIL,
    ws_open: wsOpen,
    ws_ready_state: wsReadyState,
    connection_state: wsConnectionState,
    heartbeat_at: heartbeatAt,
    health_url: healthUrl,
    updated_at: heartbeatAt,
  };
  lastState = payload;
  try {
    const tmp = `${STATE_FILE}.tmp.${process.pid}`;
    fs.writeFileSync(tmp, JSON.stringify(payload, null, 2), "utf8");
    fs.renameSync(tmp, STATE_FILE);
  } catch (err) {
    logWarn("State write warning: %s", err?.message || err);
  }
  postInternal("/api/internal/baileys/event", {
    merchant_id: MERCHANT_ID,
    status: payload.status,
    message: payload.message,
    pid: payload.pid,
    pairing_code: payload.pairing_code,
    phone_jid: rawJid || "",
    connected_phone: connectedPhone,
    bot_phone: connectedPhone,
    ws_open: payload.ws_open,
    ws_ready_state: payload.ws_ready_state,
    heartbeat_at: payload.heartbeat_at,
    health_url: payload.health_url,
  }).catch(() => {});
}

async function getCachedBaileysVersion() {
  const cacheFile = path.join(path.dirname(path.dirname(AUTH_DIR)), "_baileys_version_cache.json");
  try {
    if (fs.existsSync(cacheFile)) {
      const cached = JSON.parse(fs.readFileSync(cacheFile, "utf8"));
      if (
        cached &&
        cached.cache_tag === 2 &&
        Array.isArray(cached.version) &&
        cached.version.length === 3 &&
        typeof cached.fetched_at === "number" &&
        Date.now() - cached.fetched_at < 6 * 60 * 60 * 1000
      ) {
        return cached.version;
      }
    }
  } catch {
    // Ignore stale cache
  }

  for (const fetcher of [fetchLatestWaWebVersion, fetchLatestBaileysVersion]) {
    try {
      const fetched = await Promise.race([
        fetcher(),
        new Promise((_, reject) => setTimeout(() => reject(new Error("version fetch timeout")), 6000)),
      ]);
      if (fetched?.version && Array.isArray(fetched.version)) {
        try {
          fs.mkdirSync(path.dirname(cacheFile), { recursive: true });
          fs.writeFileSync(
            cacheFile,
            JSON.stringify({ cache_tag: 2, version: fetched.version, fetched_at: Date.now() }),
            "utf8"
          );
        } catch {
          // Non-fatal
        }
        return fetched.version;
      }
    } catch {
      // Try next version source
    }
  }
  return undefined;
}

const sentMessageIds = new Set();
function trackSentId(id) {
  if (!id) return;
  sentMessageIds.add(id);
  if (sentMessageIds.size > 500) {
    const oldest = sentMessageIds.values().next().value;
    if (oldest) sentMessageIds.delete(oldest);
  }
}

function unwrapMessageContent(msgObj) {
  if (!msgObj || typeof msgObj !== "object") return {};
  let cur = msgObj;
  for (let i = 0; i < 6; i++) {
    if (cur.ephemeralMessage?.message) cur = cur.ephemeralMessage.message;
    else if (cur.viewOnceMessage?.message) cur = cur.viewOnceMessage.message;
    else if (cur.viewOnceMessageV2?.message) cur = cur.viewOnceMessageV2.message;
    else if (cur.documentWithCaptionMessage?.message) cur = cur.documentWithCaptionMessage.message;
    else if (cur.deviceSentMessage?.message) cur = cur.deviceSentMessage.message;
    else if (cur.associatedChildMessage?.message) cur = cur.associatedChildMessage.message;
    else break;
  }
  return cur;
}

function extractTextFromContent(content) {
  if (!content) return "";
  if (typeof content.conversation === "string") return content.conversation.trim();
  if (typeof content.extendedTextMessage?.text === "string") return content.extendedTextMessage.text.trim();
  if (typeof content.imageMessage?.caption === "string") return content.imageMessage.caption.trim();
  if (typeof content.videoMessage?.caption === "string") return content.videoMessage.caption.trim();
  if (typeof content.documentMessage?.caption === "string") return content.documentMessage.caption.trim();
  if (typeof content.buttonsResponseMessage?.selectedDisplayText === "string") {
    return content.buttonsResponseMessage.selectedDisplayText.trim();
  }
  return "";
}

function isLidJid(jid) {
  return String(jid || "").trim().toLowerCase().endsWith("@lid");
}

function jidToPhone(jid) {
  if (!jid || isLidJid(jid)) return "";
  const bare = String(jid).split("@")[0].split(":")[0].replace(/\D/g, "");
  return bare ? `+${bare}` : "";
}

function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function removeIfCachedAudio(filePath) {
  if (!filePath) return;
  try {
    const resolved = path.resolve(filePath);
    const audioDir = path.resolve(BASE_DIR, "audio_cache");
    if (resolved.startsWith(audioDir) && fs.existsSync(resolved)) {
      fs.unlinkSync(resolved);
    }
  } catch {
    // Ignore cleanup error
  }
}

async function sendTextAndOptionalVoice(sock, remoteJid, replyText, voiceFilePath, typingDelayMs = 1200) {
  if (!sock || !remoteJid || !replyText) return false;
  try {
    await sock.sendPresenceUpdate("composing", remoteJid).catch(() => {});
    const delay = Math.min(Math.max(Number(typingDelayMs) || 1200, 600), 3000);
    await sleep(delay);
    const sent = await sock.sendMessage(remoteJid, { text: replyText });
    trackSentId(sent?.key?.id);
    await sock.sendPresenceUpdate("paused", remoteJid).catch(() => {});

    if (voiceFilePath && fs.existsSync(voiceFilePath)) {
      await sleep(500);
      try {
        const audioBuf = fs.readFileSync(voiceFilePath);
        const lowerExt = path.extname(voiceFilePath).toLowerCase();
        const isOpusPtt = lowerExt === ".ogg" || lowerExt === ".opus";
        const sentVoice = await sock.sendMessage(remoteJid, {
          audio: audioBuf,
          mimetype: isOpusPtt ? "audio/ogg; codecs=opus" : "audio/mpeg",
          ptt: isOpusPtt,
        });
        trackSentId(sentVoice?.key?.id);
        removeIfCachedAudio(voiceFilePath);
      } catch (voiceErr) {
        logWarn("Voice receipt send failed: %s", voiceErr?.message || voiceErr);
      }
    }
    return true;
  } catch (err) {
    logWarn("Failed sending WhatsApp reply to %s: %s", remoteJid, err?.message || err);
    return false;
  }
}

let activeSock = null;
let pollarInterval = null;
let heartbeatInterval = null;
let healthServer = null;
let loginTimeoutHandle = null;
let pairingTimeoutHandle = null;
let shuttingDown = false;
let reconnectAttempts = 0;
let restartAttempts = 0;
let everOpened = false;

function hasPairedCreds(creds) {
  return Boolean(creds && (creds.registered === true || creds.account));
}

function clearUnpairedAuthResidue(authDir) {
  const credsPath = path.join(authDir, "creds.json");
  try {
    if (!fs.existsSync(credsPath)) return false;
    const raw = fs.readFileSync(credsPath, "utf8");
    const parsed = JSON.parse(raw);
    if (!hasPairedCreds(parsed) && (parsed?.me || parsed?.pairingCode)) {
      log("Clearing stale unpaired creds.json residue before registration handshake.");
      wipeDirContents(authDir);
      return true;
    }
  } catch (err) {
    logWarn("Unreadable creds.json detected (%s); resetting auth dir.", err?.message || err);
    wipeDirContents(authDir);
    return true;
  }
  return false;
}

function formatWaPairingError(phoneDigits, code, text) {
  const c = String(code || "").trim();
  const t = String(text || "").trim();
  if (c === "429") {
    return `WhatsApp temporarily rate-limited pairing codes for +${phoneDigits} (error 429). Wait a few minutes or switch to Desktop QR.`;
  }
  if (c === "400" || c === "401" || c === "404" || c === "406") {
    return `WhatsApp rejected +${phoneDigits} for code pairing (error ${c}${t ? `: ${t}` : ""}). Double-check the country code and WhatsApp number, or use Desktop QR.`;
  }
  if (c || t) {
    return `WhatsApp pairing code request failed (${c ? `error ${c}` : "error"}${t ? `: ${t}` : ""}). Try again or scan the Desktop QR code.`;
  }
  return "WhatsApp closed before confirming the 8-digit code. Click Get 8-Digit Code to retry or use Desktop QR.";
}

async function requestPairingCodeVerified(sock, phoneDigits) {
  if (!sock?.ws?.isOpen) {
    throw new Error("WhatsApp WebSocket is not open yet.");
  }

  let settled = false;
  let resolveAck;
  const ackPromise = new Promise((resolve) => {
    resolveAck = (val) => {
      if (settled) return;
      settled = true;
      resolve(val);
    };
  });

  const onFrame = (frame) => {
    if (!frame || frame instanceof Uint8Array || frame.tag !== "iq") return;
    const iqType = String(frame.attrs?.type || "").toLowerCase();
    if (iqType === "result") {
      resolveAck({ ok: true, kind: "result" });
      return;
    }
    if (iqType === "error") {
      const children = Array.isArray(frame.content) ? frame.content : [];
      const errNode = children.find((n) => n && n.tag === "error");
      const code = String(errNode?.attrs?.code || frame.attrs?.code || "").trim();
      const text = String(errNode?.attrs?.text || "").trim();
      resolveAck({ ok: false, code, text });
    }
  };
  const onClose = () => {
    resolveAck({ ok: false, code: "closed", text: "socket closed" });
  };

  sock.ws.on("frame", onFrame);
  sock.ws.on("close", onClose);

  let code = "";
  let timer = null;
  try {
    code = String((await sock.requestPairingCode(phoneDigits)) || "").trim();
    const ack = await Promise.race([
      ackPromise,
      new Promise((resolve) => {
        timer = setTimeout(() => {
          resolve(sock?.ws?.isOpen ? { ok: true, kind: "timeout_open" } : { ok: false, code: "closed", text: "socket closed" });
        }, 5500);
      }),
    ]);
    return { code, ack };
  } finally {
    if (timer) clearTimeout(timer);
    try { sock.ws.off("frame", onFrame); } catch {}
    try { sock.ws.off("close", onClose); } catch {}
  }
}

function stopTimers() {
  if (pollarInterval) {
    clearInterval(pollarInterval);
    pollarInterval = null;
  }
  if (heartbeatInterval) {
    clearInterval(heartbeatInterval);
    heartbeatInterval = null;
  }
  if (loginTimeoutHandle) {
    clearTimeout(loginTimeoutHandle);
    loginTimeoutHandle = null;
  }
  if (pairingTimeoutHandle) {
    clearTimeout(pairingTimeoutHandle);
    pairingTimeoutHandle = null;
  }
}

function startHealthServer() {
  if (healthServer) return;
  try {
    healthServer = http.createServer(async (req, res) => {
      try {
        if (INTERNAL_SECRET) {
          const provided = String(req.headers["x-baileys-secret"] || "").trim();
          if (provided !== INTERNAL_SECRET) {
            res.writeHead(401, { "Content-Type": "application/json" });
            res.end(JSON.stringify({ ok: false, error: "unauthorized" }));
            return;
          }
        }
        const urlPath = (req.url || "/").split("?")[0];
        if (urlPath !== "/health" && urlPath !== "/probe") {
          res.writeHead(404, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ ok: false, error: "not_found" }));
          return;
        }
        const h = getSocketHealth();
        let probeOk = false;
        if (h.ws_open && activeSock) {
          try {
            await Promise.race([
              activeSock.query({ tag: "iq", attrs: { to: "@s.whatsapp.net", type: "get", xmlns: "w:p" } }),
              new Promise((_, reject) => setTimeout(() => reject(new Error("probe_timeout")), 3500)),
            ]);
            probeOk = true;
          } catch {
            probeOk = false;
          }
        }
        const ok = Boolean(h.ws_open && probeOk);
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(
          JSON.stringify({
            ok,
            ws_open: h.ws_open,
            ws_ready_state: h.ws_ready_state,
            probe_ok: probeOk,
            connection_state: h.connection_state,
            pid: process.pid,
            ever_opened: everOpened,
            heartbeat_at: new Date().toISOString(),
          })
        );
      } catch (err) {
        res.writeHead(500, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ ok: false, error: err?.message || "probe_failed" }));
      }
    });
    healthServer.listen(0, "127.0.0.1", () => {
      const addr = healthServer?.address();
      if (addr && typeof addr === "object" && addr.port) {
        healthPort = Number(addr.port);
      }
    });
    healthServer.on("error", (err) => {
      logWarn("Health server error: %s", err?.message || err);
    });
  } catch (err) {
    logWarn("Could not start health server: %s", err?.message || err);
  }
}

function shutdown(reason = "Stopped by user") {
  if (shuttingDown) return;
  shuttingDown = true;
  wsConnectionState = "stopped";
  stopTimers();
  unlinkSafe(QR_FILE);
  writeSessionState("STOPPED", reason, { qrAvailable: false, qrData: "", pairingCode: "", wsOpen: false });
  try {
    activeSock?.ws?.close();
  } catch {
    // Ignore
  }
  try {
    healthServer?.close();
  } catch {
    // Ignore
  }
  setTimeout(() => process.exit(0), 250);
}

process.on("SIGINT", () => shutdown("Encrypted WhatsApp session stopped."));
process.on("SIGTERM", () => shutdown("Encrypted WhatsApp session stopped."));

async function startSocket() {
  if (shuttingDown) return;
  startHealthServer();
  wsConnectionState = "connecting";
  writeSessionState(
    "STARTING",
    PAIR_PHONE
      ? `Connecting to WhatsApp to request 8-digit code for +${PAIR_PHONE}...`
      : "Initializing Solabort Cloud Bridge...",
    { wsOpen: false }
  );

  // Never reload a half-baked creds.json (creds.me set by an aborted requestPairingCode while unregistered)
  clearUnpairedAuthResidue(AUTH_DIR);

  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const version = await getCachedBaileysVersion();
  log(
    "Starting WhatsApp socket (version=%s, pairMode=%s, registered=%s)",
    Array.isArray(version) ? version.join(".") : "default",
    PAIR_PHONE ? `+${PAIR_PHONE}` : "qr",
    hasPairedCreds(state.creds)
  );

  const sockConfig = {
    auth: {
      creds: state.creds,
      keys: makeCacheableSignalKeyStore(state.keys, logger),
    },
    logger,
    browser: Browsers.macOS("Chrome"),
    printQRInTerminal: false,
    syncFullHistory: false,
    markOnlineOnConnect: false,
    generateHighQualityLinkPreview: false,
    connectTimeoutMs: 30000,
    defaultQueryTimeoutMs: 30000,
  };
  if (version) {
    sockConfig.version = version;
  }

  const sock = makeWASocket(sockConfig);
  activeSock = sock;
  let pairingRequested = false;
  let sawNewLogin = false;
  let credsSaveQueue = Promise.resolve();

  if (RAW_PAIR_PHONE && !PAIR_PHONE) {
    const badMsg = "Invalid WhatsApp number format. Include your full country code without leading 0 (e.g. 2348142397718).";
    logWarn("Invalid RAW_PAIR_PHONE=%s", RAW_PAIR_PHONE);
    writeSessionState("NEEDS_QR", badMsg, { pairingCode: "", pairingError: badMsg });
  }

  if (!loginTimeoutHandle) {
    loginTimeoutHandle = setTimeout(() => {
      if (!everOpened && !shuttingDown) {
        logWarn("Pairing timed out after %ds.", LOGIN_TIMEOUT_SECONDS);
        shuttingDown = true;
        stopTimers();
        unlinkSafe(QR_FILE);
        writeSessionState(
          "STOPPED",
          "WhatsApp pairing timed out. Click Get 8-Digit Code or Launch & Generate QR to try again.",
          { qrAvailable: false, qrData: "", pairingCode: "", pairingError: "" }
        );
        try {
          sock?.ws?.close();
        } catch {}
        setTimeout(() => process.exit(0), 250);
      }
    }, LOGIN_TIMEOUT_SECONDS * 1000);
  }

  async function maybeRequestPairingCode() {
    if (!PAIR_PHONE || pairingRequested || hasPairedCreds(state.creds) || shuttingDown || activeSock !== sock) return;
    pairingRequested = true;
    try {
      // Wait briefly after pair-device/QR so the Noise handshake and pair-device IQ result finish flushing
      await sleep(500);
      if (shuttingDown || activeSock !== sock || !sock?.ws?.isOpen) {
        pairingRequested = false;
        return;
      }
      log("Requesting 8-digit pairing code from WhatsApp for +%s...", PAIR_PHONE);
      const { code, ack } = await requestPairingCodeVerified(sock, PAIR_PHONE);
      if (shuttingDown || activeSock !== sock) return;
      if (!ack?.ok) {
        const errMsg = formatWaPairingError(PAIR_PHONE, ack?.code, ack?.text);
        logWarn("WhatsApp rejected pairing code for +%s (code=%s text=%s)", PAIR_PHONE, ack?.code, ack?.text);
        writeSessionState("NEEDS_QR", errMsg, {
          qrAvailable: fs.existsSync(QR_FILE),
          qrData: lastState.qr_data,
          pairingCode: "",
          pairingError: errMsg,
        });
        return;
      }
      const formatted = String(code || "").replace(/[^A-Za-z0-9]/g, "").toUpperCase();
      if (formatted.length < 8) {
        const errMsg = "Could not generate a valid 8-digit WhatsApp code. Try again or scan the Desktop QR code.";
        logWarn("Unexpected short pairing code from Baileys: %s", code);
        writeSessionState("NEEDS_QR", errMsg, {
          qrAvailable: fs.existsSync(QR_FILE),
          qrData: lastState.qr_data,
          pairingCode: "",
          pairingError: errMsg,
        });
        return;
      }
      const displayCode = formatted.length === 8 ? `${formatted.slice(0, 4)}-${formatted.slice(4)}` : formatted;
      log("8-digit pairing code confirmed by WhatsApp (%s) for +%s: %s", ack.kind, PAIR_PHONE, displayCode);
      writeSessionState(
        "NEEDS_QR",
        `Enter 8-digit code ${displayCode} in WhatsApp -> Linked Devices -> Link with phone number.`,
        {
          qrAvailable: fs.existsSync(QR_FILE),
          qrData: lastState.qr_data,
          pairingCode: displayCode,
          pairingError: "",
        }
      );
    } catch (err) {
      pairingRequested = false;
      const errMsg = `Could not request 8-digit code (${err?.message || "network error"}). Retry or use Desktop QR.`;
      logWarn("Pairing code request failed: %s", err?.message || err);
      writeSessionState("NEEDS_QR", errMsg, {
        qrAvailable: fs.existsSync(QR_FILE),
        qrData: lastState.qr_data,
        pairingCode: "",
        pairingError: errMsg,
      });
    }
  }

  sock.ev.on("creds.update", () => {
    credsSaveQueue = credsSaveQueue
      .then(() => saveCreds())
      .catch((err) => logWarn("Failed persisting WhatsApp creds: %s", err?.message || err));
  });

  sock.ev.on("connection.update", async (update) => {
    if (shuttingDown || activeSock !== sock) return;
    const { connection, lastDisconnect, qr, isNewLogin } = update;

    if (isNewLogin) {
      sawNewLogin = true;
      log("WhatsApp pairing accepted (isNewLogin=true). Saving credentials before final reconnect...");
      writeSessionState(
        "RECONNECTING",
        "Pairing accepted on your phone! Finalizing encrypted WhatsApp connection...",
        {
          qrAvailable: false,
          qrData: "",
          pairingCode: "",
          pairingError: "",
          wsOpen: false,
        }
      );
    }

    if (qr) {
      try {
        const tmpQr = `${QR_FILE}.tmp.${process.pid}.png`;
        await QRCode.toFile(tmpQr, qr, {
          type: "png",
          scale: 6,
          margin: 4,
          errorCorrectionLevel: "L",
          color: { dark: "#000000", light: "#ffffff" },
        });
        fs.renameSync(tmpQr, QR_FILE);
        logDebug("QR code generated in %s", QR_FILE);
        const msg = lastState.pairing_code
          ? `Enter 8-digit code ${lastState.pairing_code} in WhatsApp -> Linked Devices -> Link with phone number.`
          : lastState.pairing_error
            ? lastState.pairing_error
            : PAIR_PHONE && !pairingRequested
              ? `Requesting 8-digit WhatsApp code for +${PAIR_PHONE}...`
              : "Scan the QR code in your Dashboard with WhatsApp -> Linked Devices.";
        writeSessionState("NEEDS_QR", msg, {
          qrAvailable: true,
          qrData: qr,
          pairingCode: lastState.pairing_code,
          pairingError: lastState.pairing_error,
        });
      } catch (err) {
        logWarn("Failed rendering QR PNG: %s", err?.message || err);
        writeSessionState("NEEDS_QR", "Scan the QR code in your Dashboard with WhatsApp -> Linked Devices.", {
          qrAvailable: false,
          qrData: qr,
          pairingCode: lastState.pairing_code,
          pairingError: lastState.pairing_error,
        });
      }
      if (PAIR_PHONE && !hasPairedCreds(state.creds) && !pairingRequested) {
        maybeRequestPairingCode().catch(() => {});
      }
    }

    if (connection === "open") {
      everOpened = true;
      reconnectAttempts = 0;
      restartAttempts = 0;
      wsConnectionState = "open";
      if (loginTimeoutHandle) {
        clearTimeout(loginTimeoutHandle);
        loginTimeoutHandle = null;
      }
      if (pairingTimeoutHandle) {
        clearTimeout(pairingTimeoutHandle);
        pairingTimeoutHandle = null;
      }
      unlinkSafe(QR_FILE);
      log("WhatsApp bridge session ONLINE (user=%s)", sock.user?.id || "unknown");
      const openReadyState = sock?.ws?.socket?.readyState ?? 1;
      const openIsOpen = sock?.ws?.isOpen === true && openReadyState === 1;
      writeSessionState(
        openIsOpen ? "ONLINE" : "RECONNECTING",
        openIsOpen
          ? "Online - WhatsApp Live and actively listening."
          : "WhatsApp socket opened without active WebSocket. Reconnecting...",
        {
          qrAvailable: false,
          qrData: "",
          pairingCode: "",
          phoneJid: sock.user?.id || "",
          wsOpen: openIsOpen,
          wsReadyState: openReadyState,
        }
      );

      if (heartbeatInterval) clearInterval(heartbeatInterval);
      heartbeatInterval = setInterval(() => {
        if (shuttingDown || activeSock !== sock) return;
        const wsOpenNow = Boolean(sock?.ws?.isOpen === true && sock?.ws?.socket?.readyState === 1);
        const rsNow = sock?.ws?.socket?.readyState ?? null;
        if (wsOpenNow) {
          writeSessionState(
            "ONLINE",
            "Online - WhatsApp Live and actively listening.",
            {
              qrAvailable: false,
              qrData: "",
              pairingCode: "",
              phoneJid: sock.user?.id || "",
              wsOpen: true,
              wsReadyState: rsNow,
            }
          );
        } else if (wsConnectionState === "open") {
          wsConnectionState = "reconnecting";
          writeSessionState(
            "RECONNECTING",
            "WhatsApp socket dropped. Reconnecting...",
            {
              qrAvailable: false,
              qrData: "",
              pairingCode: "",
              wsOpen: false,
              wsReadyState: rsNow,
            }
          );
        }
      }, 10000);

      if (pollarInterval) clearInterval(pollarInterval);
      let pollarPollInFlight = false;
      pollarInterval = setInterval(async () => {
        if (shuttingDown || activeSock !== sock || pollarPollInFlight) return;
        pollarPollInFlight = true;
        try {
          const pending = await getInternal(`/api/internal/baileys/pollar-pending?merchant_id=${MERCHANT_ID}`);
          const items = Array.isArray(pending?.items) ? pending.items : [];
          for (const item of items) {
            const digits = String(item.recipient_phone || "").replace(/\D/g, "");
            const targetJid = item.recipient_phone?.includes("@")
              ? item.recipient_phone
              : digits
                ? `${digits}@s.whatsapp.net`
                : "";
            if (!targetJid || !item.reply_text) continue;
            const ok = await sendTextAndOptionalVoice(sock, targetJid, item.reply_text, item.voice_file_path, 900);
            if (ok && item.id) {
              await postInternal("/api/internal/baileys/pollar-notified", { tx_id: item.id });
            }
          }
        } finally {
          pollarPollInFlight = false;
        }
      }, POLLAR_POLL_MS);
    }

    if (connection === "close") {
      if (pollarInterval) {
        clearInterval(pollarInterval);
        pollarInterval = null;
      }
      if (heartbeatInterval) {
        clearInterval(heartbeatInterval);
        heartbeatInterval = null;
      }
      const statusCode = lastDisconnect?.error?.output?.statusCode;
      const errMsg = lastDisconnect?.error?.message || "Connection closed";

      if (statusCode === DisconnectReason.loggedOut) {
        logWarn("WhatsApp device logged out (401). Clearing auth state.");
        wsConnectionState = "logged_out";
        shuttingDown = true;
        stopTimers();
        unlinkSafe(QR_FILE);
        wipeDirContents(AUTH_DIR);
        writeSessionState("DISCONNECTED", "WhatsApp session logged out. Click Launch to pair again.", {
          qrAvailable: false,
          qrData: "",
          pairingCode: "",
          wsOpen: false,
          wsReadyState: 3,
        });
        setTimeout(() => process.exit(0), 250);
        return;
      }

      const isRestartRequired = statusCode === DisconnectReason.restartRequired || statusCode === 515;
      if (isRestartRequired) {
        restartAttempts += 1;
        if (restartAttempts > 5) {
          logWarn("Too many WhatsApp 515 restarts (%d). Stopping.", restartAttempts);
          wsConnectionState = "offline";
          shuttingDown = true;
          stopTimers();
          unlinkSafe(QR_FILE);
          writeSessionState("OFFLINE", "WhatsApp requested too many restarts. Click Launch or Get 8-Digit Code to retry.", {
            qrAvailable: false,
            wsOpen: false,
            wsReadyState: 3,
          });
          setTimeout(() => process.exit(1), 250);
          return;
        }
        wsConnectionState = "reconnecting";
        writeSessionState(
          "RECONNECTING",
          sawNewLogin || hasPairedCreds(state.creds)
            ? "Pairing accepted! Completing encrypted WhatsApp handshake..."
            : "WhatsApp requested a quick socket restart. Reconnecting...",
          {
            qrAvailable: false,
            qrData: "",
            pairingCode: "",
            pairingError: "",
            wsOpen: false,
            wsReadyState: sock?.ws?.socket?.readyState ?? 3,
          }
        );
        log("Socket closed with 515 restartRequired (restart %d/5). Flushing creds before reconnect...", restartAttempts);
        await credsSaveQueue;
        setTimeout(() => {
          startSocket().catch((reErr) => logWarn("Reconnect error: %s", reErr?.message || reErr));
        }, 700);
        return;
      }

      if (reconnectAttempts >= 8) {
        logWarn("Max bridge reconnect attempts reached (%s).", errMsg);
        wsConnectionState = "offline";
        shuttingDown = true;
        stopTimers();
        unlinkSafe(QR_FILE);
        writeSessionState("OFFLINE", `WhatsApp bridge connection lost: ${errMsg}`, {
          qrAvailable: false,
          wsOpen: false,
          wsReadyState: 3,
        });
        setTimeout(() => process.exit(1), 250);
        return;
      }

      // If closed before pairing completed (e.g. 408 QR refs expired), clear unpaired residue so reconnect gets fresh registration
      await credsSaveQueue;
      if (!everOpened && !sawNewLogin && !hasPairedCreds(state.creds)) {
        clearUnpairedAuthResidue(AUTH_DIR);
      }

      reconnectAttempts += 1;
      wsConnectionState = "reconnecting";
      const isQrExpired = statusCode === DisconnectReason.timedOut || statusCode === 408;
      const backoffMs = isQrExpired ? 1000 : Math.min(15000, reconnectAttempts * 2000);
      writeSessionState(
        "RECONNECTING",
        isQrExpired && PAIR_PHONE
          ? "Pairing code expired. Requesting a fresh 8-digit code..."
          : `WhatsApp socket closed. Reconnecting (${reconnectAttempts}/8)...`,
        {
          qrAvailable: false,
          qrData: "",
          pairingCode: "",
          pairingError: "",
          wsOpen: false,
          wsReadyState: sock?.ws?.socket?.readyState ?? 3,
        }
      );
      log("Socket closed (code=%s: %s). Reconnecting in %dms (attempt %d/8)...", statusCode, errMsg, backoffMs, reconnectAttempts);
      setTimeout(() => {
        startSocket().catch((reErr) => logWarn("Reconnect error: %s", reErr?.message || reErr));
      }, backoffMs);
    }
  });

  sock.ev.on("messages.upsert", async ({ messages, type }) => {
    if (shuttingDown || type !== "notify" || !Array.isArray(messages)) return;
    const ownJid = sock.user?.id ? jidNormalizedUser(sock.user.id) : "";
    const rawOwnLid = sock.user?.lid || sock.authState?.creds?.me?.lid || "";
    const ownLid = rawOwnLid ? jidNormalizedUser(rawOwnLid) : "";

    for (const msg of messages) {
      try {
        if (!msg?.message || !msg?.key?.remoteJid) continue;
        const remoteJid = msg.key.remoteJid;
        const normalizedRemoteJid = jidNormalizedUser(remoteJid) || remoteJid;
        if (remoteJid === "status@broadcast") continue;
        if (msg.key.id && sentMessageIds.has(msg.key.id)) continue;

        const isGroup = remoteJid.endsWith("@g.us");
        const fromMe = Boolean(msg.key.fromMe);
        let resolvedRemoteJid = msg.key.remoteJidAlt || remoteJid;
        if (!isGroup && isLidJid(resolvedRemoteJid)) {
          try {
            const mappedRemotePn = await sock.signalRepository?.lidMapping?.getPNForLID?.(resolvedRemoteJid);
            if (mappedRemotePn && !isLidJid(mappedRemotePn)) {
              resolvedRemoteJid = jidNormalizedUser(mappedRemotePn) || mappedRemotePn;
            }
          } catch {
            // Non-fatal: keep @lid remoteJid cleanly
          }
        }
        const isSelfChat =
          !isGroup &&
          Boolean(
            (ownJid && (areJidsSameUser(remoteJid, ownJid) || areJidsSameUser(resolvedRemoteJid, ownJid))) ||
              (ownLid && (areJidsSameUser(remoteJid, ownLid) || areJidsSameUser(resolvedRemoteJid, ownLid)))
          );

        const content = unwrapMessageContent(msg.message);
        const text = extractTextFromContent(content);
        const hasImage = Boolean(content.imageMessage);
        if (!text && !hasImage) continue;

        let senderJid = fromMe
          ? (ownJid || msg.key.participantAlt || msg.key.remoteJidAlt || remoteJid)
          : (isGroup
              ? msg.key.participantAlt || msg.key.participant || remoteJid
              : msg.key.remoteJidAlt || remoteJid);

        if (isLidJid(senderJid)) {
          try {
            const mappedPn = await sock.signalRepository?.lidMapping?.getPNForLID?.(senderJid);
            if (mappedPn && !isLidJid(mappedPn)) {
              senderJid = jidNormalizedUser(mappedPn) || mappedPn;
            }
          } catch {
            // Non-fatal: keep @lid JID cleanly
          }
        }

        const isExplicitCommand = text.startsWith("!") || text.startsWith("/");
        if (fromMe && !isSelfChat && !isExplicitCommand) continue;

        const senderPhone = jidToPhone(senderJid);
        const pushName = String(msg.pushName || "").trim();

        let imageBase64 = "";
        if (hasImage) {
          try {
            const buf = await downloadMediaMessage(
              msg,
              "buffer",
              {},
              { logger, reuploadRequest: sock.updateMediaMessage }
            );
            if (Buffer.isBuffer(buf) && buf.length > 0 && buf.length <= 4 * 1024 * 1024) {
              imageBase64 = buf.toString("base64");
            }
          } catch (dlErr) {
            logWarn("Failed downloading inbound WhatsApp image: %s", dlErr?.message || dlErr);
          }
        }

        const resp = await postInternal("/api/internal/baileys/inbound", {
          merchant_id: MERCHANT_ID,
          remote_jid: normalizedRemoteJid,
          sender_jid: senderJid,
          sender_phone: senderPhone,
          push_name: pushName,
          from_me: fromMe,
          is_self_chat: isSelfChat,
          is_group: isGroup,
          text,
          image_base64: imageBase64,
        }, 30000);

        if (resp?.reply_text) {
          const sentPrimary = await sendTextAndOptionalVoice(
            sock,
            normalizedRemoteJid,
            resp.reply_text,
            resp.voice_file_path || "",
            resp.typing_delay_ms || 1400
          );
          if (!sentPrimary && senderJid && senderJid !== normalizedRemoteJid) {
            await sendTextAndOptionalVoice(
              sock,
              senderJid,
              resp.reply_text,
              resp.voice_file_path || "",
              resp.typing_delay_ms || 1400
            );
          }
        }
      } catch (msgErr) {
        logWarn("Inbound message processing error: %s", msgErr?.message || msgErr);
      }
    }
  });
}

startSocket().catch((err) => {
  logWarn("Fatal WhatsApp bridge error: %s", err?.message || err);
  writeSessionState("OFFLINE", `WhatsApp bridge startup error: ${err?.message || err}`, { qrAvailable: false });
  process.exit(1);
});
