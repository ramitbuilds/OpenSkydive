const shell = document.getElementById("shell");
const form = document.getElementById("command");
const promptInput = document.getElementById("prompt");
const goBtn = document.getElementById("goBtn");
const stopBtn = document.getElementById("stopBtn");
const settingsBtn = document.getElementById("settingsBtn");
const clearBtn = document.getElementById("clearBtn");
const statusText = document.getElementById("statusText");
const statusDot = document.getElementById("statusDot");
const providerLabel = document.getElementById("providerLabel");
const modeLabel = document.getElementById("modeLabel");
const settingsPanel = document.getElementById("settingsPanel");
const cfgProvider = document.getElementById("cfgProvider");
const cfgMode = document.getElementById("cfgMode");
const cfgKey = document.getElementById("cfgKey");
const saveSettingsBtn = document.getElementById("saveSettingsBtn");
const cancelSettingsBtn = document.getElementById("cancelSettingsBtn");

let currentState = {
  provider: "demo:scripted",
  mode: "dry-run",
  busy: false,
  listening: false,
};

function syncWindowSize() {
  const rect = shell.getBoundingClientRect();
  const width = 656;
  const height = Math.ceil(rect.height) + 32;
  window.openskydive.resize(width, height);
}

const ro = new ResizeObserver(() => {
  requestAnimationFrame(syncWindowSize);
});
ro.observe(shell);

function formatProvider(spec) {
  if (!spec) return "Unconfigured";
  const idx = spec.indexOf(":");
  if (idx === -1) return spec;
  const vendor = spec.slice(0, idx).toUpperCase();
  const model = spec.slice(idx + 1);
  return `${vendor} · ${model}`;
}

function updateGoButton() {
  const hasText = promptInput.value.trim().length > 0;
  goBtn.classList.toggle("has-text", hasText);
  goBtn.classList.toggle("listening", Boolean(currentState.listening) && !hasText);
}

function applyState(state) {
  currentState = { ...currentState, ...state };
  providerLabel.textContent = formatProvider(currentState.provider);
  const statusWord = currentState.busy
    ? "Working"
    : currentState.listening
      ? "Listening"
      : "Ready";
  modeLabel.textContent = `${currentState.mode} · ${statusWord}`;
  statusDot.classList.toggle("busy", Boolean(currentState.busy || currentState.listening));
  if (!cfgProvider.matches(":focus")) {
    cfgProvider.value = currentState.provider || "";
  }
  if (!cfgMode.matches(":focus")) {
    cfgMode.value = currentState.mode || "dry-run";
  }
  updateGoButton();
}

promptInput.addEventListener("input", updateGoButton);

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = promptInput.value.trim();
  if (!text) {
    window.openskydive.send({ type: "voice.toggle" });
    return;
  }
  statusDot.classList.remove("error");
  statusText.textContent = `Running: ${text}`;
  window.openskydive.send({ type: "run", text });
  promptInput.value = "";
  updateGoButton();
});

stopBtn.addEventListener("click", () => {
  window.openskydive.send({ type: "stop" });
  statusText.textContent = "Stopped.";
});

clearBtn.addEventListener("click", () => {
  statusDot.classList.remove("error");
  statusText.textContent = "Ready — type a request or click voice.";
});

settingsBtn.addEventListener("click", () => {
  settingsPanel.hidden = !settingsPanel.hidden;
  syncWindowSize();
});

cancelSettingsBtn.addEventListener("click", () => {
  settingsPanel.hidden = true;
  syncWindowSize();
});

saveSettingsBtn.addEventListener("click", () => {
  window.openskydive.send({
    type: "config.save",
    provider: cfgProvider.value.trim(),
    mode: cfgMode.value,
    api_key: cfgKey.value.trim(),
  });
  cfgKey.value = "";
  settingsPanel.hidden = true;
  statusText.textContent = "Saved settings to .env.";
  syncWindowSize();
});

window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (!settingsPanel.hidden) {
      settingsPanel.hidden = true;
      syncWindowSize();
    } else if (currentState.busy) {
      window.openskydive.send({ type: "stop" });
    } else {
      window.openskydive.hide();
    }
  }
});

window.openskydive.onEvent((msg) => {
  if (!msg || !msg.type) return;
  if (msg.type === "state") {
    applyState(msg);
  } else if (msg.type === "run.started") {
    applyState({ busy: true });
    statusDot.classList.remove("error");
    statusText.textContent = `Thinking: ${msg.text || ""}`;
  } else if (msg.type === "runtime.computer.commands") {
    const cmds = (msg.data && msg.data.cmds) || [];
    const line = cmds.length > 0 && cmds[0].line ? cmds[0].line : "";
    if (line) {
      statusText.textContent = `Step: ${line}`;
    }
  } else if (msg.type === "run.finished") {
    applyState({ busy: false });
    statusDot.classList.remove("error");
    statusText.textContent = msg.message || "Completed.";
  } else if (msg.type === "run.stopped") {
    applyState({ busy: false });
    statusText.textContent = "Stopped by user.";
  } else if (msg.type === "run.error" || msg.type === "error") {
    applyState({ busy: false });
    statusDot.classList.add("error");
    statusText.textContent = `Error: ${msg.message || "Unknown error"}`;
  } else if (msg.type === "voice.state") {
    applyState({ listening: Boolean(msg.listening) });
    if (msg.listening) {
      statusText.textContent = "Listening...";
    }
  } else if (msg.type === "voice.transcript") {
    promptInput.value = msg.text || "";
    updateGoButton();
  }
});

window.openskydive.onUIAction((action) => {
  if (action === "focus-input") {
    promptInput.focus();
  } else if (action === "toggle-settings") {
    settingsPanel.hidden = !settingsPanel.hidden;
    syncWindowSize();
  }
});
