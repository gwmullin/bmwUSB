import { fetchJson } from './api.js';

// Board tab: the board's own health, recorded by boardstats.py
// (doc/BoardStats.md). One chart per group of values (CPU, temperatures,
// encoder, disks, ...), all on the same time axis with a shared crosshair.
// The OBD tab (obdlive.js) reuses the controller and charts with its own
// endpoint, which answers in the same shape.

const ENDPOINT = 'cgi-bin/boardstats.sh';

export const RANGES = {
  live: { label: 'Live', seconds: 600 },
  '15m': { label: '15 min', seconds: 900 },
  '1h': { label: '1 h', seconds: 3600 },
  '3h': { label: '3 h', seconds: 3 * 3600 },
  '24h': { label: '24 h', seconds: 86400 },
  '7d': { label: '7 d', seconds: 7 * 86400 },
};

// Groups drawn from 0 to 100 % (or with axis: 'percent' in the answer)
const PERCENT_FIXED = new Set(['cpu', 'encoder', 'accel', 'disk_util', 'mem', 'space']);
// Groups whose lines that stay at 0 are listed in a note instead of drawn
// (a board has many video decoders etc. that are never used here)
const HIDE_IDLE = new Set(['accel']);
// Groups whose axis needn't start at zero (or axis: 'float')
const FLOATING = new Set(['temp', 'freq', 'power']);
// Not drawn as charts (shown in the tiles, or as shading)
const NOT_CHARTED = new Set(['status']);

// Categorical slots in fixed order (validated light and dark steps). A group
// with more than eight series reuses the hues with a dashed line.
const SERIES_LIGHT = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'];
const SERIES_DARK = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'];
const DASHES = [[], [6, 4], [2, 3]];

// ---------------------------------------------------------------------------
// Pure helpers (tested in tests/test_webui_boardstats.mjs)
// ---------------------------------------------------------------------------

/** Join two answers {columns, samples}: union of the columns, rows sorted by
 * time, a sample in both kept once (the newer answer wins). */
export function mergeData(a, b) {
  if (!a || !a.columns) return b ? { columns: [...b.columns], samples: [...b.samples] } : null;
  if (!b || !b.columns) return a;
  const columns = [...a.columns];
  for (const c of b.columns) if (!columns.includes(c)) columns.push(c);
  const remap = (data) => {
    const idx = data.columns.map((c) => columns.indexOf(c));
    return data.samples.map((row) => {
      const out = new Array(columns.length).fill(null);
      row.forEach((v, i) => {
        out[idx[i]] = v;
      });
      return out;
    });
  };
  const byT = new Map();
  for (const row of remap(a)) byT.set(Math.round(row[0]), row);
  for (const row of remap(b)) byT.set(Math.round(row[0]), row);
  const samples = [...byT.values()].sort((x, y) => x[0] - y[0]);
  return { columns, samples };
}

/** Drop samples older than `from`. */
export function trimData(data, from) {
  if (!data) return data;
  const i = data.samples.findIndex((r) => r[0] >= from);
  return { columns: data.columns, samples: i < 0 ? [] : data.samples.slice(i) };
}

/** Index of the sample nearest to time t (samples sorted by time), or -1. */
export function nearestIndex(samples, t) {
  if (!samples.length) return -1;
  let lo = 0;
  let hi = samples.length - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (samples[mid][0] < t) lo = mid + 1;
    else hi = mid;
  }
  if (lo > 0 && Math.abs(samples[lo - 1][0] - t) <= Math.abs(samples[lo][0] - t)) return lo - 1;
  return lo;
}

/** [[t, v], ...] runs of one column, split where a value is missing or the
 * samples are further apart than maxGap seconds (board off). */
export function segments(samples, col, maxGap) {
  const out = [];
  let cur = [];
  let lastT = null;
  for (const row of samples) {
    const v = row[col];
    const t = row[0];
    if (v == null || (lastT != null && t - lastT > maxGap)) {
      if (cur.length) out.push(cur);
      cur = [];
    }
    if (v != null) cur.push([t, v]);
    lastT = t;
  }
  if (cur.length) out.push(cur);
  return out;
}

