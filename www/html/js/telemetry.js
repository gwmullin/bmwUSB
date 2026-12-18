// OBD-II telemetry: the data collection settings (Settings › Vehicle
// telemetry) and the overlay drawn over the viewer from a recording's
// _Telemetry.json sidecar. The OBD tab's charts are in obdlive.js.
// See doc/Telemetry.md and run/bmwobd.py.

import { fetchJson } from './api.js';

const STALE_SEC = 5;
const UNITS_KEY = 'dashcam_obd_units';
export const STATE_TEXT = {
  connected: 'Connected',
  connecting: 'Connecting...',
  error: 'Not connected',
  'no-device': 'No dongle set',
  'nothing-to-record': 'Nothing selected',
  paused: 'Paused while pairing',
  disabled: 'Off',
  'not-running': 'Not running',
  stopped: 'Stopped',
  starting: 'Starting...',
};
export const STATE_BADGE = { connected: 'ok', connecting: 'warn', error: 'danger' };

/** The Diagnostics panel's text from obd.sh?probe's answer. */
export function diagText(data) {
  const parts = [];
  if (data?.report) {
    parts.push(`### Latest failure report (${data.report_name || 'report'})`, '', data.report.trimEnd(), '');
  } else {
    parts.push('No failed pairing or connection report has been recorded.', '');
  }
  if (data?.probe) parts.push('### The Bluetooth setup now', '', data.probe.trimEnd());
  return parts.join('\n');
}

