import { useEffect } from 'react';
import { X } from 'lucide-react';
import type { ReactNode } from 'react';

interface Props {
  title: string;
  onClose: () => void;
  children: ReactNode;
}

export default function PanelDialog({ title, onClose, children }: Props) {
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/70 p-4 backdrop-blur-sm"
      onMouseDown={event => {
        if (event.target === event.currentTarget) onClose();
      }}
      role="presentation"
    >
      <section
        aria-label={title}
        aria-modal="true"
        className="glass-panel flex max-h-[calc(100vh-2rem)] w-full max-w-3xl flex-col overflow-hidden border-white/10 shadow-2xl"
        role="dialog"
      >
        <header className="flex shrink-0 items-center justify-between border-b border-jarvis-border px-4 py-3">
          <h2 className="text-sm font-semibold text-jarvis-text">{title}</h2>
          <button
            type="button"
            aria-label={`Close ${title}`}
            onClick={onClose}
            className="rounded-lg p-2 text-jarvis-muted transition-colors hover:bg-white/5 hover:text-jarvis-text"
          >
            <X size={16} />
          </button>
        </header>
        <div className="min-h-0 overflow-y-auto p-4">
          {children}
        </div>
      </section>
    </div>
  );
}
