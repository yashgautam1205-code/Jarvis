const { spawn, execFile } = require('child_process');
const http = require('http');
const path = require('path');
const fs = require('fs');
const { EventEmitter } = require('events');

const HEALTH_PATH = '/api/health';

/** Manages the local FastAPI process and exposes readiness and shutdown state. */
class BackendManager extends EventEmitter {
  constructor(options = {}) {
    super();
    this.pythonPath = options.pythonPath || 'python';
    this.backendDir = options.backendDir || path.join(__dirname, '..', '..', 'backend');
    this.host = options.host || '127.0.0.1';
    this.port = options.port || 8000;
    this.startupTimeout = options.startupTimeout || 45000;
    this.startupPollInterval = options.startupPollInterval || 300;
    this.healthCheckInterval = options.healthCheckInterval || 10000;
    this.healthCheckTimeout = options.healthCheckTimeout || 2500;
    this.shutdownTimeout = options.shutdownTimeout || 5000;
    this.maxRetries = options.maxRetries ?? 3;
    this.env = options.env || {};
    this.desktopToken = options.desktopToken || null;
    this.logFile = options.logFile || null;

    this._process = null;
    this._healthTimer = null;
    this._retryTimer = null;
    this._retryCount = 0;
    this._stopping = false;
    this._started = false;
    this._startPromise = null;
    this._stopPromise = null;
    this._externalBackend = false;
    this._pingInFlight = false;
    this._lastFailure = null;
    this._lastHealthFailure = null;
    this._consecutiveHealthFailures = 0;
    this._recentOutput = [];
  }

  start() {
    if (this._startPromise) return this._startPromise;
    if (this._started) return Promise.resolve();

    this._stopping = false;
    this._stopPromise = null;
    this._startPromise = this._startBackend().finally(() => {
      this._startPromise = null;
    });
    return this._startPromise;
  }

  _writeLog(message, isError = false) {
    const line = `[${new Date().toISOString()}] ${message}`;
    (isError ? console.error : console.info)(message);
    if (this.logFile) {
      try {
        fs.appendFileSync(this.logFile, `${line}\n`, 'utf8');
      } catch (error) {
        console.error(`[BackendManager] Could not append startup log ${this.logFile}: ${error.message}`);
      }
    }
  }

  async _startBackend() {
    if (this._stopping) return;
    const existing = await this._probeHealth(this.healthCheckTimeout);
    if (existing.healthy) {
      this._externalBackend = true;
      this._started = true;
      this._retryCount = 0;
      this._writeLog(`[BackendManager] Using healthy backend at ${this.host}:${this.port}.`);
      this._startHealthCheck();
      this.emit('healthy');
      return;
    }

    if (existing.errorCode !== 'ECONNREFUSED') {
      const detail = existing.statusCode
        ? `HTTP ${existing.statusCode} from ${this.host}:${this.port}${existing.body ? ` (${existing.body})` : ''}`
        : `${existing.error || 'The port responded without a valid JARVIS health response.'}`;
      throw new Error(
        `Port ${this.port} is already occupied by a service that did not identify itself as a healthy JARVIS backend: ${detail}`,
      );
    }

    this._externalBackend = false;
    const child = this._spawnProcess();
    try {
      await this._waitForReady(child);
    } catch (error) {
      await this._terminateChild(child);
      throw error;
    }

    if (this._stopping) {
      await this._terminateChild(child);
      return;
    }

    this._started = true;
    this._retryCount = 0;
    this._lastFailure = null;
    this._lastHealthFailure = null;
    this._consecutiveHealthFailures = 0;
    this._writeLog(`[BackendManager] Backend is ready at http://${this.host}:${this.port}${HEALTH_PATH}.`);
    this._startHealthCheck();
    this.emit('healthy');
  }

