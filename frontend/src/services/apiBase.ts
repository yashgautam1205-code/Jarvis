const isElectron = typeof window !== 'undefined' && window.electronAPI?.isElectron === true;
const usesViteElectronRenderer = isElectron
  && window.location.hostname === 'localhost'
  && window.location.port === '3000';
const backendPort = window.electronAPI?.backendPort ?? 8000;
const API_BASE = isElectron && (window.location.protocol === 'file:' || usesViteElectronRenderer)
  ? `http://127.0.0.1:${backendPort}/api`
  : '/api';

export function apiUrl(path: string): string {
  return `${API_BASE}/${path.replace(/^\/+/, '')}`;
}

export function websocketUrl(path: string): string {
  if (API_BASE.startsWith('http')) {
    return `${new URL(API_BASE).origin.replace(/^http/, 'ws')}/${path.replace(/^\/+/, '')}`;
  }
  const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${protocol}//${window.location.host}/${path.replace(/^\/+/, '')}`;
}

export function websocketOriginUrl(path: string): string {
  if (API_BASE.startsWith('http')) {
    return `${new URL(API_BASE).origin.replace(/^http/, 'ws')}/${path.replace(/^\/+/, '')}`;
  }
  const origin = window.location.protocol === 'file:'
    ? 'ws://127.0.0.1:8000'
    : `${window.location.protocol === 'https:' ? 'wss:' : 'ws:'}//${window.location.host}`;
  return `${origin}/${path.replace(/^\/+/, '')}`;
}

export default API_BASE;
