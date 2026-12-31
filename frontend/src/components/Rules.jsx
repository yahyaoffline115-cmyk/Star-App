import { AnimatePresence, motion } from 'framer-motion';
import { useState } from 'react';
import { ACTION, count } from '../format';
import { spring, usePrefersReducedMotion } from '../motion';

const BLANK = { field: 'amount', op: '>', value: '' };
const PLACEHOLDER = { amount: '2000', risk: '80', hour: '4' };

function ClauseEditor({ index, clause, schema, merchants, onChange, onRemove }) {
  const field = schema.fields.find((f) => f.id === clause.field);
  const isMerchant = field?.kind === 'merchant';
  const ops = isMerchant ? schema.merchant_ops : schema.number_ops;
  const pickField = (id) => {
    const next = schema.fields.find((f) => f.id === id);
    onChange(next.kind === 'merchant' ? { field: id, op: 'is', value: merchants[0]?.id ?? '' } : { field: id, op: '>', value: '' });
  };
  return (
    <div className="clause">
      <span className="clause-join muted small">{index === 0 ? 'When' : 'and'}</span>
      <select aria-label={`Condition ${index + 1}: what to check`} value={clause.field} onChange={(e) => pickField(e.target.value)}>
        {schema.fields.map((f) => (
          <option key={f.id} value={f.id}>
            {f.label}
          </option>
        ))}
      </select>
      <select aria-label={`Condition ${index + 1}: comparison`} value={clause.op} onChange={(e) => onChange({ ...clause, op: e.target.value })}>
        {ops.map((o) => (
          <option key={o} value={o}>
            {o}
          </option>
        ))}
      </select>
      {isMerchant ? (
        <select aria-label={`Condition ${index + 1}: merchant`} value={clause.value} onChange={(e) => onChange({ ...clause, value: e.target.value })}>
          {merchants.map((m) => (
            <option key={m.id} value={m.id}>
              {m.name}
            </option>
          ))}
        </select>
      ) : (
        <input
          aria-label={`Condition ${index + 1}: value`}
          type="number"
          inputMode="decimal"
          min="0"
          step="any"
          placeholder={PLACEHOLDER[clause.field]}
          value={clause.value}
          onChange={(e) => onChange({ ...clause, value: e.target.value })}
        />
      )}
      {onRemove && (
        <button type="button" className="icon-btn" aria-label={`Remove condition ${index + 1}`} onClick={onRemove}>
          ×
        </button>
      )}
    </div>
  );
}

export default function Rules({ rules, schema, merchants, sandbox, onAdd, onToggle, onDelete }) {
  const reduced = usePrefersReducedMotion();
  const [action, setAction] = useState('review');
  const [clauses, setClauses] = useState([BLANK]);
  const [busy, setBusy] = useState(false);
  const full = schema && rules.length >= schema.max_rules;
  const complete = clauses.every((c) => c.value !== '' && c.value != null);

  const submit = async (e) => {
    e.preventDefault();
    if (!complete || busy) return;
    setBusy(true);
    const body = { action, clauses: clauses.map((c) => ({ ...c, value: c.field === 'merchant' ? c.value : Number(c.value) })) };
    const ok = await onAdd(body);
    setBusy(false);
    if (ok) setClauses([BLANK]);
  };

  return (
    <section className="card rules" aria-labelledby="rules-title">
      <div className="card-head">
        <h2 id="rules-title">Fraud rules</h2>
        <span className="pill tone-gray">{count(rules.filter((r) => r.enabled).length)} on</span>
      </div>
      <p className="muted small">Checked next to the model on every payment. Block wins, then allow, then review. When nothing matches, the risk score decides.</p>
      <ul className="rule-list">
        <AnimatePresence initial={false}>
          {rules.map((r) => {
            const a = ACTION[r.action];
            return (
              <motion.li
                key={r.id}
                layout={!reduced}
                initial={reduced ? false : { opacity: 0, y: -8 }}
                animate={{ opacity: 1, y: 0 }}
                exit={reduced ? { opacity: 0 } : { opacity: 0, x: 30 }}
                transition={spring}
                className={r.enabled ? 'rule-row' : 'rule-row is-off'}
              >
                <span className={`pill tone-${a.tone} rule-action`}>{a.label}</span>
                <span className="rule-main">
                  <span className="rule-name">{r.name}</span>
                  <span className="muted small">
                    {r.description} · <span className="num">{count(r.hits)}</span> {r.hits === 1 ? 'payment' : 'payments'}
                  </span>
                </span>
                <label className="switch">
                  <input
                    type="checkbox"
                    checked={r.enabled}
                    disabled={!sandbox}
                    onChange={(e) => onToggle(r.id, e.target.checked)}
                    aria-label={`${r.name}: ${r.enabled ? 'on' : 'off'}`}
                  />
                  <span aria-hidden="true" />
                </label>
                {sandbox && (
                  <button type="button" className="icon-btn" aria-label={`Delete the rule ${r.name}`} onClick={() => onDelete(r.id)}>
                    ×
                  </button>
                )}
              </motion.li>
            );
          })}
        </AnimatePresence>
      </ul>
      {sandbox && schema && (
        <form className="rule-form" onSubmit={submit}>
          <div className="rule-form-head">
            <span className="strong">New rule</span>
            <div className="segmented" role="radiogroup" aria-label="What the new rule does">
              {schema.actions.map((id) => (
                <button key={id} type="button" role="radio" aria-checked={action === id} className={action === id ? `seg is-on seg-${id}` : 'seg'} onClick={() => setAction(id)}>
                  {ACTION[id].label}
                </button>
              ))}
            </div>
          </div>
          {clauses.map((c, i) => (
            <ClauseEditor
              key={i}
              index={i}
              clause={c}
              schema={schema}
              merchants={merchants}
              onChange={(next) => setClauses((cs) => cs.map((x, j) => (j === i ? next : x)))}
              onRemove={clauses.length > 1 ? () => setClauses((cs) => cs.filter((_, j) => j !== i)) : null}
            />
          ))}
          <div className="rule-form-foot">
            {clauses.length < schema.max_clauses ? (
              <button type="button" className="btn btn-link" onClick={() => setClauses((cs) => [...cs, BLANK])}>
                + Add a condition
              </button>
            ) : (
              <span />
            )}
            <button type="submit" className="btn btn-small btn-primary" disabled={!complete || busy || full}>
              {full ? 'Rule limit reached' : 'Add rule'}
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