  _spawnProcess() {
    if (this._stopping) throw new Error('Backend startup was cancelled during shutdown.');
    const args = [
      '-m', 'uvicorn', 'app.main:app',
      '--host', this.host,
      '--port', String(this.port),
    ];
    this._writeLog(`[BackendManager] Starting ${this.pythonPath} ${args.join(' ')} in ${this.backendDir}.`);

    let child;
    try {
      child = spawn(this.pythonPath, args, {
        cwd: this.backendDir,
        stdio: ['ignore', 'pipe', 'pipe'],
        env: { ...process.env, ...this.env },
        windowsHide: true,
      });
    } catch (error) {
      throw new Error(`Could not start the backend process: ${error.message}`);
    }
    this._process = child;

    const logOutput = (stream, label, isError) => {
      stream.on('data', (data) => {
        const message = data.toString().trim();
        if (!message) return;
        for (const line of message.split(/\r?\n/)) {
          this._recentOutput.push(line);
          if (this._recentOutput.length > 30) this._recentOutput.shift();
          this._writeLog(`[Backend ${label}] ${line}`, isError);
        }
      });
    };
    logOutput(child.stdout, 'stdout', false);
    logOutput(child.stderr, 'stderr', true);

    child.on('error', (error) => {
      this._lastFailure = `Could not launch backend (${this.pythonPath}): ${error.message}`;
      this._writeLog(`[BackendManager] ${this._lastFailure}`, true);
    });
    child.on('exit', (code, signal) => {
      if (this._process !== child) return;
      const wasStarted = this._started;
      this._process = null;
      this._started = false;
      this._clearHealthCheck();
      if (code !== 0 || signal) {
        this._lastFailure = this._lastFailure
          || `Backend process exited with code ${code}${signal ? ` (${signal})` : ''}.`;
      }
      this._writeLog(`[BackendManager] Backend exited (code=${code}, signal=${signal || 'none'}).`, true);
      if (!this._stopping && (wasStarted || !this._startPromise)) {
        this._scheduleRestart(this._lastFailure);
      }
    });
    return child;
  }

  async _waitForReady(child) {
    const deadline = Date.now() + this.startupTimeout;
    let lastProblem = 'health endpoint has not responded yet';
    while (!this._stopping && Date.now() < deadline) {
      if (child.exitCode !== null || child.signalCode !== null) {
        const exit = `Backend exited before readiness (code=${child.exitCode}, signal=${child.signalCode || 'none'}).`;
        throw new Error(this._withRecentOutput(this._lastFailure || exit));
      }

      const result = await this._probeHealth(Math.min(this.healthCheckTimeout, Math.max(250, deadline - Date.now())));
      if (result.healthy && child.exitCode === null) return;
      if (result.statusCode) {
        lastProblem = `health endpoint returned HTTP ${result.statusCode}${result.body ? ` (${result.body})` : ''}`;
      } else {
        lastProblem = result.error || 'health endpoint is not accepting requests';
      }
      await new Promise((resolve) => setTimeout(resolve, this.startupPollInterval));
    }

    if (this._stopping) throw new Error('Backend startup was cancelled during shutdown.');
    throw new Error(this._withRecentOutput(
      `Backend did not become healthy within ${this.startupTimeout} ms at http://${this.host}:${this.port}${HEALTH_PATH}; last check: ${lastProblem}.`,
    ));
  }

  _probeHealth(timeout) {
    return new Promise((resolve) => {
      let complete = false;
      let body = '';
      const finish = (result) => {
        if (complete) return;
        complete = true;
        resolve(result);
      };
      const request = http.get({
        hostname: this.host,
        port: this.port,
        path: HEALTH_PATH,
        method: 'GET',
        timeout,
        headers: {
          Accept: 'application/json',
          ...(this.desktopToken ? { 'X-Jarvis-Desktop-Token': this.desktopToken } : {}),
        },
      }, (response) => {
        response.setEncoding('utf8');
        response.on('data', (chunk) => {
          if (body.length < 4096) body += chunk.slice(0, 4096 - body.length);
        });
        response.on('end', () => {
          let health;
          try {
            health = JSON.parse(body);
          } catch {
            health = null;
          }
          finish({
            healthy: response.statusCode === 200
              && health?.status === 'online'
              && health?.access_mode === 'trusted-desktop',
            statusCode: response.statusCode,
            body: health?.status ? `status=${health.status}` : body.slice(0, 200),
          });
        });
      });
      request.on('error', (error) => finish({ error: error.message, errorCode: error.code }));
      request.on('timeout', () => {
        request.destroy();
        finish({ error: `health check timed out after ${timeout} ms`, errorCode: 'ETIMEDOUT' });
      });
    });
  }

  _withRecentOutput(message) {
    if (!this._recentOutput.length) return message;
    return `${message}\nRecent backend output:\n${this._recentOutput.slice(-12).join('\n')}`;
  }

  _startHealthCheck() {
    this._clearHealthCheck();
    this._healthTimer = setInterval(() => this._ping(), this.healthCheckInterval);
    this._ping();
  }

