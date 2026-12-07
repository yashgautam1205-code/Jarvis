import { CheckCircle, Loader, AlertCircle, Clock } from 'lucide-react';
import type { Task } from '../types';

interface Props {
  tasks: Task[];
  loading?: boolean;
  error?: string;
  compact?: boolean;
  onViewAll?: () => void;
  onViewOperations?: () => void;
}

export default function TaskPanel({
  tasks,
  loading = false,
  error,
  compact = false,
  onViewAll,
  onViewOperations,
}: Props) {
  const visibleTasks = compact ? tasks.slice(0, 2) : tasks;

  return (
    <div className={compact ? 'pt-2' : 'glass-panel h-full overflow-y-auto p-4 scrollbar-thin'}>
      {!compact && (
        <span className="text-xs font-mono text-jarvis-muted tracking-wider">TASK ACTIVITY</span>
      )}

      {error ? (
        <div role="alert" className="mt-3 text-xs text-jarvis-error">{error}</div>
      ) : loading ? (
        <div role="status" className="mt-3 text-xs text-jarvis-muted">Loading task activity…</div>
      ) : visibleTasks.length === 0 ? (
        <div className={`text-xs text-jarvis-muted ${compact ? 'py-2' : 'mt-4 text-center text-jarvis-muted/50'}`}>
          {!compact && <Clock size={20} className="mx-auto mb-2 opacity-30" />}
          No active tasks
        </div>
      ) : (
        <div className={compact ? 'space-y-1' : 'mt-3 space-y-3'}>
          {visibleTasks.map(task => (
            <div
              key={task.id}
              className={`flex items-center justify-between gap-2 rounded-lg border border-jarvis-border/50 bg-white/[0.02] ${
                compact ? 'px-2.5 py-1' : 'flex-col items-stretch p-3'
              }`}
            >
              <span className="min-w-0 truncate text-xs font-medium text-jarvis-text">{task.name}</span>
              <div className="flex shrink-0 items-center gap-2">
                <StatusBadge status={task.status} />
                {!compact && task.progress > 0 && task.progress < 100 && (
                  <span className="text-[10px] tabular-nums text-jarvis-muted">{task.progress}%</span>
                )}
              </div>
              {!compact && task.progress > 0 && task.progress < 100 && (
                <div className="w-full h-1 bg-white/5 rounded-full overflow-hidden mb-2">
                  <div className="h-full bg-jarvis-cyan rounded-full transition-all duration-500"
                    style={{ width: `${task.progress}%` }} />
                </div>
              )}
              {!compact && task.steps.length > 0 && (
                <div className="space-y-1">
                  {task.steps.slice(-3).map(step => (
                    <div key={step.id} className="flex items-center gap-2 text-[10px]">
                      <StepIcon status={step.status} />
                      <span className="text-jarvis-muted">{step.name}</span>
                    </div>
                  ))}
                </div>
              )}
            </div>
          ))}
        </div>
      )}
      {compact && (
        <div className="mt-1.5 flex items-center justify-between gap-3 border-t border-jarvis-border pt-1.5">
          <button
            type="button"
            onClick={onViewAll}
            className="text-xs text-jarvis-cyan transition-colors hover:text-jarvis-text"
          >
            View all tasks
          </button>
          {onViewOperations && (
            <button
              type="button"
              onClick={onViewOperations}
              className="text-[11px] text-jarvis-muted transition-colors hover:text-jarvis-text"
            >
              Payments &amp; operations
            </button>
          )}
        </div>
      )}
    </div>
  );
}

function StatusBadge({ status }: { status: string }) {
  const styles: Record<string, string> = {
    running: 'text-jarvis-cyan bg-jarvis-cyan/10',
    completed: 'text-jarvis-success bg-jarvis-success/10',
    failed: 'text-jarvis-error bg-jarvis-error/10',
    pending: 'text-jarvis-muted bg-white/5',
    cancelled: 'text-jarvis-warning bg-jarvis-warning/10',
    awaiting_approval: 'text-jarvis-warning bg-jarvis-warning/10',
    recovery_pending: 'text-jarvis-cyan bg-jarvis-cyan/10',
    recovery_review_required: 'text-jarvis-warning bg-jarvis-warning/10',
    paused: 'text-jarvis-muted bg-white/5',
    blocked: 'text-jarvis-error bg-jarvis-error/10',
  };
  const labels: Record<string, string> = {
    running: 'Working',
    completed: 'Complete',
    failed: 'Failed',
    pending: 'Queued',
    cancelled: 'Cancelled',
    awaiting_approval: 'Needs approval',
    recovery_pending: 'Recovering',
    recovery_review_required: 'Needs review',
    paused: 'Paused',
    blocked: 'Blocked',
  };
  return (
    <span className={`text-[9px] px-1.5 py-0.5 rounded font-mono ${styles[status] || styles.pending}`}>
      {labels[status] || status.replace(/_/g, ' ')}
    </span>
  );
}

function StepIcon({ status }: { status: string }) {
  if (status === 'completed') return <CheckCircle size={10} className="text-jarvis-success" />;
  if (status === 'running') return <Loader size={10} className="text-jarvis-cyan animate-spin" />;
  if (status === 'failed') return <AlertCircle size={10} className="text-jarvis-error" />;
  return <Clock size={10} className="text-jarvis-muted/40" />;
}

