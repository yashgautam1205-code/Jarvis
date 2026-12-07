import { ShieldCheck } from 'lucide-react';
import WorkspaceLayout from '../components/WorkspaceLayout';
import ApprovalPanel from '../components/ApprovalPanel';

export default function ApprovalsPage() {
  return (
    <WorkspaceLayout title="Approval review" description="Review the exact action, parameters, owner, and expiry before deciding.">
      <div className="workspace-summary-row">
        <div className="workspace-summary-card"><span className="workspace-summary-icon is-purple"><ShieldCheck size={17} /></span><div><small>Security boundary</small><strong>One-time approval</strong></div></div>
        <p className="workspace-inline-note">Consequential actions stay blocked until the matching request is approved.</p>
      </div>
      <section className="workspace-content-card approval-workspace" aria-label="Pending approval requests"><ApprovalPanel /></section>
    </WorkspaceLayout>
  );
}
