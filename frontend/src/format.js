export const money = (cents, { compact = false } = {}) => {
  const value = (cents || 0) / 100;
  if (compact && Math.abs(value) >= 10_000) {
    return '$' + new Intl.NumberFormat('en-US', { notation: 'compact', maximumFractionDigits: 1 }).format(value);
  }
  return value.toLocaleString('en-US', { style: 'currency', currency: 'USD' });
};

export const count = (n) => (n ?? 0).toLocaleString('en-US');

export const pct = (x) => (x == null ? '—' : `${Math.round(x * 100)}%`);

export const clockTime = (iso) =>
  iso ? new Date(iso).toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', second: '2-digit' }) : '';

export const hourOfDay = (h) => {
  if (h == null) return '';
  const hr = Math.floor(h);
  const min = Math.floor((h - hr) * 60);
  const suffix = hr < 12 ? 'AM' : 'PM';
  return `${hr % 12 === 0 ? 12 : hr % 12}:${String(min).padStart(2, '0')} ${suffix}`;
};

// Risk is 0-100. Show one decimal under 1 so tiny scores don't all read as 0.
export const risk = (r) => (r == null ? '—' : r < 1 ? r.toFixed(1) : Math.round(r).toString());

// What each model input means. V1-V28 come from the bank already anonymized.
export const featureLabel = (reason) => {
  if (reason.feature === 'Amount') return { name: 'Amount', detail: money(Math.round(reason.value * 100)) };
  if (reason.feature === 'Hour') return { name: 'Time of day', detail: hourOfDay(reason.value) };
  return { name: `Signal ${reason.feature}`, detail: 'anonymized by the bank' };
};

export const STATUS = {
  posted: { label: 'Posted', tone: 'blue' },
  held: { label: 'Held for review', tone: 'amber' },
  declined: { label: 'Declined', tone: 'gray' },
  rejected: { label: 'Rejected', tone: 'gray' },
};

export const ACTION = {
  block: { label: 'Block', tone: 'red' },
  allow: { label: 'Allow', tone: 'green' },
  review: { label: 'Review', tone: 'amber' },
};

export const KIND = { refund: 'Refund', chargeback: 'Chargeback', chargeback_fee: 'Chargeback fee' };
