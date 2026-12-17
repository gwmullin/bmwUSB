// Settings tab: every option in dashcam-usb_setup_variables.conf, grouped,
// with Wi-Fi and Bluetooth discovery. The backend is cgi-bin/settings.sh
// (run/dashcam_settings.py), which also says how each option takes effect.

const ENDPOINT = 'cgi-bin/settings.sh';

export const APPLY_INFO = {
  now: { label: 'Applied right away', title: 'Takes effect as soon as it is saved.' },
  restart: { label: 'Service restart', title: 'Takes effect when the Dashcam USB service restarts.' },
  setup: { label: 'Needs setup', title: 'Takes effect when setup is re-run (the board reboots afterwards).' },
  initial: { label: 'When created', title: 'Only used when the drive or partition is first created.' },
};

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v == null || v === false) continue;
    if (k === 'className') node.className = v;
    else if (k === 'text') node.textContent = v;
    else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
    else if (k in node && typeof v !== 'string') node[k] = v;
    else node.setAttribute(k, v === true ? '' : v);
  }
  for (const c of children.flat()) {
    if (c == null || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

async function api(action, body) {
  const url = action ? `${ENDPOINT}?${action}` : ENDPOINT;
  const opts = { cache: 'no-store' };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  let data;
  try {
    data = await res.json();
  } catch {
    throw new Error(`HTTP ${res.status} from ${url}`);
  }
  if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

/** The pairing PIN dialog's options: BLE dongles use a 6-digit passkey
 * (the OBDLink CX's is 123456), Classic ones a PIN, usually 1234 or 0000. */
export function pinPrompt(name, ble) {
  return ble
    ? { title: `Pair with ${name}`, label: 'Passkey (the OBDLink CX uses 123456; it only accepts pairing in the first 5 minutes after it is plugged in, so replug it first)', defaultValue: '123456', confirmLabel: 'Pair' }
    : { title: `Pair with ${name}`, label: 'PIN (most dongles use 1234 or 0000)', defaultValue: '1234', confirmLabel: 'Pair' };
}

/** Is a show_if condition ({KEY: [values]}) met? get(key) gives the current value. */
export function conditionMet(cond, get) {
  if (!cond) return true;
  return Object.entries(cond).every(([k, allowed]) => allowed.includes(get(k) ?? ''));
}

/** Does a field match a search query (label, key, help or section/group title)? */
export function fieldMatches(field, query, context = '') {
  const q = query.trim().toLowerCase();
  if (!q) return true;
  const hay = [field.label, field.key, field.help, field.placeholder, context]
    .filter(Boolean).join(' ').toLowerCase();
  return q.split(/\s+/).every((w) => hay.includes(w));
}

/** Should saving value for field ask first? (danger fields, unless value is a safe one) */
export function isRiskyEdit(field, value) {
  if (!field?.danger) return false;
  return !(field.safe_values || []).includes(value);
}

/**
 * Is value (an edit; null clears the setting) the same as what's in effect?
 * cur is the file's entry ({value} / {set} / undefined) and def the
 * field's default. An unset setting is "the same" as its default.
 */
export function isUnchanged(value, cur, def) {
  if (cur && 'set' in cur) return value === null ? !cur.set : false;
  const orig = cur && 'value' in cur ? cur.value : undefined;
  if (Array.isArray(value) || Array.isArray(orig)) {
    return Array.isArray(value) && Array.isArray(orig) && value.join('\n') === orig.join('\n');
  }
  if (orig === undefined) return value === null || (def !== undefined && value === def);
  return value === orig;
}

/** The group in a '#settings?group=network' hash, or null. */
export function groupFromHash(hash) {
  const i = hash.indexOf('?');
  return i < 0 ? null : new URLSearchParams(hash.slice(i + 1)).get('group');
}

/** Prefix for a Bluetooth device used as the OBD dongle. */
export function dongleAddress(dev) {
  return `${dev.ble ? 'ble' : 'bt'}:${dev.address}`;
}

/** One line for a Wi-Fi channel: "channel 48 (5 GHz)". */
export function channelText(channel, freq) {
  if (!channel) return '';
  let band = '';
  if (freq >= 2400 && freq < 2500) band = '2.4 GHz';
  else if (freq >= 4900 && freq < 5925) band = '5 GHz';
  else if (freq >= 5925) band = '6 GHz';
  return band ? `channel ${channel} (${band})` : `channel ${channel}`;
}

/**
 * The access point's state, from the network findings (settings.sh?network)
 * and the saved AP_SSID: { state: ok|warn|danger|'', label, detail }.
 */
export function apStatus(net, apSsid) {
  const ap = net?.ap;
  if (!ap) return { state: '', label: 'Unknown', detail: '' };
  const missing = ap.missing_packages?.length ? ` Setup installs ${ap.missing_packages.join(' and ')}.` : '';
  if (!ap.supported) {
    return { state: 'danger', label: 'Not available on this board', detail: ap.reason || '' };
  }
  if (ap.running) {
    const where = [ap.ssid ? `“${ap.ssid}”` : null, `on ${ap.iface}`, channelText(ap.channel, ap.freq)].filter(Boolean).join(', ');
    return { state: 'ok', label: 'Running', detail: `${where}.` };
  }
  if (ap.configured) {
    const why = {
      'hostapd-networkd': 'Its service (dashcam-usb-ap) isn\'t running; Logs or “journalctl -u dashcam-usb-ap” on the board say why.',
      networkmanager: 'NetworkManager brings it up with the Wi-Fi connection; restarting the board usually does it.',
      'hostapd-dnsmasq': 'hostapd isn\'t running on ap0; restarting the board usually does it.',
    }[ap.method] || '';
    return { state: 'warn', label: 'Set up, not running', detail: why };
  }
  if (apSsid) {
    return { state: 'warn', label: 'Not set up yet', detail: `Re-run setup to create it. Setup builds it with ${ap.method_label}.${missing}` };
  }
  return { state: '', label: 'Off', detail: `Give it a name and password, then re-run setup, which builds it with ${ap.method_label}.${missing}` };
}

/** [label, value] rows describing the board's network (settings.sh?network). */
export function networkRows(net) {
  const rows = [['Network software', net.stack_label || net.stack]];
  rows.push(['Wi-Fi interface', net.iface ? `${net.iface}${net.driver ? ` (${net.driver})` : ''}` : 'None found']);
  if (net.bands?.length) rows.push(['Wi-Fi bands', net.bands.join(', ')]);
  if (net.iface) {
    const link = net.link;
    rows.push(['Connected to', link ? [link.ssid, channelText(link.channel, link.freq)].filter(Boolean).join(', ') : 'Not connected']);
  }
  const wifi = net.wifi || {};
  rows.push(['Saved networks kept in', wifi.kind === 'none' ? `Can't manage them here: ${wifi.reason}` : (wifi.store || wifi.kind)]);
  const c = net.concurrent || {};
  let both = 'Unknown (the driver doesn\'t say)';
  if (c.supported === false) both = 'No';
  else if (c.supported && c.channels > 1) both = `Yes, on up to ${c.channels} channels`;
  else if (c.supported) both = 'Yes, on the same channel';
  if (net.iface) rows.push(['Access point alongside Wi-Fi', both]);
  rows.push(['Access point built with', net.ap?.supported ? net.ap.method_label : 'Not available']);
  const pk = net.packages || {};
  const tools = ['iw', 'wpa_supplicant', 'hostapd', 'dnsmasq', 'nmcli', 'netplan', 'iwctl', 'dhcpcd'];
  const have = tools.filter((t) => pk[t]);
  if (have.length) rows.push(['Tools installed', have.join(', ')]);
  return rows;
}

function signalBars(pct) {
  const bars = pct >= 75 ? 4 : pct >= 50 ? 3 : pct >= 25 ? 2 : pct > 0 ? 1 : 0;
  const w = el('div', { className: 'wifi-bars', 'data-bars': String(bars), 'aria-hidden': 'true' });
  for (let i = 0; i < 4; i += 1) w.append(el('span'));
  return w;
}

export class SettingsController {
  constructor(root, { confirmDialog, promptDialog, onSetupStarted, obdSettings = null }) {
    this.root = root;
    this.confirmDialog = confirmDialog;
    this.promptDialog = promptDialog;
    this.onSetupStarted = onSetupStarted;
    // Vehicle telemetry › Data collection: its own controls and its own Save
    // (telemetry.js), shown by the obd-collection widget
    this.obdSettings = obdSettings;
    this.active = false;
    if (obdSettings) obdSettings.onChange = () => this.renderGroupNav();

    this.data = null;          // last GET
    this.edits = new Map();    // key -> new value (null clears it)
    this.activeGroup = null;
    this.query = '';
    this.showAdvanced = localStorage.getItem('dashcam_settings_advanced') === '1';
    this.loaded = false;
    this.loading = null;

    const q = (s) => root.querySelector(s);
    this.searchEl = q('#settingsSearch');
    this.groupSelectEl = q('#settingsGroupSelect');
    this.groupListEl = q('#settingsGroupList');
    this.advancedEl = q('#settingsShowAdvanced');
    this.fileInfoEl = q('#settingsFileInfo');
    this.bannerEl = q('#settingsBanner');
    this.titleEl = q('#settingsGroupTitle');
    this.helpEl = q('#settingsGroupHelp');
    this.sectionsEl = q('#settingsSections');
    this.saveBarEl = q('#settingsSaveBar');
    this.dirtyEl = q('#settingsDirtyCount');
    this.saveBtn = q('#settingsSaveBtn');
    this.discardBtn = q('#settingsDiscardBtn');

    this.advancedEl.checked = this.showAdvanced;
    this.advancedEl.addEventListener('change', () => {
      this.showAdvanced = this.advancedEl.checked;
      localStorage.setItem('dashcam_settings_advanced', this.showAdvanced ? '1' : '0');
      this.render();
    });
    this.searchEl.addEventListener('input', () => {
      this.query = this.searchEl.value;
      this.render();
    });
    this.groupSelectEl.addEventListener('change', () => this.selectGroup(this.groupSelectEl.value));
    this.saveBtn.addEventListener('click', () => this.save());
    this.discardBtn.addEventListener('click', () => {
      this.edits.clear();
      this.render();
    });
    window.addEventListener('beforeunload', (e) => {
      if (this.edits.size || this.obdSettings?.isDirty) e.preventDefault();
    });
    // #settings?group=... typed in, or back/forward, while the tab is open
    window.addEventListener('hashchange', () => {
      const group = groupFromHash(location.hash);
      if (this.loaded && group && group !== this.activeGroup && this.groups().some((g) => g.id === group)) {
        this.activeGroup = group;
        this.render();
      }
    });

    this.discover = this.createDiscoverDialog();
  }

  setActive(active) {
    this.active = active;
    if (active && !this.loaded && !this.loading) this.load();
    this.syncObdSettings();
  }

  /** Poll the telemetry logger only while its controls are on screen. */
  syncObdSettings() {
    if (!this.obdSettings) return;
    this.obdSettings.setActive(this.active && this.sectionsEl.contains(this.obdSettings.el));
  }

  async load() {
    this.loading = (async () => {
      this.sectionsEl.replaceChildren(el('p', { className: 'muted-text', text: 'Loading settings…' }));
      try {
        this.data = await api('');
        this.loaded = true;
        if (!this.activeGroup) {
          const fromHash = groupFromHash(location.hash);
          this.activeGroup = this.groups().some((g) => g.id === fromHash) ? fromHash : this.groups()[0].id;
        }
        this.render();
      } catch (err) {
        this.sectionsEl.replaceChildren(
          el('div', { className: 'inline-alert', role: 'alert' },
            el('span', { text: `Couldn't load settings: ${err.message}` }),
            el('button', { type: 'button', className: 'btn btn-sm', text: 'Retry', onclick: () => this.load() })),
        );
      } finally {
        this.loading = null;
      }
    })();
    return this.loading;
  }

  // -- model ---------------------------------------------------------------

  groups() {
    const groups = [...(this.data?.groups || [])];
    groups.push({
      id: 'other',
      title: 'Other variables',
      help: 'Variables in the settings file that this page has no dedicated control for. You can add your own here too.',
      sections: [],
    });
    return groups;
  }

  fieldsByKey() {
    const out = new Map();
    for (const g of this.data?.groups || []) {
      for (const s of g.sections) for (const f of s.fields) if (!out.has(f.key)) out.set(f.key, f);
    }
    return out;
  }

  /** Current value of key as text (edits first, then the file, then the default). */
  value(key) {
    if (this.edits.has(key)) {
      const v = this.edits.get(key);
      return v == null ? (this.fieldsByKey().get(key)?.default ?? '') : v;
    }
    const cur = this.data?.values?.[key] ?? this.data?.other?.[key];
    if (cur && 'value' in cur) return cur.value;
    return this.fieldsByKey().get(key)?.default ?? '';
  }

  isSet(key) {
    const cur = this.data?.values?.[key] ?? this.data?.other?.[key];
    if (!cur) return false;
    return 'set' in cur ? cur.set : true;
  }

  setEdit(key, value) {
    const cur = this.data?.values?.[key] ?? this.data?.other?.[key];
    if (isUnchanged(value, cur, this.fieldsByKey().get(key)?.default)) this.edits.delete(key);
    else this.edits.set(key, value);
    this.updateSaveBar();
    this.renderGroupNav();
  }

  groupHasEdits(group) {
    if (group.id === 'other') {
      const known = this.fieldsByKey();
      return [...this.edits.keys()].some((k) => !known.has(k));
    }
    if (this.obdSettings?.isDirty && group.sections.some((s) => s.widget === 'obd-collection')) return true;
    return group.sections.some((s) => s.fields.some((f) => this.edits.has(f.key)));
  }

  selectGroup(id) {
    this.activeGroup = id;
    if (this.query) {
      this.query = '';
      this.searchEl.value = '';
    }
    history.replaceState(null, '', `#settings?group=${encodeURIComponent(id)}`);
    this.render();
    this.root.querySelector('.settings-main')?.scrollTo({ top: 0 });
  }

  // -- rendering -----------------------------------------------------------

  render() {
    if (!this.data) return;
    this.renderGroupNav();
    this.renderFileInfo();
    this.updateSaveBar();
    if (this.query.trim()) this.renderSearch();
    else this.renderGroup(this.groups().find((g) => g.id === this.activeGroup) || this.groups()[0]);
    this.syncObdSettings();
  }

  renderGroupNav() {
    const groups = this.groups();
    this.groupListEl.replaceChildren(...groups.map((g) => el('button', {
      type: 'button',
      className: `settings-group-btn${g.id === this.activeGroup && !this.query ? ' is-active' : ''}`,
      'aria-current': g.id === this.activeGroup && !this.query ? 'page' : null,
      onclick: () => this.selectGroup(g.id),
    }, el('span', { text: g.title }), this.groupHasEdits(g) ? el('span', { className: 'dirty-dot', title: 'Unsaved changes' }) : null)));
    this.groupSelectEl.replaceChildren(...groups.map((g) => el('option', {
      value: g.id, text: `${g.title}${this.groupHasEdits(g) ? ' •' : ''}`,
    })));
    this.groupSelectEl.value = this.activeGroup;
  }

  renderFileInfo() {
    const f = this.data.file || {};
    const parts = [`Saved in ${f.path || 'the settings file'}.`];
    if (f.read_only_fs) parts.push('That filesystem is read-only; it is made writable just while saving.');
    if (!f.exists) parts.push('The file doesn\'t exist yet; saving creates it.');
    this.fileInfoEl.textContent = parts.join(' ');
    if (this.data.setup_running && !this.bannerEl.dataset.sticky) {
      this.showBanner('info', 'Setup is running. Follow it in Logs › Setup Log, then restart the device.');
    }
  }

  renderGroup(group) {
    this.titleEl.textContent = group.title;
    this.helpEl.textContent = group.help || '';
    this.helpEl.hidden = !group.help;
    if (group.id === 'other') {
      this.sectionsEl.replaceChildren(this.renderOther());
      return;
    }
    const get = (k) => this.value(k);
    const cards = [];
    let hiddenAdvanced = 0;
    for (const s of group.sections) {
      if (!conditionMet(s.show_if, get)) continue;
      if (s.advanced && !this.showAdvanced && !s.fields.some((f) => this.edits.has(f.key))) {
        hiddenAdvanced += 1;
        continue;
      }
      cards.push(this.renderSection(s, group));
    }
    if (hiddenAdvanced) {
      cards.push(el('p', { className: 'muted-text settings-adv-note' },
        `${hiddenAdvanced} advanced section${hiddenAdvanced > 1 ? 's' : ''} hidden. `,
        el('button', {
          type: 'button', className: 'btn btn-ghost btn-sm', text: 'Show advanced',
          onclick: () => { this.advancedEl.checked = true; this.advancedEl.dispatchEvent(new Event('change')); },
        })));
    }
    this.sectionsEl.replaceChildren(...cards);
  }

  renderSearch() {
    this.titleEl.textContent = `Search: “${this.query.trim()}”`;
    this.helpEl.hidden = true;
    const cards = [];
    for (const g of this.data.groups) {
      for (const s of g.sections) {
        const ctx = `${g.title} ${s.title}`;
        const fields = s.fields.filter((f) => fieldMatches(f, this.query, ctx));
        if (fields.length) cards.push(this.renderSection({ ...s, fields, show_if: null, widget: null, title: `${g.title} › ${s.title}` }, g, true));
      }
    }
    const other = Object.keys(this.data.other || {}).filter((k) => fieldMatches({ key: k, label: k }, this.query));
    if (other.length) cards.push(this.renderOther(other));
    this.sectionsEl.replaceChildren(...(cards.length ? cards : [el('p', { className: 'muted-text', text: 'No settings match.' })]));
  }

  renderSection(section, group, ignoreConditions = false) {
    const get = (k) => this.value(k);
    const card = el('article', { className: 'card settings-card', 'data-section': section.id });
    card.append(el('div', { className: 'card-header' }, el('h3', { text: section.title }),
      section.advanced ? el('span', { className: 'status-badge', text: 'Advanced' }) : null));
    if (section.help) card.append(el('p', { className: 'muted-text settings-section-help', text: section.help }));
    const list = el('div', { className: 'settings-fields' });
    for (const f of section.fields) {
      if (!ignoreConditions && !conditionMet(f.show_if, get)) continue;
      if (f.advanced && !this.showAdvanced && !this.edits.has(f.key) && !this.isSet(f.key) && !ignoreConditions) continue;
      list.append(this.renderField(f));
    }
    if (list.childElementCount) card.append(list);
    if (section.widget === 'network-caps') card.append(this.renderNetworkCaps());
    if (section.widget === 'ap-status') card.append(this.renderApStatus());
    if (section.widget === 'wifi-saved') card.append(this.renderWifiSaved());
    if (section.widget === 'bluetooth') card.append(this.renderBluetooth());
    if (section.widget === 'obd-collection') card.append(this.renderObdCollection());
    return card;
  }

  renderField(f) {
    const id = `set-${f.key}`;
    const cur = this.data.values?.[f.key];
    const edited = this.edits.has(f.key);
    const row = el('div', { className: `setting-row${edited ? ' is-edited' : ''}${f.danger ? ' is-danger' : ''}`, 'data-key': f.key });
    const apply = APPLY_INFO[f.apply];
    const labelRow = el('div', { className: 'setting-label-row' },
      el('label', { for: id, className: 'setting-label', text: f.label }),
      el('code', { className: 'setting-key', text: f.key }),
      apply ? el('span', { className: `apply-badge apply-${f.apply}`, title: apply.title, text: apply.label }) : null);

    const control = this.renderControl(f, id);
    const err = el('p', { className: 'setting-error', hidden: true });
    row.append(labelRow, control);
    if (cur?.dynamic && !edited) {
      row.append(el('p', { className: 'setting-warn', text: `Set with a shell expression (${cur.value}); saving here replaces it with a plain value.` }));
    }
    if (f.help) row.append(el('p', { className: 'muted-text setting-help', text: f.help }));
    row.append(err);
    return row;
  }

  renderControl(f, id) {
    const value = this.value(f.key);
    const wrap = el('div', { className: 'setting-control' });
    const onText = (input) => () => {
      const v = input.value;
      this.setEdit(f.key, v === '' ? null : v);
      input.closest('.setting-row')?.classList.toggle('is-edited', this.edits.has(f.key));
    };

    if (f.type === 'bool') {
      const input = el('input', {
        id, type: 'checkbox', role: 'switch', className: 'switch', checked: value === 'true',
        onchange: () => { this.setEdit(f.key, input.checked ? 'true' : 'false'); this.render(); },
      });
      wrap.append(el('label', { className: 'switch-wrap' }, input, el('span', { className: 'muted-text', text: value === 'true' ? 'On' : 'Off' })));
      if (this.isSet(f.key) || this.edits.has(f.key)) wrap.append(this.resetButton(f));
      return wrap;
    }

    if (f.type === 'enum') {
      const select = el('select', {
        id, className: 'select-sm setting-input',
        onchange: () => { this.setEdit(f.key, select.value === '' ? null : select.value); this.render(); },
      }, ...f.options.map(([v, label]) => el('option', { value: v, text: label })));
      select.value = f.options.some(([v]) => v === value) ? value : (f.default ?? '');
      wrap.append(select);
      return wrap;
    }

    if (f.type === 'array' || f.type === 'text') {
      const text = Array.isArray(value) ? value.join('\n') : value;
      const ta = el('textarea', {
        id, className: 'input-field setting-input setting-textarea', rows: f.type === 'array' ? 3 : 2,
        placeholder: f.placeholder || '', spellcheck: 'false',
      });
      ta.value = text;
      ta.addEventListener('input', () => {
        const v = f.type === 'array' ? ta.value.split('\n').map((s) => s.trim()).filter(Boolean) : ta.value.trim();
        this.setEdit(f.key, (Array.isArray(v) ? v.length : v) ? v : null);
        ta.closest('.setting-row')?.classList.toggle('is-edited', this.edits.has(f.key));
      });
      wrap.append(ta);
      return wrap;
    }

    if (f.type === 'secret') {
      const isSet = this.isSet(f.key);
      const edit = this.edits.get(f.key);
      const input = el('input', {
        id, type: 'password', className: 'input-field setting-input', autocomplete: 'new-password',
        spellcheck: 'false',
        placeholder: edit === null ? '(will be cleared)' : isSet ? '•••••••• (saved — type to change)' : (f.placeholder || 'Not set'),
      });
      input.value = typeof edit === 'string' ? edit : '';
      input.addEventListener('input', () => {
        if (input.value === '') this.edits.delete(f.key);
        else this.edits.set(f.key, input.value);
        this.updateSaveBar();
        this.renderGroupNav();
        input.closest('.setting-row')?.classList.toggle('is-edited', this.edits.has(f.key));
      });
      const show = el('button', {
        type: 'button', className: 'btn btn-ghost btn-sm', text: 'Show', 'aria-pressed': 'false',
        onclick: () => {
          const showing = input.type === 'text';
          input.type = showing ? 'password' : 'text';
          show.textContent = showing ? 'Show' : 'Hide';
          show.setAttribute('aria-pressed', String(!showing));
        },
      });
      wrap.append(input, show);
      if (isSet && edit !== null) {
        wrap.append(el('button', {
          type: 'button', className: 'btn btn-ghost btn-sm', text: 'Clear',
          onclick: () => { this.edits.set(f.key, null); this.render(); },
        }));
      }
      if (edit === null) wrap.append(this.resetButton(f, 'Undo'));
      return wrap;
    }

    const input = el('input', {
      id,
      type: f.type === 'int' ? 'number' : 'text',
      inputmode: f.type === 'int' ? 'numeric' : null,
      min: f.min, max: f.max,
      className: 'input-field setting-input',
      placeholder: f.placeholder || (f.default ? `${f.default} (default)` : ''),
      spellcheck: 'false',
      autocapitalize: 'off',
      list: f.suggest === 'timezones' ? 'settingsTimezones' : null,
    });
    input.value = Array.isArray(value) ? value.join(' ') : (this.edits.has(f.key) || this.isSet(f.key) ? value : '');
    input.addEventListener('input', onText(input));
    wrap.append(input);

    if (f.suggest === 'timezones') this.ensureTimezoneList();
    if (f.discover === 'wifi') {
      wrap.append(el('button', {
        type: 'button', className: 'btn btn-sm', text: 'Scan…',
        onclick: () => this.openWifiPicker({ onPick: (net) => {
          this.setEdit('SSID', net.ssid);
          this.render();
          if (net.security) this.root.querySelector('#set-WIFIPASS')?.focus();
        } }),
      }));
    }
    if (f.discover === 'bluetooth') {
      wrap.append(el('button', {
        type: 'button', className: 'btn btn-sm', text: 'Scan…',
        onclick: () => this.openBluetoothPicker({ onPick: (dev) => {
          this.setEdit(f.key, dongleAddress(dev));
          this.render();
        } }),
      }));
    }
    if (this.isSet(f.key) && !this.edits.has(f.key)) {
      wrap.append(el('button', {
        type: 'button', className: 'btn btn-ghost btn-sm', text: 'Clear', title: 'Remove this setting (use the default)',
        onclick: () => { this.setEdit(f.key, null); this.render(); },
      }));
    } else if (this.edits.has(f.key)) {
      wrap.append(this.resetButton(f));
    }
    return wrap;
  }

  resetButton(f, label = 'Undo') {
    return el('button', {
      type: 'button', className: 'btn btn-ghost btn-sm', text: label, title: 'Discard this change',
      hidden: !this.edits.has(f.key),
      onclick: () => { this.edits.delete(f.key); this.render(); },
    });
  }

  ensureTimezoneList() {
    if (document.getElementById('settingsTimezones')) return;
    let zones = [];
    try {
      zones = Intl.supportedValuesOf ? Intl.supportedValuesOf('timeZone') : [];
    } catch { /* older browsers */ }
    const list = el('datalist', { id: 'settingsTimezones' }, el('option', { value: 'auto' }),
      ...zones.map((z) => el('option', { value: z })));
    document.body.append(list);
  }

  renderOther(onlyKeys = null) {
    const known = this.fieldsByKey();
    const other = this.data.other || {};
    const keys = new Set(onlyKeys || Object.keys(other));
    if (!onlyKeys) for (const k of this.edits.keys()) if (!known.has(k)) keys.add(k);
    const card = el('article', { className: 'card settings-card' },
      el('div', { className: 'card-header' }, el('h3', { text: 'Other variables' })));
    const list = el('div', { className: 'settings-fields' });
    for (const key of [...keys].sort()) {
      // values of secret-looking names aren't sent to the browser
      const secret = other[key] && 'set' in other[key];
      list.append(this.renderField({ key, label: key, type: secret ? 'secret' : 'string', apply: 'setup' }));
    }
    if (!keys.size) list.append(el('p', { className: 'muted-text', text: 'None.' }));
    card.append(list);
    if (!onlyKeys) {
      card.append(el('div', { className: 'action-row' }, el('button', {
        type: 'button', className: 'btn btn-sm', text: 'Add variable…',
        onclick: async () => {
          const name = (await this.promptDialog({ title: 'Add variable', label: 'Variable name', confirmLabel: 'Next' }) || '').trim();
          if (!name) return;
          if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) {
            this.showBanner('error', `“${name}” isn't a valid variable name.`);
            return;
          }
          if (known.has(name)) {
            this.showBanner('info', `${name} has its own control; search for it above.`);
            this.searchEl.value = name;
            this.query = name;
            this.render();
            return;
          }
          const value = await this.promptDialog({ title: `Set ${name}`, label: 'Value', confirmLabel: 'Set' });
          if (value == null) return;
          this.setEdit(name, value);
          this.render();
        },
      })));
    }
    return card;
  }

  // -- saving --------------------------------------------------------------

  updateSaveBar() {
    const n = this.edits.size;
    this.saveBarEl.hidden = n === 0;
    this.dirtyEl.textContent = `${n} unsaved change${n === 1 ? '' : 's'}`;
  }

  async save() {
    if (!this.edits.size) return;
    const fields = this.fieldsByKey();
    const risky = [...this.edits.keys()].filter((k) => isRiskyEdit(fields.get(k), this.edits.get(k)));
    if (risky.length) {
      const ok = await this.confirmDialog({
        title: 'Save risky settings?',
        message: `${risky.map((k) => fields.get(k).label).join(', ')}: ${risky.map((k) => fields.get(k).help).filter(Boolean).join(' ')}`,
        confirmLabel: 'Save anyway',
        dangerous: true,
      });
      if (!ok) return;
    }
    this.saveBtn.disabled = true;
    this.saveBtn.textContent = 'Saving…';
    try {
      const out = await api('', { values: Object.fromEntries(this.edits) });
      this.edits.clear();
      this.data = out.settings;
      this.render();
      this.showSaved(out);
    } catch (err) {
      this.showBanner('error', `Not saved: ${err.message}`);
      this.markFieldError(err.message);
    } finally {
      this.saveBtn.disabled = false;
      this.saveBtn.textContent = 'Save';
    }
  }

  markFieldError(message) {
    const fields = this.fieldsByKey();
    for (const row of this.root.querySelectorAll('.setting-row')) {
      const f = fields.get(row.dataset.key);
      const errEl = row.querySelector('.setting-error');
      const hit = f && message.startsWith(`${f.label}:`);
      errEl.hidden = !hit;
      errEl.textContent = hit ? message.slice(f.label.length + 1).trim() : '';
      if (hit) row.scrollIntoView({ block: 'center', behavior: 'smooth' });
    }
  }

  showSaved(out) {
    if (!out.changed.length) {
      this.showBanner('info', 'Nothing changed.');
      return;
    }
    const actions = [];
    const msgs = [`Saved ${out.changed.length} setting${out.changed.length === 1 ? '' : 's'}.`];
    if (out.apply.includes('restart')) {
      msgs.push('Some take effect when the service restarts.');
      actions.push(el('button', {
        type: 'button', className: 'btn btn-sm btn-primary', text: 'Restart service now',
        onclick: (e) => this.runApply('restart', e.currentTarget),
      }));
    }
    if (out.apply.includes('setup')) {
      msgs.push('Some take effect when setup is re-run.');
      actions.push(el('button', {
        type: 'button', className: 'btn btn-sm', text: 'Re-run setup…',
        onclick: (e) => this.runApply('setup', e.currentTarget),
      }));
    }
    if (out.apply.includes('initial')) {
      msgs.push('Some are only used when a drive or partition is created.');
    }
    this.showBanner('ok', msgs.join(' '), out.notes, actions);
  }

  async runApply(action, btn) {
    const ok = await this.confirmDialog(action === 'setup' ? {
      title: 'Re-run setup?',
      message: 'Setup stops archiving, downloads the latest scripts, reconfigures the board and reboots it. It takes several minutes, and the car has no drive until the board is back up.',
      confirmLabel: 'Run setup',
    } : {
      title: 'Restart the service?',
      message: 'The drives are taken from the car while they are checked (as at startup), usually for under a minute, and any archiving in progress starts over. Best done while the car is parked.',
      confirmLabel: 'Restart',
    });
    if (!ok) return;
    if (btn) btn.disabled = true;
    try {
      const out = await api('apply', { action });
      this.showBanner('ok', out.message);
      if (action === 'setup') this.onSetupStarted?.();
    } catch (err) {
      this.showBanner('error', err.message);
      if (btn) btn.disabled = false;
    }
  }

  showBanner(kind, message, notes = [], actions = []) {
    this.bannerEl.dataset.kind = kind;
    this.bannerEl.dataset.sticky = kind === 'info' ? '' : '1';
    this.bannerEl.replaceChildren(
      el('div', { className: 'settings-banner-text' }, el('strong', { text: message }),
        ...notes.map((n) => el('span', { className: 'muted-text', text: n }))),
      el('div', { className: 'settings-banner-actions' }, ...actions,
        el('button', {
          type: 'button', className: 'btn btn-ghost btn-sm', 'aria-label': 'Dismiss', text: '✕',
          onclick: () => { this.bannerEl.hidden = true; },
        })),
    );
    this.bannerEl.hidden = false;
    this.bannerEl.scrollIntoView({ block: 'nearest' });
  }

  // -- Network findings ----------------------------------------------------

  /** settings.sh?network, fetched once per page load (force: again). */
  loadNetwork(force = false) {
    if (!this.network || force) {
      this.network = api('network');
      this.network.catch(() => { this.network = null; });
    }
    return this.network;
  }

  renderObdCollection() {
    if (!this.obdSettings) return el('p', { className: 'muted-text', text: 'Not available.' });
    return this.obdSettings.el;
  }

  renderNetworkCaps() {
    const box = el('div', { className: 'netcaps' });
    const body = el('div', {}, el('p', { className: 'muted-text', text: 'Checking the board…' }));
    const refresh = el('button', {
      type: 'button', className: 'btn btn-ghost btn-sm', text: 'Check again',
      onclick: () => { this.loadNetwork(true); this.render(); },
    });
    box.append(body, el('div', { className: 'netcaps-actions' }, refresh));
    this.loadNetwork().then((net) => {
      body.replaceChildren(el('dl', { className: 'kv-list netcaps-list' },
        ...networkRows(net).map(([k, v]) => el('div', {}, el('dt', { text: k }), el('dd', { text: v })))));
    }).catch((err) => {
      body.replaceChildren(el('p', { className: 'muted-text', text: `Couldn't check the board's network: ${err.message}` }));
    });
    return box;
  }

  renderApStatus() {
    const badge = el('span', { className: 'status-badge', text: 'Checking…' });
    const detail = el('p', { className: 'muted-text ap-status-detail' });
    const notes = el('ul', { className: 'ap-status-notes muted-text' });
    const box = el('div', { className: 'settings-subpanel ap-status' },
      el('div', { className: 'subpanel-head' }, el('h4', { text: 'Status' }), badge), detail, notes);
    this.loadNetwork().then((net) => {
      const saved = this.data?.values?.AP_SSID?.value || '';
      const st = apStatus(net, saved);
      badge.textContent = st.label;
      if (st.state) badge.dataset.state = st.state;
      detail.textContent = st.detail;
      detail.hidden = !st.detail;
      notes.replaceChildren(...(net.ap?.supported ? net.ap.notes || [] : []).map((n) => el('li', { text: n })));
      notes.hidden = !notes.childElementCount;
    }).catch((err) => {
      badge.textContent = 'Unknown';
      detail.textContent = `Couldn't check: ${err.message}`;
    });
    return box;
  }

  // -- Wi-Fi ---------------------------------------------------------------

  renderWifiSaved() {
    const backend = this.data?.wifi_backend || {};
    const unmanaged = backend.kind === 'none';
    const box = el('div', { className: 'settings-subpanel' },
      el('div', { className: 'subpanel-head' }, el('h4', { text: 'Saved networks' }),
        el('button', {
          type: 'button', className: 'btn btn-sm', text: 'Add network…', disabled: unmanaged,
          title: unmanaged ? backend.reason : null,
          onclick: () => this.openWifiPicker({ add: true, onDone: () => this.loadWifiSaved(list) }),
        })));
    if (unmanaged) {
      box.append(el('p', { className: 'muted-text', text: backend.reason || 'Saved networks can\'t be managed on this board.' }));
    } else if (backend.store && backend.kind !== 'networkmanager') {
      box.append(el('p', { className: 'muted-text settings-store-note' }, 'Kept in ', el('code', { text: backend.store }), '.'));
    }
    const list = el('ul', { className: 'device-list' }, el('li', { className: 'muted-text', text: 'Loading…' }));
    box.append(list);
    this.loadWifiSaved(list);
    return box;
  }

  async loadWifiSaved(list) {
    try {
      const { saved } = await api('wifi-saved');
      this.fillWifiSaved(list, saved);
    } catch (err) {
      list.replaceChildren(el('li', { className: 'muted-text', text: `Couldn't list networks: ${err.message}` }));
    }
  }

  fillWifiSaved(list, saved) {
    if (!saved.length) {
      list.replaceChildren(el('li', { className: 'muted-text', text: 'No saved networks.' }));
      return;
    }
    list.replaceChildren(...saved.map((n) => el('li', { className: 'device-item' },
      el('div', { className: 'device-main' },
        el('strong', { text: n.ssid || n.name }),
        n.active ? el('span', { className: 'status-badge', 'data-state': 'ok', text: 'Connected' }) : null,
        n.access_point ? el('span', { className: 'status-badge', text: 'This board\'s access point' }) : null),
      n.access_point ? null : el('button', {
        type: 'button', className: 'btn btn-ghost btn-sm', text: 'Forget',
        onclick: async () => {
          const ok = await this.confirmDialog({
            title: `Forget “${n.ssid}”?`,
            message: n.active
              ? 'The board is connected to this network now. Forgetting it may disconnect this page.'
              : 'The board won\'t join this network any more.',
            confirmLabel: 'Forget', dangerous: true,
          });
          if (!ok) return;
          try {
            const out = await api('wifi-remove', { id: n.id });
            this.fillWifiSaved(list, out.saved);
          } catch (err) {
            this.showBanner('error', err.message);
          }
        },
      }))));
  }

  // -- Bluetooth -----------------------------------------------------------

  renderBluetooth() {
    const box = el('div', { className: 'settings-subpanel' });
    const list = el('ul', { className: 'device-list' });
    const status = el('span', { className: 'muted-text pre-line' });
    const scanBtn = el('button', {
      type: 'button', className: 'btn btn-sm', text: 'Scan for devices',
      onclick: async () => {
        scanBtn.disabled = true;
        status.textContent = 'Scanning (about 10 seconds)…';
        try {
          const { devices } = await api('bt-scan');
          status.textContent = `${devices.length} device${devices.length === 1 ? '' : 's'} found.`;
          this.fillBluetooth(list, devices, status);
        } catch (err) {
          status.textContent = `Scan failed: ${err.message}`;
        } finally {
          scanBtn.disabled = false;
        }
      },
    });
    box.append(el('div', { className: 'subpanel-head' }, el('h4', { text: 'Bluetooth devices' }), scanBtn), status, list);
    if (!this.data.bluetooth) status.textContent = 'Bluetooth tools (bluez) aren\'t installed yet; they are installed by setup when telemetry is on.';
    return box;
  }

  fillBluetooth(list, devices, status) {
    const current = String(this.value('BMW_OBD_DEVICE') || '').toUpperCase();
    list.replaceChildren(...devices.map((d) => {
      const using = current.endsWith(d.address.toUpperCase());
      return el('li', { className: 'device-item' },
        el('div', { className: 'device-main' },
          el('strong', { text: d.name || 'Unnamed device' }),
          el('code', { className: 'setting-key', text: d.address }),
          d.likely_obd ? el('span', { className: 'status-chip', text: 'OBD dongle?' }) : null,
          d.ble ? el('span', { className: 'status-badge', text: 'BLE' }) : null,
          d.paired ? el('span', { className: 'status-badge', 'data-state': 'ok', text: 'Paired' }) : null,
          using ? el('span', { className: 'status-badge', 'data-state': 'ok', text: 'Default dongle' }) : null),
        el('div', { className: 'device-actions' },
          using ? null : el('button', {
            type: 'button', className: 'btn btn-sm', text: 'Use as dongle',
            onclick: () => { this.setEdit('BMW_OBD_DEVICE', dongleAddress(d)); this.render(); },
          }),
          el('button', {
            type: 'button', className: 'btn btn-sm', text: d.paired ? 'Re-pair…' : 'Pair…',
            onclick: async (e) => {
              const pin = await this.promptDialog(pinPrompt(d.name || d.address, d.ble));
              if (pin == null) return;
              const btn = e.currentTarget;
              btn.disabled = true;
              status.textContent = `Pairing with ${d.name || d.address}…`;
              try {
                const out = await api('bt-pair', { address: d.address, pin, ble: !!d.ble });
                status.textContent = out.ok ? `Paired with ${d.name || d.address}.` : `Pairing failed: ${out.output || 'no answer'}`;
                if (out.ok) { d.paired = true; this.fillBluetooth(list, devices, status); }
              } catch (err) {
                status.textContent = `Pairing failed: ${err.message}`;
              } finally {
                btn.disabled = false;
              }
            },
          }),
          d.paired ? el('button', {
            type: 'button', className: 'btn btn-ghost btn-sm', text: 'Remove',
            onclick: async () => {
              const ok = await this.confirmDialog({ title: `Remove ${d.name || d.address}?`, message: 'The pairing is deleted; you would have to pair again to use it.', confirmLabel: 'Remove', dangerous: true });
              if (!ok) return;
              try {
                await api('bt-remove', { address: d.address });
                d.paired = false;
                this.fillBluetooth(list, devices, status);
              } catch (err) {
                status.textContent = err.message;
              }
            },
          }) : null));
    }));
  }

  // -- discovery dialog ----------------------------------------------------

  createDiscoverDialog() {
    const title = el('h1', { className: 'dialog-title' });
    const status = el('p', { className: 'muted-text discover-status' });
    const list = el('ul', { className: 'device-list discover-list' });
    const rescan = el('button', { type: 'button', className: 'btn btn-sm', text: 'Rescan' });
    const close = el('button', { type: 'button', className: 'btn btn-ghost btn-sm', 'aria-label': 'Close', text: '✕' });
    const form = el('form', { className: 'dialog-form discover-form', hidden: true });
    const dlg = el('dialog', { className: 'app-dialog dialog-wide', closedby: 'any', 'aria-label': 'Discover devices' },
      el('div', { className: 'dialog-header-row' }, title, el('div', { className: 'dialog-header-actions' }, rescan, close)),
      status, list, form);
    close.addEventListener('click', () => dlg.close());
    document.body.append(dlg);
    // each opening gets a new token; a scan that finishes after the dialog
    // was closed or reopened for something else is ignored
    const d = { dlg, title, status, list, rescan, form, token: 0 };
    dlg.addEventListener('close', () => { d.token += 1; });
    return d;
  }

  async openWifiPicker({ onPick, add = false, onDone }) {
    const d = this.discover;
    d.token += 1;
    const token = d.token;
    d.title.textContent = add ? 'Add a Wi-Fi network' : 'Choose a Wi-Fi network';
    d.form.hidden = true;
    const scan = async () => {
      d.rescan.disabled = true;
      d.status.textContent = 'Scanning for networks…';
      d.list.replaceChildren();
      try {
        const { networks } = await api('wifi-scan');
        if (token !== d.token) return;
        d.status.textContent = networks.length ? 'Pick a network.' : 'No networks found.';
        d.list.replaceChildren(...networks.map((n) => el('li', {},
          el('button', {
            type: 'button', className: 'device-pick',
            onclick: () => (add ? this.showWifiAddForm(n, onDone) : (d.dlg.close(), onPick(n))),
          },
          signalBars(n.signal),
          el('span', { className: 'device-main' },
            el('strong', { text: n.ssid }),
            n.in_use ? el('span', { className: 'status-badge', 'data-state': 'ok', text: 'Connected' }) : null,
            n.saved ? el('span', { className: 'status-badge', text: 'Saved' }) : null),
          el('span', { className: 'muted-text' },
            [n.security ? `🔒 ${n.security}` : 'Open', n.freq ? (n.freq > 4000 ? '5 GHz' : '2.4 GHz') : '']
              .filter(Boolean).join(' · '))))));
      } catch (err) {
        if (token === d.token) d.status.textContent = `Scan failed: ${err.message}`;
      } finally {
        if (token === d.token) d.rescan.disabled = false;
      }
    };
    d.rescan.onclick = scan;
    if (add) {
      const manual = el('button', {
        type: 'button', className: 'btn btn-ghost btn-sm', text: 'Hidden network…',
        onclick: () => this.showWifiAddForm({ ssid: '', security: 'WPA2', hidden: true }, onDone),
      });
      d.status.after(manual);
      d.dlg.addEventListener('close', () => manual.remove(), { once: true });
    }
    d.dlg.showModal();
    scan();
  }

  showWifiAddForm(net, onDone) {
    const d = this.discover;
    const ssid = el('input', { className: 'input-field', required: true, value: net.ssid, maxlength: 32, autocapitalize: 'off', spellcheck: 'false' });
    const pw = el('input', { className: 'input-field', type: 'password', autocomplete: 'new-password', minlength: net.security ? 8 : null, required: !!net.security });
    const hidden = el('input', { type: 'checkbox', checked: !!net.hidden });
    const connect = el('input', { type: 'checkbox' });
    const msg = el('p', { className: 'setting-error', hidden: true });
    const saveBtn = el('button', { type: 'submit', className: 'btn btn-primary', text: 'Save network' });
    d.form.replaceChildren(
      el('label', { className: 'dialog-label' }, 'Network name', ssid),
      el('label', { className: 'dialog-label' }, net.security ? `Password (${net.security})` : 'Password (leave empty for an open network)', pw),
      el('label', { className: 'obd-check' }, hidden, ' Hidden network'),
      el('label', { className: 'obd-check' }, connect, ' Connect now (this page may lose its connection)'),
      msg,
      el('div', { className: 'dialog-actions' },
        el('button', { type: 'button', className: 'btn', text: 'Back', onclick: () => { d.form.hidden = true; d.list.hidden = false; } }),
        saveBtn));
    d.form.onsubmit = async (e) => {
      e.preventDefault();
      saveBtn.disabled = true;
      msg.hidden = true;
      try {
        await api('wifi-add', { ssid: ssid.value, password: pw.value, hidden: hidden.checked, connect: connect.checked });
        d.dlg.close();
        this.showBanner('ok', `Saved Wi-Fi network “${ssid.value}”. The board joins it whenever it's in range.`);
        if (onDone) onDone();
      } catch (err) {
        msg.textContent = err.message;
        msg.hidden = false;
      } finally {
        saveBtn.disabled = false;
      }
    };
    d.list.hidden = true;
    d.form.hidden = false;
    (net.ssid ? pw : ssid).focus();
    d.dlg.addEventListener('close', () => { d.list.hidden = false; d.form.hidden = true; }, { once: true });
  }

  async openBluetoothPicker({ onPick }) {
    const d = this.discover;
    d.token += 1;
    const token = d.token;
    d.title.textContent = 'Choose a Bluetooth OBD-II dongle';
    d.form.hidden = true;
    const scan = async () => {
      d.rescan.disabled = true;
      d.status.textContent = 'Scanning for Bluetooth devices (about 10 seconds)…';
      d.list.replaceChildren();
      try {
        const { devices } = await api('bt-scan');
        if (token !== d.token) return;
        d.status.textContent = devices.length ? 'Pick the dongle, then pair it under Telemetry › Bluetooth devices (an OBDLink CX only within 5 minutes of being plugged in).' : 'No devices found. Is the dongle plugged in and the car on?';
        d.list.replaceChildren(...devices.map((dev) => el('li', {},
          el('button', { type: 'button', className: 'device-pick', onclick: () => { d.dlg.close(); onPick(dev); } },
            el('span', { className: 'device-main' },
              el('strong', { text: dev.name || 'Unnamed device' }),
              dev.likely_obd ? el('span', { className: 'status-chip', text: 'OBD dongle?' }) : null,
              dev.ble ? el('span', { className: 'status-badge', text: 'BLE' }) : null,
              dev.paired ? el('span', { className: 'status-badge', 'data-state': 'ok', text: 'Paired' }) : null),
            el('code', { className: 'setting-key', text: dongleAddress(dev) })))));
      } catch (err) {
        if (token === d.token) d.status.textContent = `Scan failed: ${err.message}`;
      } finally {
        if (token === d.token) d.rescan.disabled = false;
      }
    };
    d.rescan.onclick = scan;
    d.dlg.showModal();
    scan();
  }
}
