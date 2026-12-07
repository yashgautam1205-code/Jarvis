import { useEffect, useState } from 'react';
import { useNavigate } from 'react-router-dom';
import { ArrowRight, CalendarPlus, CreditCard, FileText, RefreshCw, RotateCcw } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import PaymentPanel from '../components/PaymentPanel';
import DocumentsPanel from '../components/DocumentsPanel';
import API_BASE from '../services/apiBase';

interface OperationsData {
  upcoming_bills: Array<{ id: string; title: string; amount: number | null; currency: string; due_at: string | null; status: string }>;
  open_refunds: Array<{ id: string; merchant: string; order_id: string | null; amount: number | null; status: string }>;
  upcoming_bookings: Array<{ id: string; provider: string; service: string; status: string; scheduled_at: string | null }>;
  recent_plans: Array<{ id: string; status: string; request: string }>;
  recent_workflows: Array<{ id: string; name: string; enabled: boolean; trigger_type: string }>;
}

export default function OperationsPage() {
  const navigate = useNavigate();
  const [data, setData] = useState<OperationsData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [provider, setProvider] = useState('');
  const [service, setService] = useState('');
  const [scheduledAt, setScheduledAt] = useState('');
  const [bookingBusy, setBookingBusy] = useState(false);
  const [notice, setNotice] = useState('');

  const load = async () => {
    setLoading(true);
    try {
      const response = await fetch(`${API_BASE}/dashboard`);
      if (!response.ok) throw new Error(`Operations data failed (HTTP ${response.status})`);
      setData(await response.json() as OperationsData);
      setError('');
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Operations data could not be loaded.');
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { void load(); }, []);

  const planBooking = async (event: React.FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBookingBusy(true);
    setError('');
    setNotice('');
    try {
      const response = await fetch(`${API_BASE}/bookings`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          provider: provider.trim(),
          service: service.trim(),
          scheduled_at: scheduledAt ? new Date(scheduledAt).toISOString() : null,
          timezone: Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC',
        }),
      });
      const result = await response.json().catch(() => ({})) as { detail?: string; committed?: boolean; message?: string };
      if (!response.ok) throw new Error(result.detail || `Booking plan failed (HTTP ${response.status})`);
      setNotice(result.message || 'Local booking plan saved. No provider commitment was made.');
      setProvider('');
      setService('');
      setScheduledAt('');
      await load();
    } catch (bookingError) {
      setError(bookingError instanceof Error ? bookingError.message : 'Booking plan could not be saved.');
    } finally {
      setBookingBusy(false);
    }
  };

  const askAboutRefund = () => navigate('/', { state: { assistantPrompt: 'Help me review an existing refund and prepare an approval-bound follow-up if needed. Do not claim the merchant issued a refund without provider evidence.' } });
  const askAboutBooking = () => navigate('/', { state: { assistantPrompt: 'Help me review the selected booking record. If I request cancellation, explain and use the existing approval flow. Distinguish a local plan from provider-confirmed availability or booking.' } });

  return (
    <WorkspaceLayout title="Operations" description="Finance, payment reconciliation, refunds, bookings, and document workflows from persisted JARVIS data." actions={<button type="button" className="workspace-action" onClick={() => void load()}><RefreshCw size={14} /> Refresh</button>}>
      {error && <p role="alert" className="workspace-error">{error}</p>}
      {notice && <p role="status" className="workspace-success">{notice}</p>}
      <div className="operations-grid">
        <section className="workspace-content-card operations-section">
          <div className="workspace-section-heading"><div><h2>Upcoming bills</h2><p>Finance records currently marked pending or overdue.</p></div><span>{loading ? '—' : data?.upcoming_bills.length ?? '—'}</span></div>
          {loading ? <p className="workspace-empty">Loading finance data…</p> : !data?.upcoming_bills.length ? <p className="workspace-empty">No pending bills recorded.</p> : (
            <div className="operations-record-list">{data.upcoming_bills.map(bill => <article key={bill.id}><span className="operations-record-icon is-orange"><CreditCard size={15} /></span><div><strong>{bill.title}</strong><p>{bill.due_at ? new Date(bill.due_at).toLocaleDateString() : 'No due date'} · {bill.status}</p></div><b>{bill.amount == null ? bill.status : `${bill.currency} ${bill.amount.toFixed(2)}`}</b></article>)}</div>
          )}
        </section>

        <section className="workspace-content-card operations-section">
          <div className="workspace-section-heading"><div><h2>Refund tracking</h2><p>Locally recorded merchant follow-ups.</p></div><span>{loading ? '—' : data?.open_refunds.length ?? '—'}</span></div>
          {loading ? <p className="workspace-empty">Loading refund data…</p> : !data?.open_refunds.length ? <p className="workspace-empty">No open refund records.</p> : (
            <div className="operations-record-list">{data.open_refunds.map(refund => <article key={refund.id}><span className="operations-record-icon is-purple"><RotateCcw size={15} /></span><div><strong>{refund.merchant}</strong><p>{refund.order_id ? `Order ${refund.order_id}` : 'Order not recorded'} · {refund.status}</p></div><b>{refund.amount == null ? refund.status : `${refund.amount.toFixed(2)}`}</b></article>)}</div>
          )}
          <button type="button" className="workspace-inline-action" onClick={askAboutRefund}>Ask JARVIS about a refund <ArrowRight size={13} /></button>
        </section>

        <section className="workspace-content-card operations-section">
          <div className="workspace-section-heading"><div><h2>Booking records</h2><p>Local plans and provider evidence are shown separately.</p></div><span>{loading ? '—' : data?.upcoming_bookings.length ?? '—'}</span></div>
          {loading ? <p className="workspace-empty">Loading booking data…</p> : !data?.upcoming_bookings.length ? <p className="workspace-empty">No booking records.</p> : (
            <div className="operations-record-list">{data.upcoming_bookings.map(booking => <article key={booking.id}><span className="operations-record-icon is-blue"><CalendarPlus size={15} /></span><div><strong>{booking.service}</strong><p>{booking.provider} · {booking.scheduled_at ? new Date(booking.scheduled_at).toLocaleString() : 'Time not set'}</p><button type="button" className="operations-record-action" onClick={askAboutBooking}>Review or request cancellation</button></div><b>{booking.status}</b></article>)}</div>
          )}
          <form className="booking-plan-form" onSubmit={event => void planBooking(event)}>
            <h3>Record a booking plan</h3>
            <div className="booking-plan-fields"><input required maxLength={100} value={provider} onChange={event => setProvider(event.target.value)} placeholder="Provider" aria-label="Booking provider" /><input required maxLength={255} value={service} onChange={event => setService(event.target.value)} placeholder="Service" aria-label="Booking service" /><input type="datetime-local" value={scheduledAt} onChange={event => setScheduledAt(event.target.value)} aria-label="Scheduled time" /></div>
            <button type="submit" className="workspace-action is-primary" disabled={bookingBusy}>{bookingBusy ? 'Saving…' : 'Save local plan'} <CalendarPlus size={14} /></button>
            <p>A saved plan does not contact a booking provider or confirm availability.</p>
          </form>
        </section>

        <section className="workspace-content-card operations-section operations-payments">
          <div className="workspace-section-heading"><div><h2>Payment reconciliation</h2><p>Uncertain provider outcomes, job status, evidence, and retries.</p></div></div>
          <PaymentPanel />
        </section>

        <section className="workspace-content-card operations-section operations-documents">
          <div className="workspace-section-heading"><div><h2>Documents &amp; forms</h2><p>Extract locally, review exact field values, and prepare with Level 5 approval.</p></div><span><FileText size={15} /></span></div>
          <DocumentsPanel />
        </section>
      </div>
    </WorkspaceLayout>
  );
}
