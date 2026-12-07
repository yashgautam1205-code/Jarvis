import { useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, CheckCircle2, Search, ShieldCheck, Wrench } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import API_BASE from '../services/apiBase';

interface RegisteredTool {
  name: string;
  description: string;
  category: string;
  requires_confirmation: boolean;
}

export default function ToolsPage() {
  const navigate = useNavigate();
  const [tools, setTools] = useState<RegisteredTool[]>([]);
  const [search, setSearch] = useState('');
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    setLoading(true);
    try {
      const response = await fetch(`${API_BASE}/tools`);
      if (!response.ok) throw new Error(`Tool registry failed (HTTP ${response.status})`);
      const data = await response.json() as RegisteredTool[];
      setTools(data);
      setError('');
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Tool registry could not be loaded.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void load(); }, [load]);

  const filtered = useMemo(() => tools.filter(tool =>
    `${tool.name} ${tool.description} ${tool.category}`.toLowerCase().includes(search.toLowerCase()),
  ), [tools, search]);
  const categories = useMemo(() => [...new Set(filtered.map(tool => tool.category))].sort(), [filtered]);

  const askJARVIS = (tool: RegisteredTool) => {
    const approvalNote = tool.requires_confirmation
      ? ' This action requires approval; explain the exact parameters and wait for the user to approve before proceeding.'
      : '';
    navigate('/', { state: { assistantPrompt: `Use the registered JARVIS tool “${tool.name}” for my request. Explain what information you need before acting.${approvalNote}` } });
  };

  return (
    <WorkspaceLayout title="Registered tools" description="Capabilities loaded from the backend tool registry. JARVIS routes execution through its existing validation and approval checks.">
      <div className="workspace-summary-row">
        <div className="workspace-summary-card"><span className="workspace-summary-icon is-blue"><Wrench size={17} /></span><div><small>Registered actions</small><strong>{loading ? '—' : tools.length}</strong></div></div>
        <p className="workspace-inline-note"><ShieldCheck size={14} /> Consequential actions require the server approval flow.</p>
      </div>
      <label className="workspace-search"><Search size={16} /><input value={search} onChange={event => setSearch(event.target.value)} placeholder="Search registered tools" aria-label="Search registered tools" /></label>
      {error && <div role="alert" className="workspace-error-row"><span>{error}</span><button type="button" onClick={() => void load()}>Retry</button></div>}
      {loading ? <div className="workspace-content-card workspace-empty" role="status">Loading registered tools…</div> : filtered.length === 0 ? (
        <div className="workspace-content-card workspace-empty">{tools.length ? 'No tools match that search.' : 'No tools are currently registered.'}</div>
      ) : categories.map(category => (
        <section className="tool-category" key={category}>
          <div className="workspace-section-heading"><div><h2>{category}</h2><p>{filtered.filter(tool => tool.category === category).length} available actions</p></div></div>
          <div className="tool-card-grid">
            {filtered.filter(tool => tool.category === category).map(tool => (
              <article className="tool-card" key={tool.name}>
                <div className="tool-card-header"><span className="tool-card-icon"><Wrench size={16} /></span><span className={tool.requires_confirmation ? 'tool-approval-badge' : 'tool-readonly-badge'}>{tool.requires_confirmation ? <><ShieldCheck size={12} /> Approval required</> : <><CheckCircle2 size={12} /> No confirmation flag</>}</span></div>
                <h3>{tool.name.replace(/_/g, ' ')}</h3>
                <p>{tool.description}</p>
                <button type="button" onClick={() => askJARVIS(tool)}>Ask JARVIS <ArrowRight size={14} /></button>
              </article>
            ))}
          </div>
        </section>
      ))}
      <p className="workspace-info-note">This catalog is read from `/api/tools`. Parameters are requested through chat; this page does not directly execute tools.</p>
    </WorkspaceLayout>
  );
}