  _clearHealthCheck() {
    if (this._healthTimer) clearInterval(this._healthTimer);
    this._healthTimer = null;
  }

  async _ping() {
    if (this._pingInFlight || this._stopping) return;
    this._pingInFlight = true;
    try {
      const result = await this._probeHealth(this.healthCheckTimeout);
      if (result.healthy) {
        this._retryCount = 0;
        this._consecutiveHealthFailures = 0;
        this._lastHealthFailure = null;
        this.emit('healthy');
      } else {
        const details = result.statusCode
          ? { statusCode: result.statusCode, error: result.body }
          : { error: result.error || 'Unknown health-check failure.' };
        this._handleHealthFailure(details);
      }
    } finally {
      this._pingInFlight = false;
    }
  }

  _handleHealthFailure(details) {
    this._consecutiveHealthFailures += 1;
    this._lastHealthFailure = details.statusCode
      ? `Backend health endpoint returned HTTP ${details.statusCode}.`
      : `Backend health check failed: ${details.error || 'no response'}.`;
    this._writeLog(`[BackendManager] ${this._lastHealthFailure}`, true);
    this.emit('unhealthy', {
      ...details,
      consecutiveFailures: this._consecutiveHealthFailures,
    });

    if (
      this._consecutiveHealthFailures >= 3
      && !this._externalBackend
      && this._process
      && this._process.exitCode === null
    ) {
      console.error('[BackendManager] Three consecutive health checks failed; restarting the managed backend.');
      this._lastFailure = this._lastHealthFailure;
      this._process.kill('SIGTERM');
    }
  }

  _scheduleRestart(error) {
    if (this._stopping || this._retryTimer) return;
    this._retryCount += 1;
    if (this._retryCount > this.maxRetries) {
      this._lastFailure = error || this._lastFailure || 'Backend restart limit reached.';
      this._writeLog(`[BackendManager] Backend failed after ${this.maxRetries} retries: ${this._lastFailure}`, true);
      this.emit('failed', { retries: this._retryCount, error: this._lastFailure });
      return;
    }

    const delay = Math.min(1000 * (2 ** (this._retryCount - 1)), 15000);
    this._writeLog(`[BackendManager] Retrying backend in ${delay} ms (${this._retryCount}/${this.maxRetries}).`, true);
    this._retryTimer = setTimeout(() => {
      this._retryTimer = null;
      this.start().catch((restartError) => {
        if (this._stopping) return;
        this._lastFailure = restartError.message;
        this._scheduleRestart(this._lastFailure);
      });
    }, delay);
  }

  _terminateChild(child) {
    if (!child || child.exitCode !== null || child.signalCode !== null) return Promise.resolve();
    return new Promise((resolve) => {
      let settled = false;
      const finish = () => {
        if (settled) return;
        settled = true;
        clearTimeout(forceTimer);
        child.removeListener('exit', finish);
        resolve();
      };
      child.once('exit', finish);
      const forceTimer = setTimeout(() => {
        if (child.exitCode !== null || child.signalCode !== null) {
          finish();
          return;
        }
        if (process.platform === 'win32' && child.pid) {
          execFile('taskkill.exe', ['/PID', String(child.pid), '/T', '/F'], { windowsHide: true }, () => {
            if (child.exitCode === null && child.signalCode === null) child.kill('SIGKILL');
            setTimeout(finish, 250);
          });
        } else {
          child.kill('SIGKILL');
          setTimeout(finish, 250);
        }
      }, this.shutdownTimeout);
      try {
        child.kill('SIGTERM');
      } catch {
        finish();
      }
    });
  }

  stop() {
    if (this._stopPromise) return this._stopPromise;
    this._stopping = true;
    this._started = false;
    this._externalBackend = false;
    this._clearHealthCheck();
    if (this._retryTimer) clearTimeout(this._retryTimer);
    this._retryTimer = null;
    const child = this._process;
    if (!child) return Promise.resolve();

    this._writeLog(`[BackendManager] Stopping backend process ${child.pid}.`);
    this._stopPromise = this._terminateChild(child).finally(() => {
      if (this._process === child) this._process = null;
      this._stopPromise = null;
    });
    return this._stopPromise;
  }

  get isRunning() {
    return this._started && (this._externalBackend || (this._process && this._process.exitCode === null));
  }
}

module.exports = BackendManager;
