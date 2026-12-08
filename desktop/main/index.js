const { app, BrowserWindow, dialog, ipcMain, session, shell, Tray, Menu } = require('electron');
const path = require('path');
const os = require('os');
const fs = require('fs');
const crypto = require('crypto');
const BackendManager = require('./backend-manager');
const { SpotifyWindows } = require('./spotify-windows');

// ─── Constants ───────────────────────────────────────────────────────────────

const IS_DEV = !app.isPackaged;
if (process.env.JARVIS_USER_DATA_DIR) {
  app.setPath('userData', path.resolve(process.env.JARVIS_USER_DATA_DIR));
} else if (app.isPackaged) {
  app.setPath('userData', path.join(app.getPath('appData'), 'JARVIS'));
}
const VITE_DEV_URL = 'http://localhost:3000';
const MIN_WIDTH = 1000;
const MIN_HEIGHT = 680;
const DEFAULT_WIDTH = 1600;
const DEFAULT_HEIGHT = 1000;
const BG_COLOR = '#05080D';
const BACKEND_STARTUP_TIMEOUT_MS = 45000;
const RENDERER_LOAD_TIMEOUT_MS = 30000;
const RENDERER_READY_TIMEOUT_MS = 15000;
const DESKTOP_TOKEN_HEADER = 'X-Jarvis-Desktop-Token';

function resolveBackendPort() {
  const value = process.env.JARVIS_BACKEND_PORT === undefined
    ? 8000
    : Number(process.env.JARVIS_BACKEND_PORT);
  if (!Number.isInteger(value) || value < 1 || value > 65535) {
    throw new Error('JARVIS_BACKEND_PORT must be an integer between 1 and 65535.');
  }
  return value;
}

let BACKEND_PORT = 8000;
let desktopAccessToken = null;

// The dedicated YouTube player must be allowed to autoplay the user's selected result.
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');

// ─── Single Instance Lock ────────────────────────────────────────────────────

const gotTheLock = app.requestSingleInstanceLock();

if (!gotTheLock) {
  app.quit();
}

// ─── State ───────────────────────────────────────────────────────────────────

let mainWindow = null;
let backendManager = null;
let backendReady = false;
let microphonePermissionGranted = false;
let rendererLoaded = false;
let rendererBootstrapped = false;
let rendererReadyWaiter = null;
let rendererAutomationStatus = { state: 'idle' };
let rendererAutomationTimer = null;
let googleOAuthWindow = null;
let appIsQuitting = false;
let tray = null;
let trayEnabled = false;
let desktopNotificationsAllowed = false;
let startupFailureReported = false;
let shutdownPromise = null;
let allowQuitAfterShutdown = false;
const spotifyWindows = new SpotifyWindows({ shell });

// ─── Window Creation ─────────────────────────────────────────────────────────

function createMainWindow() {
  const iconPath = resolveIcon();

  mainWindow = new BrowserWindow({
    width: DEFAULT_WIDTH,
    height: DEFAULT_HEIGHT,
    minWidth: MIN_WIDTH,
    minHeight: MIN_HEIGHT,
    frame: false,
    titleBarStyle: 'hidden',
    backgroundColor: BG_COLOR,
    show: false,
    icon: iconPath,
    webPreferences: {
      preload: path.join(__dirname, '..', 'preload', 'index.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webviewTag: false,
      spellcheck: false,
      devTools: IS_DEV,
      backgroundThrottling: false,
    },
  });
  rendererLoaded = false;
  rendererBootstrapped = false;
  mainWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  mainWindow.webContents.on('will-navigate', (event, url) => {
    if (!isTrustedAppUrl(url)) event.preventDefault();
  });

  mainWindow.once('ready-to-show', () => {
    if (rendererLoaded && rendererBootstrapped && mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.show();
    }
  });

  mainWindow.on('minimize', (event) => {
    if (trayEnabled && !appIsQuitting) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.on('close', (event) => {
    if (trayEnabled && !appIsQuitting) {
      event.preventDefault();
      mainWindow.hide();
    }
  });

  mainWindow.webContents.on('render-process-gone', (_event, details) => {
    const message = `[Electron] Renderer process exited: ${JSON.stringify(details)}`;
    console.error(message);
    if (!rendererLoaded && !appIsQuitting) {
      reportStartupFailure('Renderer failed to start', message);
    }
    rendererLoaded = false;
    rendererBootstrapped = false;
  });

  mainWindow.webContents.on('did-fail-load', (_event, code, description, url, isMainFrame) => {
    if (!isMainFrame || code === -3) return;
    console.error(`[Electron] Main frame failed to load ${url}: ${description} (${code}).`);
  });

  mainWindow.webContents.on('did-finish-load', () => {
    rendererLoaded = true;
    console.info(`[Electron] Renderer navigation completed: ${mainWindow?.webContents.getURL()}`);
  });

  mainWindow.webContents.on('unresponsive', () => {
    console.error('[Electron] Renderer is unresponsive.');
  });

  mainWindow.webContents.on('responsive', () => {
    console.info('[Electron] Renderer is responsive again.');
  });

  mainWindow.on('closed', () => {
    mainWindow = null;
    rendererLoaded = false;
    rendererBootstrapped = false;
  });
  return mainWindow;
}

function waitForRendererReady() {
  if (rendererBootstrapped) return Promise.resolve();
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      rendererReadyWaiter = null;
      reject(new Error(`Frontend loaded but did not complete its startup handshake within ${RENDERER_READY_TIMEOUT_MS} ms.`));
    }, RENDERER_READY_TIMEOUT_MS);
    rendererReadyWaiter = {
      resolve: () => {
        clearTimeout(timer);
        rendererReadyWaiter = null;
        resolve();
      },
      reject: (error) => {
        clearTimeout(timer);
        rendererReadyWaiter = null;
        reject(error);
      },
    };
  });
}

