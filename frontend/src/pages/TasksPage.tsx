import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, ListTodo, RefreshCw } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import TaskPanel from '../components/TaskPanel';
import API_BASE from '../services/apiBase';
import type { Task } from '../types';

interface Workflow { id: string; name: string; }
interface Run {
  id: string;
  status: string;
  progress: number;
  created_at: string;
  completed_at?: string | null;
  error?: string | null;
  actions: Array<{ action_index: number; action_name: string; status: string; attempt_count: number }>;
}

export default function TasksPage() {
  const navigate = useNavigate();
  const [tasks, setTasks] = useState<Task[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  useEffect(() => {
    let active = true;
    const load = async () => {
      try {
        const response = await fetch(`${API_BASE}/workflows`);
        if (!response.ok) throw new Error(`Tasks unavailable (HTTP ${response.status})`);
        const workflows = await response.json() as Workflow[];
        const groups = await Promise.all(workflows.map(async workflow => {
          const runsResponse = await fetch(`${API_BASE}/workflows/${workflow.id}/runs`);
          if (!runsResponse.ok) throw new Error(`Workflow activity failed (HTTP ${runsResponse.status})`);
          return { workflow, runs: await runsResponse.json() as Run[] };
        }));
        const activeStatuses = new Set([
          'pending', 'running', 'awaiting_approval', 'recovery_pending',
          'recovery_review_required', 'paused',
        ]);
        const visible = groups.flatMap(({ workflow, runs }) => runs.map(run => ({ workflow, run })))
          .filter(({ run }) => activeStatuses.has(run.status))
          .map(({ workflow, run }) => ({
            id: run.id,
            name: workflow.name,
            status: run.status,
            progress: run.progress,
            createdAt: run.created_at,
            completedAt: run.completed_at || undefined,
            error: run.error || undefined,
            steps: run.actions.map(action => ({
              id: `${run.id}:${action.action_index}`,
              name: action.action_name,
              status: action.status,
              detail: `Attempts: ${action.attempt_count}`,
              timestamp: run.created_at,
            })),
          } satisfies Task));
        visible.sort((left, right) => right.createdAt.localeCompare(left.createdAt));
        if (active) { setTasks(visible); setError(''); }
      } catch (loadError) {
        if (active) setError(loadError instanceof Error ? loadError.message : 'Task activity could not be loaded.');
      } finally {
        if (active) setLoading(false);
      }
    };
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => { active = false; window.clearInterval(timer); };
  }, []);

  return (
    <WorkspaceLayout
      title="Task management"
      description="Track persisted workflow runs, approvals, progress, and recovery state."
      actions={<button type="button" className="workspace-action" onClick={() => navigate('/automation')}><RefreshCw size={14} /> Workflows</button>}
    >
      <div className="workspace-summary-row">
        <div className="workspace-summary-card"><span className="workspace-summary-icon is-blue"><ListTodo size={17} /></span><div><small>Active runs</small><strong>{loading ? '—' : error ? '—' : tasks.length}</strong></div></div>
        <button type="button" className="workspace-summary-action" onClick={() => navigate('/', { state: { assistantPrompt: 'Help me create a task. Ask me what outcome I want and clarify any consequential actions before doing them.' } })}>
          Ask JARVIS to plan a task <ArrowRight size={15} />
        </button>
      </div>
      {error && <p role="alert" className="workspace-error">{error}</p>}
      <div className="workspace-content-card"><TaskPanel tasks={tasks} loading={loading} error={error} /></div>
      <div className="workspace-info-note">Completed and cancelled runs remain available under the matching workflow’s run history.</div>
    </WorkspaceLayout>
  );
}
