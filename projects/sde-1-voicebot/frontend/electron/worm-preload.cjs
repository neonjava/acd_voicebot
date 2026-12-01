// Preload for the worm overlay: receives worm state from the main process only.
const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('worm', {
  onState: (cb) => ipcRenderer.on('worm:state', (_e, s) => cb(s)),
});
