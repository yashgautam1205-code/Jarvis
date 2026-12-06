import { useCallback, useEffect, useState } from 'react';
import { Zap, Plus, Play, Pause, Trash2, X, RotateCw, Check } from 'lucide-react';
import API_BASE from '../services/apiBase';

interface Workflow {
  id: string;
  name: string;
  description: string;
  trigger_type: string;
  enabled: boolean;
}

interface WorkflowRun {
  id: string;
  status: string;
  progress: number;
  error?: string | null;
  actions: Array<{ action_name: string; status: string; attempt_count: number }>;
}

export default function AutomationPanel() {
  const [workflows, setWorkflows] = useState<Workflow[]>([]);
  const [runs, setRuns] = useState<Record<string, WorkflowRun[]>>({});
  const [name, setName] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const response = await fetch(`${API_BASE}/workflows`);
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const loaded = await response.json() as Workflow[];
      const runEntries = await Promise.all(loaded.map(async workflow => {
        const runResponse = await fetch(`${API_BASE}/workflows/${workflow.id}/runs`);
        if (!runResponse.ok) throw new Error(`Workflow run history failed (HTTP ${runResponse.status})`);
        return [workflow.id, await runResponse.json() as WorkflowRun[]] as const;
      }));
      setWorkflows(loaded);
      setRuns(Object.fromEntries(runEntries));
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not load workflows');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 5000);
    return () => window.clearInterval(timer);
  }, [load]);

  const createWorkflow = async () => {
    if (!name.trim()) return;
    const response = await fetch(`${API_BASE}/workflows`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: name.trim(),
        description: 'User-created automation',
        trigger_type: 'manual',
        trigger_config: {},
        actions: [{ name: 'get_time', parameters: {} }],
        enabled: true,
      }),
    });
    if (!response.ok) {
      setError(`Could not create workflow (HTTP ${response.status})`);
      return;
    }
    setName('');
    await load();
  };

  const runWorkflow = async (id: string) => {
    const response = await fetch(`${API_BASE}/workflows/${id}/run`, { method: 'POST' });
    if (!response.ok) {
      setError(`Could not run workflow (HTTP ${response.status})`);
      return;
    }
    await load();
  };

  const cancelWorkflow = async (id: string) => {
    const response = await fetch(`${API_BASE}/workflows/${id}/cancel`, { method: 'POST' });
    if (!response.ok) {
      setError(`Could not cancel workflow (HTTP ${response.status})`);
      return;
    }
    await load();
  };

  const controlRun = async (workflowId: string, runId: string, action: 'pause' | 'resume') => {
    const response = await fetch(
      `${API_BASE}/workflows/${workflowId}/runs/${runId}/${action}`,
      { method: 'POST' },
    );
    if (!response.ok) {
      setError(`Could not ${action} workflow run (HTTP ${response.status})`);
      return;
    }
    await load();
  };

  const recoverRun = async (
    workflowId: string,
    runId: string,
    resolution: 'retry' | 'mark_completed' | 'cancel',
  ) => {
    const confirmNotExecuted = resolution === 'retry'
      && window.confirm('Retry only if you verified that the external action did not execute. Continue?');
    if (resolution === 'retry' && !confirmNotExecuted) return;
    const evidence = window.prompt(
      resolution === 'retry'
        ? 'Describe how you verified the action did not execute:'
        : resolution === 'mark_completed'
          ? 'Describe the provider evidence confirming completion:'
          : 'Describe why this run is being cancelled:',
    );
    if (!evidence || evidence.trim().length < 8) return;
    const response = await fetch(`${API_BASE}/workflows/${workflowId}/runs/${runId}/recover`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ resolution, evidence: evidence.trim(), confirm_not_executed: confirmNotExecuted }),
    });
    if (!response.ok) {
      setError(`Could not recover workflow run (HTTP ${response.status})`);
      return;
    }
    await load();
  };

  const deleteWorkflow = async (id: string) => {
    const response = await fetch(`${API_BASE}/workflows/${id}`, { method: 'DELETE' });
    if (!response.ok) {
      setError(`Could not delete workflow (HTTP ${response.status})`);
      return;
    }
    await load();
  };

  return (
    <div className="space-y-4">
      <div className="glass-panel p-4">
        <div className="flex gap-2">
          <input
            value={name}
            onChange={event => setName(event.target.value)}
            placeholder="Workflow name"
            className="flex-1 rounded border border-jarvis-border bg-jarvis-bg px-3 py-2 text-sm text-jarvis-text"
          />
          <button onClick={createWorkflow} className="flex items-center gap-2 rounded bg-jarvis-cyan/15 px-3 py-2 text-sm text-jarvis-cyan">
            <Plus size={16} /> Create
          </button>
        </div>
      </div>
      {error && <div role="alert" className="glass-panel p-3 text-sm text-jarvis-error">{error}</div>}
      {loading ? (
        <div className="glass-panel p-6 text-sm text-jarvis-muted">Loading workflows...</div>
      ) : workflows.length === 0 ? (
        <div className="glass-panel p-6 text-center">
          <Zap size={28} className="mx-auto mb-3 text-jarvis-cyan/30" />
          <p className="text-sm text-jarvis-muted">No workflows created.</p>
        </div>
      ) : (
        workflows.map(workflow => (
          <div key={workflow.id} className="glass-panel p-4 flex items-center justify-between">
            <div>
              <h3 className="text-sm font-medium text-jarvis-text">{workflow.name}</h3>
              <p className="text-xs text-jarvis-muted">{workflow.trigger_type} · {workflow.enabled ? 'enabled' : 'disabled'}</p>
              {(runs[workflow.id] || []).slice(0, 3).map(run => (
                <div key={run.id} className="mt-2 text-xs text-jarvis-muted">
                  <p>Run: {run.status} · {run.progress}%</p>
                  {run.error && <p role="alert" className="text-jarvis-error">{run.error}</p>}
                  {['pending', 'running', 'awaiting_approval', 'recovery_pending'].includes(run.status) && (
                    <button
                      onClick={() => void controlRun(workflow.id, run.id, 'pause')}
                      className="mt-1 flex items-center gap-1 text-jarvis-cyan"
                      type="button"
                      aria-label={`Pause ${workflow.name} run`}
                    >
                      <Pause size={13} /> Pause
                      {run.status === 'running' ? ' after current action' : ''}
                    </button>
                  )}
                  {run.status === 'paused' && (
                    <button
                      onClick={() => void controlRun(workflow.id, run.id, 'resume')}
                      className="mt-1 flex items-center gap-1 text-jarvis-cyan"
                      type="button"
                      aria-label={`Resume ${workflow.name} run`}
                    >
                      <Play size={13} /> Resume
                    </button>
                  )}
                  {run.status === 'recovery_review_required' && (
                    <div className="mt-1 flex gap-2">
                      <button
                        onClick={() => void recoverRun(workflow.id, run.id, 'retry')}
                        className="flex items-center gap-1 text-jarvis-cyan"
                        type="button"
                      >
                        <RotateCw size={13} /> Verify &amp; retry
                      </button>
                      <button
                        onClick={() => void recoverRun(workflow.id, run.id, 'mark_completed')}
                        className="flex items-center gap-1 text-jarvis-cyan"
                        type="button"
                      >
                        <Check size={13} /> Verify complete
                      </button>
                      <button
                        onClick={() => void recoverRun(workflow.id, run.id, 'cancel')}
                        className="flex items-center gap-1 text-jarvis-error"
                        type="button"
                      >
                        <X size={13} /> Cancel run
                      </button>
                    </div>
                  )}
                  {run.actions.map((action, index) => (
                    <p key={`${run.id}-${index}`} className="ml-2">
                      {action.action_name}: {action.status} · attempts {action.attempt_count}
                    </p>
                  ))}
                </div>
              ))}
            </div>
            <div className="flex gap-2">
              <button onClick={() => void runWorkflow(workflow.id)} title="Run workflow" className="p-2 text-jarvis-cyan">
                <Play size={16} />
              </button>
              {workflow.enabled && (
                <button onClick={() => void cancelWorkflow(workflow.id)} title="Cancel workflow" className="p-2 text-jarvis-error">
                  <X size={16} />
                </button>
              )}
              <button onClick={() => void deleteWorkflow(workflow.id)} title="Delete workflow" className="p-2 text-jarvis-error">
                <Trash2 size={16} />
              </button>
            </div>
          </div>
        ))
      )}
    </div>
  );
}
