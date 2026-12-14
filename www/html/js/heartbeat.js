// Connection heartbeat: asks cgi-bin/heartbeat.sh every few seconds and shows
// in the header whether the board is answering. The answer carries the
// board's boot ID, which changes when it reboots.

export const HEARTBEAT_URL = 'cgi-bin/heartbeat.sh';

const NORMAL_MS = 5000;     // between beats while connected
const FAST_MS = 1500;       // while something (the update dialog) wants to know quickly
const OFFLINE_MS = 3000;    // between tries once the board has stopped answering
const HIDDEN_MS = 30000;    // while the tab is in the background
const TIMEOUT_MS = 4000;    // a beat that takes longer than this has failed

/** Ask the board once. Resolves to {boot_id, uptime}; rejects when it doesn't answer. */
export async function ping({ timeoutMs = TIMEOUT_MS } = {}) {
  const ctl = new AbortController();
  const timer = setTimeout(() => ctl.abort(), timeoutMs);
  try {
    const res = await fetch(HEARTBEAT_URL, { cache: 'no-store', signal: ctl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    if (!data || typeof data !== 'object') throw new Error('bad heartbeat');
    return data;
  } finally {
    clearTimeout(timer);
  }
}

/**
 * The indicator's state from the run of failed beats: one miss can be a
 * dropped packet, so it says "Reconnecting" until a second one.
 */
export function connectionState(failures, everConnected) {
  if (failures === 0) return everConnected ? 'online' : 'connecting';
  if (failures === 1 && everConnected) return 'unstable';
  return 'offline';
}

const LABELS = {
  connecting: 'Connecting…',
  online: 'Connected',
  unstable: 'Reconnecting…',
  offline: 'Disconnected',
};

/** "just now", "12 s ago", "3 min ago". */
export function describeAge(ms) {
  const s = Math.max(0, Math.round(ms / 1000));
  if (s < 2) return 'just now';
  if (s < 90) return `${s} s ago`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m} min ago`;
  return `${Math.round(m / 60)} h ago`;
}

export class Heartbeat {
  constructor(el) {
    this.el = el;
    this.dotEl = el?.querySelector('.conn-dot');
    this.labelEl = el?.querySelector('.conn-label');
    this.failures = 0;
    this.everConnected = false;
    this.lastSeen = 0;
    this.bootId = null;
    this.state = 'connecting';
    this.fastHolds = 0;
    this.timer = null;
    this.inFlight = null;
    this.listeners = new Set();

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) this.checkNow();
    });
    // the tooltip's "last heard" keeps counting between beats
    setInterval(() => this.renderTitle(), 5000);
    this.render();
  }

  start() {
    this.checkNow();
  }

  /** Listen for {state, bootId, rebooted} after every beat. Returns an unsubscribe function. */
  subscribe(fn) {
    this.listeners.add(fn);
    return () => this.listeners.delete(fn);
  }

  /** Beat faster until the returned function is called. */
  holdFast() {
    this.fastHolds += 1;
    this.schedule();
    let released = false;
    return () => {
      if (released) return;
      released = true;
      this.fastHolds -= 1;
      this.schedule();
    };
  }

  interval() {
    if (document.hidden) return HIDDEN_MS;
    if (this.fastHolds > 0) return FAST_MS;
    return this.failures > 0 ? OFFLINE_MS : NORMAL_MS;
  }

  schedule(ms = this.interval()) {
    clearTimeout(this.timer);
    if (this.inFlight) return; // the beat in flight schedules the next
    this.timer = setTimeout(() => this.beat(), ms);
  }

  checkNow() {
    clearTimeout(this.timer);
    return this.beat();
  }

  beat() {
    if (this.inFlight) return this.inFlight;
    this.inFlight = (async () => {
      let rebooted = false;
      try {
        const data = await ping();
        if (this.bootId && data.boot_id && data.boot_id !== this.bootId) rebooted = true;
        if (data.boot_id) this.bootId = data.boot_id;
        this.failures = 0;
        this.everConnected = true;
        this.lastSeen = Date.now();
        this.pulse();
      } catch {
        this.failures += 1;
      }
      this.state = connectionState(this.failures, this.everConnected);
      this.render();
      for (const fn of this.listeners) {
        try {
          fn({ state: this.state, bootId: this.bootId, rebooted });
        } catch (err) {
          console.error(err);
        }
      }
    })();
    return this.inFlight.finally(() => {
      this.inFlight = null;
      this.schedule();
    });
  }

  pulse() {
    if (!this.dotEl) return;
    this.dotEl.classList.remove('is-beating');
    void this.dotEl.offsetWidth; // restart the animation
    this.dotEl.classList.add('is-beating');
  }

  render() {
    if (!this.el) return;
    this.el.dataset.state = this.state;
    this.labelEl.textContent = LABELS[this.state];
    this.renderTitle();
  }

  renderTitle() {
    if (!this.el) return;
    const parts = [`Board: ${LABELS[this.state].replace('…', '')}`];
    if (this.lastSeen) parts.push(`last heard from ${describeAge(Date.now() - this.lastSeen)}`);
    if (this.state !== 'online' && this.state !== 'connecting') parts.push('still trying');
    const text = parts.join(' · ');
    this.el.title = text;
    this.el.setAttribute('aria-label', text);
  }
}