function withTimeout(promise, timeoutMs, description) {
  let timer;
  return Promise.race([
    promise,
    new Promise((_, reject) => {
      timer = setTimeout(() => reject(new Error(`${description} timed out after ${timeoutMs} ms.`)), timeoutMs);
    }),
  ]).finally(() => clearTimeout(timer));
}

async function loadRenderer() {
  if (!mainWindow || mainWindow.isDestroyed()) throw new Error('The main window was not available for renderer startup.');
  const rendererUrl = IS_DEV ? VITE_DEV_URL : `http://127.0.0.1:${BACKEND_PORT}/`;
  rendererLoaded = false;
  rendererBootstrapped = false;
  console.info(`[Electron] Loading renderer from ${rendererUrl}.`);

  try {
    await withTimeout(mainWindow.loadURL(rendererUrl), RENDERER_LOAD_TIMEOUT_MS, `Renderer load (${rendererUrl})`);
    await waitForRendererReady();
    rendererLoaded = true;
    if (mainWindow && !mainWindow.isDestroyed() && !mainWindow.isVisible()) mainWindow.show();
    console.info('[Electron] Renderer startup handshake completed.');
  } catch (error) {
    rendererLoaded = false;
    if (rendererReadyWaiter) rendererReadyWaiter.reject(error);
    throw new Error(`Could not start the JARVIS renderer at ${rendererUrl}: ${error.message}`);
  }
}

function appendStartupLog(message) {
  try {
    const logsDir = path.join(app.getPath('userData'), 'logs');
    fs.mkdirSync(logsDir, { recursive: true });
    fs.appendFileSync(
      path.join(logsDir, 'electron-startup.log'),
      `${new Date().toISOString()} ${message}\n`,
      'utf8',
    );
    return path.join(logsDir, 'electron-startup.log');
  } catch (error) {
    console.error('[Electron] Could not persist startup diagnostics:', error.message);
    return null;
  }
}

function reportStartupFailure(title, error) {
  if (startupFailureReported || appIsQuitting) return;
  startupFailureReported = true;
  const detail = error instanceof Error ? error.stack || error.message : String(error);
  const logPath = appendStartupLog(`${title}: ${detail}`);
  const diagnostic = `${detail}${logPath ? `\n\nDiagnostic log: ${logPath}` : ''}`;
  console.error(`[Electron] ${title}:\n${diagnostic}`);

  if (process.env.JARVIS_E2E === '1') {
    appIsQuitting = true;
    setTimeout(() => app.exit(1), 0);
    return;
  }

  dialog.showMessageBox({
    type: 'error',
    title: `JARVIS startup failed: ${title}`,
    message: 'JARVIS could not finish starting.',
    detail: diagnostic,
    buttons: ['Quit'],
    defaultId: 0,
    noLink: true,
  }).catch((dialogError) => {
    console.error('[Electron] Could not display the startup error dialog:', dialogError.message);
  }).finally(() => {
    appIsQuitting = true;
    app.quit();
  });
}

// ─── Icon Resolution ─────────────────────────────────────────────────────────

function resolveIcon() {
  if (app.isPackaged) {
    const packagedIcon = path.join(process.resourcesPath, 'icon.ico');
    return fs.existsSync(packagedIcon) ? packagedIcon : undefined;
  }
  const publicDir = path.join(__dirname, '..', '..', 'frontend', 'public');
  let iconFile;
  if (process.platform === 'win32') {
    iconFile = path.join(publicDir, 'icon.ico');
  } else if (process.platform === 'darwin') {
    iconFile = path.join(publicDir, 'icon.icns');
  } else {
    iconFile = path.join(publicDir, 'icon.png');
  }
  return fs.existsSync(iconFile) ? iconFile : undefined;
}

