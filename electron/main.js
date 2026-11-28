// Heroic Ratings desktop shell: starts the bundled Python backend and shows the
// UI in its own (fullscreen by default) window. No system browser or Python needed.
//
//   runtime/electron/electron --no-sandbox electron [--windowed]
"use strict";
const { app, BrowserWindow, ipcMain, clipboard } = require("electron");
const { spawn } = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const net = require("net");
const path = require("path");

const ROOT = path.resolve(__dirname, "..");
const WINDOWED = process.argv.includes("--windowed");
const SCREENSHOT = process.env.HEROIC_RATINGS_SCREENSHOT; // test hook: capture & quit
const DEFAULT_PORT = Number(process.env.HEROIC_RATINGS_PORT || 8787);

let backend = null;
// A secret for this run: the backend only answers API calls that carry it (so other
// programs and websites can't drive the app), and the page gets it in the URL fragment.
const TOKEN = crypto.randomBytes(24).toString("base64url");
let win = null;
let quitting = false;

app.commandLine.appendSwitch("disable-features", "Translate,MediaRouter,HardwareMediaKeyHandling");
app.commandLine.appendSwitch("disable-http-cache"); // UI is local; keeps updates instant
const DATA = process.env.HEROIC_RATINGS_DATA || path.join(ROOT, "data");
// Keep Electron's own state with the app data (the app folder, or ~/.local/share/... for the AppImage).
app.setPath("userData", path.join(DATA, "electron"));

// GPU drawing (Settings → Display): off draws the window on the CPU instead. Electron only
// decides this at start-up, so a change applies from the next launch. --no-gpu forces it off.
function gpuWanted() {
  if (process.argv.includes("--no-gpu") || process.env.HEROIC_RATINGS_NO_GPU === "1") return false;
  try { return JSON.parse(fs.readFileSync(path.join(DATA, "display.json"), "utf8")).gpu !== false; } catch { return true; }
}
const GPU = gpuWanted();
if (!GPU) {
  app.disableHardwareAcceleration();
  app.commandLine.appendSwitch("disable-gpu");
}

// Log to stderr and to <data>/logs/electron.log (one old file kept), so problems in the
// window are visible after the fact, e.g. a renderer killed for running out of memory.
const LOG_FILE = path.join(DATA, "logs", "electron.log");
function log(...a) {
  const line = `${new Date().toISOString()} ${a.map(x => (typeof x === "string" ? x : JSON.stringify(x))).join(" ")}`;
  console.error("[heroic-ratings]", ...a);
  try {
    fs.mkdirSync(path.dirname(LOG_FILE), { recursive: true });
    if (fs.existsSync(LOG_FILE) && fs.statSync(LOG_FILE).size > 1_000_000) fs.renameSync(LOG_FILE, LOG_FILE + ".1");
    fs.appendFileSync(LOG_FILE, line + "\n");
  } catch { /* logging must never break the app */ }
}
process.on("uncaughtException", e => log("uncaught exception:", e.stack || String(e)));
app.on("render-process-gone", (_e, _wc, d) => log("page process gone:", d));        // e.g. reason "oom", "crashed"
app.on("child-process-gone", (_e, d) => log("child process gone:", d));             // GPU, network, video decoding…

function pythonBin() {
  const bundled = path.join(ROOT, "runtime", "python", "bin", "python3");
  return fs.existsSync(bundled) ? bundled : "python3";
}

function caBundle() {
  return ["/etc/ssl/certs/ca-certificates.crt", "/etc/ssl/cert.pem", "/etc/pki/tls/certs/ca-bundle.crt"]
    .find(p => fs.existsSync(p));
}

function status(port) {
  return new Promise(resolve => {
    const req = http.get({ host: "127.0.0.1", port, path: "/api/ping", timeout: 1500 }, res => {
      let body = "";
      res.on("data", c => (body += c));
      res.on("end", () => { try { resolve(JSON.parse(body).app === "heroic-ratings"); } catch { resolve(false); } });
    });
    req.on("error", () => resolve(false));
    req.on("timeout", () => { req.destroy(); resolve(false); });
  });
}

function portFree(port) {
  return new Promise(resolve => {
    const s = net.createServer().once("error", () => resolve(false))
      .once("listening", () => s.close(() => resolve(true))).listen(port, "127.0.0.1");
  });
}

function anyPort() {
  return new Promise(resolve => {
    const s = net.createServer().listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => resolve(p)); });
  });
}

