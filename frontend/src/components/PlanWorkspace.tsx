import { useCallback, useEffect, useState } from 'react';
import { ArrowDown, ArrowUp, ChevronDown, AlertCircle, Play, Plus, RefreshCw, Sparkles, Trash2 } from 'lucide-react';
import API_BASE from '../services/apiBase';

interface ToolInfo {
  name: string;
  description: string;
  category: string;
  requires_confirmation: boolean;
}

interface PlanStep {
  id: string;
  agent: string;
  action: string;
  dependencies: string[];
  status: string;
  error?: string | null;
  approval_id?: string | null;
}

interface Plan {
  id: string;
  original_request: string;
  status: string;
  summary?: string | null;
  result?: unknown;
  steps: PlanStep[];
  created_at: string;
}

interface DraftStep {
  step_id: string;
  action: string;
  parameters: string;
  dependencies: string[];
}

function newStep(action = ''): DraftStep {
  return { step_id: crypto.randomUUID(), action, parameters: '{}', dependencies: [] };
}

export default function PlanWorkspace() {
  const [plans, setPlans] = useState<Plan[]>([]);
  const [tools, setTools] = useState<ToolInfo[]>([]);
  const [request, setRequest] = useState('');
  const [steps, setSteps] = useState<DraftStep[]>([newStep()]);
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [runningId, setRunningId] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const [plansResponse, toolsResponse] = await Promise.all([
        fetch(`${API_BASE}/plans`),
        fetch(`${API_BASE}/tools`),
      ]);
      if (!plansResponse.ok) throw new Error(`Plans unavailable (HTTP ${plansResponse.status})`);
      if (!toolsResponse.ok) throw new Error(`Registered tools unavailable (HTTP ${toolsResponse.status})`);
      const [planData, toolData] = await Promise.all([
        plansResponse.json() as Promise<Plan[]>,
        toolsResponse.json() as Promise<ToolInfo[]>,
      ]);
      setPlans(planData);
      setTools(toolData);
      setSteps(current => current.map((step, index) => ({
        ...step,
        action: step.action || (index === 0 ? toolData[0]?.name || '' : ''),
      })));
      setError('');
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Plan data could not be loaded.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const createPlan = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setError('');
    setNotice('');
    if (!request.trim()) return;
    try {
      const payloadSteps = steps.map(step => {
        const actionInfo = tools.find(tool => tool.name === step.action);
        if (!actionInfo) throw new Error('Choose an action from the registered tool list for every step.');
        let parameters: Record<string, unknown>;
        try {
          parameters = JSON.parse(step.parameters || '{}') as Record<string, unknown>;
        } catch {
          throw new Error(`Parameters for ${step.action} must be valid JSON.`);
        }
        if (!parameters || Array.isArray(parameters) || typeof parameters !== 'object') {
          throw new Error(`Parameters for ${step.action} must be a JSON object.`);
        }
        return {
          step_id: step.step_id,
          agent: 'orchestrator',
          action: step.action,
          parameters,
          dependencies: step.dependencies,
        };
      });
      setSaving(true);
      const response = await fetch(`${API_BASE}/plans`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ original_request: request.trim(), steps: payloadSteps }),
      });
      const result = await response.json().catch(() => ({})) as { detail?: string };
      if (!response.ok) throw new Error(result.detail || `Plan creation failed (HTTP ${response.status})`);
      setRequest('');
      setSteps([newStep(tools[0]?.name || '')]);
      setNotice('Plan saved. Review the steps below before running it.');
      await load();
    } catch (createError) {
      setError(createError instanceof Error ? createError.message : 'Plan could not be saved.');
    } finally {
      setSaving(false);
    }
  };

  const executePlan = async (id: string) => {
    setError('');
    setNotice('');
    setRunningId(id);
    try {
      const response = await fetch(`${API_BASE}/plans/${id}/execute`, { method: 'POST' });
      const result = await response.json().catch(() => ({})) as { detail?: string; status?: string };
      if (!response.ok) throw new Error(result.detail || `Plan execution failed (HTTP ${response.status})`);
      setNotice('Plan execution started. Consequential steps may wait for approval review.');
      await load();
    } catch (executeError) {
      setError(executeError instanceof Error ? executeError.message : 'Plan execution failed.');
    } finally {
      setRunningId('');
    }
  };

  const updateStep = (stepId: string, update: Partial<DraftStep>) => {
    setSteps(current => current.map(step => step.step_id === stepId ? { ...step, ...update } : step));
  };

  return (
    <div className="plan-workspace">
      <div className="plan-intro">
        <span className="plan-intro-icon"><Sparkles size={17} /></span>
        <div>
          <h2>Plan a sequence of work</h2>
          <p>Build a plan from registered JARVIS actions. Dependency checks and approval gates are enforced by the backend.</p>
        </div>
        <button type="button" onClick={() => void load()} className="plan-refresh" aria-label="Refresh plans"><RefreshCw size={15} /></button>
      </div>

      {error && <div role="alert" className="plan-feedback is-error"><AlertCircle size={15} />{error}</div>}
      {notice && <div role="status" className="plan-feedback">{notice}</div>}

      <form className="plan-builder" onSubmit={event => void createPlan(event)}>
        <label className="plan-field">
          <span>What should this plan accomplish?</span>
          <textarea
            value={request}
            onChange={event => setRequest(event.target.value)}
            maxLength={20000}
            rows={2}
            required
            placeholder="Describe the outcome and context for this plan…"
          />
        </label>
        <div className="plan-steps-heading">
          <div><strong>Steps</strong><span>{steps.length} of 50</span></div>
          <button type="button" onClick={() => setSteps(current => [...current, newStep()])} disabled={steps.length >= 50}>
            <Plus size={14} /> Add step
          </button>
        </div>
        <div className="plan-draft-steps">
          {steps.map((step, index) => {
            const selectedTool = tools.find(tool => tool.name === step.action);
            const previousSteps = steps.slice(0, index);
            return (
              <article key={step.step_id} className="plan-draft-step">
                <div className="plan-step-number">{String(index + 1).padStart(2, '0')}</div>
                <div className="plan-step-fields">
                  <label className="plan-field">
                    <span>Registered action</span>
                    <select value={step.action} onChange={event => updateStep(step.step_id, { action: event.target.value })} required>
                      <option value="" disabled>Select a tool</option>
                      {tools.map(tool => <option value={tool.name} key={tool.name}>{tool.name} · {tool.category}</option>)}
                    </select>
                  </label>
                  {selectedTool?.requires_confirmation && (
                    <p className="plan-approval-note">This action requires user approval before it can run.</p>
                  )}
                  <label className="plan-field">
                    <span>Parameters (JSON object)</span>
                    <textarea value={step.parameters} onChange={event => updateStep(step.step_id, { parameters: event.target.value })} rows={2} spellCheck={false} />
                  </label>
                  {previousSteps.length > 0 && (
                    <label className="plan-field">
                      <span>Wait for earlier steps</span>
                      <select
                        multiple
                        value={step.dependencies}
                        onChange={event => updateStep(step.step_id, { dependencies: Array.from(event.target.selectedOptions, option => option.value) })}
                        aria-label={`Dependencies for step ${index + 1}`}
                      >
                        {previousSteps.map((previous, previousIndex) => (
                          <option value={previous.step_id} key={previous.step_id}>Step {previousIndex + 1} · {previous.action || 'Select action'}</option>
                        ))}
                      </select>
                      <small>Use Ctrl or Command to select more than one.</small>
                    </label>
                  )}
                </div>
                <div className="plan-step-order">
                  <button type="button" disabled={index === 0} aria-label={`Move step ${index + 1} up`} onClick={() => setSteps(current => { const next = [...current]; [next[index - 1], next[index]] = [next[index], next[index - 1]]; return next; })}><ArrowUp size={14} /></button>
                  <button type="button" disabled={index === steps.length - 1} aria-label={`Move step ${index + 1} down`} onClick={() => setSteps(current => { const next = [...current]; [next[index], next[index + 1]] = [next[index + 1], next[index]]; return next; })}><ArrowDown size={14} /></button>
                  <button type="button" disabled={steps.length === 1} aria-label={`Remove step ${index + 1}`} onClick={() => setSteps(current => current.filter(item => item.step_id !== step.step_id).map(item => ({ ...item, dependencies: item.dependencies.filter(id => id !== step.step_id) })))}><Trash2 size={14} /></button>
                </div>
              </article>
            );
          })}
          {tools.length === 0 && !loading && <p className="plan-empty-note">No registered actions are available. Check the Tools page and backend status.</p>}
        </div>
        <div className="plan-submit-row">
          <p>Running a plan can create approval requests. Review exact parameters in Approvals before any consequential action.</p>
          <button type="submit" disabled={saving || loading || tools.length === 0 || !request.trim()}>
            {saving ? 'Saving…' : 'Save plan'} <ChevronDown size={15} />
          </button>
        </div>
      </form>

      <section className="saved-plans">
        <div className="plan-steps-heading"><div><strong>Saved plans</strong><span>{loading ? 'Loading…' : plans.length}</span></div></div>
        {error && plans.length === 0 ? null : loading ? (
          <div className="plan-empty-note">Loading plans…</div>
        ) : plans.length === 0 ? (
          <div className="plan-empty-note">Saved plans will appear here. Create a plan above to get started.</div>
        ) : (
          <div className="saved-plan-list">
            {plans.map(plan => (
              <article className="saved-plan-card" key={plan.id}>
                <div className="saved-plan-header">
                  <div><h3>{plan.summary || plan.original_request}</h3><p>{new Date(plan.created_at).toLocaleString()}</p></div>
                  <span className={`plan-status-badge status-${plan.status.replace(/[^a-z0-9_-]/gi, '')}`}>{plan.status.replace(/_/g, ' ')}</span>
                </div>
                <ol className="saved-plan-steps">
                  {plan.steps.map((step, index) => (
                    <li key={step.id}>
                      <span className="saved-plan-step-index">{index + 1}</span>
                      <div><strong>{step.action}</strong><small>{step.dependencies.length ? `After ${step.dependencies.length} step${step.dependencies.length === 1 ? '' : 's'}` : step.agent}</small>
                        {step.error && <p className="text-xs text-jarvis-error">{step.error}</p>}
                      </div>
                      <span className="saved-plan-step-status">{step.status.replace(/_/g, ' ')}</span>
                    </li>
                  ))}
                </ol>
                {plan.status === 'ready' && (
                  <button type="button" className="saved-plan-run" onClick={() => void executePlan(plan.id)} disabled={runningId === plan.id}>
                    <Play size={14} /> {runningId === plan.id ? 'Starting…' : 'Run plan'}
                  </button>
                )}
              </article>
            ))}
          </div>
        )}
      </section>
    </div>
  );
}