/** Round axis steps covering [min, max] with about `count` ticks. */
export function niceTicks(min, max, count = 4) {
  if (!(max > min)) max = min + 1;
  const raw = (max - min) / count;
  const mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || 10 * mag;
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks = [];
  for (let v = lo; v <= hi + step / 1e6; v += step) ticks.push(Number(v.toFixed(10)));
  return { lo, hi, step, ticks };
}

const TIME_STEPS = [60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400];

/** Time ticks (epoch seconds, on local-time boundaries) for [from, to]. */
export function timeTicks(from, to, count = 6, tzOffsetMin = new Date(to * 1000).getTimezoneOffset()) {
  const span = to - from;
  const step = TIME_STEPS.find((s) => span / s <= count) || 86400 * Math.ceil(span / 86400 / count);
  const shift = -tzOffsetMin * 60; // local time = utc + shift
  const first = Math.ceil((from + shift) / step) * step - shift;
  const ticks = [];
  for (let t = first; t <= to; t += step) ticks.push(t);
  return { step, ticks };
}

/** Columns of one group that have at least one value; `idle` when every
 * value is 0. */
export function groupColumns(data, meta, group) {
  if (!data) return [];
  return data.columns
    .map((c, i) => ({ c, i }))
    .filter(({ c, i }) => c !== 't' && meta[c]?.group === group && data.samples.some((r) => r[i] != null))
    .map(({ c, i }) => ({ c, i, idle: !data.samples.some((r) => r[i] != null && r[i] !== 0) }));
}

/** Values for the summary tiles from the newest sample. */
export function summarize(data, meta) {
  const out = {};
  if (!data || !data.samples.length) return out;
  const row = data.samples[data.samples.length - 1];
  const val = (c) => {
    const i = data.columns.indexOf(c);
    return i < 0 ? null : row[i];
  };
  const maxOf = (pred) => {
    let best = null;
    data.columns.forEach((c, i) => {
      if (c !== 't' && pred(c, meta[c] || {}) && row[i] != null && (best == null || row[i] > best)) best = row[i];
    });
    return best;
  };
  out.t = row[0];
  out.cpu = val('cpu');
  out.iowait = val('iowait');
  out.load1 = val('load1');
  out.temp = maxOf((c, m) => m.group === 'temp');
  // hardware counters where there are some (MPP), else ffmpeg's CPU use
  const hw = (c, m) => m.group === 'encoder' && c.startsWith('mpp_');
  out.encoderIsCpu = !data.columns.some((c) => hw(c, meta[c] || {}));
  out.encoder = out.encoderIsCpu ? val('ffmpeg_cpu') : maxOf(hw);
  out.await = maxOf((c, m) => m.group === 'disk_await');
  out.mem = val('mem_used');
  out.usb = val('usb_host');
  out.throttled = val('throttled');
  return out;
}

/** "12.3" / "45" / "0.05": enough digits to read, no more. */
export function fmtValue(v) {
  if (v == null || !Number.isFinite(v)) return '–';
  const a = Math.abs(v);
  if (a >= 100) return v.toFixed(0);
  if (a >= 10) return v.toFixed(1);
  if (a >= 1) return v.toFixed(2).replace(/\.?0+$/, '') || '0';
  if (a === 0) return '0';
  return v.toFixed(2);
}

/** An axis label: as many decimals as the tick step needs. */
export function fmtTick(v, step) {
  const decimals = Math.min(3, (String(Number(step.toPrecision(6))).split('.')[1] || '').length);
  return v.toFixed(decimals);
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------

const timeFmt = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit' });
const timeSecFmt = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const dayFmt = new Intl.DateTimeFormat(undefined, { weekday: 'short', day: 'numeric' });
const fullFmt = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit',
});

