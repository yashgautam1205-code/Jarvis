import { useCallback, useEffect, useState } from 'react';
import TopBar from '../components/TopBar';
import Sidebar from '../components/Sidebar';
import AICore from '../components/AICore';
import ChatPanel from '../components/ChatPanel';
import SystemPanel from '../components/SystemPanel';
import CommandBar from '../components/CommandBar';
import TaskPanel from '../components/TaskPanel';
import ApprovalPanel from '../components/ApprovalPanel';
import PaymentPanel from '../components/PaymentPanel';
import ReminderNotificationCenter from '../components/ReminderNotificationCenter';
import GridBackground from '../components/GridBackground';
import ParticleField from '../components/ParticleField';
import DemoModeBanner from '../components/DemoModeBanner';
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

export default function Dashboard() {
  const [chiefDashboard, setChiefDashboard] = useState<ChiefDashboard | null>(null);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [taskError, setTaskError] = useState('');
  const [tasksLoading, setTasksLoading] = useState(true);
  useEffect(() => {
    let active = true;
    const loadDashboard = async () => {
      try {
        const dashboardResponse = await fetch(`${API_BASE}/dashboard`);
        if (!dashboardResponse.ok) {
          throw new Error(`Dashboard data failed (HTTP ${dashboardResponse.status})`);
        }
        const data = await dashboardResponse.json() as ChiefDashboard;
        const runGroups = await Promise.all(data.recent_workflows.map(async workflow => {
          const response = await fetch(`${API_BASE}/workflows/${workflow.id}/runs`);
          if (!response.ok) {
            throw new Error(`Workflow activity failed (HTTP ${response.status})`);
          }
          return {
            workflow,
            runs: await response.json() as WorkflowRun[],
          };
        }));
        const activeStatuses = new Set([
          'pending',
          'running',
          'awaiting_approval',
          'recovery_pending',
          'recovery_review_required',
          'paused',
        ]);
        const activeTasks = runGroups.flatMap(({ workflow, runs }) => runs
          .filter(run => activeStatuses.has(run.status))
          .map(run => ({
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
          } satisfies Task)));
        activeTasks.sort((a, b) => b.createdAt.localeCompare(a.createdAt));
        if (active) {
          setChiefDashboard(data);
          setTasks(activeTasks.slice(0, 10));
          setTaskError('');
        }
      } catch (error) {
        if (active) {
          setChiefDashboard(null);
          setTasks([]);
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
  const {
    messages, aiState, demoMode,
    sendMessage, streamMessage, stopGeneration, clearChat, setAiState,
  } = useChat();
  const { metrics, connected } = useSystemMetrics();
  const { settings } = useSettings();

  const handleTranscript = useCallback((text: string) => {
    streamMessage(text);
  }, [streamMessage]);

  const modelLabel = settings.active_provider === 'ollama'
    ? `Ollama (${settings.ollama_model})`
    : (demoMode ? 'Local AI setup needed' : settings.ai_model);

  return (
    <div className="flex flex-col h-screen bg-jarvis-bg overflow-hidden relative">
      <GridBackground />
      <ParticleField count={20} />

      {/* Top Bar */}
      <TopBar
        connected={connected}
        aiAvailable={settings.ai_available}
        aiModel={modelLabel}
      />

      {demoMode && !settings.ai_available && <DemoModeBanner />}

      <div className="flex flex-1 overflow-hidden relative z-10">
        {/* Sidebar */}
        <Sidebar />

        {/* Main Content */}
        <div className="flex-1 flex overflow-hidden">
          {/* Left: Chat */}
          <div className="flex-1 flex flex-col min-w-0">
            <div className="flex-1 flex overflow-hidden p-3 gap-3">
              {/* Center: AI Core + Chat */}
              <div className="flex-1 flex flex-col gap-3 min-w-0">
                {/* AI Core Visualization */}
                <div className="flex items-center justify-center py-4">
                  <AICore state={aiState} size={200} />
                </div>

                {/* Chat Panel */}
                <div className="flex-1 min-h-0">
                  <ChatPanel messages={messages} onClear={clearChat} />
                </div>
              </div>

              {/* Right Panels */}
              <div className="w-64 flex-shrink-0 flex flex-col gap-3 overflow-y-auto">
                <div className="flex-1">
                  <SystemPanel metrics={metrics} connected={connected} aiState={aiState} />
                </div>
                <div className="h-48">
                  <TaskPanel tasks={tasks} loading={tasksLoading} error={taskError} />
                </div>
                {chiefDashboard && (
                  <div className="glass-panel max-h-64 overflow-y-auto p-3 text-xs">
                    <p className="mb-2 font-medium text-jarvis-text">Chief of Staff</p>
                    <ApprovalPanel />
                    <PaymentPanel />
                    <div className="space-y-2 text-jarvis-muted">
                      <p>Bills: {chiefDashboard.upcoming_bills.length}</p>
                      <p>Open refunds: {chiefDashboard.open_refunds.length}</p>
                      <p>Plans: {chiefDashboard.recent_plans.length}</p>
                      <p>Workflows: {chiefDashboard.recent_workflows.length}</p>
                      <p>Bookings: {chiefDashboard.upcoming_bookings.length}</p>
                      <p>Reminders: {chiefDashboard.upcoming_reminders.length}</p>
                      {chiefDashboard.upcoming_bills.slice(0, 3).map(bill => (
                        <p key={bill.id} className="truncate text-jarvis-text">
                          {bill.title}{bill.amount != null ? ` · ${bill.currency} ${bill.amount.toFixed(2)}` : ''}
                        </p>
                      ))}
                    </div>
                  </div>
                )}
                <ReminderNotificationCenter />
              </div>
            </div>

            {/* Command Bar */}
            <CommandBar
              onSend={streamMessage}
              onStop={stopGeneration}
              onTranscript={handleTranscript}
              setAiState={setAiState}
              aiState={aiState}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
