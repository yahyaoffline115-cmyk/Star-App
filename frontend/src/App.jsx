import { AnimatePresence, motion } from 'framer-motion';
import { useCallback } from 'react';
import AnimatedNumber from './components/AnimatedNumber';
import Disputes from './components/Disputes';
import Feed from './components/Feed';
import FlowMap from './components/FlowMap';
import ModelCard from './components/ModelCard';
import PaymentDetail from './components/PaymentDetail';
import ReviewQueue from './components/ReviewQueue';
import RiskStream from './components/RiskStream';
import Rules from './components/Rules';
import StressTest from './components/StressTest';
import Webhooks from './components/Webhooks';
import { count, money } from './format';
import { useStar } from './useStar';

const fmtCount = (v) => count(Math.round(v));
const fmtMoney = (v) => money(Math.round(v));

function StarMark({ size = 28 }) {
  return (
    <span className="mark" style={{ width: size, height: size }} aria-hidden="true">
      <svg width={size * 0.62} height={size * 0.62} viewBox="0 0 24 24">
        <path d="M12 2.8l2.7 5.8 6.4.7-4.8 4.4 1.3 6.3L12 16.9 6.4 20l1.3-6.3-4.8-4.4 6.4-.7z" fill="#fff" />
      </svg>
    </span>
  );
}

