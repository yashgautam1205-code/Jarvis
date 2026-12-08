const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const root = path.resolve(__dirname, '..');
const configPath = path.join(root, 'electron-builder.json');
const config = JSON.parse(fs.readFileSync(configPath, 'utf8'));
const isWindows = process.platform === 'win32';

function prepareWindowsBackendRuntime() {
  const python = process.env.JARVIS_BUILD_PYTHON
    || path.join(root, 'backend', '.venv', 'Scripts', 'python.exe');
  if (!fs.existsSync(python)) {
    throw new Error(
      `Windows packaging requires the backend build environment at ${python}. `
      + 'Create backend/.venv and install backend/requirements.txt, or set JARVIS_BUILD_PYTHON.',
    );
  }

  const result = spawnSync(
    python,
    [path.join(root, 'backend', 'scripts', 'package_backend_runtime.py')],
    { cwd: root, stdio: 'inherit', windowsHide: true },
  );
  if (result.error) throw result.error;
  if (result.status !== 0) {
    throw new Error(`Portable Windows backend runtime preparation failed (${result.status}).`);
  }

  config.extraResources.push({
    from: 'build/backend-runtime',
    to: 'backend/runtime',
    filter: ['**/*', '!**/.env', '!**/.env.*', '!**/backend.env', '!**/*.db', '!**/*.sqlite', '!**/*.sqlite3'],
  });
}

async function main() {
  const windowsTarget = process.argv.includes('--windows');
  if (windowsTarget && !isWindows) {
    throw new Error('The Windows NSIS installer must be built on Windows.');
  }
  if (isWindows) prepareWindowsBackendRuntime();

  if (process.env.JARVIS_ELECTRON_OUTPUT) {
    config.directories.output = path.resolve(root, process.env.JARVIS_ELECTRON_OUTPUT);
  }

  const { build, createTargets, Platform } = require('electron-builder');
  const options = { projectDir: root, config };
  if (windowsTarget) options.targets = createTargets([Platform.WINDOWS], 'nsis');
  const artifacts = await build(options);
  for (const artifact of artifacts || []) console.info(`[electron-builder] ${artifact}`);
}

main().catch((error) => {
  console.error(`[electron-builder] ${error.stack || error.message || error}`);
  process.exitCode = 1;
});
