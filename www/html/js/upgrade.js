// The update dialog: follows setup's output while it runs (settings.sh?setup-log),
// then, when the board reboots, counts down the time it usually takes to come
// back and looks for it again. The heartbeat's boot ID says when it has
// really rebooted, as opposed to the web server restarting during setup.

import { ping } from './heartbeat.js';
import { shortSha } from './update.js';

const ENDPOINT = 'cgi-bin/settings.sh';
const POLL_MS = 1000;              // setup-log while setup runs
const LOST_POLL_MS = 2000;         // setup-log while the board doesn't answer
const LOST_MEANS_REBOOT_MS = 60000; // that long without an answer and no reboot line: assume one
const RECONNECT_MS = 2000;         // heartbeat once the countdown is over
const RECONNECT_SLOW_MS = 5000;    // ... once it's taking longer than it should
const DEFAULT_REBOOT_WAIT = 90;    // seconds, if the board didn't say
const MAX_LINES = 5000;

export async function settingsApi(action, body) {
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
  if (!res.ok || data.error) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.answered = true; // the board answered; it's not a lost connection
    throw err;
  }
  return data;
}

/** A line setup prints right before it reboots the board. */
export function looksLikeReboot(line) {
  return /\brebooting\b/i.test(line);
}

/** How a setup run that has stopped (without rebooting) ended, from its last lines. */
export function setupOutcome(lines) {
  const tail = lines.slice(-40).join('\n');
  if (/Failed with result|Main process exited, code=\w+, status=[1-9]|^STOP:|giving up/im.test(tail)) {
    return 'failed';
  }
  if (/Deactivated successfully|Succeeded\.|All done\./i.test(tail)) return 'finished';
  return 'unknown';
}

/** m:ss */
export function formatClock(sec) {
  const s = Math.max(0, Math.ceil(sec));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/**
 * What a setup-log answer means while setup is being followed:
 *   'rebooted'  the board has a new boot ID: it rebooted while we weren't looking
 *   'rebooting' it is shutting down, or setup said it's rebooting and has stopped
 *   'stopped'   setup isn't running and said nothing about a reboot
 *   'running'
 */
export function readSetupLog(r, { bootId, sawReboot }) {
  if (bootId && r.boot_id && r.boot_id !== bootId) return 'rebooted';
  if (r.system === 'stopping') return 'rebooting';
  if (!r.running) return sawReboot ? 'rebooting' : 'stopped';
  return 'running';
}

/** Should a board that has stopped answering count as rebooting? */
export function lostMeansReboot({ sawReboot, lostForMs }) {
  return sawReboot || lostForMs >= LOST_MEANS_REBOOT_MS;
}

function timeOfDay(t) {
  if (!Number.isFinite(t)) return '';
  return new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false });
}

export class UpgradeMonitor {
  constructor(dialog, { heartbeat, onFinished } = {}) {
    this.dialog = dialog;
    this.heartbeat = heartbeat;
    this.onFinished = onFinished;
    this.listeners = new Set();
    const q = (sel) => dialog.querySelector(sel);
    this.titleEl = q('#upgradeDialogTitle');
    this.statusEl = q('#upgradeStatus');
    this.logEl = q('#upgradeLog');
    this.countdownEl = q('#upgradeCountdown');
    this.barEl = q('#upgradeCountdownBar');
    this.countdownTextEl = q('#upgradeCountdownText');
    this.followEl = q('#upgradeFollow');
    this.tryNowBtn = q('#upgradeTryNowBtn');
    this.rebootBtn = q('#upgradeRebootBtn');
    this.reloadBtn = q('#upgradeReloadBtn');
    this.closeBtn = q('#upgradeCloseBtn');

    this.tryNowBtn.addEventListener('click', () => this.startReconnecting());
    this.rebootBtn.addEventListener('click', () => this.rebootBoard());
    this.reloadBtn.addEventListener('click', () => location.reload());
    this.closeBtn.addEventListener('click', () => this.hide());
    this.logEl.addEventListener('scroll', () => {
      const el = this.logEl;
      this.followEl.checked = el.scrollHeight - el.scrollTop - el.clientHeight < 24;
    });
    this.followEl.addEventListener('change', () => {
      if (this.followEl.checked) this.scrollToEnd();
    });
    this.reset();
  }