function isDark() {
  const theme = document.documentElement.dataset.theme;
  if (theme === 'dark') return true;
  if (theme === 'light') return false;
  return window.matchMedia?.('(prefers-color-scheme: dark)').matches ?? false;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

class Chart {
  constructor(ctrl, group) {
    this.ctrl = ctrl;
    this.group = group;
    this.hidden = new Set();
    this.series = [];

    this.card = el('article', 'card bs-chart-card');
    const header = el('div', 'card-header');
    const h = el('h2', null, group.title);
    if (group.unit) h.append(el('span', 'bs-unit', ` ${group.unit}`));
    header.append(h);
    this.card.append(header);

    this.plot = el('div', 'bs-plot');
    this.canvas = el('canvas');
    this.canvas.setAttribute('role', 'img');
    this.canvas.setAttribute('aria-label', `${group.title} over time`);
    this.tip = el('div', 'bs-tooltip');
    this.tip.hidden = true;
    this.plot.append(this.canvas, this.tip);
    this.legend = el('div', 'bs-legend');
    this.idleNote = el('p', 'bs-idle-note muted-text');
    this.idleNote.hidden = true;
    this.card.append(this.plot, this.legend, this.idleNote);

    this.plot.addEventListener('pointermove', (e) => {
      const r = this.canvas.getBoundingClientRect();
      const x = e.clientX - r.left;
      if (!this.layout || x < this.layout.left || x > this.layout.right) {
        this.ctrl.setHover(null);
        return;
      }
      this.ctrl.setHover(this.layout.tAt(x), this);
    });
    this.plot.addEventListener('pointerleave', () => this.ctrl.setHover(null));
  }

  setData(data, meta) {
    const cols = groupColumns(data, meta, this.group.id);
    // colour by position among all of the group's columns, so a line keeps
    // its colour when others go idle
    const all = cols.map(({ c, i, idle }, n) => ({
      col: c,
      index: i,
      idle,
      label: meta[c].label,
      gap: meta[c].gap || 0, // read less often than the others
      slot: n % 8,
      dash: DASHES[Math.floor(n / 8) % DASHES.length],
    }));
    const hideIdle = HIDE_IDLE.has(this.group.id);
    this.series = hideIdle ? all.filter((s) => !s.idle) : all;
    const idle = hideIdle ? all.filter((s) => s.idle).map((s) => s.label) : [];
    this.idleNote.textContent = idle.length ? `At 0 the whole time: ${idle.join(', ')}` : '';
    this.idleNote.hidden = !idle.length;
    this.buildLegend();
  }

  buildLegend() {
    this.legend.replaceChildren();
    this.legendValues = new Map();
    for (const s of this.series) {
      const b = el('button', 'bs-legend-item');
      b.type = 'button';
      b.setAttribute('aria-pressed', String(!this.hidden.has(s.col)));
      b.title = 'Show or hide this line';
      const key = el('span', 'bs-key');
      key.dataset.slot = String(s.slot);
      if (s.dash.length) key.classList.add('bs-key-dashed');
      const val = el('strong', 'bs-legend-value', '–');
      b.append(key, el('span', 'bs-legend-label', s.label), val);
      b.addEventListener('click', () => {
        if (this.hidden.has(s.col)) this.hidden.delete(s.col);
        else this.hidden.add(s.col);
        b.setAttribute('aria-pressed', String(!this.hidden.has(s.col)));
        this.draw();
      });
      this.legendValues.set(s.col, val);
      this.legend.append(b);
    }
  }

  yDomain(samples, from) {
    let min = Infinity;
    let max = -Infinity;
    for (const s of this.series) {
      if (this.hidden.has(s.col)) continue;
      for (const row of samples) {
        const v = row[s.index];
        if (v == null || row[0] < from) continue;
        if (v < min) min = v;
        if (v > max) max = v;
      }
    }
    const id = this.group.id;
    const axis = this.group.axis;
    if (PERCENT_FIXED.has(id) || axis === 'percent') return niceTicks(0, 100, 4);
    if (!Number.isFinite(min)) return niceTicks(0, 1, 4);
    if (id === 'load') max = Math.max(max, this.ctrl.ncpu || 1);
    if (FLOATING.has(id) || axis === 'float') {
      const pad = Math.max((max - min) * 0.1, id === 'temp' ? 2 : 0.05 * Math.abs(max));
      return niceTicks(min - pad, max + pad, 4);
    }
    return niceTicks(0, Math.max(max * 1.05, id === 'pressure' ? 5 : 1e-9), 4);
  }

  draw() {
    const { data, from, to, dark, maxGap, shadeIndex } = this.ctrl.view;
    const w = this.plot.clientWidth;
    const h = this.plot.clientHeight;
    if (!w || !h) return;
    const dpr = window.devicePixelRatio || 1;
    if (this.canvas.width !== Math.round(w * dpr) || this.canvas.height !== Math.round(h * dpr)) {
      this.canvas.width = Math.round(w * dpr);
      this.canvas.height = Math.round(h * dpr);
      this.canvas.style.width = `${w}px`;
      this.canvas.style.height = `${h}px`;
    }
    const ctx = this.canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, w, h);

    const css = getComputedStyle(this.card);
    const textMuted = css.getPropertyValue('--text-muted').trim() || '#666';
    const border = css.getPropertyValue('--border-color').trim() || '#ccc';
    const palette = dark ? SERIES_DARK : SERIES_LIGHT;
    const samples = data?.samples || [];

    const y = this.yDomain(samples, from);
    ctx.font = '11px system-ui, sans-serif';
    const labelW = Math.max(...y.ticks.map((v) => ctx.measureText(fmtTick(v, y.step)).width));
    const left = Math.ceil(labelW) + 10;
    const right = w - 8;
    const top = 8;
    const bottom = h - 20;
    const xAt = (t) => left + ((t - from) / (to - from)) * (right - left);
    const yAt = (v) => bottom - ((v - y.lo) / (y.hi - y.lo)) * (bottom - top);
    this.layout = { left, right, tAt: (x) => from + ((x - left) / (right - left)) * (to - from), xAt };

    // shading while a status column is on (the car has the drive; braking)
    if (shadeIndex >= 0) {
      ctx.fillStyle = dark ? 'rgba(148, 163, 184, 0.09)' : 'rgba(71, 85, 105, 0.07)';
      for (const seg of segments(samples, shadeIndex, maxGap)) {
        let start = null;
        for (let k = 0; k <= seg.length; k++) {
          const on = k < seg.length && seg[k][1] >= 0.5;
          if (on && start == null) start = seg[k][0];
          if (!on && start != null) {
            const end = seg[Math.min(k, seg.length - 1)][0];
            const x0 = Math.max(left, xAt(start));
            const x1 = Math.min(right, xAt(end));
            if (x1 > x0) ctx.fillRect(x0, top, x1 - x0, bottom - top);
            start = null;
          }
        }
      }
    }

    // grid and y labels
    ctx.lineWidth = 1;
    ctx.strokeStyle = border;
    ctx.fillStyle = textMuted;
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (const v of y.ticks) {
      const yy = Math.round(yAt(v)) + 0.5;
      ctx.globalAlpha = v === y.lo ? 0.9 : 0.45;
      ctx.beginPath();
      ctx.moveTo(left, yy);
      ctx.lineTo(right, yy);
      ctx.stroke();
      ctx.globalAlpha = 1;
      ctx.fillText(fmtTick(v, y.step), left - 6, yy);
    }

    // x labels
    ctx.textAlign = 'center';
    ctx.textBaseline = 'alphabetic';
    const xt = timeTicks(from, to, Math.max(2, Math.floor((right - left) / 90)));
    for (const t of xt.ticks) {
      const x = xAt(t);
      const d = new Date(t * 1000);
      const midnight = d.getHours() === 0 && d.getMinutes() === 0;
      const label = xt.step >= 86400 || (midnight && xt.step >= 3600) ? dayFmt.format(d) : timeFmt.format(d);
      const half = ctx.measureText(label).width / 2;
      if (x - half < left - 4 || x + half > w) continue;
      ctx.fillText(label, x, h - 5);
    }

    // reference line: one task per core
    if (this.group.id === 'load' && this.ctrl.ncpu) {
      const yy = Math.round(yAt(this.ctrl.ncpu)) + 0.5;
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = textMuted;
      ctx.globalAlpha = 0.8;
      ctx.beginPath();
      ctx.moveTo(left, yy);
      ctx.lineTo(right, yy);
      ctx.stroke();
      ctx.restore();
      ctx.fillStyle = textMuted;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      ctx.fillText(`${this.ctrl.ncpu} cores`, left + 4, yy - 2);
    }

    // lines
    ctx.save();
    ctx.beginPath();
    ctx.rect(left, top - 2, right - left, bottom - top + 4);
    ctx.clip();
    ctx.lineWidth = 2;
    ctx.lineJoin = 'round';
    ctx.lineCap = 'round';
    for (const s of this.series) {
      if (this.hidden.has(s.col)) continue;
      ctx.strokeStyle = palette[s.slot];
      ctx.fillStyle = palette[s.slot];
      ctx.setLineDash(s.dash);
      for (const seg of segments(samples, s.index, Math.max(maxGap, s.gap))) {
        if (seg.length === 1) {
          ctx.beginPath();
          ctx.arc(xAt(seg[0][0]), yAt(seg[0][1]), 2, 0, Math.PI * 2);
          ctx.fill();
          continue;
        }
        ctx.beginPath();
        seg.forEach(([t, v], k) => {
          if (k === 0) ctx.moveTo(xAt(t), yAt(v));
          else ctx.lineTo(xAt(t), yAt(v));
        });
        ctx.stroke();
      }
    }
    ctx.restore();

    this.drawHover(ctx, { top, bottom, xAt, yAt, palette, textMuted, dark });
  }

  drawHover(ctx, { top, bottom, xAt, yAt, palette, textMuted, dark }) {
    const { data, hoverIndex } = this.ctrl.view;
    const samples = data?.samples || [];
    const row = hoverIndex >= 0 ? samples[hoverIndex] : samples[samples.length - 1];
    for (const s of this.series) {
      this.legendValues.get(s.col).textContent = row ? fmtValue(row[s.index]) : '–';
    }
    if (hoverIndex < 0 || !row) {
      this.tip.hidden = true;
      return;
    }
    const x = Math.round(xAt(row[0])) + 0.5;
    ctx.strokeStyle = textMuted;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, top);
    ctx.lineTo(x, bottom);
    ctx.stroke();
    const surface = dark ? '#131a26' : '#ffffff';
    for (const s of this.series) {
      const v = row[s.index];
      if (v == null || this.hidden.has(s.col)) continue;
      ctx.beginPath();
      ctx.arc(x, yAt(v), 4, 0, Math.PI * 2);
      ctx.fillStyle = palette[s.slot];
      ctx.strokeStyle = surface;
      ctx.lineWidth = 2;
      ctx.fill();
      ctx.stroke();
    }

    // Tooltip only on the chart under the pointer; the others show the
    // values in their legends.
    if (this.ctrl.hoverChart !== this) {
      this.tip.hidden = true;
      return;
    }
    this.tip.replaceChildren(el('div', 'bs-tooltip-time', fullFmt.format(new Date(row[0] * 1000))));
    for (const s of this.series) {
      if (this.hidden.has(s.col)) continue;
      const line = el('div', 'bs-tooltip-row');
      const key = el('span', 'bs-tip-key');
      key.dataset.slot = String(s.slot);
      line.append(key, el('strong', null, `${fmtValue(row[s.index])}${this.group.unit && this.group.unit !== '' ? ` ${this.group.unit}` : ''}`), el('span', null, s.label));
      this.tip.append(line);
    }
    this.tip.hidden = false;
    const pw = this.plot.clientWidth;
    const tw = this.tip.offsetWidth;
    this.tip.style.left = `${x + 12 + tw > pw ? Math.max(0, x - 12 - tw) : x + 12}px`;
  }
}

