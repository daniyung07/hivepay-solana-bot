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
const PAIR_PHONE = String(args["pair-phone"] || process.env.BAILEYS_PAIR_PHONE || "").replace(/\D/g, "");
const LOGIN_TIMEOUT_SECONDS = Math.max(30, Number(args["login-timeout"] || process.env.LOGIN_TIMEOUT_SECONDS || "300") || 300);
const POLLAR_POLL_MS = Math.max(2000, Number(process.env.POLLAR_TX_POLL_INTERVAL || "5") * 1000 || 5000);
const BASE_DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");

fs.mkdirSync(AUTH_DIR, { recursive: true });
fs.mkdirSync(path.dirname(STATE_FILE), { recursive: true });
fs.mkdirSync(path.dirname(QR_FILE), { recursive: true });

const VERBOSE_WA_LOGS = process.env.VERBOSE_WA_LOGS === "1";
const logger = pino({ level: process.env.BAILEYS_LOG_LEVEL || "silent" });

function log(msg, ...rest) {
  if (!VERBOSE_WA_LOGS) return;
  const ts = new Date().toTimeString().slice(0, 8);
  console.log(`${ts} [INFO] [Bridge#${MERCHANT_ID}] ${msg}`, ...rest);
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
  const connectedPhone = clearLine ? "" : jidToPhone(rawJid);
  const payload = {
    status,
    connected: status === "ONLINE" && wsOpen,
    engine: "baileys",
    headless: true,
    qr_available: clearQr ? false : Boolean(opts.qrAvailable ?? lastState.qr_available),
    qr_data: clearQr ? "" : String(opts.qrData ?? lastState.qr_data ?? ""),
    pairing_code: clearQr ? "" : String(opts.pairingCode ?? lastState.pairing_code ?? ""),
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
        new Promise((_, reject) => setTimeout(() => reject(new Error("version fetch timeout")), 2500)),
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
        const sentVoice = await sock.sendMessage(remoteJid, {
          audio: audioBuf,
          mimetype: "audio/mpeg",
          ptt: false,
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
let everOpened = false;
let pairingRequested = false;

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
  writeSessionState("STARTING", "Initializing Solabort Cloud Bridge...", { wsOpen: false });

  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR);
  const version = await getCachedBaileysVersion();

  const sockConfig = {
    auth: {
      creds: state.creds,
      keys: makeCacheableSignalKeyStore(state.keys, logger),
    },
    logger,
    browser: Browsers.ubuntu("Chrome"),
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

  if (!loginTimeoutHandle) {
    loginTimeoutHandle = setTimeout(() => {
      if (!everOpened && !shuttingDown) {
        logWarn("Pairing timed out after %ds.", LOGIN_TIMEOUT_SECONDS);
        shuttingDown = true;
        stopTimers();
        unlinkSafe(QR_FILE);
        writeSessionState(
          "STOPPED",
          "WhatsApp pairing timed out. Click Launch & Generate QR to try again.",
          { qrAvailable: false, qrData: "", pairingCode: "" }
        );
        try {
          sock?.ws?.close();
        } catch {}
        setTimeout(() => process.exit(0), 250);
      }
    }, LOGIN_TIMEOUT_SECONDS * 1000);
  }

  async function maybeRequestPairingCode() {
    if (!PAIR_PHONE || pairingRequested || state.creds.registered || shuttingDown) return;
    pairingRequested = true;
    try {
      const code = await sock.requestPairingCode(PAIR_PHONE);
      const formatted = String(code || "").trim();
      const displayCode = formatted.length === 8 ? `${formatted.slice(0, 4)}-${formatted.slice(4)}` : formatted;
      log("8-digit pairing code generated for +%s: %s", PAIR_PHONE, displayCode);
      writeSessionState(
        "NEEDS_QR",
        `Enter 8-digit pairing code ${displayCode} in WhatsApp -> Linked Devices -> Link with phone number.`,
        {
          qrAvailable: fs.existsSync(QR_FILE),
          qrData: lastState.qr_data,
          pairingCode: displayCode,
        }
      );
    } catch (err) {
      pairingRequested = false;
      logWarn("Pairing code request failed: %s", err?.message || err);
    }
  }

  if (PAIR_PHONE && !state.creds.registered && !pairingRequested) {
    pairingTimeoutHandle = setTimeout(() => {
      maybeRequestPairingCode().catch(() => {});
    }, 1500);
  }

  sock.ev.on("creds.update", saveCreds);

  sock.ev.on("connection.update", async (update) => {
    if (shuttingDown) return;
    const { connection, lastDisconnect, qr } = update;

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
        log("QR code generated in %s", QR_FILE);
        const msg = lastState.pairing_code
          ? `Scan QR code or enter pairing code ${lastState.pairing_code} in WhatsApp -> Linked Devices.`
          : "Scan the QR code in your Dashboard with WhatsApp -> Linked Devices.";
        writeSessionState("NEEDS_QR", msg, {
          qrAvailable: true,
          qrData: qr,
          pairingCode: lastState.pairing_code,
        });
      } catch (err) {
        logWarn("Failed rendering QR PNG: %s", err?.message || err);
        writeSessionState("NEEDS_QR", "Scan the QR code in your Dashboard with WhatsApp -> Linked Devices.", {
          qrAvailable: false,
          qrData: qr,
          pairingCode: lastState.pairing_code,
        });
      }
      if (PAIR_PHONE && !state.creds.registered && !pairingRequested) {
        maybeRequestPairingCode().catch(() => {});
      }
    }

    if (connection === "open") {
      everOpened = true;
      reconnectAttempts = 0;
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

      reconnectAttempts += 1;
      wsConnectionState = "reconnecting";
      const backoffMs = isRestartRequired ? 500 : Math.min(15000, reconnectAttempts * 2000);
      writeSessionState(
        "RECONNECTING",
        `WhatsApp socket closed. Reconnecting (${reconnectAttempts}/8)...`,
        {
          qrAvailable: false,
          qrData: "",
          pairingCode: "",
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
        let isSelfChat =
          !isGroup &&
          Boolean(
            (ownJid && areJidsSameUser(remoteJid, ownJid)) ||
              (ownLid && areJidsSameUser(remoteJid, ownLid))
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
        if (!isSelfChat && !isGroup && fromMe && ownJid && senderJid && areJidsSameUser(senderJid, ownJid)) {
          isSelfChat = true;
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