async function startBackend() {
  // (A backend left running from an earlier start can't be reused: it has another token.)
  const port = (await portFree(DEFAULT_PORT)) ? DEFAULT_PORT : await anyPort();
  const env = { ...process.env, PYTHONDONTWRITEBYTECODE: "1", PYTHONUNBUFFERED: "1", HEROIC_RATINGS_TOKEN: TOKEN,
                HEROIC_RATINGS_GPU: GPU ? "on" : "off" };   // what this window started with, for Settings
  delete env.ELECTRON_RUN_AS_NODE;
  if (!env.SSL_CERT_FILE && caBundle()) env.SSL_CERT_FILE = caBundle();
  const py = pythonBin();
  log("backend:", py, "port", port);
  backend = spawn(py, [path.join(ROOT, "heroic_ratings.py"), "--port", String(port), ...extraBackendArgs()],
    { cwd: ROOT, env, stdio: ["ignore", "inherit", "inherit"] });
  backend.on("exit", code => {
    log("backend exited", code);
    backend = null;
    if (!quitting) app.quit(); // "Quit" in the menu stops the backend -> close the window too
  });
  for (let i = 0; i < 100; i++) {         // wait up to ~10 s
    if (await status(port)) return port;
    if (!backend) throw new Error("backend failed to start");
    await new Promise(r => setTimeout(r, 100));
  }
  throw new Error("backend did not respond");
}

function extraBackendArgs() {
  const out = [];
  const i = process.argv.indexOf("--heroic-dir");
  if (i > 0 && process.argv[i + 1]) out.push("--heroic-dir", process.argv[i + 1]);
  if (process.argv.includes("--no-sync")) out.push("--no-sync");
  return out;
}

function stopBackend() {
  quitting = true;
  if (backend) { try { backend.kill("SIGTERM"); } catch { /* already gone */ } }
}

async function createWindow() {
  let port;
  try {
    port = await startBackend();
  } catch (e) {
    log(e.message);
    app.exit(1);
    return;
  }
  const base = `http://127.0.0.1:${port}/`;
  win = new BrowserWindow({
    width: 1280, height: 800,
    fullscreen: !WINDOWED && !SCREENSHOT,
    show: !SCREENSHOT,
    title: "Heroic Ratings",
    backgroundColor: "#0e141b",
    autoHideMenuBar: true,
    icon: path.join(ROOT, "web", "icon.png"),
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true, offscreen: !!SCREENSHOT,
                      preload: path.join(__dirname, "preload.js") },
  });
  win.setMenu(null);
  win.on("unresponsive", () => log("window stopped responding"));
  win.on("responsive", () => log("window responding again"));
  win.webContents.on("console-message", (e, level, message, line, source) => {
    // newer Electron passes one event object (level "error"); older ones positional args (level 3)
    const lvl = e?.level ?? level, msg = e?.message ?? message;
    if (lvl === "error" || lvl === 3) log("page error:", msg, `(${path.basename(e?.sourceId ?? source ?? "")}:${e?.lineNumber ?? line})`);
  });
  // Only ever show our own local page.
  win.webContents.setWindowOpenHandler(() => ({ action: "deny" }));
  win.webContents.on("will-navigate", (e, url) => { if (!url.startsWith(base)) e.preventDefault(); });
  win.webContents.on("before-input-event", (e, input) => {
    if (input.type !== "keyDown") return;
    if (input.key === "F11") { win.setFullScreen(!win.isFullScreen()); e.preventDefault(); }
    if (input.control && input.key.toLowerCase() === "q") { app.quit(); e.preventDefault(); }
  });
  // "Step aside" for Heroic: leave fullscreen and minimise so Heroic's own windows
  // (its install dialog) are visible. Fullscreen comes back when the player returns.
  let steppedAside = false;
  log("window ready:", base, WINDOWED ? "windowed" : "fullscreen", `Electron ${process.versions.electron}`, `GPU drawing ${GPU ? "on" : "off"}`);
  // Paste (keys and secrets are long): the clipboard's text, only for this app's own page,
  // only when it asks (the Paste key), and never logged.
  ipcMain.removeHandler("read-clipboard");
  ipcMain.handle("read-clipboard", async e => {
    if (e.sender !== win.webContents) return "";
    const text = await clipboard.readText();     // (newer Electron versions answer with a promise)
    return String(text || "").slice(0, 4096);
  });
  ipcMain.on("step-aside", e => {
    if (e.sender !== win.webContents || win.isMinimized()) return;
    const wasFull = win.isFullScreen();
    if (wasFull) win.setFullScreen(false);
    setTimeout(() => {
      if (win.isDestroyed()) return;
      win.minimize();
      steppedAside = wasFull;  // armed only once minimised
      log("stepped aside for Heroic (minimised:", win.isMinimized() + ")");
    }, 150);
  });
  const comeBack = () => {
    if (!steppedAside || win.isMinimized()) return;
    steppedAside = false;
    win.setFullScreen(true);
  };
  win.on("restore", comeBack);
  win.on("focus", comeBack);
  await win.loadURL(`${base}#t=${TOKEN}`);

  if (SCREENSHOT) {
    win.setContentSize(1280, 720);
    await new Promise(r => setTimeout(r, 3000));
    fs.writeFileSync(SCREENSHOT, (await win.webContents.capturePage()).toPNG());
    log("screenshot saved", SCREENSHOT);
    app.quit();
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => { if (win) { if (win.isMinimized()) win.restore(); win.focus(); } });
  app.whenReady().then(createWindow);
  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", stopBackend);
  process.on("SIGTERM", () => app.quit());
  process.on("SIGINT", () => app.quit());
}
