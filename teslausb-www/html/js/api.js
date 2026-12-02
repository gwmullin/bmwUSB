// Shared API client, formatters, log tailer, and safe parsers.

export function cacheBust(url) {
  const sep = url.includes('?') ? '&' : '?';
  return `${url}${sep}_=${Date.now()}`;
}

// `cache: 'no-store'` already bypasses the browser cache. Cache-busting is
// opt-in because the CGI scripts treat every `&`-separated query item as a
// positional argument (a path to list, move, delete, ...), so an appended
// `_=<timestamp>` would be taken as one more file name.
export async function fetchText(url, { signal, bust = false } = {}) {
  const res = await fetch(bust ? cacheBust(url) : url, {
    cache: 'no-store',
    signal,
  });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status} for ${url}`);
  }
  return res.text();
}

export async function fetchJson(url, options = {}) {
  const text = await fetchText(url, options);
  return JSON.parse(text);
}

/**
 * Safely parse a fraction string like "58/70" or "0.85" without eval().
 * Returns a number in [0, 1], or null if unavailable.
 */
export function parseFraction(raw) {
  if (raw == null) return null;
  const s = String(raw).trim();
  if (!s || s === 'N/A') return null;
  if (s.includes('/')) {
    const parts = s.split('/');
    if (parts.length !== 2) return null;
    const num = Number(parts[0]);
    const den = Number(parts[1]);
    if (!Number.isFinite(num) || !Number.isFinite(den) || den <= 0) return null;
    return Math.min(1, Math.max(0, num / den));
  }
  const val = Number(s);
  if (!Number.isFinite(val)) return null;
  return Math.min(1, Math.max(0, val));
}

export function formatBytes(bytes) {
  const n = Number(bytes);
  if (!Number.isFinite(n) || n < 0) return '0 B';
  if (n < 1024) return `${Math.round(n)} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(n < 10240 ? 1 : 0)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(n < 104857600 ? 1 : 0)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function formatDurationMs(ms) {
  const totalSec = Math.max(0, Math.floor((Number(ms) || 0) / 1000));
  const hours = Math.floor(totalSec / 3600);
  const mins = Math.floor((totalSec % 3600) / 60);
  const secs = totalSec % 60;
  const mm = String(mins).padStart(2, '0');
  const ss = String(secs).padStart(2, '0');
  return hours > 0 ? `${hours}:${mm}:${ss}` : `${mm}:${ss}`;
}

export function formatUptime(secs) {
  const total = Math.max(0, Math.round(Number(secs) || 0));
  const days = Math.floor(total / 86400);
  const hours = Math.floor((total % 86400) / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const remSecs = total % 60;
  const clock = [hours, mins, remSecs].map((v) => String(v).padStart(2, '0')).join(':');
  if (days === 1) return `1 day, ${clock}`;
  if (days > 1) return `${days} days, ${clock}`;
  return clock;
}

const longDateFmt = new Intl.DateTimeFormat(navigator.language || undefined, {
  weekday: 'short',
  year: 'numeric',
  month: 'short',
  day: 'numeric',
});

const dayNameFmt = new Intl.DateTimeFormat(navigator.language || undefined, {
  weekday: 'short',
});

export function formatEpochDate(epochSec) {
  const s = Number(epochSec);
  if (!Number.isFinite(s) || s <= 0) return '';
  return longDateFmt.format(new Date(s * 1000));
}

export function formatDateHeading(dateStr) {
  const parts = String(dateStr).split('-').map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return dateStr;
  const d = new Date(parts[0], parts[1] - 1, parts[2]);
  return longDateFmt.format(d);
}

export function getDayName(dateStr) {
  const parts = String(dateStr).split('-').map(Number);
  if (parts.length !== 3 || parts.some(Number.isNaN)) return '';
  return dayNameFmt.format(new Date(parts[0], parts[1] - 1, parts[2]));
}

/**
 * Tail a growing text log via HTTP Range requests, recovering from log rotation/truncation.
 */
export function createLogTailer({ url, onReset, onAppend, onError, shouldPoll }) {
  let offset = 0;
  let tailTail = '';
  let timer = null;
  let stopped = false;
  let initialized = false;
  let controller = null;

  const schedule = (ms) => {
    if (stopped) return;
    clearTimeout(timer);
    timer = setTimeout(tick, ms);
  };

  async function loadFull() {
    controller = new AbortController();
    const res = await fetch(cacheBust(url), { cache: 'no-store', signal: controller.signal });
    if (!res.ok) {
      throw new Error(`HTTP ${res.status}`);
    }
    const text = await res.text();
    const encoder = new TextEncoder();
    offset = encoder.encode(text).length;
    tailTail = text.slice(-200);
    initialized = true;
    onReset(text);
  }

  async function tick() {
    if (stopped) return;
    if (shouldPoll && !shouldPoll()) {
      schedule(1000);
      return;
    }

    try {
      if (!initialized) {
        await loadFull();
        schedule(1000);
        return;
      }

      const startByte = Math.max(0, offset - 1);
      const endByte = startByte + 32768;
      controller = new AbortController();
      const res = await fetch(cacheBust(url), {
        cache: 'no-store',
        headers: { Range: `bytes=${startByte}-${endByte}` },
        signal: controller.signal,
      });

      if (res.status === 206) {
        const buf = new Uint8Array(await res.arrayBuffer());
        const chunk = new TextDecoder().decode(buf);
        const delta = offset > 0 ? chunk.slice(1) : chunk;
        if (delta.length > 0) {
          offset += new TextEncoder().encode(delta).length;
          tailTail = (tailTail + delta).slice(-200);
          onAppend(delta);
        }
        schedule(750);
      } else if (res.status === 416) {
        // File was rotated or truncated; reload and resync.
        const fullRes = await fetch(cacheBust(url), { cache: 'no-store', signal: controller.signal });
        if (fullRes.ok) {
          const text = await fullRes.text();
          const idx = tailTail ? text.indexOf(tailTail) : -1;
          if (idx >= 0) {
            const extra = text.slice(idx + tailTail.length);
            offset = new TextEncoder().encode(text).length;
            tailTail = text.slice(-200);
            if (extra) onAppend(extra);
          } else {
            offset = new TextEncoder().encode(text).length;
            tailTail = text.slice(-200);
            onReset(text);
          }
        }
        schedule(1000);
      } else if (res.status === 200) {
        const text = await res.text();
        offset = new TextEncoder().encode(text).length;
        tailTail = text.slice(-200);
        onReset(text);
        schedule(1200);
      } else {
        schedule(2000);
      }
    } catch (err) {
      if (err.name === 'AbortError') return;
      if (onError) onError(err);
      schedule(2500);
    }
  }

  return {
    start() {
      stopped = false;
      tick();
    },
    refresh() {
      initialized = false;
      clearTimeout(timer);
      if (controller) controller.abort();
      tick();
    },
    stop() {
      stopped = true;
      clearTimeout(timer);
      if (controller) controller.abort();
    },
  };
}
