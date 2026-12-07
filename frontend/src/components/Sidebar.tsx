import { useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  Activity, Bell, Brain, CalendarDays, CheckSquare2, Home,
  PanelLeftClose, PanelLeftOpen, Plug, Settings, ShieldCheck, Wrench,
} from 'lucide-react';
import API_BASE from '../services/apiBase';

const navItems = [
  { label: 'Home', path: '/', icon: Home },
  { label: 'Tasks', path: '/tasks', icon: CheckSquare2 },
  { label: 'Calendar', path: '/calendar', icon: CalendarDays },
  { label: 'Reminders', path: '/reminders', icon: Bell },
  { label: 'Approvals', path: '/approvals', icon: ShieldCheck },
  { label: 'Memory', path: '/memory', icon: Brain },
  { label: 'Tools', path: '/tools', icon: Wrench },
  { label: 'Integrations', path: '/integrations', icon: Plug },
  { label: 'Settings', path: '/settings', icon: Settings },
];

interface SidebarStatus {
  online: boolean | null;
  version: string;
  provider: string;
  model: string;
  approvals: number | null;
  reminders: number | null;
}

export default function Sidebar() {
  const [collapsed, setCollapsed] = useState(() => {
    try {
      return window.localStorage.getItem('jarvis.sidebar.collapsed') === 'true';
    } catch {
      return false;
    }
  });
  const [status, setStatus] = useState<SidebarStatus>({
    online: null, version: '', provider: 'AI provider', model: '', approvals: null, reminders: null,
  });
  const location = useLocation();
  const navigate = useNavigate();

  useEffect(() => {
    let active = true;
    const refresh = async () => {
      const [health, settings, approvals, reminders] = await Promise.allSettled([
        fetch(`${API_BASE}/health`).then(async response => {
          if (!response.ok) throw new Error('Health check unavailable');
          return response.json() as Promise<{ status?: string; version?: string }>;
        }),
        fetch(`${API_BASE}/settings`).then(async response => {
          if (!response.ok) throw new Error('Settings unavailable');
          return response.json() as Promise<{ active_provider?: string; gemini_active_model?: string; ai_model?: string }>;
        }),
        fetch(`${API_BASE}/approvals`).then(async response => {
          if (!response.ok) throw new Error('Approvals unavailable');
          return response.json() as Promise<Array<{ status: string }>>;
        }),
        fetch(`${API_BASE}/notifications?unread_only=true&limit=100`).then(async response => {
          if (!response.ok) throw new Error('Reminders unavailable');
          return response.json() as Promise<unknown[]>;
        }),
      ]);
      if (!active) return;
      const providerData = settings.status === 'fulfilled' ? settings.value : null;
      setStatus({
        online: health.status === 'fulfilled' ? health.value.status === 'online' : false,
        version: health.status === 'fulfilled' ? health.value.version || '' : '',
        provider: providerData?.active_provider || 'AI provider',
        model: providerData?.gemini_active_model || providerData?.ai_model || '',
        approvals: approvals.status === 'fulfilled'
          ? approvals.value.filter(item => item.status === 'pending').length
          : null,
        reminders: reminders.status === 'fulfilled' ? reminders.value.length : null,
      });
    };
    void refresh();
    const interval = window.setInterval(() => void refresh(), 30000);
    return () => {
      active = false;
      window.clearInterval(interval);
    };
  }, []);

  const toggleCollapsed = () => {
    setCollapsed(value => {
      const next = !value;
      try {
        window.localStorage.setItem('jarvis.sidebar.collapsed', String(next));
      } catch {
        // Persisting the preference is optional in restricted browser contexts.
      }
      return next;
    });
  };

  return (
    <aside className={`app-sidebar ${collapsed ? 'is-collapsed' : ''}`} aria-label="Main navigation">
      <button type="button" className="sidebar-brand" onClick={() => navigate('/')} aria-label="JARVIS home">
        <img src="/icon.png" alt="" className="sidebar-brand-mark" />
        <span className="sidebar-brand-copy">
          <span className="sidebar-brand-name">JARVIS</span>
          <span className="sidebar-brand-caption">Personal AI Chief of Staff</span>
        </span>
      </button>

      <nav className="sidebar-navigation" aria-label="Workspace">
        {navItems.map(({ label, path, icon: Icon }) => {
          const active = path === '/'
            ? location.pathname === '/'
            : location.pathname === path || location.pathname.startsWith(`${path}/`);
          const badge = path === '/approvals' ? status.approvals : path === '/reminders' ? status.reminders : null;
          return (
            <button
              key={path}
              type="button"
              className={`sidebar-link ${active ? 'is-active' : ''}`}
              onClick={() => navigate(path)}
              aria-current={active ? 'page' : undefined}
              aria-label={label}
              title={collapsed ? label : undefined}
            >
              <Icon size={18} strokeWidth={1.8} aria-hidden="true" />
              <span className="sidebar-label">{label}</span>
              {badge != null && badge > 0 && (
                <span className={`sidebar-badge ${path === '/approvals' ? 'is-urgent' : ''}`} aria-label={`${badge} ${label.toLowerCase()}`}>
                  {badge > 99 ? '99+' : badge}
                </span>
              )}
              {active && <span className="sidebar-active-indicator" aria-hidden="true" />}
            </button>
          );
        })}
      </nav>

      <div className="sidebar-status">
        <div className={`sidebar-status-orb ${status.online ? 'is-online' : status.online === false ? 'is-offline' : ''}`} aria-hidden="true" />
        <div className="sidebar-status-copy">
          <span className="sidebar-status-title">
            {status.online === null ? 'Connecting…' : status.online ? 'System online' : 'Backend unavailable'}
          </span>
          <span className="sidebar-status-detail">
            {status.online === false ? 'Check backend connection' : status.model || 'Checking AI provider'}
          </span>
        </div>
      </div>

      <div className="sidebar-provider">
        <Activity size={17} aria-hidden="true" />
        <div className="sidebar-provider-copy">
          <span>Active provider</span>
          <strong>{status.provider}</strong>
        </div>
      </div>

      <button
        type="button"
        className="sidebar-collapse"
        onClick={toggleCollapsed}
        aria-label={collapsed ? 'Expand navigation' : 'Collapse navigation'}
        title={collapsed ? 'Expand navigation' : 'Collapse navigation'}
      >
        {collapsed ? <PanelLeftOpen size={17} /> : <><PanelLeftClose size={17} /><span>Collapse sidebar</span></>}
        {collapsed && <span className="sr-only">Expand sidebar</span>}
      </button>
      <span className="sidebar-version">JARVIS{status.version ? ` v${status.version}` : ''}</span>
    </aside>
  );
}
