import { useCallback, useEffect, useState } from 'react';
import { Check, X } from 'lucide-react';
import API_BASE from '../services/apiBase';

interface Approval {
  id: string;
  action_category: number;
  action_name: string;
  summary: string;
  parameters: Record<string, unknown>;
  status: string;
  created_at: string;
  expires_at: string | null;
}

function parseApiDate(value: string): Date {
  return new Date(/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value : `${value}Z`);
}

export default function ApprovalPanel() {
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');

  const load = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE}/approvals`);
      if (!response.ok) throw new Error(`Approvals failed (HTTP ${response.status})`);
      const items = await response.json() as Approval[];
      setApprovals(items.filter(item => item.status === 'pending'));
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Approvals could not be loaded');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 10000);
    return () => window.clearInterval(timer);
  }, [load]);

  const resolve = async (id: string, decision: 'approved' | 'rejected') => {
    setBusyId(id);
    setError('');
    try {
      const response = await fetch(`${API_BASE}/approvals/${id}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision }),
      });
      if (!response.ok) {
        const result = await response.json().catch(() => ({})) as { detail?: string };
        throw new Error(result.detail || `Could not ${decision === 'approved' ? 'approve' : 'reject'} request (HTTP ${response.status})`);
      }
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Approval decision could not be saved');
    } finally {
      setBusyId('');
    }
  };

  return (
    <section aria-label="Pending approvals" className="mb-3 border-b border-jarvis-border pb-3">
      <div className="mb-2 flex items-center justify-between">
        <p className="font-medium text-jarvis-text">Approval review</p>
        <span className="rounded bg-jarvis-warning/10 px-1.5 py-0.5 text-jarvis-warning">
          {approvals.length} pending
        </span>
      </div>
      {error && <p role="alert" className="mb-2 text-jarvis-error">{error}</p>}
      {loading ? (
        <p className="text-jarvis-muted">Loading approvals...</p>
      ) : approvals.length === 0 ? (
        <p className="text-jarvis-muted">No pending approvals</p>
      ) : (
        <div className="space-y-2">
          {approvals.map(approval => {
            const expired = approval.expires_at != null
              && parseApiDate(approval.expires_at).getTime() <= Date.now();
            return (
              <article key={approval.id} className="rounded border border-jarvis-border bg-jarvis-bg/60 p-2">
                <p className="font-medium text-jarvis-text">{approval.summary}</p>
                <p className="mt-1 break-all text-jarvis-muted">
                  {approval.action_name} · Level {approval.action_category}
                </p>
                <details open className="mt-2">
                  <summary className="cursor-pointer text-jarvis-accent">Review exact action parameters</summary>
                  <pre className="mt-1 max-h-32 overflow-auto whitespace-pre-wrap break-words rounded bg-black/20 p-2 text-[10px] text-jarvis-text">
                    {JSON.stringify(approval.parameters, null, 2)}
                  </pre>
                </details>
                {approval.expires_at && (
                  <p className={expired ? 'mt-1 text-jarvis-error' : 'mt-1 text-jarvis-muted'}>
                    {expired ? 'Expired' : 'Expires'}: {parseApiDate(approval.expires_at).toLocaleString()}
                  </p>
                )}
                <div className="mt-2 flex gap-2">
                  <button
                    type="button"
                    aria-label={`Approve ${approval.action_name}`}
                    disabled={busyId === approval.id || expired}
                    onClick={() => void resolve(approval.id, 'approved')}
                    className="flex items-center gap-1 rounded bg-jarvis-success/15 px-2 py-1 text-jarvis-success disabled:opacity-50"
                  >
                    <Check size={12} /> Approve
                  </button>
                  <button
                    type="button"
                    aria-label={`Reject ${approval.action_name}`}
                    disabled={busyId === approval.id || expired}
                    onClick={() => void resolve(approval.id, 'rejected')}
                    className="flex items-center gap-1 rounded bg-jarvis-error/15 px-2 py-1 text-jarvis-error disabled:opacity-50"
                  >
                    <X size={12} /> Reject
                  </button>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </section>
  );
}