  reset() {
    clearTimeout(this.timer);
    this.releaseFast?.();
    this.releaseFast = null;
    this.phase = 'idle';
    this.cursor = null;
    this.bootId = null;
    this.sawReboot = false;
    this.lostSince = 0;
    this.stoppedPolls = 0;
    this.rebootWait = DEFAULT_REBOOT_WAIT;
    this.lines = [];      // as shown
    this.recent = [];     // the last messages, for setupOutcome()
    this.firstT = null;   // board clock: when the first and last lines were written
    this.lastT = null;
    this.plainReboot = false;
    this.logEl.textContent = '';
    this.followEl.checked = true;
  }

  /** True between starting to follow setup and the board being back. */
  get active() {
    return !['idle', 'done', 'finished', 'failed'].includes(this.phase);
  }

  /** Listen for phase changes ({phase, message}). */
  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  /**
   * Follow a setup run that has just been started (or was already running
   * when the page loaded). title: the dialog's title while it runs;
   * doneTitle: once the board is back.
   */
  follow({ title = 'Updating', doneTitle = 'Update complete', bootId = null } = {}) {
    if (this.active) {
      this.show();
      return;
    }
    this.reset();
    this.title = title;
    this.doneTitle = doneTitle;
    this.bootId = bootId;
    this.releaseFast = this.heartbeat?.holdFast() || null;
    this.setPhase('running', 'Setup is running. This takes several minutes; the board reboots when it\'s done.');
    this.show();
    this.poll();
  }

  show() {
    if (!this.dialog.open) this.dialog.showModal();
    if (this.followEl.checked) this.scrollToEnd();
  }

  hide() {
    if (this.dialog.open) this.dialog.close();
  }

  setPhase(phase, message) {
    this.phase = phase;
    this.dialog.dataset.phase = phase;
    const titles = {
      running: `${this.title}…`,
      lost: `${this.title}…`,
      rebooting: 'Rebooting…',
      reconnecting: 'Reconnecting…',
      done: this.doneTitle,
      finished: 'Setup finished',
      failed: 'Setup stopped',
    };
    this.titleEl.textContent = titles[phase] || this.title;
    this.statusEl.textContent = message;
    this.countdownEl.hidden = !['rebooting', 'reconnecting'].includes(phase);
    this.tryNowBtn.hidden = phase !== 'rebooting';
    this.rebootBtn.hidden = phase !== 'failed' && phase !== 'finished';
    this.reloadBtn.hidden = phase !== 'done' || this.plainReboot;
    this.closeBtn.textContent = this.active ? 'Hide' : 'Close';
    if (!this.active) {
      this.releaseFast?.();
      this.releaseFast = null;
    }
    for (const fn of this.listeners) fn({ phase, message, active: this.active });
  }

  // -- Following setup's output ------------------------------------------