export function displayValue(field, value, units) {
  if (value == null || !Number.isFinite(Number(value))) return null;
  let v = Number(value);
  let unit = field.unit || '';
  if (units === 'imperial' && field.imperial) {
    v = v * field.imperial.factor + field.imperial.offset;
    unit = field.imperial.unit;
  }
  const decimals = Number(field.decimals) || 0;
  let text = v.toFixed(decimals);
  if (/^-0(\.0+)?$/.test(text)) text = text.slice(1);
  return { text, unit };
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'className') node.className = v;
    else if (k === 'dataset') Object.assign(node.dataset, v);
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (v === true) node.setAttribute(k, '');
    else node.setAttribute(k, String(v));
  }
  for (const c of children) {
    if (c == null) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

/** Latest sample index with t <= sec (binary search), or -1. */
export function sampleIndexAt(samples, sec) {
  let lo = 0;
  let hi = samples.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (samples[mid][0] <= sec) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

/** {key: value} at `sec`: each field's newest value no older than STALE_SEC. */
export function valuesAt(sidecar, sec) {
  const out = {};
  if (!sidecar || !Array.isArray(sidecar.samples)) return out;
  const cols = sidecar.columns || [];
  let i = sampleIndexAt(sidecar.samples, sec);
  const pending = new Set(cols.slice(1));
  while (i >= 0 && pending.size > 0) {
    const row = sidecar.samples[i];
    if (sec - row[0] > STALE_SEC) break;
    for (let c = 1; c < cols.length; c++) {
      if (pending.has(cols[c]) && row[c] != null) {
        out[cols[c]] = row[c];
        pending.delete(cols[c]);
      }
    }
    i--;
  }
  return out;
}

// ---------------------------------------------------------------------------
// Overlay over the viewer
// ---------------------------------------------------------------------------

export class TelemetryOverlay {
  constructor(stageEl, toggleBtn) {
    this.stageEl = stageEl;
    this.toggleBtn = toggleBtn;
    this.enabled = localStorage.getItem('dashcam_telemetry_overlay') !== 'false';
    this.sidecar = null;
    this.url = null;
    this.lastKey = '';
    this.loadToken = 0;

    this.el = el('div', { className: 'telemetry-overlay', 'aria-live': 'off', hidden: true });
    this.stageEl.append(this.el);
    if (this.toggleBtn) {
      this.toggleBtn.addEventListener('click', () => this.setEnabled(!this.enabled));
    }
    this.syncButton();
  }

  get units() {
    return localStorage.getItem(UNITS_KEY) || 'metric';
  }

  setEnabled(on) {
    this.enabled = on;
    localStorage.setItem('dashcam_telemetry_overlay', String(on));
    this.syncButton();
    this.lastKey = '';
    this.el.hidden = !(this.enabled && this.sidecar);
  }

  syncButton() {
    if (!this.toggleBtn) return;
    this.toggleBtn.hidden = !this.sidecar;
    this.toggleBtn.setAttribute('aria-pressed', String(this.enabled));
    this.toggleBtn.textContent = this.enabled ? 'Telemetry: On' : 'Telemetry: Off';
  }

  clear() {
    this.loadToken++;
    this.sidecar = null;
    this.url = null;
    this.lastKey = '';
    this.el.replaceChildren();
    this.el.hidden = true;
    this.syncButton();
  }

  async load(url) {
    if (url && url === this.url && this.sidecar) return;
    this.clear();
    if (!url) return;
    const token = this.loadToken;
    try {
      const data = await fetchJson(url);
      if (token !== this.loadToken) return;
      if (!Array.isArray(data?.samples) || !Array.isArray(data?.columns)) return;
      data.samples.sort((a, b) => a[0] - b[0]);
      this.sidecar = data;
      this.url = url;
      this.fieldMap = new Map((data.fields || []).map((f) => [f.key, f]));
      this.syncButton();
      this.el.hidden = !this.enabled;
      this.update(0);
    } catch {
      // No sidecar or unreadable: no overlay.
    }
  }

  update(sec) {
    if (!this.sidecar || !this.enabled) return;
    const values = valuesAt(this.sidecar, sec);
    const units = this.units;
    const key = JSON.stringify([values, units]);
    if (key === this.lastKey) return;
    this.lastKey = key;
    this.render(values, units);
  }

  render(values, units) {
    const fields = (this.sidecar.fields || []).filter((f) => f.key in values);
    const main = el('div', { className: 'telemetry-main' });
    const bars = el('div', { className: 'telemetry-bars' });
    const chips = el('div', { className: 'telemetry-chips' });

    for (const f of fields) {
      const v = values[f.key];
      if (f.key === 'braking') {
        main.append(
          el('span', { className: 'telemetry-brake', dataset: { on: v ? '1' : '0' } }, 'BRAKE')
        );
        continue;
      }
      const d = displayValue(f, v, units);
      if (!d) continue;
      if (f.key === 'speed' || f.key === 'rpm') {
        main.append(
          el(
            'span',
            { className: `telemetry-big telemetry-${f.key}` },
            el('strong', {}, d.text),
            el('small', {}, d.unit)
          )
        );
      } else if (f.unit === '%') {
        const pct = Math.max(0, Math.min(100, Number(v)));
        const fill = el('span', { className: 'telemetry-bar-fill' });
        fill.style.inlineSize = `${pct}%`;
        bars.append(
          el(
            'div',
            { className: 'telemetry-bar', title: f.label },
            el('span', { className: 'telemetry-bar-label' }, f.short || f.label),
            el('span', { className: 'telemetry-bar-track' }, fill),
            el('span', { className: 'telemetry-bar-value' }, `${d.text}%`)
          )
        );
      } else {
        chips.append(
          el('span', { className: 'telemetry-chip', title: f.label }, `${f.short || f.label} ${d.text}${d.unit}`)
        );
      }
    }
    const parts = [main, bars, chips].filter((p) => p.childElementCount > 0);
    if (parts.length === 0) {
      parts.push(el('span', { className: 'telemetry-chip' }, 'No telemetry here'));
    }
    this.el.replaceChildren(...parts);
  }
}

// ---------------------------------------------------------------------------
// Data collection settings (bmw_obd.json, saved through cgi-bin/obd.sh).
// The controls live in index.html; SettingsController puts them into the
// Vehicle telemetry group's "Data collection" card (settings.js).
// ---------------------------------------------------------------------------

export class TelemetrySettingsController {
  constructor(cardEl, { confirmDialog, promptDialog } = {}) {
    this.card = cardEl;
    this.el = cardEl;
    this.confirmDialog = confirmDialog;
    this.promptDialog = promptDialog;
    this.data = null;
    this.dirty = false;
    this.active = false;
    this.pollTimer = null;
    const q = (sel) => cardEl.querySelector(sel);
    this.badgeEl = q('#obdStateBadge');
    this.statusEl = q('#obdStatusText');
    this.enabledEl = q('#obdEnabled');
    this.deviceEl = q('#obdDevice');
    this.scanBtn = q('#obdScanBtn');
    this.pairBtn = q('#obdPairBtn');
    this.forgetBtn = q('#obdForgetBtn');
    this.diagBtn = q('#obdDiagBtn');
    this.diagEl = q('#obdDiag');
    this.diagMsgEl = q('#obdDiagMsg');
    this.diagPre = q('#obdDiagPre');
    this.devicesEl = q('#obdDevices');
    this.fieldsEl = q('#obdFields');
    this.unitsEl = q('#obdUnits');
    this.positionEl = q('#obdPosition');
    this.srtEl = q('#obdSrt');
    this.saveBtn = q('#obdSaveBtn');
    this.msgEl = q('#obdSaveMsg');

    this.scanBtn.addEventListener('click', () => this.scan());
    this.pairBtn.addEventListener('click', () => this.pair());
    this.forgetBtn?.addEventListener('click', () => this.forget());
    this.diagBtn?.addEventListener('click', () => this.diagnostics());
    q('#obdDiagClose')?.addEventListener('click', () => {
      this.diagEl.hidden = true;
    });
    q('#obdDiagCopy')?.addEventListener('click', () => this.copyDiagnostics());
    this.saveBtn.addEventListener('click', () => this.save());
    this.card.addEventListener('input', (e) => {
      if (e.target.closest('[data-obd-setting]')) this.markDirty();
    });
    this.card.addEventListener('change', (e) => {
      if (e.target.closest('[data-obd-setting]')) this.markDirty();
      // burning a value in only works if it's recorded
      const burn = e.target.closest('input[data-burnin]');
      if (burn?.checked) {
        const rec = this.fieldsEl.querySelector(`input[data-record="${burn.dataset.burnin}"]`);
        if (rec) rec.checked = true;
      }
      const rec = e.target.closest('input[data-record]');
      if (rec && !rec.checked) {
        const b = this.fieldsEl.querySelector(`input[data-burnin="${rec.dataset.record}"]`);
        if (b) b.checked = false;
      }
    });
  }

  setActive(active) {
    if (active === this.active) return;
    this.active = active;
    clearTimeout(this.pollTimer);
    if (active) this.refresh();
  }

  get isDirty() {
    return this.dirty;
  }

  markDirty() {
    const was = this.dirty;
    this.dirty = true;
    this.msgEl.textContent = 'Unsaved changes';
    if (!was) this.onChange?.();
  }

  async refresh() {
    clearTimeout(this.pollTimer);
    try {
      const data = await fetchJson('cgi-bin/obd.sh');
      if (data.error) throw new Error(data.error);
      this.data = data;
      if (!this.dirty) this.renderSettings();
      this.renderStatus();
    } catch (e) {
      this.badgeEl.textContent = 'Unavailable';
      this.badgeEl.dataset.state = 'danger';
      this.statusEl.textContent = `Couldn't load the telemetry settings: ${e.message}`;
    } finally {
      if (this.active) {
        this.pollTimer = setTimeout(() => this.refresh(), 3000);
      }
    }
  }

  renderSettings() {
    const { settings, fields, positions } = this.data;
    localStorage.setItem(UNITS_KEY, settings.units);
    this.enabledEl.checked = settings.enabled;
    this.deviceEl.value = settings.device || '';
    this.unitsEl.value = settings.units;
    this.positionEl.replaceChildren(
      ...positions.map((p) => el('option', { value: p, selected: p === settings.burnin_position }, p.replace('-', ' ')))
    );
    this.srtEl.checked = settings.srt;

    const supported = new Set(this.data.status?.supported || []);
    const knowSupport = supported.size > 0;
    const rows = fields.map((f) => {
      const unsupported = knowSupport && !supported.has(f.key);
      return el(
        'tr',
        { className: unsupported ? 'is-unsupported' : null },
        el(
          'th',
          { scope: 'row' },
          f.label,
          unsupported ? el('small', { className: 'muted-text' }, ' (not reported by this car)') : null,
          f.note ? el('small', { className: 'obd-note muted-text' }, f.note) : null
        ),
        el(
          'td',
          {},
          el('input', {
            type: 'checkbox',
            dataset: { record: f.key, obdSetting: '1' },
            checked: settings.record.includes(f.key),
            'aria-label': `Record ${f.label}`,
          })
        ),
        el(
          'td',
          {},
          el('input', {
            type: 'checkbox',
            dataset: { burnin: f.key, obdSetting: '1' },
            checked: settings.burnin.includes(f.key),
            'aria-label': `Burn ${f.label} into the video`,
          })
        )
      );
    });
    this.fieldsEl.replaceChildren(...rows);
  }

  renderStatus() {
    const s = this.data.status || {};
    const state = s.state || 'not-running';
    this.badgeEl.textContent = STATE_TEXT[state] || state;
    this.badgeEl.dataset.state = STATE_BADGE[state] || 'muted';
    const parts = [];
    if (!this.data.obd_enabled) parts.push('Turned off with BMW_OBD=false in the config file.');
    if (state === 'connected') {
      parts.push([s.elm, s.protocol].filter(Boolean).join(' • '));
      if (s.queries_per_second) parts.push(`${s.queries_per_second} readings/s`);
      parts.push('live values on the OBD tab');
    } else if (state === 'error' && s.error) {
      parts.push(s.error);
    } else if (state === 'no-device') {
      parts.push('Pick the dongle below (Scan lists nearby Bluetooth devices), then Save.');
    } else if (state === 'not-running') {
      parts.push('The telemetry logger is not running.');
    }
    if (s.bond_refused && state !== 'connected') {
      parts.push(
        'The dongle refuses the bond saved on the board (it was reset, or paired elsewhere): unplug it, plug it back in and press Pair, which replaces the bond. Diagnostics shows what happened.'
      );
    } else if (s.needs_pairing && state !== 'connected') {
      parts.push(
        'The dongle needs pairing: unplug it, wait a few seconds and plug it back in, and the logger pairs it by itself within a minute (or press Pair). Diagnostics shows what happened last time.'
      );
    }
    if (s.pairing_agent && s.pairing_agent !== 'ready') {
      parts.push(`The logger can't pair the dongle by itself: ${s.pairing_agent}`);
    }
    if (!this.data.bluetooth) parts.push('bluetoothctl is missing (install bluez) - scanning and pairing won\'t work.');
    if (this.data.ble === false && /^ble:/.test(this.data.settings.device || '')) {
      parts.push('Bluetooth LE dongles need python3-bleak, which isn\'t installed.');
    }
    this.statusEl.textContent = parts.filter(Boolean).join(' — ');
  }

  collect() {
    const record = [...this.fieldsEl.querySelectorAll('input[data-record]:checked')].map(
      (i) => i.dataset.record
    );
    const burnin = [...this.fieldsEl.querySelectorAll('input[data-burnin]:checked')].map(
      (i) => i.dataset.burnin
    );
    return {
      enabled: this.enabledEl.checked,
      device: this.deviceEl.value.trim(),
      record,
      burnin,
      units: this.unitsEl.value,
      burnin_position: this.positionEl.value,
      srt: this.srtEl.checked,
    };
  }

  async post(url, body) {
    const res = await fetch(url, {
      method: 'POST',
      cache: 'no-store',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    let data = null;
    try {
      data = await res.json();
    } catch {
      // fall through
    }
    if (!res.ok || !data || data.error) {
      throw new Error(data?.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async save() {
    this.saveBtn.disabled = true;
    this.msgEl.textContent = 'Saving...';
    try {
      this.data = await this.post('cgi-bin/obd.sh', this.collect());
      this.dirty = false;
      this.onChange?.();
      this.renderSettings();
      this.renderStatus();
      this.msgEl.textContent = 'Saved. The logger picks it up within seconds; it applies to recordings from now on.';
    } catch (e) {
      this.msgEl.textContent = `Couldn't save: ${e.message}`;
    } finally {
      this.saveBtn.disabled = false;
    }
  }

  async scan() {
    this.scanBtn.disabled = true;
    this.scanBtn.textContent = 'Scanning...';
    this.devicesEl.replaceChildren();
    try {
      // the board answers 400 with {"error": ...} saying why it can't scan
      const res = await fetch('cgi-bin/obd.sh?scan', { cache: 'no-store' });
      let data;
      try {
        data = await res.json();
      } catch {
        throw new Error(`HTTP ${res.status}`);
      }
      if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
      const devices = data.devices || [];
      if (devices.length === 0) {
        this.devicesEl.append(
          el('p', { className: 'muted-text' }, 'No Bluetooth devices found. Is the dongle plugged in and the ignition on?')
        );
      }
      for (const d of devices) {
        this.devicesEl.append(
          el(
            'button',
            {
              type: 'button',
              className: `btn btn-sm${d.likely_obd ? ' btn-accent' : ''}`,
              title: d.address,
              onclick: () => {
                this.deviceEl.value = `${d.ble ? 'ble' : 'bt'}:${d.address}`;
                this.markDirty();
              },
            },
            `${d.name ? `${d.name} (${d.address})` : d.address}${d.ble ? ' · BLE' : ''}`
          )
        );
      }
    } catch (e) {
      this.devicesEl.append(el('p', { className: 'muted-text pre-line' }, `Scan failed: ${e.message}`));
    } finally {
      this.scanBtn.disabled = false;
      this.scanBtn.textContent = 'Scan';
    }
  }

  dongleAddress() {
    const m = this.deviceEl.value.trim().match(/^(?:bt:|ble:)?([0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5})/);
    return m ? m[1].toUpperCase() : null;
  }

  async forget() {
    const address = this.dongleAddress();
    if (!address) {
      this.msgEl.textContent = 'Enter or pick a Bluetooth dongle (bt:AA:BB:CC:DD:EE:FF or ble:AA:BB:CC:DD:EE:FF) first.';
      return;
    }
    const message =
      "The board's pairing with this dongle is deleted, so it pairs from scratch. " +
      'Afterwards unplug the dongle and plug it back in: the logger pairs it again by itself, or press Pair.';
    const ok = this.confirmDialog
      ? await this.confirmDialog({ title: `Forget ${address}?`, message, confirmLabel: 'Forget', dangerous: true })
      : window.confirm(`Forget ${address}? ${message}`);
    if (!ok) return;
    this.forgetBtn.disabled = true;
    this.msgEl.textContent = 'Forgetting the dongle...';
    try {
      const data = await this.post('cgi-bin/obd.sh?forget', { address });
      this.msgEl.textContent = data.ok ? data.output : `Forget failed: ${data.output || 'no answer'}`;
      this.refresh();
    } catch (e) {
      this.msgEl.textContent = `Forget failed: ${e.message}`;
    } finally {
      this.forgetBtn.disabled = false;
    }
  }

  async pair() {
    const address = this.dongleAddress();
    if (!address) {
      this.msgEl.textContent = 'Enter or pick a Bluetooth dongle (bt:AA:BB:CC:DD:EE:FF or ble:AA:BB:CC:DD:EE:FF) first.';
      return;
    }
    const ble = /^ble:/i.test(this.deviceEl.value.trim());
    const ask = ble
      ? {
          label:
            'Passkey (the OBDLink CX uses 123456). It only accepts pairing in the first 5 minutes after it is plugged in, so replug it first.',
          value: '123456',
        }
      : { label: 'Dongle PIN (usually 1234 or 0000)', value: '1234' };
    const pin = this.promptDialog
      ? await this.promptDialog({
          title: 'Pair OBD-II dongle',
          label: ask.label,
          defaultValue: ask.value,
          confirmLabel: 'Pair',
        })
      : window.prompt(`${ask.label}:`, ask.value);
    if (pin == null) return;
    this.pairBtn.disabled = true;
    this.msgEl.textContent = 'Looking for the dongle and pairing (up to a minute and a half)...';
    try {
      const data = await this.post('cgi-bin/obd.sh?pair', { address, pin, ble });
      if (data.ok) {
        this.msgEl.textContent = this.dirty
          ? 'Paired. Save to start using it.'
          : 'Paired. The logger will connect within a few seconds.';
        if (!this.dirty) this.refresh();
      } else {
        this.msgEl.textContent = `Pairing failed: ${data.output || 'no answer'}`;
      }
    } catch (e) {
      this.msgEl.textContent = `Pairing failed: ${e.message}`;
    } finally {
      this.pairBtn.disabled = false;
    }
  }

  async diagnostics() {
    this.diagBtn.disabled = true;
    this.diagEl.hidden = false;
    this.diagMsgEl.textContent = 'Checking the Bluetooth setup (a few seconds)...';
    this.diagPre.textContent = '';
    try {
      const res = await fetch('cgi-bin/obd.sh?probe', { cache: 'no-store' });
      let data;
      try {
        data = await res.json();
      } catch {
        throw new Error(`HTTP ${res.status}`);
      }
      if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
      const n = (data.reports || []).length;
      this.diagMsgEl.textContent = `${n} failed-pairing report${n === 1 ? '' : 's'} kept in ${data.dir} (with HCI captures). Copy this when asking for help.`;
      this.diagPre.textContent = diagText(data);
    } catch (e) {
      this.diagMsgEl.textContent = `Diagnostics failed: ${e.message}`;
    } finally {
      this.diagBtn.disabled = false;
    }
  }

  async copyDiagnostics() {
    const text = this.diagPre.textContent;
    try {
      await navigator.clipboard.writeText(text);
      this.diagMsgEl.textContent = 'Copied.';
    } catch {
      // no clipboard over plain http: select it for a manual copy
      const range = document.createRange();
      range.selectNodeContents(this.diagPre);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      this.diagMsgEl.textContent = 'Selected: press Ctrl+C (or Cmd+C) to copy.';
    }
  }
}
