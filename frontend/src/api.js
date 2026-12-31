// Empty by default: the API serves the dashboard, so requests go to the same address.
// In development Vite proxies /v1 to the local API. Set VITE_API_URL only if the
// dashboard is hosted somewhere else.
const BASE = (import.meta.env.VITE_API_URL || '').replace(/\/$/, '');

export async function api(path, { method = 'GET', body, headers } = {}) {
  const res = await fetch(BASE + path, {
    method,
    headers: { 'content-type': 'application/json', ...(headers || {}) },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || data.detail || `Request failed (${res.status})`);
  return data;
}

export const streamUrl = () => `${BASE}/v1/stream`;