function desktopPreferencesPath() {
  return path.join(app.getPath('userData'), 'desktop-preferences.json');
}

function readDesktopPreferences() {
  try {
    const raw = fs.readFileSync(desktopPreferencesPath(), 'utf8');
    const preferences = JSON.parse(raw);
    return {
      trayEnabled: preferences.trayEnabled === true,
      desktopNotificationsAllowed: preferences.desktopNotificationsAllowed === true,
    };
  } catch (error) {
    if (error.code !== 'ENOENT') {
      console.error('[Electron] Could not read desktop preferences:', error.message);
    }
    return { trayEnabled: false, desktopNotificationsAllowed: false };
  }
}

function saveDesktopPreferences() {
  try {
    fs.mkdirSync(app.getPath('userData'), { recursive: true });
    fs.writeFileSync(desktopPreferencesPath(), JSON.stringify({
      trayEnabled,
      desktopNotificationsAllowed,
    }), { encoding: 'utf8', mode: 0o600 });
  } catch (error) {
    console.error('[Electron] Could not save desktop preferences:', error.message);
  }
}

function showMainWindow() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  if (mainWindow.isMinimized()) mainWindow.restore();
  mainWindow.show();
  mainWindow.focus();
}

function createTray() {
  if (tray) return true;
  const iconPath = resolveIcon();
  if (!iconPath) {
    console.error('[Electron] Tray operation is unavailable because no application icon was found.');
    return false;
  }
  try {
    tray = new Tray(iconPath);
    tray.setToolTip('JARVIS');
    tray.setContextMenu(Menu.buildFromTemplate([
      { label: 'Open JARVIS', click: showMainWindow },
      { type: 'separator' },
      { label: 'Quit JARVIS', click: () => app.quit() },
    ]));
    tray.on('click', showMainWindow);
    return true;
  } catch (error) {
    console.error('[Electron] Could not create the system tray icon:', error.message);
    tray = null;
    return false;
  }
}

function destroyTray() {
  if (!tray) return;
  tray.destroy();
  tray = null;
}

function isTrustedAppUrl(value) {
  try {
    const url = new URL(value);
    if (url.protocol !== 'http:') return false;
    return url.origin === new URL(VITE_DEV_URL).origin
      || url.origin === `http://127.0.0.1:${parseInt(process.env.JARVIS_BACKEND_PORT || '8000', 10)}`;
  } catch {
    return false;
  }
}

function isTrustedMainFrame(event) {
  return event.sender === mainWindow?.webContents
    && event.senderFrame === mainWindow?.webContents.mainFrame
    && isTrustedAppUrl(event.senderFrame.url);
}

function isTrustedGoogleOAuthUrl(value) {
  try {
    const url = new URL(value);
    return isTrustedAppUrl(value)
      || (url.protocol === 'https:' && url.hostname === 'accounts.google.com');
  } catch {
    return false;
  }
}

function openGoogleOAuthWindow() {
  if (googleOAuthWindow && !googleOAuthWindow.isDestroyed()) {
    googleOAuthWindow.focus();
    return;
  }

  const authorizeUrl = `http://127.0.0.1:${BACKEND_PORT}/api/integrations/google/authorize`;
  const oauthWindow = new BrowserWindow({
    parent: mainWindow || undefined,
    width: 620,
    height: 780,
    minWidth: 480,
    minHeight: 600,
    autoHideMenuBar: true,
    backgroundColor: BG_COLOR,
    webPreferences: {
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
    },
  });
  googleOAuthWindow = oauthWindow;
  oauthWindow.webContents.setWindowOpenHandler(() => ({ action: 'deny' }));
  const validateNavigation = (event, url) => {
    if (!isTrustedGoogleOAuthUrl(url)) event.preventDefault();
  };
  oauthWindow.webContents.on('will-navigate', validateNavigation);
  oauthWindow.webContents.on('will-redirect', validateNavigation);
  oauthWindow.webContents.on('did-navigate', (_event, value) => {
    try {
      const url = new URL(value);
      if (isTrustedAppUrl(value) && url.searchParams.get('google_connected') === 'true') {
        oauthWindow.close();
      }
    } catch {
      return;
    }
  });
  oauthWindow.on('closed', () => {
    if (googleOAuthWindow === oauthWindow) googleOAuthWindow = null;
  });
  oauthWindow.loadURL(authorizeUrl).catch((error) => {
    console.error('[Electron] Google OAuth window failed to load:', error.message);
    if (!oauthWindow.isDestroyed()) {
      dialog.showErrorBox('Google authorization failed', 'JARVIS could not open the Google authorization page.');
      oauthWindow.close();
    }
  });
}

