import { useEffect, useState } from 'react';
import { Activity, ChevronRight, Clock3, Cpu, HardDrive, MemoryStick, PlugZap, Sparkles } from 'lucide-react';
import { useNavigate } from 'react-router-dom';
import API_BASE from '../services/apiBase';

interface Metrics {
  cpu: number;
  memory: number;
  memoryUsedGB: number;
  memoryTotalGB: number;
  disk: number;
  networkSent: number;
  networkRecv: number;
  uptime: string;
}

interface Props {
  connected: boolean;
  aiAvailable: boolean;
  aiState: string;
  aiModel?: string;
  provider?: string;
  responseMs?: number | null;
  metrics?: Metrics;
}

interface GoogleStatus {
  connected: boolean;
  configured: boolean;
  status: string;
}

interface PaymentStatus {
  configured: boolean;
  test_mode: boolean;
  provider_test_verification_ready: boolean;
}

export default function SystemPanel({
  connected, aiAvailable, aiState, aiModel, provider, responseMs, metrics,
}: Props) {
  const navigate = useNavigate();
  const [google, setGoogle] = useState<GoogleStatus | null>(null);
  const [payments, setPayments] = useState<PaymentStatus | null>(null);
  const status = !connected || !aiAvailable || aiState === 'error'
    ? 'Needs attention'
    : aiState === 'thinking'
      ? 'Processing'
      : ['listening', 'speaking', 'executing'].includes(aiState)
        ? 'Working'
        : 'Ready';
  const statusTone = status === 'Needs attention' ? 'text-jarvis-warning' : 'text-jarvis-success';

  useEffect(() => {
    let active = true;
    Promise.allSettled([
      fetch(`${API_BASE}/integrations/google/status`).then(response => {
        if (!response.ok) throw new Error('Google status unavailable');
        return response.json() as Promise<GoogleStatus>;
      }),
      fetch(`${API_BASE}/finance/payment-provider/status`).then(response => {
        if (!response.ok) throw new Error('Payment status unavailable');
        return response.json() as Promise<PaymentStatus>;
      }),
    ]).then(([googleResult, paymentResult]) => {
      if (!active) return;
      if (googleResult.status === 'fulfilled') setGoogle(googleResult.value);
      if (paymentResult.status === 'fulfilled') setPayments(paymentResult.value);
    });
    return () => { active = false; };
  }, []);

  const googleLabel = !google
    ? 'Checking'
    : google.connected
      ? 'Connected'
      : google.configured
        ? google.status.replace(/_/g, ' ')
        : 'Needs setup';
  const stripeLabel = !payments
    ? 'Checking'
    : !payments.configured
      ? 'Not configured'
      : payments.test_mode
        ? payments.provider_test_verification_ready ? 'Test mode ready' : 'Test mode · webhook setup needed'
        : 'Live key detected';

  return (
    <section aria-label="System overview" className="dashboard-rail-card system-overview-card">
      <div className="dashboard-side-heading">
        <h2>System overview</h2>
        <span className={`system-health-pill ${connected ? 'is-online' : 'is-offline'}`}>
          <span />{connected ? 'Online' : 'Offline'}
        </span>
      </div>

      <div className="system-overview-rows">
        <SystemRow icon={Sparkles} label="AI provider" value={provider || 'Unknown'} />
        <SystemRow icon={Activity} label="Active model" value={aiModel || 'Not available'} />
        <SystemRow
          icon={Clock3}
          label="Response time"
          value={typeof responseMs === 'number' ? `${responseMs} ms` : 'No recent measurement'}
          tone={typeof responseMs === 'number' ? 'success' : undefined}
        />
        <SystemRow icon={PlugZap} label="Google Workspace" value={googleLabel} tone={google?.connected ? 'success' : undefined} />
        <SystemRow icon={Activity} label="Stripe" value={stripeLabel} tone={payments?.provider_test_verification_ready ? 'success' : undefined} />
        <SystemRow icon={Clock3} label="System status" value={status} tone={status === 'Ready' ? 'success' : undefined} />
      </div>

      <details className="system-details">
        <summary>System diagnostics</summary>
        {connected && metrics ? (
          <div className="system-details-grid">
            <Metric icon={Cpu} label="CPU" value={`${metrics.cpu.toFixed(1)}%`} />
            <Metric icon={MemoryStick} label="Memory" value={`${metrics.memoryUsedGB.toFixed(1)} / ${metrics.memoryTotalGB.toFixed(1)} GB`} />
            <Metric icon={HardDrive} label="Disk" value={`${metrics.disk.toFixed(1)}%`} />
            <Metric icon={Activity} label="Network sent" value={`${metrics.networkSent} MB`} />
            <Metric icon={Activity} label="Network received" value={`${metrics.networkRecv} MB`} />
            <Metric icon={Clock3} label="Uptime" value={metrics.uptime} />
          </div>
        ) : (
          <p className="mt-2 text-[10px] text-jarvis-muted">Diagnostics are unavailable while the backend is offline.</p>
        )}
      </details>

      <button type="button" onClick={() => navigate('/system')} className="dashboard-ops-link">
        View system details <ChevronRight size={13} />
      </button>
    </section>
  );
}

function SystemRow({ icon: Icon, label, value, tone }: {
  icon: typeof Activity;
  label: string;
  value: string;
  tone?: 'success';
}) {
  return (
    <div className="system-overview-row">
      <span className="system-overview-label"><Icon size={14} aria-hidden="true" />{label}</span>
      <span className={tone === 'success' ? 'system-overview-value is-success' : 'system-overview-value'} title={value}>{value}</span>
    </div>
  );
}

function Metric({ icon: Icon, label, value }: { icon: typeof Activity; label: string; value: string }) {
  return (
    <div className="system-metric">
      <span><Icon size={12} aria-hidden="true" />{label}</span>
      <strong>{value}</strong>
    </div>
  );
}
