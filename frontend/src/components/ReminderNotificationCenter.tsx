import { useCallback, useEffect, useState } from 'react';
import { Bell, CalendarClock, Clock3 } from 'lucide-react';
import API_BASE from '../services/apiBase';
import PanelDialog from './PanelDialog';

type Channel = 'in_app' | 'desktop' | 'email';

interface Delivery {
  channel: Channel;
  status: string;
  attempt_count: number;
  last_error: string | null;
  approval_id: string | null;
  delivered_at: string | null;
}

interface ReminderNotification {
  id: string;
  reminder_id: string;
  title: string;
  details: string | null;
  priority: string;
  status: string;
  delivered_at: string;
  occurrence_number: number;
  missed_count: number;
  deliveries: Delivery[];
}

interface UpcomingReminder {
  id: string;
  title: string;
  remind_at: string;
  status: string;
  recurrence: string | null;
  weekdays: number[];
  interval_minutes: number | null;
  timezone: string;
  occurrence_count: number;
  max_occurrences: number | null;
}

interface Preferences {
  enabled_channels: Channel[];
  timezone: string;
  quiet_hours_start: string | null;
  quiet_hours_end: string | null;
  priority: 'low' | 'normal' | 'high';
  snooze_minutes: number;
  gmail_available: boolean;
}

const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

interface Props {
  compact?: boolean;
}

