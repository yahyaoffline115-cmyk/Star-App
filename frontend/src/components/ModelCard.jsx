import { pct } from '../format';

function Compare({ label, ours, base, hint, format = (v) => v.toFixed(3) }) {
  return (
    <div className="compare">
      <div className="compare-head">
        <span>{label}</span>
        <span className="muted small">{hint}</span>
      </div>
      <div className="compare-bars">
        <div className="compare-line">
          <span className="compare-name">LightGBM</span>
          <div className="bar-track">
            <div className="bar-fill ours" style={{ width: `${Math.max(2, ours * 100)}%` }} />
          </div>
          <span className="num strong">{format(ours)}</span>
        </div>
        <div className="compare-line">
          <span className="compare-name muted">Baseline</span>
          <div className="bar-track">
            <div className="bar-fill base" style={{ width: `${Math.max(2, base * 100)}%` }} />
          </div>
          <span className="num muted">{format(base)}</span>
        </div>
      </div>
    </div>
  );
}

export default function ModelCard({ model }) {
  if (!model || !model.metrics) return null;
  const m = model.metrics;
  const b = model.baseline;
  const top = model.importance.slice(0, 6);
  return (
    <section className="card model" aria-labelledby="model-title">
      <div className="card-head">
        <h2 id="model-title">The model</h2>
        {model.stand_in ? <span className="pill tone-amber">Stand-in: fake data</span> : <span className="pill tone-green">Real card data</span>}
      </div>
      <p className="muted small">{model.data}. Scores come from the last 15% of the timeline, which the model never saw while training or picking its line.</p>
      <div className="model-grid">
        <Compare label="Precision-recall AUC" hint="the fair score when fraud is rare" ours={m.pr_auc} base={b.pr_auc} />
        <Compare label="Catch rate" hint="fraud it holds" ours={m.catch_rate} base={b.catch_rate} format={pct} />
        <Compare label="Flag accuracy" hint="holds that were real fraud" ours={m.flag_accuracy} base={b.flag_accuracy} format={pct} />
        <div className="compare importance">
          <div className="compare-head">
            <span>What it leans on most</span>
            <span className="muted small">share of the model's gain</span>
          </div>
          {top.map((f) => (
            <div className="compare-line" key={f.feature}>
              <span className="compare-name">{f.feature === 'Hour' ? 'Time of day' : f.feature === 'Amount' ? 'Amount' : `Signal ${f.feature}`}</span>
              <div className="bar-track">
                <div className="bar-fill ours" style={{ width: `${Math.max(2, (f.share / top[0].share) * 100)}%` }} />
              </div>
              <span className="num muted">{pct(f.share)}</span>
            </div>
          ))}
        </div>
      </div>
      <p className="muted small">
        {m.trees} trees. On the test set: {m.caught} frauds caught, {m.missed} missed, {m.false_alarms} false alarms out of{' '}
        {(m.caught + m.missed + m.false_alarms + m.true_negatives).toLocaleString('en-US')} payments.
      </p>
    </section>
  );
}
