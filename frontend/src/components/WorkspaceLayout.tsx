import type { ReactNode } from 'react';
import TopBar from './TopBar';
import Sidebar from './Sidebar';
import { useSystemMetrics } from '../hooks/useSystemMetrics';
import { useSettings } from '../hooks/useSettings';

interface Props {
  title: string;
  description: string;
  actions?: ReactNode;
  children: ReactNode;
}

export default function WorkspaceLayout({ title, description, actions, children }: Props) {
  const { connected } = useSystemMetrics(10000);
  const { settings } = useSettings();
  const provider = settings.active_provider;
  const model = provider === 'gemini'
    ? settings.gemini_active_model || settings.gemini_primary_model
    : provider === 'ollama' ? settings.ollama_model : 'Unavailable';
  const aiModel = model === 'Unavailable' ? 'AI unavailable' : `${provider} · ${model}`;

  return (
    <div className="flex h-screen flex-col overflow-hidden bg-jarvis-bg">
      <TopBar
        connected={connected}
        aiAvailable={settings.ai_available}
        aiModel={aiModel}
        responseMs={provider === 'gemini' ? settings.gemini_last_response_ms : null}
      />
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <Sidebar />
        <main className="workspace-scene workspace-main scrollbar-thin">
          <div className="workspace-main-inner">
            <header className="page-heading workspace-page-heading">
              <div><h1>{title}</h1><p>{description}</p></div>
              {actions && <div className="workspace-heading-actions">{actions}</div>}
            </header>
            {children}
          </div>
        </main>
      </div>
    </div>
  );
}
