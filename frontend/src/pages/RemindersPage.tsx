import { BellRing } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import ReminderNotificationCenter from '../components/ReminderNotificationCenter';

export default function RemindersPage() {
  return (
    <WorkspaceLayout title="Reminders" description="Manage schedules, recurrence, delivery channels, quiet hours, and notification history.">
      <div className="workspace-summary-row">
        <div className="workspace-summary-card"><span className="workspace-summary-icon is-orange"><BellRing size={17} /></span><div><small>Persistent reminders</small><strong>Local schedule</strong></div></div>
        <p className="workspace-inline-note">Email delivery requires a connected Gmail account and approval for each message.</p>
      </div>
      <ReminderNotificationCenter />
    </WorkspaceLayout>
  );
}
