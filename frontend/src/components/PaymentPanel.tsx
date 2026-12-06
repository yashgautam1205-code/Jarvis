import { useCallback, useEffect, useState } from 'react';
import API_BASE from '../services/apiBase';

interface PaymentHistoryEvent {
  source: string;
  outcome: string;
  status: string;
  reservation_status: string | null;
  evidence: string;
  created_at: string;
}

interface Payment {
  id: string;
  provider_session_id: string | null;
  amount: number;
  currency: string;
  description: string;
  status: string;
  evidence: string | null;
  checkout_url: string | null;
  reservation_status: string | null;
  last_reconciled_at: string | null;
  reconciliation_count: number;
  reconciliation_in_progress: boolean;
  reconciliation_job_status: string;
  reconciliation_next_attempt_at: string | null;
  reconciliation_max_attempts: number;
  reconciliation_history: PaymentHistoryEvent[];
}

const terminalStatuses = new Set(['paid', 'expired', 'failed', 'creation_failed']);

function isCheckoutUrl(value: string | null): value is string {
  if (!value) return false;
  try {
    const url = new URL(value);
    return url.protocol === 'https:' && url.hostname === 'checkout.stripe.com';
  } catch {
    return false;
  }
}

export default function PaymentPanel() {
  const [payments, setPayments] = useState<Payment[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState('');
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const pendingJobs = payments.filter(payment =>
    ['pending', 'retrying', 'running'].includes(payment.reconciliation_job_status),
  ).length;
  const failedJobs = payments.filter(payment =>
    ['exhausted', 'manual_review'].includes(payment.reconciliation_job_status),
  ).length;

  const load = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE}/finance/payments`);
      if (!response.ok) throw new Error(`Payments failed (HTTP ${response.status})`);
      setPayments(await response.json() as Payment[]);
      setError('');
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Payments could not be loaded');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => window.clearInterval(timer);
  }, [load]);

  const reconcile = async (id: string) => {
    setBusyId(id);
    setError('');
    setNotice('');
    try {
      const response = await fetch(`${API_BASE}/finance/payments/${id}/reconcile`, {
        method: 'POST',
      });
      const result = await response.json().catch(() => ({})) as {
        evidence?: string;
        detail?: string;
        reconciliation_in_progress?: boolean;
      };
      if (!response.ok) {
        throw new Error(result.detail || `Reconciliation failed (HTTP ${response.status})`);
      }
      setNotice(result.reconciliation_in_progress
        ? 'A status check is already in progress.'
        : result.evidence || 'Provider status refreshed.');
      await load();
    } catch (err) {
      await load();
      setError(err instanceof Error ? err.message : 'Payment reconciliation failed');
    } finally {
      setBusyId('');
    }
  };

  return (
    <section aria-label="Payment reconciliation" className="mb-3 border-b border-jarvis-border pb-3">
      <div className="mb-2 flex items-center justify-between">
        <p className="font-medium text-jarvis-text">Payments</p>
        <span className="rounded bg-jarvis-warning/10 px-1.5 py-0.5 text-jarvis-warning">
          {payments.filter(payment => !terminalStatuses.has(payment.status)).length} unresolved
        </span>
      </div>
      <p className="mb-2 text-xs text-jarvis-muted" aria-live="polite">
        Background reconciliation: {pendingJobs} pending · {failedJobs} need review
      </p>
      {error && <p role="alert" className="mb-2 text-jarvis-error">{error}</p>}
      {notice && <p role="status" className="mb-2 text-jarvis-muted">{notice}</p>}
      {loading ? (
        <p className="text-jarvis-muted">Loading payment records...</p>
      ) : payments.length === 0 ? (
        <p className="text-jarvis-muted">No payment records</p>
      ) : (
        <div className="space-y-2">
          {payments.map(payment => (
            <article key={payment.id} className="rounded border border-jarvis-border bg-jarvis-bg/60 p-2">
              <p className="font-medium text-jarvis-text">
                {payment.currency} {payment.amount.toFixed(2)} · {payment.description}
              </p>
              <p className="mt-1 break-words text-jarvis-muted">
                {payment.status.replace(/_/g, ' ')} · reservation: {payment.reservation_status || 'none'}
              </p>
              <p className="mt-1 text-xs text-jarvis-muted">
                Job: {payment.reconciliation_job_status.replace(/_/g, ' ')} · attempts {payment.reconciliation_count}/{payment.reconciliation_max_attempts}
                {payment.reconciliation_next_attempt_at && (
                  <> · next check {new Date(payment.reconciliation_next_attempt_at).toLocaleString()}</>
                )}
              </p>
              {payment.evidence && <p className="mt-1 text-jarvis-muted">{payment.evidence}</p>}
              {payment.provider_session_id && (
                <p className="mt-1 break-all text-jarvis-muted">
                  Stripe session: {payment.provider_session_id}
                </p>
              )}
              {isCheckoutUrl(payment.checkout_url) && (
                <a
                  className="mt-1 inline-block text-jarvis-accent underline"
                  href={payment.checkout_url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Open Stripe Checkout
                </a>
              )}
              {!terminalStatuses.has(payment.status) && (
                <button
                  type="button"
                  disabled={busyId === payment.id || payment.reconciliation_in_progress}
                  onClick={() => void reconcile(payment.id)}
                  className="mt-2 rounded bg-jarvis-accent/15 px-2 py-1 text-jarvis-accent disabled:opacity-50"
                >
                  {payment.reconciliation_in_progress
                    ? 'Status check in progress'
                    : busyId === payment.id
                      ? 'Checking Stripe...'
                      : 'Reconcile with Stripe'}
                </button>
              )}
              {payment.reconciliation_history.length > 0 && (
                <details className="mt-2">
                  <summary className="cursor-pointer text-jarvis-accent">Status history</summary>
                  <ul className="mt-1 space-y-1 text-jarvis-muted">
                    {payment.reconciliation_history.map((event, index) => (
                      <li key={`${event.created_at}-${index}`}>
                        {event.source}: {event.outcome} · {event.reservation_status || 'no reservation'}
                      </li>
                    ))}
                  </ul>
                </details>
              )}
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
