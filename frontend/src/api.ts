type RuntimeConfig = { backendUrl?: string };

export function apiUrl(path: string): string {
  const runtime = (window as Window & { __RAG_CONFIG__?: RuntimeConfig }).__RAG_CONFIG__?.backendUrl?.trim();
  const envBase = (import.meta.env.VITE_API_BASE_URL as string | undefined)?.trim();
  let defaultBase = '';
  if (typeof window !== 'undefined') {
    const isLocal = window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1' || window.location.protocol === 'file:';
    if (isLocal && window.location.port !== '5000') {
      defaultBase = 'http://127.0.0.1:5000';
    }
  }
  const base = runtime || envBase || defaultBase;
  const normalizedPath = path.startsWith('/') ? path : `/${path}`;
  return base ? `${base.replace(/\/$/, '')}${normalizedPath}` : normalizedPath;
}
