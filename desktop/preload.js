const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("openskydive", {
  send: (payload) => ipcRenderer.send("bridge:send", payload),
  resize: (width, height) => ipcRenderer.send("window:resize", { width, height }),
  setClickThrough: (ignore) => ipcRenderer.send("window:click-through", Boolean(ignore)),
  hide: () => ipcRenderer.send("window:hide"),
  quit: () => ipcRenderer.send("app:quit"),
  onEvent: (handler) => {
    const listener = (_event, data) => handler(data);
    ipcRenderer.on("bridge:event", listener);
    return () => ipcRenderer.removeListener("bridge:event", listener);
  },
  onUIAction: (handler) => {
    const listener = (_event, action) => handler(action);
    ipcRenderer.on("ui:action", listener);
    return () => ipcRenderer.removeListener("ui:action", listener);
  },
  onOverlay: (handler) => {
    const listener = (_event, payload) => handler(payload);
    ipcRenderer.on("overlay:event", listener);
    return () => ipcRenderer.removeListener("overlay:event", listener);
  },
});
