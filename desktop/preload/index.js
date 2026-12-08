const { contextBridge, ipcRenderer } = require('electron');

/**
 * JARVIS Desktop — Preload Script
 *
 * Exposes a safe, minimal API to the renderer process via contextBridge.
 * No direct Node.js APIs are leaked to the frontend.
 */
contextBridge.exposeInMainWorld('electronAPI', {
  // ─── Identity ────────────────────────────────────────────────────────
  isElectron: true,
  platform: process.platform,
  backendPort: Number(process.env.JARVIS_BACKEND_PORT || 8000),

  // ─── Window Controls ─────────────────────────────────────────────────
  minimizeWindow: () => ipcRenderer.invoke('window-minimize'),
  maximizeWindow: () => ipcRenderer.invoke('window-maximize'),
  closeWindow: () => ipcRenderer.invoke('window-close'),
  getTrayEnabled: () => ipcRenderer.invoke('desktop-tray-state'),
  setTrayEnabled: (enabled) => ipcRenderer.invoke('desktop-tray-set', enabled),
  authorizeDesktopNotifications: () => ipcRenderer.invoke('desktop-notification-permission'),
  launchSpotifyDesktop: () => ipcRenderer.invoke('spotify-desktop-launch'),
  searchSpotifyDesktop: (query) => ipcRenderer.invoke('spotify-desktop-search', query),
  getSpotifyDesktopStatus: () => ipcRenderer.invoke('spotify-desktop-status'),
  controlSpotifyMedia: (action) => ipcRenderer.invoke('spotify-desktop-control', action),
  openSpotifyUrl: (url) => ipcRenderer.invoke('spotify-open-url', url),
  playYouTubeQuery: (query) => ipcRenderer.invoke('youtube-play-query', query),
  openGoogleOAuth: () => ipcRenderer.invoke('google-oauth-open'),
  reportRendererReady: () => ipcRenderer.invoke('renderer-ready'),
  requestRendererAutomation: (command) => ipcRenderer.invoke('renderer-automation', command),
  getRendererAutomationStatus: () => ipcRenderer.invoke('renderer-automation-status'),
  acknowledgeRendererAutomation: (requestId, success, error) =>
    ipcRenderer.invoke('renderer-automation-ack', requestId, success, error),
  onRendererAutomationRequest: (callback) => {
    const listener = (_event, request) => callback(request);
    ipcRenderer.on('jarvis-renderer-automation-request', listener);
    return () => ipcRenderer.removeListener('jarvis-renderer-automation-request', listener);
  },
  onRendererAutomationStatus: (callback) => {
    const listener = (_event, status) => callback(status);
    ipcRenderer.on('jarvis-renderer-automation-status', listener);
    return () => ipcRenderer.removeListener('jarvis-renderer-automation-status', listener);
  },

  // ─── System Info ─────────────────────────────────────────────────────
  getSystemInfo: () => ipcRenderer.invoke('get-system-info'),
  onBackendStatus: (callback) => {
    const listener = (_event, status) => callback(status);
    ipcRenderer.on('jarvis-backend-status', listener);
    return () => ipcRenderer.removeListener('jarvis-backend-status', listener);
  },
});
