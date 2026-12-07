import { useCallback, useEffect, useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import {
  Activity, ArrowRight, Bell, Brain, CalendarCheck2, CheckCircle2, ChevronDown,
  ClipboardList, Clock3, Compass, ListTodo, MessageCircle, Plug, Search,
  ShieldCheck, Sparkles, Workflow, Wrench,
} from 'lucide-react';
import TopBar from '../components/TopBar';
import Sidebar from '../components/Sidebar';
import AICore from '../components/AICore';
import ChatPanel from '../components/ChatPanel';
import SystemPanel from '../components/SystemPanel';
import CommandBar from '../components/CommandBar';
import TaskPanel from '../components/TaskPanel';
import ApprovalPanel from '../components/ApprovalPanel';
import ReminderNotificationCenter from '../components/ReminderNotificationCenter';
import DemoModeBanner from '../components/DemoModeBanner';
import AutomationPanel from '../components/AutomationPanel';
import PlanWorkspace from '../components/PlanWorkspace';
import { useChat } from '../hooks/useChat';
import { useSystemMetrics } from '../hooks/useSystemMetrics';
import { useSettings } from '../hooks/useSettings';
import API_BASE from '../services/apiBase';
import type { Task } from '../types';

interface ChiefDashboard {
  pending_approvals: Array<{ id: string; action_name: string; summary: string; category: number }>;
  upcoming_bills: Array<{ id: string; title: string; amount: number | null; currency: string; due_at: string | null; status: string }>;
  open_refunds: Array<{ id: string; merchant: string; order_id: string | null; amount: number | null; status: string }>;
  recent_plans: Array<{ id: string; status: string; request: string }>;
  recent_workflows: Array<{ id: string; name: string; enabled: boolean; trigger_type: string }>;
  upcoming_bookings: Array<{ id: string; provider: string; service: string; status: string; scheduled_at: string | null }>;
  upcoming_reminders: Array<{ id: string; title: string; remind_at: string; status: string }>;
  latest_briefing: { id: string; briefing_date: string; content: string } | null;
}

interface WorkflowRun {
  id: string;
  status: string;
  progress: number;
  error?: string | null;
  created_at: string;
  completed_at?: string | null;
  actions: Array<{
    action_index: number;
    action_name: string;
    status: string;
    attempt_count: number;
  }>;
}

interface ReminderSummary {
  id: string;
  title: string;
  remind_at: string;
  status: string;
}

type AssistantTab = 'chat' | 'plan' | 'automate' | 'research';

function localDateKey(date: Date): string {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

export default function Dashboard() {
  const navigate = useNavigate();
  const location = useLocation();
  const [chiefDashboard, setChiefDashboard] = useState<ChiefDashboard | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [activeTaskCount, setActiveTaskCount] = useState<number | null>(null);
  const [completedToday, setCompletedToday] = useState<number | null>(null);
  const [taskError, setTaskError] = useState('');
  const [tasksLoading, setTasksLoading] = useState(true);
  const [upcomingReminders, setUpcomingReminders] = useState<ReminderSummary[] | null>(null);
  const [assistantTab, setAssistantTab] = useState<AssistantTab>('chat');
  const [moreOpen, setMoreOpen] = useState(false);
  const [memoryCount, setMemoryCount] = useState<number | null>(null);
  const [currentTime, setCurrentTime] = useState(new Date());

  const routeState = location.state as { assistantPrompt?: string } | null;
  const assistantPrompt = routeState?.assistantPrompt;
  useEffect(() => {
    if (!assistantPrompt) return;
    setAssistantTab('chat');
    navigate(location.pathname, { replace: true, state: null });
  }, [assistantPrompt, location.pathname, navigate]);

  useEffect(() => {
    const timer = window.setInterval(() => setCurrentTime(new Date()), 60000);
    return () => window.clearInterval(timer);
  }, []);

  useEffect(() => {
    let active = true;
    const loadDashboard = async () => {
      try {
        const dashboardResponse = await fetch(`${API_BASE}/dashboard`);
        if (!dashboardResponse.ok) {
          throw new Error(`Dashboard data failed (HTTP ${dashboardResponse.status})`);
        }
        const data = await dashboardResponse.json() as ChiefDashboard;
        const workflowsResponse = await fetch(`${API_BASE}/workflows`);
        if (!workflowsResponse.ok) throw new Error(`Workflow list failed (HTTP ${workflowsResponse.status})`);
        const workflows = await workflowsResponse.json() as Array<{ id: string; name: string }>;
        const runGroups = await Promise.all(workflows.map(async workflow => {
          const response = await fetch(`${API_BASE}/workflows/${workflow.id}/runs`);
          if (!response.ok) throw new Error(`Workflow activity failed (HTTP ${response.status})`);
          return { workflow, runs: await response.json() as WorkflowRun[] };
        }));
        const activeStatuses = new Set([
          'pending', 'running', 'awaiting_approval', 'recovery_pending',
          'recovery_review_required', 'paused',
        ]);
        const allRuns = runGroups.flatMap(({ workflow, runs }) => runs.map(run => ({ workflow, run })));
        const activeTasks = allRuns
          .filter(({ run }) => activeStatuses.has(run.status))
          .map(({ workflow, run }) => ({
            id: run.id,
            name: workflow.name,
            status: run.status,
            progress: run.progress,
            createdAt: run.created_at,
            completedAt: run.completed_at ?? undefined,
            error: run.error ?? undefined,
            steps: run.actions.map(action => ({
              id: `${run.id}:${action.action_index}`,
              name: action.action_name,
              status: action.status,
              detail: `Attempts: ${action.attempt_count}`,
              timestamp: run.created_at,
            })),
          } satisfies Task));
        activeTasks.sort((a, b) => b.createdAt.localeCompare(a.createdAt));
        const today = localDateKey(new Date());
        const completedRunsToday = allRuns.filter(({ run }) =>
          run.status === 'completed' && run.completed_at && localDateKey(new Date(run.completed_at)) === today,
        ).length;
        if (active) {
          setChiefDashboard(data);
          setTasks(activeTasks.slice(0, 4));
          setActiveTaskCount(activeTasks.length);
          setCompletedToday(completedRunsToday);
          setTaskError('');
        }
      } catch (error) {
        if (active) {
          setChiefDashboard(null);
          setTasks([]);
          setActiveTaskCount(null);
          setCompletedToday(null);
          setTaskError(error instanceof Error ? error.message : 'Dashboard data could not be loaded');
        }
      } finally {
        if (active) setTasksLoading(false);
      }
    };
    void loadDashboard();
    const timer = window.setInterval(() => void loadDashboard(), 10000);
    return () => {
      active = false;
      window.clearInterval(timer);
    };
  }, []);

  useEffect(() => {
    let active = true;
    fetch(`${API_BASE}/memories`)
      .then(async response => {
        if (!response.ok) throw new Error('Memory count unavailable');
        return response.json() as Promise<unknown[]>;
      })
      .then(items => { if (active) setMemoryCount(items.length); })
      .catch(() => { if (active) setMemoryCount(null); });
    return () => { active = false; };
  }, []);

  const {
    messages, aiState, demoMode,
    streamMessage, stopGeneration, clearChat, setAiState,
  } = useChat();
  const { metrics, connected } = useSystemMetrics();
  const { settings } = useSettings();

  const handleTranscript = useCallback((text: string) => {
    streamMessage(text);
  }, [streamMessage]);

  const modelName = settings.active_provider === 'gemini'
    ? settings.gemini_active_model || settings.gemini_primary_model
    : settings.active_provider === 'ollama'
      ? settings.ollama_model
      : 'Unavailable';
  const providerName = settings.active_provider === 'unavailable'
    ? 'AI unavailable'
    : settings.active_provider;
  const modelLabel = modelName === 'Unavailable' ? 'AI unavailable' : `${providerName} · ${modelName}`;
  const responseMs = settings.active_provider === 'gemini' ? settings.gemini_last_response_ms : null;
  useEffect(() => {
    let active = true;
    const refreshReminders = async () => {
      try {
        const response = await fetch(`${API_BASE}/reminders`);
        if (!response.ok) throw new Error(`Reminder list failed (HTTP ${response.status})`);
        const reminders = await response.json() as ReminderSummary[];
        if (active) {
          setUpcomingReminders(reminders
            .filter(reminder => reminder.status === 'scheduled' && Date.parse(reminder.remind_at) > Date.now())
            .sort((left, right) => Date.parse(left.remind_at) - Date.parse(right.remind_at)));
        }
      } catch {
        if (active) setUpcomingReminders(null);
      }
    };
    void refreshReminders();
    const timer = window.setInterval(() => void refreshReminders(), 30000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);
  const greeting = currentTime.getHours() < 12 ? 'Good morning' : currentTime.getHours() < 18 ? 'Good afternoon' : 'Good evening';
  const dateLabel = currentTime.toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric' });

  const sendSuggestion = (prompt: string) => {
    setAssistantTab('chat');
    streamMessage(prompt);
  };

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-jarvis-bg">
      <TopBar connected={connected} aiAvailable={settings.ai_available} aiModel={modelLabel} responseMs={responseMs} />
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <Sidebar />
        <div className="dashboard-scene dashboard-scroll scrollbar-thin">
          <div className="dashboard-grid">
            <main className="dashboard-primary">
              {demoMode && !settings.ai_available && <DemoModeBanner />}

              <section className="dashboard-hero" aria-labelledby="dashboard-greeting">
                <div className="dashboard-orb"><AICore state={aiState} size={126} /></div>
                <div className="dashboard-greeting">
                  <h1 id="dashboard-greeting">{greeting}.</h1>
                  <p>I'm JARVIS. How can I help you today?</p>
                  <small>{dateLabel}</small>
                </div>
              </section>

              <section className="dashboard-stats" aria-label="Today at a glance">
                <StatCard
                  tone="blue"
                  icon={MessageCircle}
                  label="Active tasks"
                  value={tasksLoading ? '—' : activeTaskCount ?? '—'}
                  detail={tasksLoading ? 'Loading workflow activity' : 'Active workflow runs'}
                />
                <StatCard
                  tone="green"
                  icon={CheckCircle2}
                  label="Completed today"
                  value={tasksLoading ? '—' : completedToday ?? '—'}
                  detail="Workflow runs completed today"
                />
                <StatCard
                  tone="orange"
                  icon={Clock3}
                  label="Upcoming reminders"
                  value={upcomingReminders === null ? '—' : upcomingReminders.length}
                  detail={upcomingReminders?.[0]
                    ? `Next · ${new Date(upcomingReminders[0].remind_at).toLocaleTimeString(undefined, { hour: 'numeric', minute: '2-digit' })}`
                    : upcomingReminders === null ? 'Reminder data unavailable' : 'No scheduled reminders'}
                />
                <StatCard
                  tone="purple"
                  icon={ShieldCheck}
                  label="Pending approvals"
                  value={tasksLoading ? '—' : chiefDashboard?.pending_approvals.length ?? '—'}
                  detail="Exact actions requiring review"
                />
              </section>

              <section className="dashboard-assistant" aria-label="JARVIS assistant workspace">
                <div className="assistant-tabs" role="tablist" aria-label="Assistant workspace">
                  <AssistantTab active={assistantTab === 'chat'} icon={MessageCircle} label="Chat" onClick={() => setAssistantTab('chat')} />
                  <AssistantTab active={assistantTab === 'plan'} icon={ClipboardList} label="Plan" onClick={() => setAssistantTab('plan')} />
                  <AssistantTab active={assistantTab === 'automate'} icon={Workflow} label="Automate" onClick={() => setAssistantTab('automate')} />
                  <AssistantTab active={assistantTab === 'research'} icon={Compass} label="Research" onClick={() => setAssistantTab('research')} />
                  <div className="assistant-more-wrap">
                    <button type="button" className={`assistant-tab ${moreOpen ? 'is-active' : ''}`} onClick={() => setMoreOpen(value => !value)} aria-haspopup="menu" aria-expanded={moreOpen}>
                      More <ChevronDown size={14} />
                    </button>
                    {moreOpen && (
                      <div className="assistant-more-menu" role="menu">
                        <MoreItem icon={MessageCircle} label="Conversations" onClick={() => navigate('/conversations')} />
                        <MoreItem icon={Wrench} label="Registered tools" onClick={() => navigate('/tools')} />
                        <MoreItem icon={Plug} label="Integrations" onClick={() => navigate('/integrations')} />
                        <MoreItem icon={Activity} label="Operations and finance" onClick={() => navigate('/operations')} />
                        <MoreItem icon={CalendarCheck2} label="System diagnostics" onClick={() => navigate('/system')} />
                      </div>
                    )}
                  </div>
                </div>

                <div className="assistant-body">
                  {(assistantTab === 'chat' || assistantTab === 'research') && (
                    <div className="assistant-chat-body">
                      {assistantTab === 'research' && (
                        <p className="assistant-research-note">Ask a research question. JARVIS can show sources when its configured research tools return them.</p>
                      )}
                      <ChatPanel messages={messages} onClear={clearChat} />
                      {assistantTab === 'chat' && (
                        <div className="assistant-suggestions" aria-label="Suggested prompts">
                          <Suggestion icon={CalendarCheck2} label="Plan my day" onClick={() => sendSuggestion('Help me plan my day using my current tasks and reminders. Ask before any consequential action.')} />
                          <Suggestion icon={CheckCircle2} label="Check my tasks" onClick={() => sendSuggestion('Review my current tasks and workflow status using available JARVIS data.')} />
                          <Suggestion icon={Bell} label="Set a reminder" onClick={() => sendSuggestion('Help me create a reminder. Ask me for the date, time, timezone, and recurrence before saving it.')} />
                          <Suggestion icon={Search} label="Search the web" onClick={() => sendSuggestion('Search the web for current information about: ')} />
                        </div>
                      )}
                      <CommandBar
                        onSend={streamMessage}
                        onStop={stopGeneration}
                        onTranscript={handleTranscript}
                        setAiState={setAiState}
                        aiState={aiState}
                        initialPrompt={assistantPrompt}
                      />
                    </div>
                  )}
                  {assistantTab === 'plan' && <div className="assistant-feature-body"><PlanWorkspace /></div>}
                  {assistantTab === 'automate' && <div className="assistant-feature-body"><AutomationPanel /></div>}
                </div>

                <div className="assistant-mode-footer" aria-label="JARVIS capabilities">
                  <span className="mode-active"><Sparkles size={13} /> Provider-aware chat</span>
                  <span><ShieldCheck size={13} /> Approval-gated actions</span>
                  <span><Workflow size={13} /> Persistent workflows</span>
                </div>
              </section>

              <section className="dashboard-features" aria-label="JARVIS workspaces">
                <FeatureCard tone="purple" icon={ListTodo} title="Task management" description="Review active work and organize priorities." status={tasksLoading ? 'Loading' : `${activeTaskCount ?? '—'} active`} onClick={() => navigate('/tasks')} />
                <FeatureCard tone="green" icon={Workflow} title="Workflows" description="Run and recover multi-step automations." status={chiefDashboard ? `${chiefDashboard.recent_workflows.length} recent workflows` : 'View workflows'} onClick={() => navigate('/automation')} />
                <FeatureCard tone="blue" icon={Plug} title="Integrations" description="Connect Google, configure AI, and check payments." status={settings.ai_available ? 'AI provider ready' : 'Provider setup needed'} onClick={() => navigate('/integrations')} />
                <FeatureCard tone="violet" icon={Brain} title="Memory" description="Review information JARVIS has stored." status={memoryCount == null ? 'Saved context' : `${memoryCount} saved items`} onClick={() => navigate('/memory')} />
              </section>
            </main>

            <aside className="dashboard-rail" aria-label="Management overview">
              <SystemPanel
                connected={connected}
                aiAvailable={settings.ai_available}
                aiState={aiState}
                aiModel={modelName}
                provider={providerName}
                responseMs={responseMs}
                metrics={metrics}
              />
              <section className="dashboard-rail-card p-3.5" aria-label="Tasks and approvals">
                <div className="dashboard-side-heading mb-3">
                  <h2>Tasks &amp; approvals</h2>
                  <button type="button" onClick={() => navigate('/approvals')}>View all <ArrowRight size={12} className="inline" /></button>
                </div>
                <ApprovalPanel compact />
                <TaskPanel
                  tasks={tasks}
                  loading={tasksLoading}
                  error={taskError}
                  compact
                  onViewAll={() => navigate('/tasks')}
                  onViewOperations={() => navigate('/operations')}
                />
              </section>
              <div className="dashboard-rail-card p-3.5"><ReminderNotificationCenter compact /></div>
              <section className="dashboard-rail-card p-3.5">
                <div className="dashboard-side-heading mb-3">
                  <h2>Today’s operations</h2>
                  <button type="button" onClick={() => navigate('/operations')}>Open <ArrowRight size={12} className="inline" /></button>
                </div>
                {chiefDashboard ? (
                  <div className="dashboard-ops-grid">
                    <OpsCount label="Bills" count={chiefDashboard.upcoming_bills.length} />
                    <OpsCount label="Refunds" count={chiefDashboard.open_refunds.length} />
                    <OpsCount label="Bookings" count={chiefDashboard.upcoming_bookings.length} />
                  </div>
                ) : (
                  <p className="text-[11px] text-jarvis-muted">{tasksLoading ? 'Loading operations…' : taskError || 'Operations data unavailable.'}</p>
                )}
              </section>
            </aside>
          </div>
        </div>
      </div>

    </div>
  );
}

function StatCard({ tone, icon: Icon, label, value, detail }: {
  tone: 'blue' | 'green' | 'orange' | 'purple';
  icon: typeof MessageCircle;
  label: string;
  value: number | string;
  detail: string;
}) {
  return (
    <article className={`stat-card is-${tone}`}>
      <span className="stat-icon"><Icon size={19} strokeWidth={2.2} /></span>
      <div className="stat-copy"><span>{label}</span><strong>{value}</strong><small>{detail}</small></div>
    </article>
  );
}

function AssistantTab({ active, icon: Icon, label, onClick }: {
  active: boolean;
  icon: typeof MessageCircle;
  label: string;
  onClick: () => void;
}) {
  return (
    <button type="button" role="tab" aria-selected={active} className={`assistant-tab ${active ? 'is-active' : ''}`} onClick={onClick}>
      <Icon size={16} aria-hidden="true" />{label}
    </button>
  );
}

function Suggestion({ icon: Icon, label, onClick }: { icon: typeof MessageCircle; label: string; onClick: () => void }) {
  return <button type="button" className="assistant-suggestion" onClick={onClick}><Icon size={14} />{label}</button>;
}

function FeatureCard({ tone, icon: Icon, title, description, status, onClick }: {
  tone: 'purple' | 'green' | 'blue' | 'violet';
  icon: typeof MessageCircle;
  title: string;
  description: string;
  status: string;
  onClick: () => void;
}) {
  return (
    <button type="button" className={`dashboard-feature is-${tone}`} onClick={onClick}>
      <span className="feature-icon"><Icon size={18} /></span>
      <strong>{title}</strong>
      <p>{description}</p>
      <small>{status}<ArrowRight size={13} /></small>
    </button>
  );
}

function OpsCount({ label, count }: { label: string; count: number }) {
  return <div className="dashboard-ops-item"><span>{label}</span><strong>{count}</strong></div>;
}

function MoreItem({ icon: Icon, label, onClick }: { icon: typeof MessageCircle; label: string; onClick: () => void }) {
  return <button type="button" role="menuitem" onClick={onClick}><Icon size={15} />{label}</button>;
}
