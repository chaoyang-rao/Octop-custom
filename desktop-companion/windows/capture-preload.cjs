"use strict";
const { contextBridge, ipcRenderer } = require("electron");
contextBridge.exposeInMainWorld(
  "captureOverlay",
  Object.freeze({
    done: (value) => ipcRenderer.send("companion-capture-done", value),
  }),
);