export default function App() {
  const star = useStar();
  const { stats, books, settings, model, queue, selected, connection } = star;
  const { lookup, select, selectById } = star;
  const pickFromChart = useCallback((t) => select(t), [select]);
  const pickPayment = useCallback(
    (id) => {
      selectById(id);
      const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      requestAnimationFrame(() => document.querySelector('.detail')?.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'center' }));
    },
    [selectById],
  );

  if (!star.ready) {
    return (
      <div className="boot">
        <StarMark size={44} />
        {star.waking ? (
          <>
            <p>Waking up the server…</p>
            <p className="muted small boot-note">
              Star runs on free hosting that sleeps when nobody is using it, so the first visit can take up to a minute. This page connects by itself.
            </p>
          </>
        ) : (
          <p className="muted">Connecting to Star…</p>
        )}
      </div>
    );
  }

  const live = connection === 'live' && !settings.paused;
  return (
    <div className="app">
      <div className="glow" aria-hidden="true" />
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <StarMark />
            <span className="brand-name">Star</span>
            <span className="pill tone-blue">Sandbox</span>
            <span className={`pill ${live ? 'tone-cyan' : 'tone-gray'}`}>
              <span className={live ? 'dot pulse' : 'dot'} />
              {connection === 'offline' ? 'Reconnecting' : settings.paused ? 'Paused' : 'Live'}
            </span>
          </div>
          <span className="muted small">
            {model?.stand_in ? 'Stand-in model on fake data' : `${model?.name} trained on real card transactions`}
          </span>
        </div>
      </header>

      <main className="page">
        <div className="hero">
          <div className="hero-copy">
            <span className="eyebrow">Payments ledger · fraud check</span>
            <h1>Every payment, checked before it moves.</h1>
            <p className="lede">
              Star scores each card payment the moment it arrives. Safe ones post to a double-entry ledger in milliseconds. Risky ones wait for a person, and
              no money moves until they decide.
            </p>
            <div className="kpis">
              <div className="kpi">
                <span className="kpi-label">Payments checked</span>
                <AnimatedNumber className="kpi-value num" value={stats?.payments ?? 0} format={fmtCount} />
                <span className="muted small">{stats?.p50_ms != null ? `About ${stats.p50_ms.toFixed(1)} ms each` : 'Waiting for traffic'}</span>
              </div>
              <div className="kpi">
                <span className="kpi-label">Fraud stopped</span>
                <AnimatedNumber className="kpi-value num amber" value={stats?.blocked_fraud_cents ?? 0} format={fmtMoney} />
                <span className="muted small">
                  {count(stats?.caught)} caught · {count(stats?.missed)} missed
                </span>
              </div>
              <div className="kpi">
                <span className="kpi-label">Waiting for review</span>
                <AnimatedNumber className="kpi-value num" value={Math.max(stats?.held ?? 0, queue.length)} format={fmtCount} />
                <span className="muted small">{count(stats?.false_alarms)} false alarms so far</span>
              </div>
              <div className="kpi">
                <span className="kpi-label">Books</span>
                <span className={books?.balanced ? 'kpi-value balanced' : 'kpi-value amber'}>
                  {books?.balanced ? (
                    <>
                      <svg width="22" height="22" viewBox="0 0 22 22" aria-hidden="true">
                        <circle cx="11" cy="11" r="9.5" fill="none" stroke="currentColor" strokeWidth="1.8" />
                        <path d="M6.8 11.3l2.8 2.8 5.6-5.9" fill="none" stroke="currentColor" strokeWidth="1.9" strokeLinecap="round" strokeLinejoin="round" />
                      </svg>
                      Balanced
                    </>
                  ) : (
                    'Off'
                  )}
                </span>
                <span className="muted small">Every entry sums to {money(books?.entries_sum_cents ?? 0)}</span>
              </div>
            </div>
          </div>
          <section className="card flow" aria-labelledby="flow-title">
            <div className="card-head">
              <h2 id="flow-title">Money flow</h2>
              <span className="muted small">Blue posts. Amber stops at the check.</span>
            </div>
            <div className="flow-stage">
              <FlowMap accounts={star.accounts} flows={star.flows} />
            </div>
          </section>
        </div>

        <section className="card stream" aria-labelledby="stream-title">
          <div className="stream-head">
            <div>
              <h2 id="stream-title">Live risk stream</h2>
              <p className="muted small">Each dot is a payment from the held-out test set, replayed as live traffic. Anything above the line is held.</p>
            </div>
            <div className="actions">
              <button type="button" className="btn btn-glass" onClick={star.togglePause}>
                {settings.paused ? 'Resume' : 'Pause'}
              </button>
              <button type="button" className="btn btn-glass" onClick={() => star.simulate(false)}>
                Send a normal payment
              </button>
              <button type="button" className="btn btn-amber" onClick={() => star.simulate(true)}>
                Send a fraud attempt
              </button>
            </div>
          </div>
          <RiskStream points={star.points} threshold={settings.threshold} selectedId={selected?.id} lookup={lookup} onPick={pickFromChart} />
          <div className="threshold">
            <label htmlFor="threshold">
              Hold payments with risk of at least <strong className="amber num">{Math.round(settings.threshold)}</strong>
            </label>
            <input
              id="threshold"
              type="range"
              min="1"
              max="99"
              step="1"
              value={Math.round(settings.threshold)}
              onChange={(e) => star.setThreshold(Number(e.target.value))}
            />
            <button type="button" className="btn btn-glass btn-small" onClick={star.retryLast}>
              Retry the last payment
            </button>
          </div>
        </section>

        <div className="row">
          <Feed feed={star.feed} selectedId={selected?.id} onPick={star.select} />
          <PaymentDetail t={selected} detail={star.detail} threshold={settings.threshold} onReview={star.review} onRefund={star.refund} />
        </div>

        <div className="row">
          <ReviewQueue queue={queue} waiting={stats?.held} onPick={star.select} onReview={star.review} selectedId={selected?.id} />
          <Rules
            rules={star.rules}
            schema={star.ruleSchema}
            merchants={star.accounts.filter((a) => a.kind === 'merchant')}
            sandbox={settings.sandbox}
            onAdd={star.addRule}
            onToggle={star.toggleRule}
            onDelete={star.deleteRule}
          />
        </div>

        <div className="row">
          <Disputes disputes={star.disputes} stats={stats} settings={settings} onPick={pickPayment} />
          <StressTest stress={star.stress} onRun={star.runStress} />
        </div>

        <Webhooks webhooks={star.webhooks} sandbox={settings.sandbox} onMode={star.setMerchantMode} />

        <ModelCard model={model} />

        <footer className="footer">
          <span className="muted small">
            Data: Credit Card Fraud Detection dataset by Worldline and the Machine Learning Group at ULB, via Kaggle. Customers and merchants are made up.
          </span>
          {settings.sandbox && (
            <button type="button" className="btn btn-link" onClick={star.reset}>
              Reset sandbox
            </button>
          )}
        </footer>
      </main>

      <div className="toast-zone" aria-live="polite">
        <AnimatePresence>
          {star.toast && (
            <motion.div
              key={star.toast.id}
              className={`toast tone-${star.toast.tone}`}
              initial={{ opacity: 0, y: 16, scale: 0.98 }}
              animate={{ opacity: 1, y: 0, scale: 1 }}
              exit={{ opacity: 0, y: 8 }}
              transition={{ type: 'spring', stiffness: 380, damping: 30 }}
            >
              {star.toast.text}
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    </div>
  );
}