const BOARD_OPTIONS = {
  endpoint: ENDPOINT,
  what: 'board stats', // in "Couldn't load ..."
  rangeAttr: 'data-board-range', // on the time range buttons
  storageKey: 'dashcam_board_range',
  shadeColumn: 'usb_host', // shaded on every chart while it's on
  status: '#boardStatus',
  tiles: '#boardTiles',
  charts: '#boardCharts',
  empty: '#boardEmpty',
};

export class BoardStatsController {
  constructor(root, options = {}) {
    this.root = root;
    this.opts = { ...BOARD_OPTIONS, ...options };
    this.active = false;
    this.range = localStorage.getItem(this.opts.storageKey) || 'live';
    if (!RANGES[this.range]) this.range = 'live';
    this.data = null;
    this.meta = {};
    this.groups = [];
    this.charts = new Map();
    this.interval = 5; // seconds between the samples shown
    this.recordInterval = 5; // between rows written to disk
    this.ncpu = 0;
    this.clockOffset = 0; // board clock - browser clock, seconds
    this.hoverT = null;
    this.hoverChart = null;
    this.timer = null;
    this.loadSeq = 0;
    this.view = { data: null, from: 0, to: 1, dark: false, maxGap: 15, shadeIndex: -1, hoverIndex: -1 };

    const q = (s) => root.querySelector(s);
    this.rangeBtns = Array.from(root.querySelectorAll(`[${this.opts.rangeAttr}]`));
    this.statusEl = q(this.opts.status);
    this.tilesEl = q(this.opts.tiles);
    this.chartsEl = q(this.opts.charts);
    this.emptyEl = q(this.opts.empty);

    for (const b of this.rangeBtns) {
      b.addEventListener('click', () => this.setRange(b.getAttribute(this.opts.rangeAttr)));
    }
    this.markRange();

    this.resizeObs = new ResizeObserver(() => this.drawAll());
    this.resizeObs.observe(this.chartsEl);
    window.matchMedia?.('(prefers-color-scheme: dark)').addEventListener?.('change', () => this.drawAll());
    new MutationObserver(() => this.drawAll()).observe(document.documentElement, {
      attributes: true,
      attributeFilter: ['data-theme'],
    });
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden && this.active) this.refresh();
    });
  }

  setActive(active) {
    if (active === this.active) return;
    this.active = active;
    if (active) this.refresh(true);
    else clearTimeout(this.timer);
  }

  setRange(range) {
    if (!RANGES[range] || range === this.range) return;
    this.range = range;
    localStorage.setItem(this.opts.storageKey, range);
    this.markRange();
    this.refresh(true);
  }

  markRange() {
    for (const b of this.rangeBtns) b.setAttribute('aria-pressed', String(b.getAttribute(this.opts.rangeAttr) === this.range));
  }

  schedule() {
    clearTimeout(this.timer);
    if (!this.active) return;
    const live = this.range === 'live';
    const ms = live ? Math.max(1000, this.interval * 1000) : RANGES[this.range].seconds <= 3 * 3600 ? 30000 : 120000;
    this.timer = setTimeout(() => this.refresh(), ms);
  }

  boardNow() {
    return Date.now() / 1000 + this.clockOffset;
  }

  async refresh(reset = false) {
    clearTimeout(this.timer);
    if (!this.active || document.hidden) return;
    const seq = ++this.loadSeq;
    const live = this.range === 'live';
    let url;
    if (live) {
      const since = !reset && this.data?.samples.length ? this.data.samples[this.data.samples.length - 1][0] : 0;
      url = `${this.opts.endpoint}?since=${since}`;
    } else {
      url = `${this.opts.endpoint}?minutes=${RANGES[this.range].seconds / 60}&points=720`;
    }
    if (reset) this.chartsEl.classList.add('is-loading');
    try {
      const res = await fetchJson(url);
      if (seq !== this.loadSeq) return;
      if (res.error) throw new Error(res.error);
      this.apply(res, live && !reset);
    } catch (e) {
      if (seq !== this.loadSeq) return;
      this.statusEl.textContent = `Couldn't load ${this.opts.what}: ${e.message}`;
      this.statusEl.dataset.state = 'error';
    } finally {
      if (seq === this.loadSeq) {
        this.chartsEl.classList.remove('is-loading');
        this.schedule();
      }
    }
  }

  apply(res, append) {
    this.response = res;
    this.interval = res.interval || 5;
    this.recordInterval = res.record_interval || this.interval;
    this.ncpu = res.ncpu || 0;
    this.meta = { ...this.meta, ...res.meta };
    this.groups = res.groups || this.groups;
    this.clockOffset = (res.now || Date.now() / 1000) - Date.now() / 1000;
    const incoming = { columns: res.columns, samples: res.samples };
    const span = RANGES[this.range].seconds;
    if (append) {
      this.data = trimData(mergeData(this.data, incoming), this.boardNow() - span - 60);
    } else {
      this.data = incoming;
    }
    this.step = res.step || 0;
    this.running = res.running;
    this.updateStatus();
    this.buildCharts();
    this.renderTiles();
    this.drawAll();
  }

  updateStatus() {
    const n = this.data?.samples.length || 0;
    const last = n ? this.data.samples[n - 1][0] : null;
    let text;
    if (this.running) {
      text = `Recording every ${this.recordInterval} s`;
      if (this.interval < this.recordInterval) text += ` · live every ${this.interval} s`;
      if (last) text += ` · last sample ${timeSecFmt.format(new Date(last * 1000))}`;
      this.statusEl.dataset.state = 'ok';
    } else {
      text = last
        ? `Not recording now · last sample ${fullFmt.format(new Date(last * 1000))}`
        : 'Not recording (boardstats.py isn\'t running, or BOARD_STATS is off)';
      this.statusEl.dataset.state = 'muted';
    }
    if (this.step) text += ` · averaged over ${Math.round(this.step)} s`;
    this.statusEl.textContent = text;
    this.emptyEl.hidden = n > 0;
  }

  buildCharts() {
    const present = this.groups.filter(
      (g) => !NOT_CHARTED.has(g.id) && groupColumns(this.data, this.meta, g.id).length
    );
    const ids = present.map((g) => g.id).join(',');
    if (ids !== this.chartIds) {
      this.chartIds = ids;
      const old = this.charts;
      this.charts = new Map();
      this.chartsEl.replaceChildren();
      for (const g of present) {
        const c = old.get(g.id) || new Chart(this, g);
        this.charts.set(g.id, c);
        this.chartsEl.append(c.card);
      }
    }
    for (const c of this.charts.values()) c.setData(this.data, this.meta);
  }

  renderTiles() {
    const s = summarize(this.data, this.meta);
    const tiles = [
      ['CPU', s.cpu, '%', s.iowait != null ? `I/O wait ${fmtValue(s.iowait)} %` : ''],
      ['Load (1 min)', s.load1, '', this.ncpu ? `${this.ncpu} cores` : ''],
      ['Hottest sensor', s.temp, '°C', ''],
      ['Video encoder', s.encoder, '%', s.encoderIsCpu ? 'ffmpeg CPU (no encoder counter)' : ''],
      ['Disk wait', s.await, 'ms', 'slowest disk, per request'],
      ['Memory', s.mem, '%', 'RAM used'],
    ];
    this.tilesEl.replaceChildren();
    for (const [label, v, unit, sub] of tiles) {
      if (v == null) continue;
      const t = el('div', 'bs-tile');
      const val = el('div', 'bs-tile-value', fmtValue(v));
      if (unit) val.append(el('span', 'bs-tile-unit', ` ${unit}`));
      t.append(el('div', 'bs-tile-label', label), val);
      if (sub) t.append(el('div', 'bs-tile-sub', sub));
      this.tilesEl.append(t);
    }
    if (s.usb != null) {
      const t = el('div', 'bs-tile');
      const on = s.usb >= 0.5;
      const badge = el('span', 'status-badge', on ? 'Attached' : 'Not attached');
      badge.dataset.state = on ? 'ok' : 'muted';
      t.append(el('div', 'bs-tile-label', 'Car'), badge, el('div', 'bs-tile-sub', 'shaded on the charts while attached'));
      this.tilesEl.append(t);
    }
    if (s.throttled) {
      const t = el('div', 'bs-tile');
      const badge = el('span', 'status-badge', `Throttled 0x${s.throttled.toString(16)}`);
      badge.dataset.state = 'warn';
      t.append(el('div', 'bs-tile-label', 'Power / heat'), badge);
      this.tilesEl.append(t);
    }
  }

  setHover(t, chart = null) {
    this.hoverT = t;
    this.hoverChart = t == null ? null : chart;
    this.drawAll();
  }

  drawAll() {
    if (!this.active || !this.charts.size) return;
    const span = RANGES[this.range].seconds;
    const samples = this.data?.samples || [];
    const to = this.range === 'live' && samples.length
      ? Math.max(samples[samples.length - 1][0], this.boardNow())
      : this.boardNow();
    const from = to - span;
    let hoverIndex = -1;
    if (this.hoverT != null) {
      hoverIndex = nearestIndex(samples, this.hoverT);
      if (hoverIndex >= 0 && Math.abs(samples[hoverIndex][0] - this.hoverT) > Math.max(this.step, this.interval) * 3) {
        hoverIndex = -1;
      }
    }
    this.view = {
      data: this.data,
      from,
      to,
      dark: isDark(),
      maxGap: Math.max(this.interval * 3, 5, (this.step || 0) * 2.5),
      shadeIndex: this.data ? this.data.columns.indexOf(this.opts.shadeColumn) : -1,
      hoverIndex,
    };
    for (const c of this.charts.values()) c.draw();
  }
}
