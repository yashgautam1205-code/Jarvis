import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { CalendarDays, ExternalLink, RefreshCw } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import API_BASE from '../services/apiBase';

interface GoogleStatus { connected: boolean; configured: boolean; missing: string[]; status: string; account_label?: string | null; }
interface CalendarEvent {
  id: string;
  summary: string;
  start?: { dateTime?: string; date?: string };
  end?: { dateTime?: string; date?: string };
  status?: string;
}

export default function CalendarPage() {
  const navigate = useNavigate();
  const [google, setGoogle] = useState<GoogleStatus | null>(null);
  const [events, setEvents] = useState<CalendarEvent[]>([]);
  const [checking, setChecking] = useState(true);
  const [loadingEvents, setLoadingEvents] = useState(false);
  const [loadedEvents, setLoadedEvents] = useState(false);
  const [error, setError] = useState('');

  const refreshStatus = async () => {
    setChecking(true);
    try {
      const response = await fetch(`${API_BASE}/integrations/google/status`);
      if (!response.ok) throw new Error(`Google connection status failed (HTTP ${response.status})`);
      setGoogle(await response.json() as GoogleStatus);
      setError('');
    } catch (requestError) {
      setGoogle(null);
      setError(requestError instanceof Error ? requestError.message : 'Google connection status is unavailable.');
    } finally {
      setChecking(false);
    }
  };

  useEffect(() => { void refreshStatus(); }, []);

  const loadEvents = async () => {
    if (!google?.connected) return;
    setLoadingEvents(true);
    setError('');
    try {
      const start = new Date();
      const end = new Date(start.getTime() + 14 * 24 * 60 * 60 * 1000);
      const query = new URLSearchParams({ time_min: start.toISOString(), time_max: end.toISOString(), max_results: '100' });
      const response = await fetch(`${API_BASE}/integrations/calendar/events?${query}`);
      const body = await response.json().catch(() => null) as { events?: CalendarEvent[]; detail?: string } | null;
      if (!response.ok) throw new Error(body?.detail || `Calendar request failed (HTTP ${response.status})`);
      setEvents(body?.events || []);
      setLoadedEvents(true);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Calendar events could not be loaded.');
    } finally {
      setLoadingEvents(false);
    }
  };

  const formatEventTime = (value?: string) => {
    if (!value) return 'Time not provided';
    const dateOnly = /^(\d{4})-(\d{2})-(\d{2})$/.exec(value);
    if (dateOnly) {
      const date = new Date(Number(dateOnly[1]), Number(dateOnly[2]) - 1, Number(dateOnly[3]));
      return date.toLocaleDateString(undefined, { weekday: 'short', month: 'short', day: 'numeric' });
    }
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value;
    return date.toLocaleString(undefined, { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
  };

  return (
    <WorkspaceLayout
      title="Calendar"
      description="Read upcoming Google Calendar events after you request a refresh."
      actions={<button type="button" className="workspace-action" onClick={() => void refreshStatus()}><RefreshCw size={14} /> Refresh status</button>}
    >
      <section className="calendar-connection-card">
        <span className="workspace-summary-icon is-blue"><CalendarDays size={18} /></span>
        <div className="calendar-connection-copy">
          <strong>{checking ? 'Checking Google Workspace…' : google?.connected ? 'Google Calendar connected' : google?.configured ? 'Google is configured' : 'Google setup required'}</strong>
          <p>{google?.connected
            ? `Connected account: ${google.account_label || 'Google account'}`
            : google?.missing?.length ? `Missing configuration: ${google.missing.join(', ')}` : 'Connect Google to read events from your primary calendar.'}</p>
        </div>
        {google?.connected ? (
          <button type="button" className="workspace-action" onClick={() => void loadEvents()} disabled={loadingEvents}>
            <RefreshCw size={14} />{loadingEvents ? 'Loading…' : 'Load next 14 days'}
          </button>
        ) : (
          <button type="button" className="workspace-action is-primary" onClick={() => navigate('/integrations')} disabled={checking || !google?.configured}>
            Open integrations <ExternalLink size={14} />
          </button>
        )}
      </section>

      {error && <p role="alert" className="workspace-error">{error}</p>}
      <section className="workspace-content-card calendar-events-card">
        <div className="workspace-section-heading"><div><h2>Upcoming events</h2><p>Calendar reads happen only when you select Load next 14 days.</p></div>{loadedEvents && <span>{events.length} events</span>}</div>
        {!google?.connected ? (
          <div className="workspace-empty">Connect Google in Integrations to view calendar events.</div>
        ) : !loadedEvents && !loadingEvents ? (
          <div className="workspace-empty">Calendar is connected. Select “Load next 14 days” to request events.</div>
        ) : loadingEvents ? (
          <div className="workspace-empty" role="status">Loading calendar events…</div>
        ) : events.length === 0 ? (
          <div className="workspace-empty">No upcoming events were returned for the next 14 days.</div>
        ) : (
          <div className="calendar-event-list">
            {events.map(event => (
              <article className="calendar-event" key={event.id}>
                <span className="calendar-event-date">{formatEventTime(event.start?.dateTime || event.start?.date)}</span>
                <div><h3>{event.summary || '(No title)'}</h3><p>{formatEventTime(event.end?.dateTime || event.end?.date)}{event.status ? ` · ${event.status}` : ''}</p></div>
              </article>
            ))}
          </div>
        )}
      </section>
      <p className="workspace-info-note">Event creation, updates, and cancellation remain behind the existing approval flow. This view is read-only.</p>
    </WorkspaceLayout>
  );
}
