const {
  app,
  BrowserWindow,
  Menu,
  Tray,
  globalShortcut,
  ipcMain,
  nativeImage,
  screen,
} = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const readline = require("readline");

const REPO_ROOT = path.resolve(__dirname, "..");
const SRC_DIR = path.join(REPO_ROOT, "src");
const ICON_PATH = path.join(__dirname, "assets", "icon.png");
const SMOKE_MODE = process.argv.includes("--smoke");

let mainWindow = null;
let overlayWindow = null;
let tray = null;
let pyProc = null;
let quitting = false;

function resolvePythonExecutable() {
  if (process.env.OPENSKYDIVE_PYTHON && fs.existsSync(process.env.OPENSKYDIVE_PYTHON)) {
    return process.env.OPENSKYDIVE_PYTHON;
  }
  if (process.platform === "win32") {
    const localApp = process.env.LOCALAPPDATA || "";
    const candidates = [
      path.join(localApp, "Programs", "Python", "Python313", "python.exe"),
      path.join(localApp, "Programs", "Python", "Python312", "python.exe"),
      path.join(localApp, "Programs", "Python", "Python311", "python.exe"),
    ];
    for (const candidate of candidates) {
      if (fs.existsSync(candidate)) {
        return candidate;
      }
    }
  }
  return process.platform === "win32" ? "python" : "python3";
}

function sendToRenderer(channel, payload) {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send(channel, payload);
  }
}

function sendToBridge(payload) {
  if (!pyProc || !pyProc.stdin || pyProc.stdin.destroyed) {
    return;
  }
  try {
    pyProc.stdin.write(JSON.stringify(payload) + "\n");
  } catch (err) {
    sendToRenderer("bridge:event", { type: "error", message: String(err) });
  }
}

function startPythonBridge() {
  const pyExe = resolvePythonExecutable();
  const extraArgs = process.argv.includes("--mock") ? ["--mock"] : [];
  const env = {
    ...process.env,
    PYTHONPATH: process.env.PYTHONPATH
      ? `${SRC_DIR}${path.delimiter}${process.env.PYTHONPATH}`
      : SRC_DIR,
    PYTHONUTF8: "1",
  };

  pyProc = spawn(pyExe, ["-m", "openskydive", "bridge", ...extraArgs], {
    cwd: REPO_ROOT,
    env,
    stdio: ["pipe", "pipe", "pipe"],
  });

  const rl = readline.createInterface({ input: pyProc.stdout });
  rl.on("line", (line) => {
    const trimmed = line.trim();
    if (!trimmed) return;
    try {
      const msg = JSON.parse(trimmed);
      if (SMOKE_MODE && msg.type === "state") {
        console.log("ELECTRON_BRIDGE_STATE_OK", msg.provider, msg.mode);
        setTimeout(() => app.quit(), 400);
      }
      if (msg.type === "agent.cursor") {
        if (overlayWindow && !overlayWindow.isDestroyed()) {
          overlayWindow.webContents.send("overlay:event", {
            type: "cursor",
            x: msg.x,
            y: msg.y,
            click: Boolean(msg.click),
            visible: msg.visible !== false,
          });
        }
        return;
      }
      sendToRenderer("bridge:event", msg);
    } catch {
      sendToRenderer("bridge:event", { type: "log", message: trimmed });
    }
  });

  pyProc.stderr.on("data", (chunk) => {
    const text = chunk.toString("utf8").trim();
    if (text) {
      sendToRenderer("bridge:event", { type: "log", message: text });
    }
  });

  pyProc.on("exit", (code) => {
    if (!quitting) {
      sendToRenderer("bridge:event", {
        type: "error",
        message: `Backend exited unexpectedly (code ${code}).`,
      });
    }
  });
}

function createWindow() {
  Menu.setApplicationMenu(null);
  const primary = screen.getPrimaryDisplay();
  const workArea = primary.workArea;
  const initWidth = 604;
  const initHeight = 114;
  const x = Math.round(workArea.x + (workArea.width - initWidth) / 2);
  const y = Math.round(workArea.y + 24);

  mainWindow = new BrowserWindow({
    width: initWidth,
    height: initHeight,
    x,
    y,
    frame: false,
    thickFrame: false,
    autoHideMenuBar: true,
    transparent: true,
    backgroundColor: "#00000000",
    resizable: false,
    hasShadow: false,
    show: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
    },
  });

  mainWindow.setMenuBarVisibility(false);
  mainWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  mainWindow.loadFile(path.join(__dirname, "bar.html"));

  mainWindow.once("ready-to-show", () => {
    mainWindow.show();
    if (SMOKE_MODE) {
      console.log("ELECTRON_WINDOW_READY");
    }
    sendToBridge({ type: "init" });
  });

  mainWindow.on("closed", () => {
    mainWindow = null;
  });
}

