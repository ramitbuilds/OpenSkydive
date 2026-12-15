const shell = document.getElementById("shell");
const form = document.getElementById("command");
const promptInput = document.getElementById("prompt");
const goBtn = document.getElementById("goBtn");
const stopBtn = document.getElementById("stopBtn");
const settingsBtn = document.getElementById("settingsBtn");
const clearBtn = document.getElementById("clearBtn");
const responseRow = document.getElementById("responseRow");
const statusText = document.getElementById("statusText");
const statusDot = document.getElementById("statusDot");
const providerLabel = document.getElementById("providerLabel");
const modelChipBtn = document.getElementById("modelChipBtn");
const settingsPanel = document.getElementById("settingsPanel");
const cfgPreset = document.getElementById("cfgPreset");
const cfgProvider = document.getElementById("cfgProvider");
const cfgMode = document.getElementById("cfgMode");
const cfgKey = document.getElementById("cfgKey");
const cfgBaseUrl = document.getElementById("cfgBaseUrl");
const saveSettingsBtn = document.getElementById("saveSettingsBtn");
const cancelSettingsBtn = document.getElementById("cancelSettingsBtn");

let currentState = {
  provider: "",
  mode: "drive",
  busy: false,
  listening: false,
};

function syncWindowSize() {
  const rect = shell.getBoundingClientRect();
  const width = 604;
  const height = Math.ceil(rect.height) + 28;
  window.openskydive.resize(width, height);
}

const ro = new ResizeObserver(() => {
  requestAnimationFrame(syncWindowSize);
});
ro.observe(shell);

function formatProvider(spec) {
  if (!spec) return "Select model";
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
  stopBtn.hidden = !currentState.busy;
}

function showResponse(text, isError = false) {
  responseRow.hidden = false;
  statusDot.classList.toggle("error", isError);
  statusText.textContent = text;
  syncWindowSize();
}

function syncPresetDropdown(spec) {
  const match = Array.from(cfgPreset.options).some((opt) => opt.value === spec);
  cfgPreset.value = match ? spec : "custom";
}

function applyState(state) {
  currentState = { ...currentState, ...state };
  if (currentState.provider) {
    providerLabel.textContent = formatProvider(currentState.provider);
    statusDot.classList.add("ready");
  }
  statusDot.classList.toggle("busy", Boolean(currentState.busy || currentState.listening));
  if (!cfgProvider.matches(":focus") && currentState.provider) {
    cfgProvider.value = currentState.provider;
    syncPresetDropdown(currentState.provider);
  }
  if (!cfgMode.matches(":focus") && currentState.mode) {
    cfgMode.value = currentState.mode;
  }
  updateGoButton();
}

promptInput.addEventListener("input", updateGoButton);

cfgPreset.addEventListener("change", () => {
  if (cfgPreset.value !== "custom") {
    cfgProvider.value = cfgPreset.value;
  } else {
    cfgProvider.focus();
  }
});

form.addEventListener("submit", (e) => {
  e.preventDefault();
  const text = promptInput.value.trim();
  if (!text) {
    window.openskydive.send({ type: "voice.toggle" });
    return;
  }
  showResponse(`Running: ${text}`, false);
  window.openskydive.send({ type: "run", text });
  promptInput.value = "";
  updateGoButton();
});

stopBtn.addEventListener("click", () => {
  window.openskydive.send({ type: "stop" });
  showResponse("Stopped.", false);
});

clearBtn.addEventListener("click", () => {
  responseRow.hidden = true;
  statusDot.classList.remove("error");
  statusText.textContent = "";
  syncWindowSize();
});

function toggleSettings() {
  settingsPanel.hidden = !settingsPanel.hidden;
  syncWindowSize();
}

settingsBtn.addEventListener("click", toggleSettings);
modelChipBtn.addEventListener("click", toggleSettings);

cancelSettingsBtn.addEventListener("click", () => {
  settingsPanel.hidden = true;
  syncWindowSize();
});

saveSettingsBtn.addEventListener("click", () => {
  const provider = cfgProvider.value.trim();
  if (!provider) return;
  window.openskydive.send({
    type: "config.save",
    provider,
    mode: cfgMode.value,
    api_key: cfgKey.value.trim(),
    base_url: cfgBaseUrl.value.trim(),
  });
  cfgKey.value = "";
  settingsPanel.hidden = true;
  showResponse(`Switched to ${formatProvider(provider)}`, false);
});

window.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (!settingsPanel.hidden) {
      settingsPanel.hidden = true;
      syncWindowSize();
    } else if (currentState.busy) {
      window.openskydive.send({ type: "stop" });
    } else if (!responseRow.hidden) {
      responseRow.hidden = true;
      syncWindowSize();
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
    showResponse(`Thinking: ${msg.text || ""}`, false);
  } else if (msg.type === "runtime.computer.commands") {
    const cmds = (msg.data && msg.data.cmds) || [];
    const line = cmds.length > 0 && cmds[0].line ? cmds[0].line : "";
    if (line) {
      showResponse(`Step: ${line}`, false);
    }
  } else if (msg.type === "run.finished") {
    applyState({ busy: false });
    showResponse(msg.message || "Completed.", false);
  } else if (msg.type === "run.stopped") {
    applyState({ busy: false });
    showResponse("Stopped.", false);
  } else if (msg.type === "run.error" || msg.type === "error") {
    applyState({ busy: false });
    showResponse(`Error: ${msg.message || "Unknown error"}`, true);
  } else if (msg.type === "voice.state") {
    applyState({ listening: Boolean(msg.listening) });
    if (msg.listening) {
      showResponse("Listening...", false);
    } else if (
      msg.status &&
      (msg.status.startsWith("Loading") || msg.status.startsWith("Downloading"))
    ) {
      showResponse(msg.status, false);
    } else if (
      !currentState.busy &&
      !responseRow.hidden &&
      /^(Loading|Downloading|Listening)/.test(statusText.textContent || "")
    ) {
      responseRow.hidden = true;
      statusText.textContent = "";
      syncWindowSize();
    }
  } else if (msg.type === "voice.interim") {
    promptInput.value = msg.text || "";
    updateGoButton();
  } else if (msg.type === "voice.transcript") {
    promptInput.value = "";
    updateGoButton();
  }
});

window.openskydive.onUIAction((action) => {
  if (action === "focus-input") {
    promptInput.focus();
  } else if (action === "toggle-settings") {
    toggleSettings();
  }
});
