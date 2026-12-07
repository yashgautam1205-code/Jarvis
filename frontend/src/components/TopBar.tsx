import { useEffect, useState, type CSSProperties } from 'react';
import { useNavigate } from 'react-router-dom';
import { ChevronDown, LogOut, Minus, Settings, Square, UserRound, X, Zap } from 'lucide-react';
import API_BASE from '../services/apiBase';

interface TopBarProps {
  connected: boolean;
  aiAvailable: boolean;
  aiModel: string;
  responseMs?: number | null;
}

export default function TopBar({ connected, aiAvailable, aiModel, responseMs }: TopBarProps) {
  const [time, setTime] = useState(new Date());
  const [username, setUsername] = useState('');
  const [accountOpen, setAccountOpen] = useState(false);
  const [logoutError, setLogoutError] = useState('');
  const navigate = useNavigate();
  const isElectron = Boolean(window.electronAPI?.isElectron);

  useEffect(() => {
    const timer = window.setInterval(() => setTime(new Date()), 30000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    let active = true;
    fetch(`${API_BASE}/auth/status`)
      .then(async response => {
        if (!response.ok) throw new Error('Account status unavailable');
        return response.json() as Promise<{ username?: string | null }>;
      })
      .then(data => { if (active) setUsername(data.username || ''); })
      .catch(() => { if (active) setUsername(''); });
    return () => { active = false; };
  }, []);

  const logout = async () => {
    setLogoutError('');
    try {
      const response = await fetch(`${API_BASE}/auth/logout`, { method: 'POST' });
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { detail?: string } | null;
        throw new Error(body?.detail || `Sign out failed (HTTP ${response.status})`);
      }
      window.location.reload();
    } catch (error) {
      setLogoutError(error instanceof Error ? error.message : 'Sign out failed.');
    }
  };

  const title = username || 'Account';
  const initials = username.trim().slice(0, 1).toLocaleUpperCase() || <UserRound size={15} />;

  return (
    <header className="app-topbar" style={{ WebkitAppRegion: 'drag' } as CSSProperties}>
      <div className="topbar-left" style={{ WebkitAppRegion: 'no-drag' } as CSSProperties}>
        <div className={`topbar-health-dot ${connected ? 'is-online' : 'is-offline'}`} />
        <span className="topbar-health-label">{connected ? 'Backend connected' : 'Backend offline'}</span>
        <span className="topbar-divider" />
        <span className={`topbar-model ${aiAvailable ? 'is-ready' : 'is-unavailable'}`}>
          <Zap size={14} fill="currentColor" aria-hidden="true" />
          <span>{aiModel}</span>
        </span>
        {typeof responseMs === 'number' && Number.isFinite(responseMs) && (
          <>
            <span className="topbar-divider topbar-response-divider" />
            <span className="topbar-response">{responseMs} ms</span>
          </>
        )}
      </div>

      <div className="topbar-right" style={{ WebkitAppRegion: 'no-drag' } as CSSProperties}>
        <time className="topbar-clock" dateTime={time.toISOString()}>
          {time.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' })}
          <span>{time.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })}</span>
        </time>
        <div className="topbar-account-wrap">
          <button
            type="button"
            className={`topbar-account ${accountOpen ? 'is-open' : ''}`}
            onClick={() => setAccountOpen(value => !value)}
            aria-haspopup="menu"
            aria-expanded={accountOpen}
          >
            <span className="topbar-avatar">{initials}</span>
            <span className="topbar-account-copy">
              <small>Signed in</small>
              <strong>{title}</strong>
            </span>
            <ChevronDown size={14} aria-hidden="true" />
          </button>
          {accountOpen && (
            <div className="topbar-account-menu" role="menu">
              <p className="topbar-menu-identity">{username ? `Signed in as ${username}` : 'Local JARVIS account'}</p>
              <button type="button" role="menuitem" onClick={() => { setAccountOpen(false); navigate('/settings'); }}>
                <Settings size={15} /> Account settings
              </button>
              <button type="button" role="menuitem" onClick={() => void logout()}>
                <LogOut size={15} /> Sign out
              </button>
              {logoutError && <p role="alert" className="topbar-menu-error">{logoutError}</p>}
            </div>
          )}
        </div>
        {isElectron && (
          <div className="topbar-window-controls" aria-label="Window controls">
            <button type="button" aria-label="Minimize window" onClick={() => window.electronAPI?.minimizeWindow?.()}><Minus size={13} /></button>
            <button type="button" aria-label="Maximize window" onClick={() => window.electronAPI?.maximizeWindow?.()}><Square size={11} /></button>
            <button type="button" aria-label="Close window" className="close-window" onClick={() => window.electronAPI?.closeWindow?.()}><X size={13} /></button>
          </div>
        )}
      </div>
    </header>
  );
}
