import { lazy, Suspense } from 'react';
import { useLocation } from 'react-router-dom';
import TopBar from '../components/TopBar';
import Sidebar from '../components/Sidebar';
import GridBackground from '../components/GridBackground';
import { useSystemMetrics } from '../hooks/useSystemMetrics';
import { useSettings } from '../hooks/useSettings';

const SettingsPanel = lazy(() => import('../components/SettingsPanel'));

export default function SettingsPage() {
  const location = useLocation();
  const isIntegrations = location.pathname === '/integrations';
  const { connected } = useSystemMetrics(10000);
  const { settings, error, updateSetting, refreshSettings } = useSettings();

  return (
    <div className="flex flex-col h-screen bg-jarvis-bg overflow-hidden relative">
      <GridBackground />
      <TopBar
        connected={connected}
        aiAvailable={!!settings.ai_available}
        aiModel={settings.active_provider === 'gemini'
          ? `Gemini (${settings.gemini_active_model || settings.gemini_primary_model})`
          : 'Gemini unavailable'}
      />
      <div className="flex flex-1 overflow-hidden relative z-10">
        <Sidebar />
        <div className="flex-1 p-6 overflow-y-auto scrollbar-thin">
          <h1 className="text-lg font-semibold text-jarvis-text mb-1">{isIntegrations ? 'Integrations' : 'Settings'}</h1>
          <p className="text-xs text-jarvis-muted mb-6">{isIntegrations ? 'Connect and configure the services JARVIS can use' : 'Configure JARVIS to your preferences'}</p>
          <div className="max-w-2xl">
            {error && <p role="alert" className="text-xs text-jarvis-error mb-4">{error}</p>}
            <Suspense fallback={<p role="status" className="text-xs text-jarvis-muted">Loading settings…</p>}>
              <SettingsPanel settings={settings as any} onUpdate={updateSetting} onRefresh={refreshSettings} />
            </Suspense>
          </div>
        </div>
      </div>
    </div>
  );
}