export default function ReminderNotificationCenter({ compact = false }: Props) {
  const [notifications, setNotifications] = useState<ReminderNotification[]>([]);
  const [upcoming, setUpcoming] = useState<UpcomingReminder[]>([]);
  const [preferences, setPreferences] = useState<Preferences | null>(null);
  const [trayEnabled, setTrayEnabled] = useState(false);
  const [error, setError] = useState('');
  const [showAll, setShowAll] = useState(false);
  const [unreadCount, setUnreadCount] = useState<number | null>(null);
  const [unreadCountCapped, setUnreadCountCapped] = useState(false);
  const [hasLoaded, setHasLoaded] = useState(false);
  const [desktopPermission, setDesktopPermission] = useState(
    typeof window !== 'undefined' && 'Notification' in window
      ? window.Notification.permission
      : 'unsupported',
  );
  const isElectron = Boolean(window.electronAPI?.isElectron);

  const loadNotifications = useCallback(async () => {
    try {
      const [notificationResponse, reminderResponse, preferenceResponse, unreadResponse] = await Promise.all([
        fetch(`${API_BASE}/notifications?limit=50`),
        fetch(`${API_BASE}/reminders`),
        fetch(`${API_BASE}/notification-preferences`),
        fetch(`${API_BASE}/notifications?unread_only=true&limit=100`),
      ]);
      if (
        !notificationResponse.ok
        || !reminderResponse.ok
        || !preferenceResponse.ok
        || !unreadResponse.ok
      ) {
        throw new Error('Reminder information could not be loaded.');
      }
      const [notificationData, reminderData, preferenceData, unreadData] = await Promise.all([
        notificationResponse.json() as Promise<ReminderNotification[]>,
        reminderResponse.json() as Promise<UpcomingReminder[]>,
        preferenceResponse.json() as Promise<Preferences>,
        unreadResponse.json() as Promise<ReminderNotification[]>,
      ]);
      if (
        !Array.isArray(notificationData)
        || !Array.isArray(reminderData)
        || !Array.isArray(unreadData)
      ) {
        throw new Error('Reminder information returned an invalid response.');
      }
      setNotifications(notificationData);
      setUpcoming(reminderData.filter(item => ['scheduled', 'due'].includes(item.status)));
      setPreferences(preferenceData);
      setUnreadCount(unreadData.length);
      setUnreadCountCapped(unreadData.length === 100);
      setHasLoaded(true);
      setError('');
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Reminder information could not be loaded.');
    }
  }, []);

  const deliverDesktopNotifications = useCallback(async () => {
    if (desktopPermission !== 'granted' || !('Notification' in window)) return;
    try {
      const response = await fetch(`${API_BASE}/notifications/desktop/claim`, { method: 'POST' });
      if (!response.ok) throw new Error(`Desktop delivery claim failed (HTTP ${response.status})`);
      const claimed = await response.json() as Array<{
        delivery_id: string;
        notification_id: string;
        title: string;
        priority: string;
      }>;
      for (const delivery of claimed) {
        const success = await new Promise<boolean>(resolve => {
          let settled = false;
          const finish = (shown: boolean) => {
            if (settled) return;
            settled = true;
            window.clearTimeout(timer);
            resolve(shown);
          };
          const timer = window.setTimeout(() => finish(false), 5000);
          try {
            const notification = new window.Notification(delivery.title, {
              body: 'A JARVIS reminder is due.',
              tag: delivery.notification_id,
              requireInteraction: delivery.priority === 'high',
            });
            notification.onshow = () => finish(true);
            notification.onerror = () => finish(false);
          } catch {
            finish(false);
          }
        });
        const ack = await fetch(`${API_BASE}/notifications/desktop/${delivery.delivery_id}/ack`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            success,
            error: success ? undefined : 'The operating system did not accept the notification',
          }),
        });
        if (!ack.ok) throw new Error(`Desktop delivery acknowledgement failed (HTTP ${ack.status})`);
      }
    } catch (deliveryError) {
      setError(deliveryError instanceof Error ? deliveryError.message : 'Desktop notifications could not be delivered.');
    }
  }, [desktopPermission]);

  useEffect(() => {
    void loadNotifications();
    void deliverDesktopNotifications();
    const timer = window.setInterval(() => {
      void loadNotifications();
      void deliverDesktopNotifications();
    }, 10000);
    if (window.electronAPI?.getTrayEnabled) {
      void window.electronAPI.getTrayEnabled().then(result => setTrayEnabled(result.enabled));
    }
    return () => window.clearInterval(timer);
  }, [deliverDesktopNotifications, loadNotifications]);

  const post = async (path: string, payload?: object) => {
    const response = await fetch(`${API_BASE}${path}`, {
      method: 'POST',
      headers: payload ? { 'Content-Type': 'application/json' } : undefined,
      body: payload ? JSON.stringify(payload) : undefined,
    });
    if (!response.ok) {
      const body = await response.json().catch(() => null) as { detail?: string } | null;
      throw new Error(body?.detail || `Reminder action failed (HTTP ${response.status})`);
    }
    await loadNotifications();
  };

  const updateNotification = async (path: string, payload?: object) => {
    try {
      await post(path, payload);
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : 'Reminder action failed.');
    }
  };

  const savePreferences = async (next: Preferences) => {
    try {
      const response = await fetch(`${API_BASE}/notification-preferences`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          enabled_channels: next.enabled_channels,
          timezone: next.timezone,
          quiet_hours_start: next.quiet_hours_start || null,
          quiet_hours_end: next.quiet_hours_end || null,
          priority: next.priority,
          snooze_minutes: next.snooze_minutes,
        }),
      });
      if (!response.ok) {
        const body = await response.json().catch(() => null) as { detail?: string } | null;
        throw new Error(body?.detail || `Preferences could not be saved (HTTP ${response.status})`);
      }
      const saved = await response.json() as Omit<Preferences, 'gmail_available'>;
      setPreferences({ ...saved, gmail_available: next.gmail_available });
      setError('');
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Preferences could not be saved.');
    }
  };

  const setChannel = (channel: Channel, enabled: boolean) => {
    if (!preferences) return;
    const enabled_channels = enabled
      ? [...new Set([...preferences.enabled_channels, channel])]
      : preferences.enabled_channels.filter(item => item !== channel);
    void savePreferences({ ...preferences, enabled_channels });
  };

  const setTray = async (enabled: boolean) => {
    if (!window.electronAPI?.setTrayEnabled) return;
    try {
      const result = await window.electronAPI.setTrayEnabled(enabled);
      setTrayEnabled(result.enabled);
      if (result.error) setError(result.error);
    } catch (trayError) {
      setError(trayError instanceof Error ? trayError.message : 'Tray preference could not be saved.');
    }
  };

  const enableDesktopAlerts = async () => {
    if (!('Notification' in window)) {
      setDesktopPermission('unsupported');
      return;
    }
    try {
      if (window.electronAPI?.authorizeDesktopNotifications) {
        const authorization = await window.electronAPI.authorizeDesktopNotifications();
        if (!authorization.accepted) {
          throw new Error(authorization.error || 'Desktop notifications were not authorized.');
        }
      }
      const permission = await window.Notification.requestPermission();
      setDesktopPermission(permission);
      if (permission === 'granted') void deliverDesktopNotifications();
    } catch (permissionError) {
      setError(permissionError instanceof Error ? permissionError.message : 'Desktop permission could not be requested.');
    }
  };

  const snooze = (notificationId: string) => {
    void updateNotification(`/notifications/${notificationId}/snooze`, {
      minutes: preferences?.snooze_minutes ?? 5,
    });
  };

  const sortedUpcoming = [...upcoming].sort(
    (left, right) => Date.parse(left.remind_at) - Date.parse(right.remind_at),
  );
  const now = Date.now();
  const overdueReminders = sortedUpcoming.filter(
    item => item.status === 'due' || Date.parse(item.remind_at) <= now,
  );
  const futureReminders = sortedUpcoming.filter(
    item => item.status !== 'due' && Date.parse(item.remind_at) > now,
  );
  const channelEnabled = (channel: Channel) => Boolean(
    preferences?.enabled_channels.includes(channel),
  );

  const fullCenter = (
    <section className="glass-panel p-3" aria-label="Reminder notifications">
      <div className="mb-2 flex items-center justify-between gap-2">
        <div>
          <p className="font-medium text-jarvis-text">Reminder center</p>
          <p className="text-[11px] text-jarvis-muted">{unreadCount} unread · {upcoming.length} upcoming</p>
        </div>
        {desktopPermission === 'default' && channelEnabled('desktop') && (
          <button
            type="button"
            className="rounded border border-jarvis-cyan/40 px-2 py-1 text-[10px] text-jarvis-cyan"
            onClick={() => void enableDesktopAlerts()}
          >
            Enable alerts
          </button>
        )}
        {desktopPermission === 'denied' && (
          <span className="text-[10px] text-jarvis-muted">Alerts blocked</span>
        )}
      </div>
      {error && <p role="alert" className="mb-2 text-[11px] text-red-300">{error}</p>}

      <details open className="mb-2">
        <summary className="cursor-pointer text-xs text-jarvis-cyan">Upcoming reminders</summary>
        <div className="mt-2 space-y-1">
          {sortedUpcoming.length === 0 && <p className="text-[11px] text-jarvis-muted">No upcoming reminders.</p>}
          {sortedUpcoming.map(item => (
            <div key={item.id} className="rounded border border-white/10 p-2 text-[11px]">
              <p className="truncate text-jarvis-text">{item.title}</p>
              <p className="text-jarvis-muted">
                {new Date(item.remind_at).toLocaleString(undefined, { timeZone: preferences?.timezone || 'UTC' })}
              </p>
              {item.recurrence && (
                <p className="text-jarvis-cyan">
                  {item.recurrence === 'weekly'
                    ? `Weekly · ${(item.weekdays || []).map(day => WEEKDAYS[day]).join(', ')}`
                    : item.recurrence === 'interval'
                      ? `Every ${item.interval_minutes} minutes`
                      : `${item.recurrence[0].toUpperCase()}${item.recurrence.slice(1)}`}
                  {' · '}occurrence {item.occurrence_count}{item.max_occurrences ? `/${item.max_occurrences}` : ''}
                </p>
              )}
            </div>
          ))}
        </div>
      </details>

      <details className="mb-2">
        <summary className="cursor-pointer text-xs text-jarvis-cyan">Notification preferences</summary>
        {preferences && (
          <div className="mt-2 space-y-2 text-[11px]">
            <label className="flex items-center gap-2 text-jarvis-text">
              <input type="checkbox" checked disabled /> In-app inbox (required)
            </label>
            <label className="flex items-center gap-2 text-jarvis-text">
              <input
                type="checkbox"
                checked={channelEnabled('desktop')}
                onChange={event => setChannel('desktop', event.target.checked)}
              />
              Desktop notifications
            </label>
            <label className="flex items-center gap-2 text-jarvis-text">
              <input
                type="checkbox"
                checked={channelEnabled('email')}
                disabled={!preferences.gmail_available}
                onChange={event => setChannel('email', event.target.checked)}
              />
              Gmail email (each message requires approval)
            </label>
            {!preferences.gmail_available && (
              <p className="text-jarvis-muted">Connect Gmail with send permission to enable email reminders.</p>
            )}
            {isElectron && (
              <label className="flex items-center gap-2 text-jarvis-text">
                <input type="checkbox" checked={trayEnabled} onChange={event => void setTray(event.target.checked)} />
                Keep JARVIS in the system tray when closing
              </label>
            )}
            <label className="block text-jarvis-muted">
              Time zone (IANA)
              <input
                className="mt-1 w-full rounded border border-white/10 bg-black/20 px-2 py-1 text-jarvis-text"
                value={preferences.timezone}
                maxLength={100}
                onChange={event => setPreferences({ ...preferences, timezone: event.target.value })}
                onBlur={() => void savePreferences(preferences)}
              />
            </label>
            <div className="grid grid-cols-2 gap-2">
              <label className="text-jarvis-muted">
                Quiet from
                <input
                  type="time"
                  className="mt-1 w-full rounded border border-white/10 bg-black/20 px-1 py-1 text-jarvis-text"
                  value={preferences.quiet_hours_start || ''}
                  onChange={event => setPreferences({ ...preferences, quiet_hours_start: event.target.value || null })}
                  onBlur={() => {
                    if (Boolean(preferences.quiet_hours_start) === Boolean(preferences.quiet_hours_end)) {
                      void savePreferences(preferences);
                    }
                  }}
                />
              </label>
              <label className="text-jarvis-muted">
                Quiet until
                <input
                  type="time"
                  className="mt-1 w-full rounded border border-white/10 bg-black/20 px-1 py-1 text-jarvis-text"
                  value={preferences.quiet_hours_end || ''}
                  onChange={event => setPreferences({ ...preferences, quiet_hours_end: event.target.value || null })}
                  onBlur={() => {
                    if (Boolean(preferences.quiet_hours_start) === Boolean(preferences.quiet_hours_end)) {
                      void savePreferences(preferences);
                    }
                  }}
                />
              </label>
            </div>
            <label className="block text-jarvis-muted">
              Priority
              <select
                className="mt-1 w-full rounded border border-white/10 bg-black/20 px-2 py-1 text-jarvis-text"
                value={preferences.priority}
                onChange={event => void savePreferences({
                  ...preferences,
                  priority: event.target.value as Preferences['priority'],
                })}
              >
                <option value="low">Low</option>
                <option value="normal">Normal</option>
                <option value="high">High</option>
              </select>
            </label>
            <label className="block text-jarvis-muted">
              Snooze minutes
              <input
                type="number"
                min={5}
                max={10080}
                className="mt-1 w-full rounded border border-white/10 bg-black/20 px-2 py-1 text-jarvis-text"
                value={preferences.snooze_minutes}
                onChange={event => setPreferences({ ...preferences, snooze_minutes: Number(event.target.value) })}
                onBlur={() => void savePreferences(preferences)}
              />
            </label>
          </div>
        )}
      </details>

      <details open>
        <summary className="cursor-pointer text-xs text-jarvis-cyan">Notification history</summary>
        <div className="mt-2 space-y-2">
          {notifications.length === 0 && (
            <p className="text-[11px] text-jarvis-muted">No notification history yet.</p>
          )}
          {notifications.map(item => (
            <article key={item.id} className="rounded border border-white/10 p-2">
              <div className="flex items-start justify-between gap-2">
                <p className="text-xs text-jarvis-text">{item.title}</p>
                <span className="text-[10px] text-jarvis-muted">{item.status} · {item.priority}</span>
              </div>
              {item.details && <p className="mt-1 text-[11px] text-jarvis-muted">{item.details}</p>}
              <p className="mt-1 text-[10px] text-jarvis-muted">
                {new Date(item.delivered_at).toLocaleString()} · occurrence {item.occurrence_number}
                {item.missed_count > 0 ? ` · ${item.missed_count} missed occurrence(s) coalesced` : ''}
              </p>
              <div className="mt-1 space-y-1">
                {item.deliveries.map(delivery => (
                  <div key={delivery.channel} className="flex items-center justify-between gap-2 text-[10px]">
                    <span className="text-jarvis-muted">{delivery.channel}: {delivery.status}</span>
                    {delivery.last_error && <span className="truncate text-red-300">{delivery.last_error}</span>}
                    {delivery.channel === 'desktop' && delivery.status === 'failed' && (
                      <button
                        type="button"
                        className="text-jarvis-cyan"
                        onClick={() => void updateNotification(`/notifications/${item.id}/retry-desktop`)}
                      >
                        Retry
                      </button>
                    )}
                    {delivery.channel === 'email' && delivery.status === 'failed' && (
                      <button
                        type="button"
                        className="text-jarvis-cyan"
                        onClick={() => void updateNotification(`/notifications/${item.id}/retry-email`)}
                      >
                        Request retry approval
                      </button>
                    )}
                  </div>
                ))}
              </div>
              <div className="mt-2 flex flex-wrap gap-2 text-[10px]">
                {item.status === 'unread' && (
                  <button
                    type="button"
                    className="text-jarvis-cyan"
                    onClick={() => void updateNotification(`/notifications/${item.id}/read`)}
                  >
                    Mark read
                  </button>
                )}
                {['unread', 'read'].includes(item.status) && (
                  <>
                    <button type="button" className="text-jarvis-cyan" onClick={() => snooze(item.id)}>
                      Snooze {preferences?.snooze_minutes ?? 5} min
                    </button>
                    <button
                      type="button"
                      className="text-jarvis-cyan"
                      onClick={() => void updateNotification(`/reminders/${item.reminder_id}/complete`)}
                    >
                      Complete
                    </button>
                  </>
                )}
              </div>
            </article>
          ))}
        </div>
      </details>
    </section>
  );

  if (!compact) return fullCenter;

  return (
    <>
      <section aria-label="Reminders" className="glass-panel p-3">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2">
            <Bell size={15} className="text-jarvis-cyan" />
            <h2 className="text-xs font-mono tracking-wider text-jarvis-muted">REMINDERS</h2>
          </div>
          {desktopPermission === 'default' && channelEnabled('desktop') && (
            <button
              type="button"
              onClick={() => void enableDesktopAlerts()}
              className="text-[10px] text-jarvis-cyan transition-colors hover:text-jarvis-text"
            >
              Enable alerts
            </button>
          )}
          {desktopPermission === 'denied' && (
            <span className="text-[10px] text-jarvis-muted">Alerts blocked</span>
          )}
        </div>
        <div className="mt-2 flex flex-wrap gap-1.5 text-[10px]">
          <span className="rounded-full border border-jarvis-cyan/20 bg-jarvis-cyan/[0.05] px-2 py-0.5 text-jarvis-text">
            <span className="font-semibold tabular-nums">
              {unreadCount === null ? '—' : `${unreadCount}${unreadCountCapped ? '+' : ''}`}
            </span> unread
          </span>
          <span className="rounded-full border border-jarvis-border bg-white/[0.02] px-2 py-0.5 text-jarvis-muted">
            <span className="font-semibold tabular-nums text-jarvis-text">
              {hasLoaded ? futureReminders.length : '—'}
            </span> upcoming
          </span>
          {overdueReminders.length > 0 && (
            <span className="rounded-full border border-jarvis-warning/20 bg-jarvis-warning/[0.06] px-2 py-0.5 text-jarvis-warning">
              <span className="font-semibold tabular-nums">{overdueReminders.length}</span> overdue
            </span>
          )}
        </div>
        {error && <p role="alert" className="mt-2 text-[11px] text-jarvis-error">{error}</p>}
        <div className="mt-2 space-y-1.5">
          {hasLoaded && overdueReminders.slice(0, 1).map(item => (
            <ReminderPreview
              key={item.id}
              item={item}
              timezone={preferences?.timezone || 'UTC'}
              overdue
            />
          ))}
          {!hasLoaded && !error && (
            <p role="status" className="py-1 text-xs text-jarvis-muted">Loading reminders…</p>
          )}
          {error && !hasLoaded && (
            <p className="py-1 text-xs text-jarvis-muted">Reminder data is unavailable.</p>
          )}
          {hasLoaded && futureReminders.length === 0 && overdueReminders.length === 0 && (
            <p className="flex items-center gap-2 py-1 text-xs text-jarvis-muted">
              <CalendarClock size={14} />
              No upcoming reminders
            </p>
          )}
          {hasLoaded && futureReminders.slice(0, 2).map(item => (
            <ReminderPreview
              key={item.id}
              item={item}
              timezone={preferences?.timezone || 'UTC'}
              overdue={false}
            />
          ))}
        </div>
        <button
          type="button"
          onClick={() => setShowAll(true)}
          className="mt-2 flex w-full items-center justify-between border-t border-jarvis-border pt-2 text-xs text-jarvis-cyan transition-colors hover:text-jarvis-text"
        >
          View all reminders
          <span aria-hidden="true">→</span>
        </button>
      </section>
      {showAll && (
        <PanelDialog title="Reminder center" onClose={() => setShowAll(false)}>
          {fullCenter}
        </PanelDialog>
      )}
    </>
  );
}

