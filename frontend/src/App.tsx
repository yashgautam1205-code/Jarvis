import { useEffect, useState } from 'react';
import { BrowserRouter, Routes, Route, useLocation, useNavigate } from 'react-router-dom';
import Dashboard from './pages/Dashboard';
import ConversationsPage from './pages/ConversationsPage';
import AutomationPage from './pages/AutomationPage';
import MemoryPage from './pages/MemoryPage';
import SystemMonitorPage from './pages/SystemMonitorPage';
import SettingsPage from './pages/SettingsPage';
import TasksPage from './pages/TasksPage';
import CalendarPage from './pages/CalendarPage';
import RemindersPage from './pages/RemindersPage';
import ApprovalsPage from './pages/ApprovalsPage';
import ToolsPage from './pages/ToolsPage';
import OperationsPage from './pages/OperationsPage';

export default function App() {
  const [automationStatus, setAutomationStatus] = useState<{
    state: 'idle' | 'running' | 'completed' | 'failed';
    command?: string;
    error?: string;
  }>({ state: 'idle' });

  useEffect(() => {
    const reportRendererReady = window.electronAPI?.reportRendererReady;
    if (!reportRendererReady) return;
    void reportRendererReady().then((result) => {
      if (result && !result.ready) {
        console.error('[JARVIS] Main process rejected renderer readiness:', result.error);
      }
    }).catch((requestError) => {
      console.error('[JARVIS] Could not report renderer readiness:', requestError);
    });
  }, []);

  return (
    <BrowserRouter>
      <BackendStatusNotice />
      <RendererAutomationBridge onStatus={setAutomationStatus} />
      {automationStatus.state !== 'idle' && (
        <div
          aria-live="polite"
          className={`fixed top-3 right-4 z-50 rounded border px-3 py-2 text-xs ${
            automationStatus.state === 'failed'
              ? 'border-jarvis-error/50 bg-jarvis-bg text-jarvis-error'
              : 'border-jarvis-cyan/40 bg-jarvis-bg text-jarvis-cyan'
          }`}
          role={automationStatus.state === 'failed' ? 'alert' : 'status'}
        >
          Renderer automation {automationStatus.state}
          {automationStatus.error ? `: ${automationStatus.error}` : ''}
        </div>
      )}
      <Routes>
        <Route path="/" element={<Dashboard />} />
        <Route path="/tasks" element={<TasksPage />} />
        <Route path="/calendar" element={<CalendarPage />} />
        <Route path="/reminders" element={<RemindersPage />} />
        <Route path="/approvals" element={<ApprovalsPage />} />
        <Route path="/tools" element={<ToolsPage />} />
        <Route path="/operations" element={<OperationsPage />} />
        <Route path="/integrations" element={<SettingsPage />} />
        <Route path="/conversations" element={<ConversationsPage />} />
        <Route path="/automation" element={<AutomationPage />} />
        <Route path="/memory" element={<MemoryPage />} />
        <Route path="/system" element={<SystemMonitorPage />} />
        <Route path="/settings" element={<SettingsPage />} />
      </Routes>
    </BrowserRouter>
  );
}

function RendererAutomationBridge({
  onStatus,
}: {
  onStatus: (status: {
    state: 'idle' | 'running' | 'completed' | 'failed';
    command?: string;
    error?: string;
  }) => void;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const [pendingNavigation, setPendingNavigation] = useState<{
    requestId: string;
    destination: string;
  } | null>(null);

  useEffect(() => {
    const api = window.electronAPI;
    if (!api?.onRendererAutomationRequest || !api.onRendererAutomationStatus) return;
    const removeRequestListener = api.onRendererAutomationRequest(request => {
      const routes: Record<string, string> = {
        'navigate-dashboard': '/',
        'navigate-automation': '/automation',
      };
      const destination = routes[request.command];
      if (!destination) {
        void api.acknowledgeRendererAutomation?.(request.requestId, false, 'Navigation is not allowlisted.');
        return;
      }
      try {
        navigate(destination);
        setPendingNavigation({ requestId: request.requestId, destination });
      } catch (error) {
        void api.acknowledgeRendererAutomation?.(
          request.requestId,
          false,
          error instanceof Error ? error.message : 'Navigation failed.',
        );
      }
    });
    const removeStatusListener = api.onRendererAutomationStatus(onStatus);
    void api.getRendererAutomationStatus?.().then(onStatus);
    return () => {
      removeRequestListener();
      removeStatusListener();
    };
  }, [navigate, onStatus]);

  useEffect(() => {
    if (!pendingNavigation || location.pathname !== pendingNavigation.destination) return;
    void window.electronAPI?.acknowledgeRendererAutomation?.(
      pendingNavigation.requestId,
      true,
    );
    setPendingNavigation(null);
  }, [location.pathname, pendingNavigation]);

  return null;
}

function BackendStatusNotice() {
  const [failure, setFailure] = useState<{ error: string; setup: string } | null>(null);

  useEffect(() => {
    const electronAPI = window.electronAPI;
    if (!electronAPI?.onBackendStatus) return;
    return electronAPI.onBackendStatus(status => {
      setFailure(status.state === 'error'
        ? {
          error: status.error || 'Backend startup failed.',
          setup: status.setup || 'Check the backend environment and restart JARVIS.',
        }
        : null);
    });
  }, []);

  if (!failure) return null;
  return (
    <div role="alert" className="fixed top-12 left-1/2 z-50 -translate-x-1/2 max-w-2xl rounded-lg border border-jarvis-error/50 bg-jarvis-bg p-4 text-sm text-jarvis-text shadow-xl">
      <p className="font-semibold text-jarvis-error">JARVIS backend did not start</p>
      <p className="mt-1">{failure.error}</p>
      <p className="mt-1 text-xs text-jarvis-muted">{failure.setup}</p>
    </div>
  );
}