  async poll() {
    clearTimeout(this.timer);
    if (this.phase !== 'running' && this.phase !== 'lost') return;
    let r;
    try {
      r = await settingsApi('setup-log', { cursor: this.cursor });
    } catch (err) {
      if (err.answered) {
        // the board is there but can't say (e.g. journalctl failed): keep trying
        this.statusEl.textContent = `Couldn't read setup's output: ${err.message}`;
        this.timer = setTimeout(() => this.poll(), LOST_POLL_MS);
        return;
      }
      this.lostContact();
      return;
    }
    if (this.phase !== 'running' && this.phase !== 'lost') return;
    if (r.reboot_wait) this.rebootWait = r.reboot_wait;
    if (!this.bootId) this.bootId = r.boot_id || null;
    if (r.cursor) this.cursor = r.cursor;
    this.appendLines(r.lines || []);

    const verdict = readSetupLog(r, { bootId: this.bootId, sawReboot: this.sawReboot });
    if (verdict === 'rebooted') {
      this.appendNote('The board has rebooted.');
      this.boardIsBack(r.boot_id);
      return;
    }
    if (verdict === 'rebooting') {
      this.startCountdown(Date.now());
      return;
    }
    if (this.phase === 'lost') {
      this.appendNote('Back in contact with the board.');
      this.setPhase('running', 'Setup is running.');
    }
    this.lostSince = 0;
    if (verdict === 'stopped') {
      // one more look: the unit may stop a moment before its last lines arrive
      this.stoppedPolls += 1;
      if (this.stoppedPolls >= 2) {
        this.setupStopped();
        return;
      }
    } else {
      this.stoppedPolls = 0;
      const mins = this.firstT != null ? Math.floor((this.lastT - this.firstT) / 60) : 0;
      this.statusEl.textContent = this.sawReboot
        ? 'Setup is done and about to reboot the board.'
        : `Setup is running${mins >= 1 ? ` (${mins} min so far)` : ''}. The board reboots when it's done.`;
    }
    this.timer = setTimeout(() => this.poll(), r.more ? 0 : POLL_MS);
  }

  lostContact() {
    const now = Date.now();
    if (!this.lostSince) this.lostSince = now;
    if (lostMeansReboot({ sawReboot: this.sawReboot, lostForMs: now - this.lostSince })) {
      this.startCountdown(this.lostSince);
      return;
    }
    if (this.phase !== 'lost') {
      this.appendNote('Lost contact with the board. Setup restarts the web server, so this is expected for a few seconds.');
      this.setPhase('lost', 'Lost contact with the board; retrying…');
    }
    this.timer = setTimeout(() => this.poll(), LOST_POLL_MS);
  }

  setupStopped() {
    const outcome = setupOutcome(this.recent);
    if (outcome === 'finished') {
      this.setPhase('finished', 'Setup finished without rebooting. Reboot the board to start the Dashcam USB service again.');
    } else {
      this.setPhase('failed', outcome === 'failed'
        ? 'Setup failed before it could reboot the board. The log below says why. Archiving stays stopped until the board reboots.'
        : 'Setup stopped without rebooting the board. Check the log below; archiving stays stopped until the board reboots.');
    }
    this.onFinished?.(this.phase);
  }

  appendLines(entries) {
    if (!entries.length) return;
    const text = [];
    for (const { t, m } of entries) {
      if (looksLikeReboot(m)) this.sawReboot = true;
      if (Number.isFinite(t)) {
        if (this.firstT == null) this.firstT = t;
        this.lastT = t;
      }
      text.push(`${timeOfDay(t)}  ${m}`.trimStart());
    }
    this.recent = this.recent.concat(entries.map((e) => e.m)).slice(-40);
    this.lines.push(...text);
    if (this.lines.length > MAX_LINES) {
      // keep the page light: show only the newest lines
      this.lines = this.lines.slice(-MAX_LINES);
      this.logEl.textContent = `${this.lines.join('\n')}\n`;
    } else {
      this.logEl.append(document.createTextNode(`${text.join('\n')}\n`));
    }
    if (this.followEl.checked) this.scrollToEnd();
  }

  appendNote(text) {
    const span = document.createElement('span');
    span.className = 'upgrade-log-note';
    span.textContent = `— ${text}\n`;
    this.logEl.append(span);
    if (this.followEl.checked) this.scrollToEnd();
  }

  scrollToEnd() {
    this.logEl.scrollTop = this.logEl.scrollHeight;
  }

  // -- Rebooting ---------------------------------------------------------

