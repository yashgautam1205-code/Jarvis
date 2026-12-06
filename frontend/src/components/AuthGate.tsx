import { FormEvent, ReactNode, useCallback, useEffect, useState } from 'react';
import { LockKeyhole, LogOut } from 'lucide-react';
import API_BASE from '../services/apiBase';

interface AuthStatus {
  setup_required: boolean;
  authenticated: boolean;
  username: string | null;
}

interface AuthGateProps {
  children: ReactNode;
}

export default function AuthGate({ children }: AuthGateProps) {
  const [status, setStatus] = useState<AuthStatus | null>(null);
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const refreshStatus = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE}/auth/status`, { credentials: 'same-origin' });
      if (!response.ok) throw new Error(`Authentication status failed (${response.status})`);
      setStatus(await response.json() as AuthStatus);
      setError('');
    } catch (requestError) {
      setStatus(null);
      setError(requestError instanceof Error ? requestError.message : 'Could not reach JARVIS.');
    }
  }, []);

  useEffect(() => {
    void refreshStatus();
  }, [refreshStatus]);

  useEffect(() => {
    if (!status && !error) return;
    void window.electronAPI?.reportRendererReady?.().then((result) => {
      if (result && !result.ready) {
        console.error('[JARVIS] Main process rejected renderer readiness:', result.error);
      }
    }).catch((requestError) => {
      console.error('[JARVIS] Could not report renderer readiness:', requestError);
    });
  }, [status, error]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!status) return;
    setBusy(true);
    setError('');
    try {
      const response = await fetch(`${API_BASE}/auth/${status.setup_required ? 'setup' : 'login'}`, {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username, password }),
      });
      const body = await response.json() as { detail?: string };
      if (!response.ok) throw new Error(body.detail || `Sign-in failed (${response.status})`);
      setPassword('');
      await refreshStatus();
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Sign-in failed.');
    } finally {
      setBusy(false);
    }
  }

  async function logout() {
    setBusy(true);
    try {
      const response = await fetch(`${API_BASE}/auth/logout`, {
        method: 'POST',
        credentials: 'same-origin',
      });
      if (!response.ok) throw new Error(`Sign-out failed (${response.status})`);
      await refreshStatus();
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Sign-out failed.');
    } finally {
      setBusy(false);
    }
  }

  if (!status || !status.authenticated) {
    return (
      <main className="flex min-h-screen items-center justify-center bg-jarvis-bg p-6">
        <form onSubmit={submit} className="glass-panel-bright w-full max-w-md space-y-5 p-8">
          <div className="flex items-center gap-3">
            <LockKeyhole className="text-jarvis-cyan" size={24} />
            <div>
              <h1 className="text-xl font-semibold text-jarvis-text">
                {status?.setup_required ? 'Create your local JARVIS account' : 'Sign in to JARVIS'}
              </h1>
              <p className="mt-1 text-xs text-jarvis-muted">
                Your password is stored as an Argon2id hash on this computer.
              </p>
            </div>
          </div>
          <label className="block text-sm text-jarvis-muted">
            Username
            <input
              autoComplete="username"
              className="mt-1 w-full rounded border border-jarvis-border bg-black/20 px-3 py-2 text-jarvis-text"
              maxLength={64}
              minLength={3}
              onChange={event => setUsername(event.target.value)}
              required
              value={username}
            />
          </label>
          <label className="block text-sm text-jarvis-muted">
            Password
            <input
              autoComplete={status?.setup_required ? 'new-password' : 'current-password'}
              className="mt-1 w-full rounded border border-jarvis-border bg-black/20 px-3 py-2 text-jarvis-text"
              maxLength={1024}
              minLength={12}
              onChange={event => setPassword(event.target.value)}
              required
              type="password"
              value={password}
            />
          </label>
          {status?.setup_required && (
            <p className="text-xs text-jarvis-muted">Use at least 12 characters. Only one local account can be created.</p>
          )}
          {error && <p role="alert" className="text-sm text-jarvis-error">{error}</p>}
          <button className="btn-primary w-full" disabled={busy || !status} type="submit">
            {busy ? 'Please wait…' : status?.setup_required ? 'Create account' : 'Sign in'}
          </button>
        </form>
      </main>
    );
  }

  return (
    <>
      <button
        aria-label="Lock JARVIS and sign out"
        className="fixed bottom-4 right-4 z-50 flex items-center gap-2 rounded border border-jarvis-border bg-jarvis-panel px-3 py-2 text-xs text-jarvis-muted shadow-lg hover:text-jarvis-text"
        disabled={busy}
        onClick={() => void logout()}
        type="button"
      >
        <LogOut size={14} /> Lock JARVIS
      </button>
      {children}
    </>
  );
}
