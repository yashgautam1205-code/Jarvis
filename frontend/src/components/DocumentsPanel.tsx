import { useCallback, useEffect, useState } from 'react';
import { ArrowDownToLine, FileCheck2, FileText, Loader, Upload } from 'lucide-react';
import API_BASE from '../services/apiBase';
import { useNavigate } from 'react-router-dom';

interface DocumentRecord {
  id: string;
  title: string;
  document_type: string;
  summary: string | null;
  status: string;
  download_url: string | null;
}

interface PDFField {
  name: string;
  label: string;
  type: string;
  required: boolean;
  current_value: string;
  options: string[];
}

interface Extraction {
  document_id: string;
  filename: string;
  page_count: number;
  text: string;
  summary: string;
  selectable_text_present: boolean;
  ocr_supported: boolean;
  fields: PDFField[];
}

export default function DocumentsPanel() {
  const navigate = useNavigate();
  const [documents, setDocuments] = useState<DocumentRecord[]>([]);
  const [extraction, setExtraction] = useState<Extraction | null>(null);
  const [fieldValues, setFieldValues] = useState<Record<string, string>>({});
  const [approvalId, setApprovalId] = useState('');
  const [approvalStatus, setApprovalStatus] = useState('');
  const [approvedValues, setApprovedValues] = useState<Record<string, string> | null>(null);
  const [loading, setLoading] = useState(true);
  const [uploading, setUploading] = useState(false);
  const [filling, setFilling] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');

  const loadDocuments = useCallback(async () => {
    try {
      const response = await fetch(`${API_BASE}/documents`);
      if (!response.ok) throw new Error(`Documents could not be loaded (HTTP ${response.status})`);
      setDocuments(await response.json() as DocumentRecord[]);
      setError('');
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Documents could not be loaded.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => { void loadDocuments(); }, [loadDocuments]);

  useEffect(() => {
    if (!approvalId || !['pending', 'checking'].includes(approvalStatus)) return;
    let active = true;
    const check = async () => {
      try {
        const response = await fetch(`${API_BASE}/approvals`);
        if (!response.ok) return;
        const approvals = await response.json() as Array<{ id: string; status: string }>;
        const approval = approvals.find(item => item.id === approvalId);
        if (approval && active && approval.status !== approvalStatus) setApprovalStatus(approval.status);
      } catch {
        // The user can still verify the request in the Approvals workspace.
      }
    };
    void check();
    const timer = window.setInterval(() => void check(), 5000);
    return () => { active = false; window.clearInterval(timer); };
  }, [approvalId, approvalStatus]);

  const extract = async (file?: File) => {
    if (!file) return;
    setUploading(true);
    setError('');
    setNotice('');
    setApprovalId('');
    setApprovalStatus('');
    setApprovedValues(null);
    try {
      const body = new FormData();
      body.append('file', file);
      const response = await fetch(`${API_BASE}/documents/extract`, { method: 'POST', body });
      const result = await response.json().catch(() => ({})) as Extraction & { detail?: string };
      if (!response.ok) throw new Error(result.detail || `PDF extraction failed (HTTP ${response.status})`);
      setExtraction(result);
      setFieldValues(Object.fromEntries(result.fields.map(field => [field.name, field.current_value || ''])));
      setNotice(`${result.filename} extracted · ${result.page_count} pages${result.fields.length ? ` · ${result.fields.length} form fields` : ''}.`);
      await loadDocuments();
    } catch (extractError) {
      setError(extractError instanceof Error ? extractError.message : 'PDF extraction failed.');
    } finally {
      setUploading(false);
    }
  };

  const fillDocument = async (values: Record<string, string>, suppliedApprovalId?: string) => {
    if (!extraction) return;
    setFilling(true);
    setError('');
    setNotice('');
    try {
      const response = await fetch(`${API_BASE}/documents/${extraction.document_id}/fill`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ fields: values, ...(suppliedApprovalId ? { approval_id: suppliedApprovalId } : {}) }),
      });
      const result = await response.json().catch(() => ({})) as { detail?: string; prepared?: boolean; document_id?: string };
      if (response.status === 202) {
        const createdApprovalId = response.headers.get('X-Approval-ID') || '';
        if (!createdApprovalId) throw new Error('Approval was created, but its identifier was missing from the response. Open Approvals to inspect the request.');
        setApprovalId(createdApprovalId);
        setApprovalStatus('pending');
        setApprovedValues(values);
        setNotice('The exact field values are waiting for Level 5 approval. Review the request in Approvals.');
        return;
      }
      if (!response.ok) throw new Error(result.detail || `PDF preparation failed (HTTP ${response.status})`);
      setApprovalStatus('completed');
      setNotice('The PDF was prepared and verified by the backend. Download it from the document list below.');
      await loadDocuments();
    } catch (fillError) {
      setError(fillError instanceof Error ? fillError.message : 'PDF preparation failed.');
    } finally {
      setFilling(false);
    }
  };

  const withdrawApproval = async () => {
    if (!approvalId) return;
    setFilling(true);
    try {
      const response = await fetch(`${API_BASE}/approvals/${approvalId}/resolve`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: 'revoked' }),
      });
      if (!response.ok) throw new Error(`Approval could not be withdrawn (HTTP ${response.status})`);
      setApprovalStatus('revoked');
      setApprovalId('');
      setApprovedValues(null);
      setNotice('Approval request withdrawn. You can edit the field values and request a new review.');
    } catch (withdrawError) {
      setError(withdrawError instanceof Error ? withdrawError.message : 'Approval request could not be withdrawn.');
    } finally {
      setFilling(false);
    }
  };

  const immutableReview = Boolean(approvalId && ['pending', 'approved', 'checking'].includes(approvalStatus));

  return (
    <div className="documents-workspace">
      <section className="document-upload-card">
        <div className="document-upload-copy"><span className="workspace-summary-icon is-blue"><Upload size={17} /></span><div><h2>Extract a PDF</h2><p>PDF text and AcroForm fields are stored locally. Maximum file size is 25 MB. OCR is not supported.</p></div></div>
        <label className="document-upload-button">
          {uploading ? <Loader size={16} className="animate-spin" /> : <Upload size={16} />}
          {uploading ? 'Extracting…' : 'Choose PDF'}
          <input type="file" accept="application/pdf,.pdf" disabled={uploading} onChange={event => { void extract(event.target.files?.[0]); event.currentTarget.value = ''; }} />
        </label>
      </section>

      {error && <p role="alert" className="workspace-error">{error}</p>}
      {notice && <p role="status" className="workspace-success">{notice}</p>}

      {extraction && (
        <section className="workspace-content-card document-extraction-card">
          <div className="workspace-section-heading"><div><h2>{extraction.filename}</h2><p>{extraction.page_count} pages · {extraction.fields.length} form fields</p></div><span className="document-status">Extracted</span></div>
          {extraction.summary && <p className="document-summary">{extraction.summary}</p>}
          {!extraction.selectable_text_present && <p className="workspace-inline-note">This PDF has no selectable text; OCR is not available.</p>}
          {extraction.fields.length > 0 ? (
            <div className="document-fields-form">
              <div className="document-fields-heading"><h3>Fillable fields</h3><p>Values are reviewed as part of the approval request.</p></div>
              {extraction.fields.map(field => (
                <label className="plan-field" key={field.name}>
                  <span>{field.label}{field.required ? ' · Required' : ''}</span>
                  {field.type === '/Ch' && field.options.length ? (
                    <select disabled={immutableReview} value={fieldValues[field.name] || ''} onChange={event => setFieldValues(values => ({ ...values, [field.name]: event.target.value }))}>
                      <option value="">Select an option</option>
                      {field.options.map(option => <option value={option} key={option}>{option}</option>)}
                    </select>
                  ) : (
                    <input disabled={immutableReview} value={fieldValues[field.name] || ''} onChange={event => setFieldValues(values => ({ ...values, [field.name]: event.target.value }))} />
                  )}
                </label>
              ))}
              <div className="document-fill-actions">
                {!approvalId && approvalStatus !== 'completed' && (
                  <button type="button" className="workspace-action is-primary" disabled={filling} onClick={() => void fillDocument(fieldValues)}>
                    <FileCheck2 size={15} /> {filling ? 'Requesting approval…' : 'Request approval to prepare PDF'}
                  </button>
                )}
                {approvalId && approvalStatus === 'pending' && (
                  <>
                    <button type="button" className="workspace-action" onClick={() => navigate('/approvals')}>Review approval request</button>
                    <button type="button" className="workspace-action is-subtle" disabled={filling} onClick={() => void withdrawApproval()}>Withdraw and edit</button>
                  </>
                )}
                {approvalId && approvalStatus === 'approved' && approvedValues && (
                  <button type="button" className="workspace-action is-primary" disabled={filling} onClick={() => void fillDocument(approvedValues, approvalId)}>
                    <FileCheck2 size={15} /> {filling ? 'Preparing…' : 'Prepare with approved values'}
                  </button>
                )}
                {approvalId && approvalStatus === 'rejected' && (
                  <>
                    <span className="document-status is-warning">Approval rejected</span>
                    <button type="button" className="workspace-action" disabled={filling} onClick={() => {
                      setApprovalId('');
                      setApprovedValues(null);
                      setApprovalStatus('');
                      void fillDocument({ ...fieldValues });
                    }}>Edit fields and request new review</button>
                  </>
                )}
                {approvalId && approvalStatus === 'revoked' && <span className="document-status">Approval withdrawn</span>}
                {approvalStatus === 'completed' && <a className="workspace-action" href={`${API_BASE}/documents/${extraction.document_id}/file`}><ArrowDownToLine size={15} /> Download prepared PDF</a>}
              </div>
              {approvalId && ['pending', 'approved', 'checking'].includes(approvalStatus) && <p className="workspace-info-note">Field edits are locked while this exact action is under review. A new review is required for changed values.</p>}
            </div>
          ) : (
            <p className="workspace-empty">No fillable AcroForm fields were found in this PDF.</p>
          )}
          {extraction.text && <details className="document-text-details"><summary>Extracted text</summary><pre>{extraction.text}</pre></details>}
        </section>
      )}

      <section className="workspace-content-card document-list-card">
        <div className="workspace-section-heading"><div><h2>Stored documents</h2><p>Records currently available in JARVIS.</p></div><span>{loading ? 'Loading…' : documents.length}</span></div>
        {loading ? <p className="workspace-empty">Loading documents…</p> : documents.length === 0 ? <p className="workspace-empty">No documents stored yet.</p> : (
          <div className="stored-document-list">
            {documents.map(document => (
              <article className="stored-document" key={document.id}>
                <span className="stored-document-icon"><FileText size={17} /></span>
                <div><strong>{document.title}</strong><p>{document.document_type} · {document.status}{document.summary ? ` · ${document.summary}` : ''}</p></div>
                {document.download_url && <a aria-label={`Download ${document.title}`} href={`${API_BASE}/documents/${document.id}/file`}><ArrowDownToLine size={15} /></a>}
              </article>
            ))}
          </div>
        )}
      </section>
      <p className="workspace-info-note">External filing is not configured. Document submission is not performed from this page.</p>
    </div>
  );
}