  startCountdown(since) {
    clearTimeout(this.timer);
    if (this.phase === 'rebooting' || this.phase === 'reconnecting') return;
    this.appendNote('The board is rebooting.');
    this.downSince = since;
    this.countdownEnd = since + this.rebootWait * 1000;
    this.setPhase('rebooting', 'The board is rebooting. The page looks for it again once it has had time to start.');
    // setTimeout rather than requestAnimationFrame, which stops in a
    // background tab: the countdown has to run out there too
    const tick = () => {
      if (this.phase !== 'rebooting') return;
      const left = (this.countdownEnd - Date.now()) / 1000;
      this.setProgress(1 - Math.max(0, left) / this.rebootWait);
      this.countdownTextEl.textContent = `Reconnecting in ${formatClock(left)}`;
      if (left <= 0) {
        this.startReconnecting();
        return;
      }
      this.timer = setTimeout(tick, 250);
    };
    tick();
  }

  setProgress(fraction) {
    const f = Math.min(1, Math.max(0, fraction));
    this.barEl.style.setProperty('--progress', String(f));
    this.barEl.parentElement.setAttribute('aria-valuenow', String(Math.round(f * 100)));
  }

  startReconnecting() {
    if (this.phase !== 'rebooting') return;
    clearTimeout(this.timer);
    this.attempts = 0;
    this.reconnectStarted = Date.now();
    this.setProgress(1);
    this.setPhase('reconnecting', 'Looking for the board…');
    this.reconnect();
  }

  async reconnect() {
    if (this.phase !== 'reconnecting') return;
    this.attempts += 1;
    const waited = (Date.now() - this.downSince) / 1000;
    this.countdownTextEl.textContent = `Trying to reconnect (attempt ${this.attempts}, ${formatClock(waited)} since it went down)`;
    let data = null;
    try {
      data = await ping();
    } catch {
      // not back yet
    }
    if (this.phase !== 'reconnecting') return;
    if (data) {
      if (!this.bootId || !data.boot_id || data.boot_id !== this.bootId) {
        this.boardIsBack(data.boot_id);
        return;
      }
      // Same boot: the board hasn't rebooted after all (only the web server
      // was away), so go back to following setup.
      this.appendNote('The board answered without having rebooted; following setup again.');
      this.lostSince = 0;
      this.sawReboot = false;
      this.setPhase('running', 'Setup is running.');
      this.poll();
      return;
    }
    const slow = Date.now() - this.reconnectStarted > Math.max(120, this.rebootWait) * 1000;
    if (slow) {
      this.statusEl.textContent = 'The board is taking longer than usual to come back. The first start after an update can be slow; if it doesn\'t return, check that it has power and is on the same network as this device. Still trying.';
    }
    this.timer = setTimeout(() => this.reconnect(), slow ? RECONNECT_SLOW_MS : RECONNECT_MS);
  }

  async boardIsBack(bootId) {
    clearTimeout(this.timer);
    if (bootId) this.bootId = bootId;
    this.appendNote('The board is back online.');
    this.heartbeat?.checkNow();
    let message = 'The board is back online.';
    try {
      const v = await settingsApi('version');
      if (v.installed?.commit) message += ` It's running ${shortSha(v.installed.commit)}.`;
      if (v.setup_running) message += ' Setup is running again; it may reboot the board once more.';
    } catch {
      // the version is a nicety
    }
    if (!this.plainReboot) message += ' Reload the page to use the updated web interface.';
    this.setPhase('done', message);
    this.onFinished?.('done');
  }

  /** From the failed or finished state: reboot to get the service running again. */
  async rebootBoard() {
    this.rebootBtn.disabled = true;
    try {
      await fetch('cgi-bin/reboot.sh', { cache: 'no-store' });
    } catch {
      // the connection may drop as it goes down
    }
    this.rebootBtn.disabled = false;
    this.releaseFast = this.heartbeat?.holdFast() || null;
    this.title = 'Rebooting';
    this.doneTitle = 'The board is back';
    this.plainReboot = true;
    this.appendNote('Reboot requested.');
    this.phase = 'running'; // so startCountdown runs
    this.startCountdown(Date.now());
  }
}