function publishRendererAutomationStatus(status) {
  rendererAutomationStatus = status;
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.webContents.send('jarvis-renderer-automation-status', status);
  }
}

// ─── IPC Handlers ────────────────────────────────────────────────────────────

function registerIPCHandlers() {
  ipcMain.handle('desktop-tray-state', (event) => {
    if (!isTrustedMainFrame(event)) return { enabled: false, error: 'Untrusted renderer.' };
    return {
      enabled: trayEnabled,
      visible: Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()),
    };
  });

  ipcMain.handle('desktop-tray-set', (event, enabled) => {
    if (!isTrustedMainFrame(event) || typeof enabled !== 'boolean') {
      return { enabled: trayEnabled, error: 'Invalid tray preference request.' };
    }
    if (enabled) {
      if (!createTray()) {
        return {
          enabled: false,
          visible: Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()),
          error: 'System tray is unavailable on this installation.',
        };
      }
      trayEnabled = true;
    } else {
      trayEnabled = false;
      destroyTray();
      showMainWindow();
    }
    saveDesktopPreferences();
    return {
      enabled: trayEnabled,
      visible: Boolean(mainWindow && !mainWindow.isDestroyed() && mainWindow.isVisible()),
    };
  });

  ipcMain.handle('desktop-notification-permission', (event) => {
    if (!isTrustedMainFrame(event)) {
      return { accepted: false, error: 'Notification permission request came from an untrusted frame.' };
    }
    desktopNotificationsAllowed = true;
    saveDesktopPreferences();
    return { accepted: true };
  });

  ipcMain.handle('renderer-ready', (event) => {
    if (!isTrustedMainFrame(event)) {
      return { ready: false, error: 'Renderer readiness came from an untrusted frame.' };
    }
    rendererBootstrapped = true;
    if (rendererReadyWaiter) rendererReadyWaiter.resolve();
    return { ready: true };
  });

  ipcMain.handle('google-oauth-open', (event) => {
    if (!isTrustedMainFrame(event)) {
      return { accepted: false, error: 'Google authorization request came from an untrusted frame.' };
    }
    openGoogleOAuthWindow();
    return { accepted: true };
  });

  ipcMain.handle('renderer-automation', async (event, command) => {
    if (!isTrustedMainFrame(event)) {
      return { accepted: false, error: 'Renderer automation request came from an untrusted frame.' };
    }
    if (!['navigate-dashboard', 'navigate-automation'].includes(command)) {
      return { accepted: false, error: 'Renderer automation command is not allowlisted.' };
    }
    if (rendererAutomationStatus.state === 'running') {
      return { accepted: false, error: 'Another renderer automation request is still running.' };
    }

    const requestId = crypto.randomUUID();
    publishRendererAutomationStatus({ requestId, command, state: 'running' });
    mainWindow.webContents.send('jarvis-renderer-automation-request', { requestId, command });
    if (rendererAutomationTimer) clearTimeout(rendererAutomationTimer);
    rendererAutomationTimer = setTimeout(() => {
      if (rendererAutomationStatus.requestId === requestId && rendererAutomationStatus.state === 'running') {
        publishRendererAutomationStatus({
          requestId,
          command,
          state: 'failed',
          error: 'Renderer did not acknowledge the navigation request.',
        });
      }
      rendererAutomationTimer = null;
    }, 10000);
    return { accepted: true, requestId };
  });

  ipcMain.handle('renderer-automation-ack', (event, requestId, success, error) => {
    if (!isTrustedMainFrame(event)) {
      return { acknowledged: false, error: 'Renderer acknowledgement came from an untrusted frame.' };
    }
    if (
      typeof requestId !== 'string'
      || rendererAutomationStatus.state !== 'running'
      || rendererAutomationStatus.requestId !== requestId
      || typeof success !== 'boolean'
      || (error !== undefined && (typeof error !== 'string' || error.length > 500))
    ) {
      return { acknowledged: false, error: 'Renderer automation acknowledgement is invalid.' };
    }
    if (rendererAutomationTimer) clearTimeout(rendererAutomationTimer);
    rendererAutomationTimer = null;
    publishRendererAutomationStatus({
      ...rendererAutomationStatus,
      state: success ? 'completed' : 'failed',
      ...(success ? {} : { error: error || 'Renderer navigation failed.' }),
    });
    return { acknowledged: true };
  });

  ipcMain.handle('renderer-automation-status', (event) => {
    if (!isTrustedMainFrame(event)) {
      return { state: 'failed', error: 'Status request came from an untrusted frame.' };
    }
    return rendererAutomationStatus;
  });

  // Window control handlers
  ipcMain.handle('window-minimize', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.minimize();
    }
  });

  ipcMain.handle('window-maximize', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      if (mainWindow.isMaximized()) {
        mainWindow.unmaximize();
      } else {
        mainWindow.maximize();
      }
    }
    return mainWindow ? mainWindow.isMaximized() : false;
  });

  ipcMain.handle('window-close', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.close();
    }
  });

  ipcMain.handle('spotify-desktop-launch', async (event) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { success: false, launched: false, confirmed: false, error: 'Spotify launch was requested by an untrusted window.' };
    }
    return spotifyWindows.launch();
  });

  ipcMain.handle('spotify-desktop-search', async (event, query) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { success: false, opened: false, confirmed: false, error: 'Spotify search was requested by an untrusted window.' };
    }
    return spotifyWindows.search(query);
  });

  ipcMain.handle('spotify-desktop-status', async (event) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { running: false, supported: false, error: 'Spotify status was requested by an untrusted window.' };
    }
    return spotifyWindows.getStatus();
  });

  ipcMain.handle('spotify-desktop-control', async (event, action) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { success: false, confirmed: false, error: 'Media control was requested by an untrusted window.' };
    }
    return spotifyWindows.control(action);
  });

  ipcMain.handle('spotify-open-url', async (event, url) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { success: false, opened: false, confirmed: false, error: 'Spotify link was requested by an untrusted window.' };
    }
    return spotifyWindows.openUrl(url);
  });

  ipcMain.handle('youtube-play-query', async (event, query) => {
    if (
      event.sender !== mainWindow?.webContents
      || event.senderFrame !== mainWindow?.webContents.mainFrame
    ) {
      return { playing: false, error: 'YouTube playback was requested by an untrusted window.' };
    }
    if (typeof query !== 'string' || !query.trim() || query.length > 300) {
      return { playing: false, error: 'YouTube search text is invalid.' };
    }

    const playerWindow = new BrowserWindow({
      width: 1100,
      height: 680,
      minWidth: 640,
      minHeight: 360,
      title: 'JARVIS YouTube Player',
      backgroundColor: BG_COLOR,
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    playerWindow.setMenuBarVisibility(false);
    playerWindow.show();

    try {
      const searchUrl = `https://www.youtube.com/results?search_query=${encodeURIComponent(query.trim())}`;
      await playerWindow.loadURL(searchUrl);
      const searchDeadline = Date.now() + 15000;
      let candidates = [];
      while (Date.now() < searchDeadline && !playerWindow.isDestroyed()) {
        candidates = await playerWindow.webContents.executeJavaScript(`(() => {
          const seen = new Set();
          return Array.from(document.querySelectorAll('a[href*="/watch?v="]'))
            .map(link => {
              const href = link.getAttribute('href') || '';
              const videoId = new URL(href, location.href).searchParams.get('v');
              const renderer = link.closest('ytd-video-renderer, ytd-rich-item-renderer, ytd-compact-video-renderer, ytd-grid-video-renderer') || link.parentElement;
              const titleElement = renderer?.querySelector('#video-title, h3, [title]');
              const title = link.getAttribute('title')
                || titleElement?.getAttribute('title')
                || link.getAttribute('aria-label')
                || link.textContent?.trim()
                || '';
              const artist = renderer?.querySelector('#channel-name a, ytd-channel-name a, .ytd-channel-name a')?.textContent?.trim() || '';
              if (!videoId || seen.has(videoId)) return null;
              seen.add(videoId);
              return { videoId, title: title.trim(), artist };
            })
            .filter(item => /^[A-Za-z0-9_-]{11}$/.test(item?.videoId || '') && item.title)
            .slice(0, 12);
        })()`, true);
        if (candidates.length) break;
        await new Promise(resolve => setTimeout(resolve, 500));
      }
      if (!candidates.length) {
        return {
          playing: false,
          error: 'YouTube did not provide readable search results. The site may have changed or blocked automated access.',
        };
      }

      const terms = query.toLowerCase().match(/[a-z0-9]+/g) || [];
      const ranked = candidates.map(candidate => {
        const candidateTerms = new Set(`${candidate.title} ${candidate.artist}`.toLowerCase().match(/[a-z0-9]+/g) || []);
        const queryTerms = new Set(terms);
        const matched = [...queryTerms].filter(term => candidateTerms.has(term)).length;
        const recall = queryTerms.size ? matched / queryTerms.size : 0;
        const precision = candidateTerms.size ? matched / candidateTerms.size : 0;
        return { ...candidate, score: 0.85 * recall + 0.15 * precision };
      }).sort((a, b) => b.score - a.score);
      const best = ranked[0];
      const second = ranked[1];
      if (best.score < 0.72) {
        return { playing: false, error: 'YouTube results did not contain a clear match. Try including the artist name.' };
      }
      if (second && best.score - second.score < 0.08) {
        return {
          playing: false,
          ambiguous: true,
          candidates: ranked.slice(0, 3).map(({ title, artist }) => ({ title, artist })),
          error: 'I found several close YouTube matches. Please tell me the artist or version you mean.',
        };
      }

      const embedUrl = `https://www.youtube.com/embed/${encodeURIComponent(best.videoId)}?autoplay=1&playsinline=1&controls=1&rel=0`;
      await playerWindow.loadURL(embedUrl);
      const deadline = Date.now() + 30000;
      while (Date.now() < deadline && !playerWindow.isDestroyed()) {
        const state = await playerWindow.webContents.executeJavaScript(`(() => {
          const video = document.querySelector('video');
          const playButton = document.querySelector('.ytp-play-button, .ytp-large-play-button, [aria-label*="Play"], [title*="Play"]');
          const ad = Boolean(document.querySelector('.ytp-ad-player-overlay') || document.querySelector('.ytp-ad-module'));
          if (video) {
            video.muted = false;
            if (video.paused && !ad) {
              try {
                const playPromise = video.play();
                if (playPromise && typeof playPromise.catch === 'function') {
                  playPromise.catch(() => {});
                }
              } catch (error) {
                // Ignore autoplay restrictions and retry with the visible button.
              }
            }
            if (playButton && video.paused && !ad && typeof playButton.click === 'function') {
              try {
                playButton.click();
              } catch (error) {
                // Ignore click failures while the embedded player is still loading.
              }
            }
          }
          return {
            playing: Boolean(video && !video.paused && !video.muted && video.currentTime > 0 && video.readyState >= 2),
            ad,
            videoReady: Boolean(video && video.readyState >= 2),
            muted: Boolean(video && video.muted),
            duration: Number.isFinite(video?.duration) ? video.duration : 0,
            error: video?.error?.code || 0,
            title: document.title || ''
          };
        })()`, true);
        if (state.playing && !state.ad) {
          return { playing: true, title: best.title, artist: best.artist };
        }
        await new Promise(resolve => setTimeout(resolve, 600));
      }
      return {
        playing: false,
        error: 'YouTube opened the selected result but playback could not be verified. The track may be blocked by an ad, sign-in page, unavailable video, or autoplay restrictions in the embedded player.',
      };
    } catch (error) {
      console.error('[Electron] YouTube playback failed:', error.message);
      return { playing: false, error: 'Could not start the selected YouTube video.' };
    }
  });

  // System info handler
  ipcMain.handle('get-system-info', () => {
    const cpus = os.cpus();
    return {
      platform: process.platform,
      arch: process.arch,
      hostname: os.hostname(),
      username: os.userInfo().username,
      osVersion: os.release(),
      osType: os.type(),
      totalMemory: os.totalmem(),
      freeMemory: os.freemem(),
      cpuModel: cpus.length > 0 ? cpus[0].model : 'Unknown',
      cpuCores: cpus.length,
      uptime: os.uptime(),
      homeDir: os.homedir(),
      electronVersion: process.versions.electron,
      chromeVersion: process.versions.chrome,
      nodeVersion: process.versions.node,
    };
  });
}

// ─── Backend Management ──────────────────────────────────────────────────────

function resolvePythonPath(backendDir) {
  if (app.isPackaged && process.platform === 'win32') {
    const bundledPython = path.join(backendDir, 'runtime', 'python', 'python.exe');
    if (!fs.existsSync(bundledPython)) {
      throw new Error(`The bundled Python backend runtime was not found at ${bundledPython}. Rebuild or reinstall JARVIS.`);
    }
    return bundledPython;
  }
  if (process.env.JARVIS_PYTHON_PATH) return process.env.JARVIS_PYTHON_PATH;
  const isWin = process.platform === 'win32';
  const venvPython = isWin
    ? path.join(backendDir, '.venv', 'Scripts', 'python.exe')
    : path.join(backendDir, '.venv', 'bin', 'python');
  if (fs.existsSync(venvPython)) {
    return venvPython;
  }
  return 'python';
}

async function startBackend() {
  const backendDir = IS_DEV
    ? path.join(__dirname, '..', '..', 'backend')
    : path.join(process.resourcesPath, 'backend');
  if (!fs.existsSync(path.join(backendDir, 'app', 'main.py'))) {
    throw new Error(`Backend application files were not found at ${backendDir}. Check the Windows package resources.`);
  }

  const pythonPath = resolvePythonPath(backendDir);
  const userDataDir = app.getPath('userData');
  const dataDir = path.join(userDataDir, 'data');
  const logsDir = path.join(userDataDir, 'logs');
  fs.mkdirSync(dataDir, { recursive: true });
  fs.mkdirSync(logsDir, { recursive: true });

  const backendEnv = {};
  backendEnv.JARVIS_DESKTOP_TOKEN = desktopAccessToken;
  backendEnv.PORT = String(BACKEND_PORT);
  if (app.isPackaged) {
    const userEnvFile = path.join(userDataDir, '.env');
    if (!fs.existsSync(userEnvFile)) {
      const template = path.join(process.resourcesPath, '.env.example');
      if (!fs.existsSync(template)) throw new Error(`Configuration template was not packaged: ${template}`);
      fs.copyFileSync(template, userEnvFile);
    }
    backendEnv.JARVIS_ENV_FILE = userEnvFile;
    backendEnv.JARVIS_USER_DATA_DIR = userDataDir;
    backendEnv.JARVIS_FRONTEND_DIST = path.join(process.resourcesPath, 'frontend', 'dist');
    backendEnv.DATABASE_PATH = path.join(dataDir, 'jarvis.db');
    backendEnv.DATABASE_URL = `sqlite+aiosqlite:///${path.join(dataDir, 'jarvis.db').replace(/\\/g, '/')}`;
    backendEnv.LOG_FILE = path.join(logsDir, 'jarvis.log');
    if (process.platform === 'win32') {
      backendEnv.JARVIS_BUNDLED_PYTHON = '1';
    }
  }

  backendManager = new BackendManager({
    pythonPath: pythonPath,
    backendDir: backendDir,
    env: backendEnv,
    desktopToken: desktopAccessToken,
    host: '127.0.0.1',
    port: BACKEND_PORT,
    startupTimeout: BACKEND_STARTUP_TIMEOUT_MS,
    healthCheckInterval: 10000,
    logFile: path.join(logsDir, 'electron-backend.log'),
    maxRetries: 3,
  });

  backendManager.on('failed', ({ error }) => {
    if (!backendReady) {
      reportStartupFailure('Backend failed to start', error || 'Backend startup retry limit reached.');
      return;
    }
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('jarvis-backend-status', {
        state: 'error',
        error: error || 'Backend startup failed.',
        setup: app.isPackaged
          ? 'The bundled backend runtime could not start. Repair or reinstall JARVIS and check the application logs.'
          : 'Install Python 3.10+ and backend requirements, or set JARVIS_PYTHON_PATH.',
      });
    }
  });
  backendManager.on('healthy', () => {
    backendReady = true;
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('jarvis-backend-status', { state: 'ready' });
    }
  });
  backendManager.on('unhealthy', ({ consecutiveFailures, error, statusCode }) => {
    if (
      consecutiveFailures >= 3
      && mainWindow
      && !mainWindow.isDestroyed()
    ) {
      mainWindow.webContents.send('jarvis-backend-status', {
        state: 'error',
        error: statusCode
          ? `Backend health checks returned HTTP ${statusCode}.`
          : `Backend did not respond to ${consecutiveFailures} health checks${error ? ` (${error})` : ''}. Restarting it now.`,
        setup: 'JARVIS will attempt to restart its managed backend automatically.',
      });
    }
  });

  await backendManager.start();
  backendReady = true;
}