function createOverlayWindow() {
  const primary = screen.getPrimaryDisplay();
  const b = primary.bounds;
  overlayWindow = new BrowserWindow({
    x: b.x,
    y: b.y,
    width: Math.max(100, b.width - 1),
    height: Math.max(100, b.height - 1),
    frame: false,
    thickFrame: false,
    autoHideMenuBar: true,
    transparent: true,
    backgroundColor: "#00000000",
    hasShadow: false,
    resizable: false,
    focusable: false,
    alwaysOnTop: true,
    skipTaskbar: true,
    show: false,
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      sandbox: true,
      contextIsolation: true,
      nodeIntegration: false,
      backgroundThrottling: false,
    },
  });
  overlayWindow.setMenuBarVisibility(false);
  overlayWindow.setIgnoreMouseEvents(true, { forward: true });
  overlayWindow.setAlwaysOnTop(true, "screen-saver");
  overlayWindow.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
  overlayWindow.loadFile(path.join(__dirname, "overlay.html"));
  overlayWindow.once("ready-to-show", () => {
    overlayWindow.showInactive();
  });
  overlayWindow.on("closed", () => {
    overlayWindow = null;
  });
}

function toggleWindow() {
  if (!mainWindow) return;
  if (mainWindow.isVisible()) {
    mainWindow.hide();
  } else {
    mainWindow.show();
    mainWindow.focus();
    sendToRenderer("ui:action", "focus-input");
  }
}

function createTray() {
  let icon = nativeImage.createFromPath(ICON_PATH);
  if (!icon.isEmpty()) {
    icon = icon.resize({ width: 16, height: 16 });
  }
  tray = new Tray(icon);
  tray.setToolTip("OpenSkydive — Desktop AI Companion");

  const menu = Menu.buildFromTemplate([
    { label: "Show / Hide Pill (Alt+Space)", click: toggleWindow },
    {
      label: "Toggle Voice",
      click: () => {
        if (mainWindow && !mainWindow.isVisible()) mainWindow.show();
        sendToBridge({ type: "voice.toggle" });
      },
    },
    { type: "separator" },
    {
      label: "Settings",
      click: () => {
        if (mainWindow && !mainWindow.isVisible()) mainWindow.show();
        sendToRenderer("ui:action", "toggle-settings");
      },
    },
    { type: "separator" },
    {
      label: "Quit OpenSkydive",
      click: () => app.quit(),
    },
  ]);

  tray.setContextMenu(menu);
  tray.on("click", toggleWindow);
}

ipcMain.on("bridge:send", (_event, payload) => {
  if (payload && payload.type === "run" && mainWindow && !mainWindow.isDestroyed()) {
    // Yield keyboard focus to the target app behind the pill before sending hotkeys/text.
    mainWindow.blur();
  }
  sendToBridge(payload);
});

ipcMain.on("window:resize", (_event, { width, height }) => {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const w = Math.max(480, Math.min(820, Math.round(Number(width) || 604)));
  const h = Math.max(88, Math.min(640, Math.round(Number(height) || 114)));
  const cur = mainWindow.getBounds();
  if (cur.width !== w || cur.height !== h) {
    mainWindow.setBounds({ x: cur.x, y: cur.y, width: w, height: h });
  }
});

ipcMain.on("window:hide", () => {
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.hide();
  }
});

ipcMain.on("app:quit", () => {
  app.quit();
});

app.whenReady().then(() => {
  startPythonBridge();
  createOverlayWindow();
  createWindow();
  createTray();

  globalShortcut.register("Alt+Space", toggleWindow) ||
    globalShortcut.register("CommandOrControl+Shift+Space", toggleWindow);
});

app.on("before-quit", () => {
  quitting = true;
  globalShortcut.unregisterAll();
  sendToBridge({ type: "quit" });
  if (pyProc && !pyProc.killed) {
    setTimeout(() => {
      try {
        pyProc.kill();
      } catch {
        // ignore
      }
    }, 250);
  }
});

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});
