// OBD tab: the car's OBD-II values as bmwobd.py logs them, live and over
// the last hours or days. The charts and controls are the Board tab's
// (boardstats.js); cgi-bin/obd.sh?since=... / ?minutes=... answers in the
// same shape, with the logger's state and newest values added. What is
// recorded is chosen in Settings › Vehicle telemetry.

import { BoardStatsController, fmtValue } from './boardstats.js';
import { STATE_TEXT, STATE_BADGE } from './telemetry.js';

const SETTINGS_LINK = '#settings?group=telemetry';

const timeSecFmt = new Intl.DateTimeFormat(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' });
const fullFmt = new Intl.DateTimeFormat(undefined, {
  weekday: 'short', month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit',
});

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

/** A tile's number: the field's own decimals, else enough to read. */
export function tileValue(v, decimals) {
  if (v == null || !Number.isFinite(v)) return '–';
  if (decimals == null) return fmtValue(v);
  const text = v.toFixed(decimals);
  return /^-0(\.0+)?$/.test(text) ? text.slice(1) : text;
}

/** One line on what the logger is doing, from the chart answer. */
export function statusLine(res, lastSampleT = null) {
  const s = res?.status || {};
  const state = s.state || 'not-running';
  const parts = [];
  if (res?.obd_enabled === false) {
    parts.push('Turned off (BMW_OBD=false in the settings file)');
  } else if (state === 'connected') {
    parts.push([s.elm, s.protocol].filter(Boolean).join(' · ') || 'Connected');
    if (s.queries_per_second) parts.push(`${s.queries_per_second} readings/s`);
  } else if (state === 'error' && s.error) {
    parts.push(s.error);
  } else if (state === 'no-device') {
    parts.push('No dongle chosen yet');
  } else if (state === 'nothing-to-record') {
    parts.push('No values chosen to record');
  } else if (state === 'disabled') {
    parts.push('Recording is turned off');
  } else if (state === 'not-running') {
    parts.push('The telemetry logger isn\'t running');
  }
  if (lastSampleT) {
    const fmt = Date.now() / 1000 - lastSampleT < 86400 ? timeSecFmt : fullFmt;
    parts.push(`last sample ${fmt.format(new Date(lastSampleT * 1000))}`);
  }
  if (res?.step) parts.push(`averaged over ${Math.round(res.step)} s`);
  return parts.join(' · ');
}

export class ObdLiveController extends BoardStatsController {
  constructor(root) {
    super(root, {
      endpoint: 'cgi-bin/obd.sh',
      what: 'OBD-II data',
      rangeAttr: 'data-obd-range',
      storageKey: 'dashcam_obd_range',
      shadeColumn: 'braking',
      status: '#obdLiveStatus',
      tiles: '#obdLiveTiles',
      charts: '#obdLiveCharts',
      empty: '#obdLiveEmpty',
    });
    this.badgeEl = root.querySelector('#obdLiveBadge');
    this.units = null;
  }

  apply(res, append) {
    // values come in the chosen units: start over when they change
    const units = res.settings?.units || null;
    const unitsChanged = this.units != null && units !== this.units;
    this.units = units;
    if (units) localStorage.setItem('dashcam_obd_units', units); // the viewer overlay's units
    if (unitsChanged) {
      // the charts' titles carry the unit
      this.charts = new Map();
      this.chartIds = null;
    }
    super.apply(res, append && !unitsChanged);
    if (unitsChanged && append) setTimeout(() => this.refresh(true), 0);
  }

  updateStatus() {
    const res = this.response || {};
    const state = res.status?.state || 'not-running';
    this.badgeEl.textContent = STATE_TEXT[state] || state;
    this.badgeEl.dataset.state = STATE_BADGE[state] || 'muted';

    const n = this.data?.samples.length || 0;
    const last = n ? this.data.samples[n - 1][0] : null;
    this.statusEl.textContent = statusLine(res, state === 'connected' ? null : last);
    this.statusEl.dataset.state = state === 'connected' ? 'ok' : state === 'error' ? 'error' : 'muted';

    this.emptyEl.hidden = n > 0;
    if (!n) {
      const recorded = res.settings?.record?.length;
      const why = res.settings && !res.settings.enabled
        ? 'Recording is turned off.'
        : !res.settings?.device
          ? 'No OBD-II dongle is chosen yet.'
          : !recorded
            ? 'No values are chosen to record.'
            : 'No OBD-II data in this time range. Data is logged while the car is on and the dongle connected.';
      const link = el('a', null, 'Settings › Vehicle telemetry');
      link.href = SETTINGS_LINK;
      this.emptyEl.replaceChildren(`${why} What is recorded, and the dongle, are set in `, link, '.');
    }
  }

  renderTiles() {
    const res = this.response || {};
    this.tilesEl.replaceChildren();
    for (const v of res.current || []) {
      const t = el('div', 'bs-tile');
      if (v.key === 'braking') {
        const badge = el('span', 'status-badge', v.value ? 'Braking' : 'Not braking');
        badge.dataset.state = v.value ? 'warn' : 'muted';
        t.append(el('div', 'bs-tile-label', 'Brakes'), badge, el('div', 'bs-tile-sub', 'estimated; shaded on the charts'));
      } else {
        const val = el('div', 'bs-tile-value', tileValue(v.value, v.decimals));
        if (v.unit) val.append(el('span', 'bs-tile-unit', ` ${v.unit}`));
        t.append(el('div', 'bs-tile-label', v.label), val);
      }
      this.tilesEl.append(t);
    }
  }
}