function ReminderPreview({
  item,
  timezone,
  overdue,
}: {
  item: UpcomingReminder;
  timezone: string;
  overdue: boolean;
}) {
  const remindAt = new Date(item.remind_at);
  const formattedDate = Number.isNaN(remindAt.getTime())
    ? 'Time unavailable'
    : remindAt.toLocaleString(undefined, {
      weekday: 'short',
      hour: 'numeric',
      minute: '2-digit',
      timeZone: timezone,
    });

  return (
    <div className={`flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 ${
      overdue
        ? 'border-jarvis-warning/25 bg-jarvis-warning/[0.05]'
        : 'border-jarvis-border/70 bg-white/[0.02]'
    }`}>
      <div className="flex min-w-0 items-center gap-2">
        <Clock3 size={12} className={overdue ? 'shrink-0 text-jarvis-warning' : 'shrink-0 text-jarvis-cyan/70'} />
        <p title={item.title} className="truncate text-[11px] text-jarvis-text">{item.title}</p>
      </div>
      {overdue && (
        <span className="shrink-0 rounded-full bg-jarvis-warning/10 px-1.5 py-0.5 text-[9px] font-medium text-jarvis-warning">
          Overdue
        </span>
      )}
      {!overdue && (
        <time className="shrink-0 text-[9px] text-jarvis-muted">
          {formattedDate}
        </time>
      )}
    </div>
  );
}