// ─── App Lifecycle ───────────────────────────────────────────────────────────

app.whenReady().then(async () => {
  if (!gotTheLock || appIsQuitting) return;
  BACKEND_PORT = resolveBackendPort();
  if (process.env.JARVIS_AUTO_START_BACKEND === 'false') {
    desktopAccessToken = process.env.JARVIS_DESKTOP_TOKEN || null;
    if (!desktopAccessToken || !/^[a-f0-9]{64}$/i.test(desktopAccessToken)) {
      throw new Error('External-backend desktop mode requires a 256-bit JARVIS_DESKTOP_TOKEN.');
    }
  } else {
    desktopAccessToken = crypto.randomBytes(32).toString('hex');
  }
  session.defaultSession.setPermissionRequestHandler((webContents, permission, callback, details) => {
    const audioOnly = details?.mediaTypes?.includes('audio') && !details?.mediaTypes?.includes('video');
    if (
      permission === 'notifications'
      && webContents === mainWindow?.webContents
      && details?.isMainFrame
      && isTrustedAppUrl(details.requestingUrl)
      && desktopNotificationsAllowed
    ) {
      callback(true);
      return;
    }
    if (permission !== 'media' || webContents !== mainWindow?.webContents || !audioOnly) {
      callback(false);
      return;
    }

    if (microphonePermissionGranted) {
      callback(true);
      return;
    }

    if (!mainWindow || mainWindow.isDestroyed()) {
      callback(false);
      return;
    }

    dialog.showMessageBox(mainWindow, {
      type: 'question',
      buttons: ['Allow microphone', 'Deny'],
      defaultId: 0,
      cancelId: 1,
      title: 'JARVIS microphone access',
      message: 'Allow JARVIS to use the microphone for push-to-talk voice input?',
      detail: 'Microphone access is not required for text chat.',
      noLink: true,
    }).then(({ response }) => {
      microphonePermissionGranted = response === 0;
      callback(microphonePermissionGranted);
    }).catch((error) => {
      console.error('[Electron] Could not request microphone permission:', error.message);
      callback(false);
    });
  });

  session.defaultSession.setPermissionCheckHandler((webContents, permission, _origin, details) => {
    if (permission === 'notifications') {
      return webContents === mainWindow?.webContents && desktopNotificationsAllowed;
    }
    return permission === 'media'
      && webContents === mainWindow?.webContents
      && microphonePermissionGranted
      && details?.mediaType === 'audio';
  });

  session.defaultSession.webRequest.onBeforeSendHeaders(
    {
      urls: [
        `http://127.0.0.1:${BACKEND_PORT}/*`,
        `ws://127.0.0.1:${BACKEND_PORT}/*`,
      ],
    },
    (details, callback) => {
      const requestHeaders = { ...details.requestHeaders };
      for (const headerName of Object.keys(requestHeaders)) {
        if (headerName.toLowerCase() === DESKTOP_TOKEN_HEADER.toLowerCase()) {
          delete requestHeaders[headerName];
        }
      }

      const requestUrl = new URL(details.url);
      const isMainRenderer = mainWindow
        && !mainWindow.isDestroyed()
        && details.webContentsId === mainWindow.webContents.id
        && isTrustedAppUrl(mainWindow.webContents.getURL())
        && isTrustedAppUrl(details.frame?.url || '');
      const isOAuthAuthorizeRequest = googleOAuthWindow
        && !googleOAuthWindow.isDestroyed()
        && details.webContentsId === googleOAuthWindow.webContents.id
        && requestUrl.pathname === '/api/integrations/google/authorize';

      if (isMainRenderer || isOAuthAuthorizeRequest) {
        requestHeaders[DESKTOP_TOKEN_HEADER] = desktopAccessToken;
      }
      if (isMainRenderer && requestHeaders.Origin === 'null') {
        requestHeaders.Origin = 'http://127.0.0.1:3000';
      }
      callback({ requestHeaders });
    },
  );

  registerIPCHandlers();
  const desktopPreferences = readDesktopPreferences();
  trayEnabled = desktopPreferences.trayEnabled;
  desktopNotificationsAllowed = desktopPreferences.desktopNotificationsAllowed;
  if (trayEnabled && !createTray()) trayEnabled = false;
  createMainWindow();
  const autoStartBackend = process.env.JARVIS_AUTO_START_BACKEND !== 'false';
  if (autoStartBackend) {
    await startBackend();
  } else if (!IS_DEV) {
    throw new Error('Packaged JARVIS requires its local backend; JARVIS_AUTO_START_BACKEND=false is only supported in development E2E runs.');
  }
  await loadRenderer();

  app.on('activate', () => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      showMainWindow();
    } else if (BrowserWindow.getAllWindows().length === 0) {
      createMainWindow();
      if (backendReady || IS_DEV) {
        loadRenderer().catch((error) => reportStartupFailure('Renderer failed to reopen', error));
      }
    }
  });
}).catch((error) => {
  reportStartupFailure('Application initialization failed', error);
});

// Handle second instance attempt (focus existing window)
app.on('second-instance', () => {
  showMainWindow();
});

app.on('window-all-closed', () => {
  if (!trayEnabled && process.platform !== 'darwin') {
    app.quit();
  }
});

app.on('before-quit', (event) => {
  if (allowQuitAfterShutdown) return;
  event.preventDefault();
  if (shutdownPromise) return;
  appIsQuitting = true;
  shutdownPromise = (backendManager ? backendManager.stop() : Promise.resolve())
    .catch((error) => {
      const message = `[Electron] Backend shutdown failed: ${error.message}`;
      appendStartupLog(message);
      console.error(message);
    })
    .finally(() => {
      allowQuitAfterShutdown = true;
      app.quit();
    });
});

app.on('will-quit', () => {
  destroyTray();
});

process.on('uncaughtException', (error) => {
  console.error('[Electron] Uncaught main-process exception:', error);
  reportStartupFailure('Main process exception', error);
});

process.on('unhandledRejection', (reason) => {
  console.error('[Electron] Unhandled main-process rejection:', reason);
  reportStartupFailure('Main process rejected an operation', reason);
});
