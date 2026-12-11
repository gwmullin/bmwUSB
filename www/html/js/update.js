// System › Software Update: what setup installed, whether GitHub has newer
// commits, and a button that runs `setup-dashcam-usb upgrade` (through
// cgi-bin/settings.sh, the same backend as the Settings tab).

import { formatEpochDate } from './api.js';

const ENDPOINT = 'cgi-bin/settings.sh';

async function api(action, body) {
  const opts = { cache: 'no-store' };
  if (body !== undefined) {
    opts.method = 'POST';
    opts.headers = { 'Content-Type': 'application/json' };
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(`${ENDPOINT}?${action}`, opts);
  let data;
  try {
    data = await res.json();
  } catch {
    throw new Error(`HTTP ${res.status} from ${ENDPOINT}`);
  }
  if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

export function shortSha(sha) {
  return sha ? String(sha).slice(0, 7) : '';
}

/** "user/repo · branch" for a source or installed record. */
export function describeSource(src) {
  if (!src || !src.repo) return '';
  return `${src.repo}/${src.repo_name || 'bmwUSB'} · ${src.branch || '?'}`;
}

/** One line for what's installed. */
export function describeInstalled(inst) {
  if (!inst) return 'Unknown (set up before versions were recorded)';
  const parts = [inst.commit ? shortSha(inst.commit) : 'unknown commit'];
  const when = formatEpochDate(inst.installed);
  if (when) parts.push(`installed ${when}`);
  return parts.join(' · ');
}

/** Badge and summary for an update-check answer. */
export function describeCheck(r) {
  const latest = r.latest ? `${shortSha(r.latest.sha)} — ${r.latest.message}` : '';
  if (r.status === 'up-to-date') {
    return { badge: 'Up to date', state: 'ok', summary: `Latest: ${latest}` };
  }
  if (r.status === 'available') {
    const n = r.ahead_by;
    const extra = r.behind_by ? ` (the installed version also has ${r.behind_by} commit${r.behind_by === 1 ? '' : 's'} the branch doesn't)` : '';
    return {
      badge: `${n} update${n === 1 ? '' : 's'}`,
      state: 'warn',
      summary: `${n} new commit${n === 1 ? '' : 's'} on ${r.source.branch}${extra}. Latest: ${latest}`,
    };
  }
  return {
    badge: 'Unknown',
    state: '',
    summary: `Can't tell what's installed, so updating is the way to be sure. Latest on ${r.source?.branch || 'the branch'}: ${latest}`,
  };
}

export class UpdateController {
  constructor(root, { confirmDialog }) {
    this.root = root;
    this.confirmDialog = confirmDialog;
    this.loaded = false;
    const q = (sel) => root.querySelector(sel);
    this.badgeEl = q('#updateBadge');
    this.installedEl = q('#updateInstalled');
    this.sourceEl = q('#updateSource');
    this.summaryEl = q('#updateSummary');
    this.commitsEl = q('#updateCommits');
    this.checkBtn = q('#updateCheckBtn');
    this.updateBtn = q('#updateNowBtn');
    this.msgEl = q('#updateMsg');
    this.checkBtn.addEventListener('click', () => this.check());
    this.updateBtn.addEventListener('click', () => this.update());
  }

  /** Load the installed version the first time the System tab is shown. */
  activate() {
    if (!this.loaded) this.load();
  }

  async load() {
    try {
      this.renderVersion(await api('version'));
      this.loaded = true;
    } catch (err) {
      this.installedEl.textContent = 'Unavailable';
      this.msgEl.textContent = err.message;
    }
  }

  renderVersion(v) {
    this.version = v;
    this.installedEl.textContent = describeInstalled(v.installed);
    this.installedEl.title = v.installed?.commit || '';
    this.sourceEl.replaceChildren();
    const src = v.source;
    if (src?.repo) {
      const a = document.createElement('a');
      a.href = `https://github.com/${src.repo}/${src.repo_name || 'bmwUSB'}/commits/${src.branch}`;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = describeSource(src);
      this.sourceEl.append(a);
    }
    this.syncButtons();
  }

  syncButtons(busy = false) {
    const v = this.version;
    this.checkBtn.disabled = busy;
    let reason = '';
    if (v && !v.setup_finished) reason = "Setup hasn't finished on this board.";
    else if (v?.setup_running) reason = 'Setup is running.';
    this.updateBtn.disabled = busy || !!reason || !v;
    this.updateBtn.title = reason;
    if (reason && !busy) this.msgEl.textContent = reason;
  }

  async check() {
    this.syncButtons(true);
    this.msgEl.textContent = 'Checking GitHub…';
    try {
      const r = await api('update-check');
      this.renderVersion(r);
      const d = describeCheck(r);
      this.badgeEl.hidden = false;
      this.badgeEl.textContent = d.badge;
      this.badgeEl.dataset.state = d.state;
      this.summaryEl.hidden = false;
      this.summaryEl.textContent = d.summary;
      this.renderCommits(r);
      this.msgEl.textContent = '';
    } catch (err) {
      this.msgEl.textContent = err.message;
    } finally {
      this.syncButtons(false);
    }
  }

  renderCommits(r) {
    const src = r.source;
    const commits = r.commits || [];
    this.commitsEl.hidden = commits.length === 0;
    this.commitsEl.replaceChildren(...commits.map((c) => {
      const li = document.createElement('li');
      const code = document.createElement('code');
      const a = document.createElement('a');
      a.href = `https://github.com/${src.repo}/${src.repo_name || 'bmwUSB'}/commit/${c.sha}`;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = shortSha(c.sha);
      code.append(a);
      const msg = document.createElement('span');
      msg.className = 'update-commit-msg';
      msg.textContent = c.message;
      li.append(code, msg);
      const t = Date.parse(c.date);
      if (Number.isFinite(t)) {
        const time = document.createElement('time');
        time.dateTime = c.date;
        time.textContent = formatEpochDate(t / 1000);
        li.append(time);
      }
      return li;
    }));
  }

  async update() {
    const src = describeSource(this.version?.source);
    const ok = await this.confirmDialog({
      title: 'Update now?',
      message: `The board downloads the latest scripts${src ? ` from ${src}` : ''}, stops archiving, re-runs setup and reboots. It takes several minutes, and the car has no drive until the board is back up. Best done while the car is parked.`,
      confirmLabel: 'Update',
    });
    if (!ok) return;
    this.syncButtons(true);
    try {
      const out = await api('apply', { action: 'update' });
      this.msgEl.textContent = out.message;
      // keep the buttons off: setup is running and the board will reboot
      this.updateBtn.disabled = true;
      this.version = { ...this.version, setup_running: true };
      this.loaded = false; // reload the version once the board is back
    } catch (err) {
      this.msgEl.textContent = err.message;
      this.syncButtons(false);
    }
  }
}
