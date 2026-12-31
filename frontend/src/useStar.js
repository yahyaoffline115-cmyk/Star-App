import { useCallback, useEffect, useRef, useState } from 'react';
import { api, streamUrl } from './api';
import { count } from './format';

const FEED_SIZE = 8;
const FLOW_LIMIT = 10;
const POINT_WINDOW_MS = 90_000;
const KNOWN_LIMIT = 600;

/**
 * All of Star's live state in one place.
 *
 * Events from the server can arrive hundreds per second during a stress test, so they
 * are collected in a buffer and applied to React state at most once per animation frame.
 * The chart reads its points from a ref every frame instead of re-rendering React.
 */
export function useStar() {
  const [ready, setReady] = useState(false);
  const [waking, setWaking] = useState(false);
  const [error, setError] = useState(null);
  const [connection, setConnection] = useState('connecting');
  const [accounts, setAccounts] = useState([]);
  const [stats, setStats] = useState(null);
  const [books, setBooks] = useState(null);
  const [settings, setSettings] = useState({ threshold: 50, paused: false, sandbox: true });
  const [model, setModel] = useState(null);
  const [feed, setFeed] = useState([]);
  const [queue, setQueue] = useState([]);
  const [flows, setFlows] = useState([]);
  const [selected, setSelected] = useState(null);
  const [stress, setStress] = useState({ running: false, summary: null, done: 0 });
  const [toast, setToast] = useState(null);

  const points = useRef([]);
  const known = useRef(new Map());
  const selectedId = useRef(null);
  const userPicked = useRef(false);
  const buffer = useRef([]);
  const frame = useRef(0);
  const lastFlowAt = useRef(0);
  const stressCount = useRef(0);
  const toastTimer = useRef(0);
  const thresholdTimer = useRef(0);

  const notify = useCallback((text, tone = 'blue') => {
    clearTimeout(toastTimer.current);
    setToast({ text, tone, id: Date.now() });
    toastTimer.current = setTimeout(() => setToast(null), 3800);
  }, []);

  const remember = (t) => {
    known.current.set(t.id, t);
    if (known.current.size > KNOWN_LIMIT) {
      const oldest = known.current.keys().next().value;
      known.current.delete(oldest);
    }
  };

  const select = useCallback((t, byUser = true) => {
    if (!t) return;
    if (byUser) userPicked.current = true;
    selectedId.current = t.id;
    setSelected(t);
  }, []);

  // Balances follow the stream: each posted transfer moves its amount from one account to another.
  const addMove = (deltas, t) => {
    if (t.status !== 'posted') return;
    deltas.set(t.from.id, (deltas.get(t.from.id) || 0) - t.amount_cents);
    deltas.set(t.to.id, (deltas.get(t.to.id) || 0) + t.amount_cents);
  };

  const load = useCallback(async () => {
    const data = await api('/v1/overview');
    const now = performance.now();
    const newest = data.recent.length ? Date.parse(data.recent[data.recent.length - 1].created_at) : Date.now();
    known.current.clear();
    points.current = data.recent.map((t) => {
      remember(t);
      return { id: t.id, risk: t.risk ?? 0, status: t.status, at: now - (newest - Date.parse(t.created_at)), born: -1e9 };
    });
    data.review_queue.forEach(remember);
    setAccounts(data.accounts);
    setStats(data.stats);
    setBooks(data.books);
    setSettings(data.settings);
    setModel(data.model);
    setFeed([...data.recent].reverse().slice(0, FEED_SIZE));
    setQueue(data.review_queue);
    if (!userPicked.current) {
      const first = data.review_queue[0] || data.recent[data.recent.length - 1];
      if (first) select(first, false);
    }
    setReady(true);
    setError(null);
  }, [select]);

  const flush = useCallback(() => {
    frame.current = 0;
    const events = buffer.current;
    buffer.current = [];
    if (!events.length) return;
    let latestStats = null;
    const fresh = [];
    const held = [];
    const reviewed = [];
    const moved = [];
    const deltas = new Map();
    const nowPerf = performance.now();
    for (const ev of events) {
      if (ev.stats) latestStats = ev.stats;
      if (ev.type === 'transfer') {
        const t = ev.transfer;
        if (ev.replayed) continue;
        addMove(deltas, t);
        if (t.kind !== 'card_payment') continue;
        remember(t);
        stressCount.current += 1;
        points.current.push({ id: t.id, risk: t.risk ?? 0, status: t.status, at: nowPerf, born: nowPerf });
        fresh.push(t);
        if (t.status === 'held') held.push(t);
        const wall = Date.now();
        if (wall - lastFlowAt.current > 90) {
          lastFlowAt.current = wall;
          moved.push({ ...t, flowKey: `${t.id}-${wall}` });
        }
      } else if (ev.type === 'review') {
        remember(ev.transfer);
        addMove(deltas, ev.transfer);
        reviewed.push(ev.transfer);
      } else if (ev.type === 'settings') {
        setSettings(ev.settings);
      } else if (ev.type === 'stress') {
        setStress({ running: false, summary: ev.summary, done: ev.summary.count });
        setBooks(ev.summary.books);
      } else if (ev.type === 'reset') {
        userPicked.current = false;
        points.current = [];
        load().catch((e) => setError(e.message));
        if (ev.reason === 'limit') notify(`The sandbox started fresh after ${count(ev.limit)} payments, so its free database never fills up.`, 'blue');
      }
    }
    const cutoff = nowPerf - POINT_WINDOW_MS;
    if (points.current.length && points.current[0].at < cutoff) {
      points.current = points.current.filter((p) => p.at >= cutoff);
    }
    if (reviewed.length) {
      const ids = new Map(reviewed.map((t) => [t.id, t]));
      points.current.forEach((p) => {
        if (ids.has(p.id)) p.status = ids.get(p.id).status;
      });
    }
    if (latestStats) setStats(latestStats);
    if (deltas.size) {
      setAccounts((prev) => prev.map((a) => (deltas.has(a.id) ? { ...a, balance_cents: a.balance_cents + deltas.get(a.id) } : a)));
    }
    if (fresh.length || reviewed.length) {
      const replaced = new Map(reviewed.map((t) => [t.id, t]));
      const newestFirst = [...fresh].reverse();
      setFeed((prev) => [...newestFirst, ...prev].slice(0, FEED_SIZE).map((t) => replaced.get(t.id) || t));
    }
    if (held.length || reviewed.length) {
      const done = new Set(reviewed.map((t) => t.id));
      const newestHeld = [...held].reverse();
      setQueue((prev) => [...newestHeld, ...prev].filter((t) => !done.has(t.id)).slice(0, 50));
    }
    if (moved.length) {
      const newestMoves = [...moved].reverse();
      setFlows((prev) => [...newestMoves, ...prev].slice(0, FLOW_LIMIT));
    }
    setStress((s) => (s.running ? { ...s, done: stressCount.current - s.base } : s));
    const current = selectedId.current;
    const update = reviewed.find((t) => t.id === current);
    if (update) setSelected(update);
    else if (!userPicked.current && held.length) select(held[held.length - 1], false);
  }, [load, select, notify]);

  useEffect(() => {
    let source;
    let wasDown = false;
    let stopped = false;
    let retryTimer = 0;
    // Free hosting sleeps when idle and can take a while to wake, so keep trying instead of giving up.
    const boot = async (attempt = 0) => {
      try {
        await load();
      } catch (e) {
        if (stopped) return;
        setError(e.message);
        retryTimer = setTimeout(() => boot(attempt + 1), Math.min(10_000, 1500 * (attempt + 1)));
      }
    };
    const wakingTimer = setTimeout(() => setWaking(true), 3000);
    boot();
    const connect = () => {
      source = new EventSource(streamUrl());
      source.onopen = () => {
        setConnection('live');
        if (wasDown) load().catch(() => {});
        wasDown = false;
      };
      source.onerror = () => {
        setConnection('offline');
        wasDown = true;
      };
      source.onmessage = (msg) => {
        buffer.current.push(JSON.parse(msg.data));
        if (!frame.current) frame.current = requestAnimationFrame(flush);
      };
    };
    connect();
    const booksTimer = setInterval(() => {
      api('/v1/ledger/check').then(setBooks).catch(() => {});
    }, 8000);
    return () => {
      stopped = true;
      clearTimeout(retryTimer);
      clearTimeout(wakingTimer);
      source && source.close();
      clearInterval(booksTimer);
      cancelAnimationFrame(frame.current);
    };
  }, [load, flush]);

  const setThreshold = useCallback((value) => {
    setSettings((s) => ({ ...s, threshold: value }));
    clearTimeout(thresholdTimer.current);
    thresholdTimer.current = setTimeout(() => {
      api('/v1/settings', { method: 'PATCH', body: { threshold: value } }).catch((e) => notify(e.message, 'amber'));
    }, 180);
  }, [notify]);

  const togglePause = useCallback(() => {
    setSettings((s) => {
      api('/v1/settings', { method: 'PATCH', body: { paused: !s.paused } }).catch((e) => notify(e.message, 'amber'));
      return { ...s, paused: !s.paused };
    });
  }, [notify]);

  const simulate = useCallback(async (fraud) => {
    try {
      const t = await api('/v1/simulate', { method: 'POST', body: { fraud } });
      select(t);
      if (fraud) notify(t.status === 'held' ? 'Fraud attempt caught and held for review.' : 'That fraud attempt slipped past the model.', t.status === 'held' ? 'amber' : 'gray');
    } catch (e) {
      notify(e.message, 'amber');
    }
  }, [notify, select]);

  const retryLast = useCallback(async () => {
    try {
      const r = await api('/v1/simulate/retry', { method: 'POST' });
      notify(r.replayed ? `Retry caught. Same key as payment #${r.transfer.id}, so nothing was charged twice.` : 'Sent.', 'blue');
    } catch (e) {
      notify(e.message, 'amber');
    }
  }, [notify]);

  const review = useCallback(async (id, approve) => {
    try {
      const t = await api(`/v1/transfers/${id}/${approve ? 'approve' : 'reject'}`, { method: 'POST' });
      notify(approve ? (t.status === 'posted' ? `Approved. ${t.from.name}'s payment posted.` : 'Approved, but the customer no longer has the money.') : 'Rejected. No money moved.', approve ? 'blue' : 'gray');
    } catch (e) {
      notify(e.message, 'amber');
    }
  }, [notify]);

  const runStress = useCallback(async () => {
    stressCount.current = 0;
    setStress({ running: true, summary: null, done: 0, base: 0 });
    try {
      const summary = await api('/v1/stress', { method: 'POST', body: { count: 1000 } });
      setStress({ running: false, summary, done: summary.count });
      setBooks(summary.books);
    } catch (e) {
      setStress((s) => ({ ...s, running: false }));
      notify(e.message, 'amber');
    }
  }, [notify]);

  const reset = useCallback(async () => {
    try {
      await api('/v1/reset', { method: 'POST' });
      setStress({ running: false, summary: null, done: 0 });
      notify('Sandbox reset. Fresh accounts, empty ledger.', 'blue');
    } catch (e) {
      notify(e.message, 'amber');
    }
  }, [notify]);

  const lookup = useCallback((id) => known.current.get(id) || null, []);

  return {
    ready, waking, error, connection, accounts, stats, books, settings, model, feed, queue, flows, selected, stress, toast,
    points, lookup, select, setThreshold, togglePause, simulate, retryLast, review, runStress, reset,
  };
}
