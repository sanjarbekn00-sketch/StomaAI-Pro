// Мост между служебными страницами (нет связи, настройки) и программой.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("stoma", {
  getUrl: () => ipcRenderer.invoke("get-url"),
  saveUrl: (url) => ipcRenderer.invoke("save-url", url),
  retry: () => ipcRenderer.invoke("retry"),
  openSettings: () => ipcRenderer.invoke("open-settings"),
});
