import { count } from '../format';
import Gauge from './Gauge';

export default function StressTest({ stress, onRun }) {
  const { running, summary, done } = stress;
  const progress = running ? Math.min(0.98, (done || 0) / 1000) : summary ? 1 : 0;
  return (
    <section className="card stress" aria-labelledby="stress-title">
      <div className="card-head">
        <h2 id="stress-title">Stress test</h2>
      </div>
      <p className="muted small">
        1,000 real payments fired at the API at once, with retries racing their originals. The books have to balance to the cent.
      </p>
      <div className="stress-body">
        <Gauge value={progress} size={150} stroke={12} color="#7D7AFF" label="Stress test progress">
          <span className="gauge-value num">{running ? count(Math.min(done || 0, 1000)) : summary ? '1,000' : '0'}</span>
          <span className="muted small">of 1,000</span>
        </Gauge>
        <div className="stress-stats">
          <div>
            <span className="stat-num num">{summary ? count(summary.posted) : '—'}</span>
            <span className="muted small">Posted</span>
          </div>
          <div>
            <span className="stat-num num">{summary ? count(summary.held) : '—'}</span>
            <span className="muted small">Held</span>
          </div>
          <div>
            <span className="stat-num num">{summary ? count(summary.retries_caught) : '—'}</span>
            <span className="muted small">Retries caught</span>
          </div>
          <div>
            <span className="stat-num num">{summary ? `${Math.round(summary.per_second)}/s` : '—'}</span>
            <span className="muted small">Throughput</span>
          </div>
          <div>
            <span className="stat-num num">{summary ? `${summary.p50_ms.toFixed(1)} ms` : '—'}</span>
            <span className="muted small">Typical (p50)</span>
          </div>
          <div>
            <span className="stat-num num">{summary ? `${summary.p95_ms.toFixed(0)} ms` : '—'}</span>
            <span className="muted small">Slowest 5% (p95)</span>
          </div>
        </div>
      </div>
      <button type="button" className="btn btn-light btn-wide" onClick={onRun} disabled={running}>
        {running ? 'Running…' : 'Run 1,000 payments'}
      </button>
      <span className="muted small center" aria-live="polite">
        {summary
          ? summary.books.balanced
            ? `Done in ${(summary.total_ms / 1000).toFixed(1)} s. Every entry still sums to $0.00.`
            : 'The books did not balance. Check /v1/ledger/check.'
          : 'Not run yet'}
      </span>
    </section>
  );
}
