import { useEffect, useState } from 'react';
import { count } from '../format';

const MODES = [
  ['up', 'Up'],
  ['flaky', 'Flaky'],
  ['down', 'Down'],
];

function outcome(d, now) {
  if (d.status === 'delivered') return { text: d.duplicate ? 'Delivered · repeat ignored' : `Delivered · ${d.last_status}`, tone: 'green' };
  if (d.status === 'dead') return { text: `Gave up after ${d.attempts} tries`, tone: 'gray' };
  if (!d.attempts) return { text: 'Sending…', tone: 'blue' };
  const left = d.retry_in_s == null ? 0 : Math.max(0, Math.ceil(d.retry_in_s - (now - d.receivedAt) / 1000));
  return { text: `${d.last_status ?? 'No answer'} · retry in ${left}s`, tone: 'amber' };
}

export default function Webhooks({ webhooks, sandbox, onMode }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  const { counts = {}, recent = [], mode, policy } = webhooks;
  return (
    <section className="card webhooks" aria-labelledby="webhooks-title">
      <div className="webhooks-head">
        <div className="webhooks-copy">
          <h2 id="webhooks-title">Webhooks</h2>
          <p className="muted small">
            Each payment event is signed with HMAC-SHA256 and sent to its merchant. A failed send is retried after about 2, 4, 8 seconds and so on, up to a minute apart,
            and gives up after {policy?.max_attempts ?? 8} tries. Merchants ignore an event they have already handled, so a retry is never processed twice.
          </p>
        </div>
        <div className="mode">
          <span className="muted small">Merchant servers</span>
          <div className="segmented" role="radiogroup" aria-label="Merchant servers">
            {MODES.map(([id, label]) => (
              <button
                key={id}
                type="button"
                role="radio"
                aria-checked={mode === id}
                disabled={!sandbox}
                className={mode === id ? `seg is-on seg-${id}` : 'seg'}
                onClick={() => onMode(id)}
              >
                {label}
              </button>
            ))}
          </div>
        </div>
      </div>
      <div className="mini-stats four">
        <div>
          <span className="stat-num num">{count(counts.delivered)}</span>
          <span className="muted small">Delivered</span>
        </div>
        <div>
          <span className="stat-num num amber">{count(counts.retrying)}</span>
          <span className="muted small">Retrying</span>
        </div>
        <div>
          <span className="stat-num num">{count(counts.dead)}</span>
          <span className="muted small">Gave up</span>
        </div>
        <div>
          <span className="stat-num num">{count(counts.duplicates_ignored)}</span>
          <span className="muted small">Repeats ignored</span>
        </div>
      </div>
      <div className="hook-table" role="table" aria-label="Latest webhook deliveries">
        <div className="hook-row hook-cols muted" role="row">
          <span role="columnheader">Event</span>
          <span role="columnheader">Merchant</span>
          <span role="columnheader">Try</span>
          <span role="columnheader">Result</span>
        </div>
        {recent.length === 0 && <div className="empty">Deliveries show up here as payments come in.</div>}
        {recent.slice(0, 8).map((d) => {
          const o = outcome(d, now);
          return (
            <div key={d.id} className="hook-row" role="row">
              <span role="cell" className="hook-event">
                <code>{d.type}</code>
                <span className="muted small">{d.event_id}</span>
              </span>
              <span role="cell" className="hook-merchant">
                {d.merchant}
              </span>
              <span role="cell" className="num">
                {d.attempts || 1}
              </span>
              <span role="cell">
                <span className={`pill tone-${o.tone}`}>{o.text}</span>
              </span>
            </div>
          );
        })}
      </div>
    </section>
  );
}
