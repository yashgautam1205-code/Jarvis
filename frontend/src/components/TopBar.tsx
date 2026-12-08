import { useEffect, useState, type CSSProperties } from 'react';
import { Minus, Square, X, Zap } from 'lucide-react';

interface TopBarProps {
  connected: boolean;
  aiAvailable: boolean;
  aiModel: string;
  responseMs?: number | null;
}

export default function TopBar({ connected, aiAvailable, aiModel, responseMs }: TopBarProps) {
  const [time, setTime] = useState(new Date());
  const isElectron = Boolean(window.electronAPI?.isElectron);

  useEffect(() => {
    const timer = window.setInterval(() => setTime(new Date()), 30000);
    return () => window.clearInterval(timer);
  }, []);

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
