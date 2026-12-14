import {
  cacheBust,
  fetchJson,
  fetchText,
  formatBytes,
  formatEpochDate,
  formatUptime,
  parseFraction,
} from './api.js';
import { UpdateController } from './update.js';

const THROTTLED_FLAGS = [
  [0, 'Undervoltage detected'],
  [1, 'CPU frequency capped'],
  [2, 'Currently throttled'],
  [3, 'Soft temperature limit active'],
  [16, 'Undervoltage occurred since reboot'],
  [17, 'CPU frequency capping occurred since reboot'],
  [18, 'Throttling occurred since reboot'],
  [19, 'Soft temperature limit occurred since reboot'],
];

export class SystemController {
  constructor(root, { confirmDialog, onStatusUpdate, upgrade }) {
    this.root = root;
    this.confirmDialog = confirmDialog;
    this.onStatusUpdate = onStatusUpdate;

    this.config = {};
    this.lastStatus = null;
    this.statusRetrievedAt = 0;
    this.pollTimer = null;
    this.uptimeTimer = null;
    this.active = false;

    this.speedAbort = null;
    this.speedBytes = 0;
    this.speedSamples = [];
    this.speedTimer = null;

    this.bleTimer = null;
    this.rebootTimer = null;

    this.bindElements();
    this.bindEvents();
    this.updates = new UpdateController(root.querySelector('#updateCard'), { confirmDialog, upgrade });
  }

  bindElements() {
    const q = (sel) => this.root.querySelector(sel);
    this.storageBarEl = q('#storageProgress');
    this.storageSummaryEl = q('#storageSummary');
    this.storageSnapshotsEl = q('#storageSnapshots');

    this.drivesBadgeEl = q('#drivesStateBadge');
    this.drivesDetailEl = q('#drivesDetail');
    this.toggleDrivesBtn = q('#toggleDrivesBtn');
    this.activityBadgesEl = q('#activityBadges');

    this.wifiInfoEl = q('#wifiInfo');
    this.wifiBarsEl = q('#wifiBars');
    this.etherRowEl = q('#etherRow');
    this.etherInfoEl = q('#etherInfo');
    this.speedTestBtn = q('#speedTestBtn');
    this.speedTestResultEl = q('#speedTestResult');

    this.deviceModelEl = q('#deviceModel');
    this.uptimeEl = q('#deviceUptime');
    this.cpuTempRowEl = q('#cpuTempRow');
    this.cpuTempEl = q('#cpuTemp');
    this.fanRowEl = q('#fanRow');
    this.fanEl = q('#fanSpeed');
    this.ext5vRowEl = q('#ext5vRow');
    this.ext5vEl = q('#ext5v');
    this.rtcRowEl = q('#rtcRow');
    this.rtcEl = q('#rtcBatt');
    this.throttledBoxEl = q('#throttledWarnings');

    this.syncBtn = q('#triggerSyncBtn');
    this.syncMsgEl = q('#syncStatusMsg');
    this.bleCardEl = q('#blePairRow');
    this.bleBtn = q('#pairBleBtn');
    this.bleMsgEl = q('#pairBleMsg');
    this.rebootBtn = q('#rebootDeviceBtn');
    this.rebootMsgEl = q('#rebootStatusMsg');
  }

  bindEvents() {
    this.toggleDrivesBtn.addEventListener('click', () => this.handleToggleDrives());
    this.syncBtn.addEventListener('click', () => this.handleTriggerSync());
    this.speedTestBtn.addEventListener('click', () => this.toggleSpeedTest());
    this.bleBtn.addEventListener('click', () => this.handlePairBle());
    this.rebootBtn.addEventListener('click', () => this.handleReboot());
  }

  setConfig(config) {
    this.config = config || {};
    this.bleCardEl.hidden = this.config.uses_ble !== 'yes';
  }

  setActive(active) {
    this.active = active;
    if (active) {
      this.refreshStatus();
      this.updates.activate();
    } else {
      this.stopSpeedTest();
    }
  }

  startPolling() {
    this.refreshStatus();
    clearInterval(this.uptimeTimer);
    this.uptimeTimer = setInterval(() => {
      if (this.lastStatus && this.active) {
        const ageSec = (Date.now() - this.statusRetrievedAt) / 1000;
        this.uptimeEl.textContent = formatUptime(Number(this.lastStatus.uptime || 0) + ageSec);
      }
    }, 1000);
  }

  async refreshStatus() {
    clearTimeout(this.pollTimer);
    try {
      const data = await fetchJson('cgi-bin/status.sh');
      this.lastStatus = data;
      this.statusRetrievedAt = Date.now();
      this.renderStatus(data);
      if (this.onStatusUpdate) this.onStatusUpdate(data);
    } catch {
      // Retry gently on transient errors (e.g. during reboot).
    } finally {
      const delay = this.active ? 4000 : 12000;
      this.pollTimer = setTimeout(() => this.refreshStatus(), delay);
    }
  }

  renderStatus(s) {
    // Storage
    const total = Number(s.total_space) || 0;
    const free = Number(s.free_space) || 0;
    const used = Math.max(0, total - free);
    const pct = total > 0 ? Math.round((used * 100) / total) : 0;

    this.storageBarEl.value = pct;
    this.storageBarEl.dataset.level = pct >= 92 ? 'danger' : pct >= 80 ? 'warn' : 'ok';
    this.storageSummaryEl.textContent =
      total > 0
        ? `${formatBytes(used)} used of ${formatBytes(total)} (${pct}% — ${formatBytes(free)} free)`
        : 'Storage telemetry unavailable';

    const numSnaps = Number(s.num_snapshots) || 0;
    let snapText = `${numSnaps} ${numSnaps === 1 ? 'snapshot' : 'snapshots'}`;
    if (numSnaps > 0 && s.snapshot_oldest) {
      const oldest = formatEpochDate(s.snapshot_oldest);
      const newest = formatEpochDate(s.snapshot_newest);
      snapText +=
        numSnaps > 1 && newest && newest !== oldest ? ` (${oldest} – ${newest})` : ` (${oldest})`;
    }
    this.storageSnapshotsEl.textContent = snapText;

    // USB Drives & background tasks
    const active = s.drives_active === 'yes';
    this.drivesBadgeEl.textContent = active ? 'Connected to Car / Host' : 'Disconnected';
    this.drivesBadgeEl.dataset.state = active ? 'ok' : 'muted';
    this.drivesDetailEl.textContent = active
      ? 'USB mass storage is currently exposed to the vehicle or host.'
      : 'USB mass storage is unmounted from the host.';
    this.toggleDrivesBtn.textContent = active
      ? 'Disconnect Drives from Host'
      : 'Connect Drives to Host';
    this.toggleDrivesBtn.dataset.active = s.drives_active;

    const badges = [];
    if (s.archiving_active === 'yes') badges.push('Archiving active');
    if (s.bmw_probe_active === 'yes') badges.push('Drive probe running');
    this.activityBadgesEl.replaceChildren(
      ...badges.map((text) => {
        const span = document.createElement('span');
        span.className = 'status-chip';
        span.textContent = text;
        return span;
      })
    );

    // Network
    if (!s.wifi_ssid) {
      this.wifiInfoEl.textContent = 'Not connected';
      this.wifiBarsEl.dataset.bars = '0';
      this.wifiBarsEl.title = 'Wi-Fi not connected';
    } else {
      const freqNum = Number(s.wifi_freq);
      const freqLabel =
        Number.isFinite(freqNum) && freqNum > 0
          ? `${(freqNum / 1e9).toFixed(1)} GHz`
          : '';
      const frac = parseFraction(s.wifi_strength);
      const pctSig = frac !== null ? `${Math.round(frac * 100)}%` : '';
      const bars = frac !== null ? Math.min(4, Math.max(1, Math.ceil(frac * 4))) : 0;
      const parts = [s.wifi_ssid, freqLabel, s.wifi_ip || 'no IP', pctSig].filter(Boolean);
      this.wifiInfoEl.textContent = parts.join(' • ');
      this.wifiBarsEl.dataset.bars = String(bars);
      this.wifiBarsEl.title = pctSig ? `Signal quality: ${pctSig}` : 'Wi-Fi connected';
    }

    if (s.ether_speed) {
      this.etherRowEl.hidden = false;
      this.etherInfoEl.textContent =
        s.ether_speed === 'Unknown!'
          ? 'Not connected'
          : [s.ether_speed, s.ether_ip].filter(Boolean).join(' • ');
    } else {
      this.etherRowEl.hidden = true;
    }

    // Device Hardware
    const modelParts = [s.device_model || 'Dashcam Board', s.hostname].filter(Boolean);
    this.deviceModelEl.textContent = modelParts.join(' • ');
    this.uptimeEl.textContent = formatUptime(s.uptime);

    const tempVal = Number(s.cpu_temp);
    if (s.cpu_temp && Number.isFinite(tempVal)) {
      this.cpuTempRowEl.hidden = false;
      this.cpuTempEl.textContent = `${(tempVal / 1000).toFixed(1)} °C`;
    } else {
      this.cpuTempRowEl.hidden = true;
    }

    if (s.fan_speed && s.fan_speed !== 'N/A') {
      this.fanRowEl.hidden = false;
      this.fanEl.textContent = `${s.fan_speed} RPM`;
    } else {
      this.fanRowEl.hidden = true;
    }

    if (s.external_5v && s.external_5v !== 'N/A') {
      this.ext5vRowEl.hidden = false;
      this.ext5vEl.textContent = `${Number(s.external_5v).toFixed(2)} V`;
    } else {
      this.ext5vRowEl.hidden = true;
    }

    const rtcNum = Number(s.rtc_batt_v);
    if (s.rtc_batt_v && s.rtc_batt_v !== 'N/A' && rtcNum >= 2.5) {
      this.rtcRowEl.hidden = false;
      this.rtcEl.textContent = `${rtcNum.toFixed(2)} V`;
    } else {
      this.rtcRowEl.hidden = true;
    }

    const warnings = [];
    if (s.throttled && s.throttled !== 'N/A') {
      const bits = Number.parseInt(s.throttled, 16);
      if (!Number.isNaN(bits)) {
        for (const [bit, label] of THROTTLED_FLAGS) {
          if ((bits & (1 << bit)) !== 0) warnings.push(label);
        }
      }
    }
    this.throttledBoxEl.hidden = warnings.length === 0;
    this.throttledBoxEl.textContent = warnings.join(' • ');
  }

  async handleToggleDrives() {
    const isActive = this.toggleDrivesBtn.dataset.active === 'yes';
    if (isActive) {
      const ok = await this.confirmDialog({
        title: 'Disconnect USB Drives?',
        message:
          'Disconnecting the USB gadget makes the storage unavailable to the vehicle until reconnected. Avoid disconnecting while a recording is actively saving.',
        confirmLabel: 'Disconnect',
        dangerous: true,
      });
      if (!ok) return;
    }
    this.toggleDrivesBtn.disabled = true;
    try {
      await fetchText('cgi-bin/toggledrives.sh');
      await this.refreshStatus();
    } finally {
      this.toggleDrivesBtn.disabled = false;
    }
  }

  async handleTriggerSync() {
    this.syncBtn.disabled = true;
    this.syncMsgEl.textContent = 'Triggering sync...';
    try {
      await fetchText('cgi-bin/trigger_sync.sh');
      this.syncMsgEl.textContent = 'Archive sync triggered';
      setTimeout(() => {
        this.syncMsgEl.textContent = '';
      }, 5000);
    } catch {
      this.syncMsgEl.textContent = 'Failed to trigger sync';
    } finally {
      this.syncBtn.disabled = false;
    }
  }

  toggleSpeedTest() {
    if (this.speedAbort) {
      this.stopSpeedTest();
    } else {
      this.startSpeedTest();
    }
  }

  async startSpeedTest() {
    const controller = new AbortController();
    this.speedAbort = controller;
    this.speedBytes = 0;
    this.speedStartAt = performance.now();
    this.speedSamples = [{ t: Date.now(), b: 0 }];
    this.speedTestBtn.textContent = 'Stop Speed Test';
    this.speedTestResultEl.textContent = 'Measuring...';

    const formatRate = (bps) => {
      const mbps = (bps * 8) / 1e6;
      const rate =
        bps > 500000 ? `${(bps / 1048576).toFixed(1)} MB/s` : `${(bps / 1024).toFixed(1)} KB/s`;
      return `${rate} (${mbps.toFixed(mbps < 20 ? 1 : 0)} Mbps)`;
    };

    clearInterval(this.speedTimer);
    this.speedTimer = setInterval(() => {
      const now = Date.now();
      this.speedSamples.push({ t: now, b: this.speedBytes });
      if (this.speedSamples.length > 6) this.speedSamples.shift();
      const first = this.speedSamples[0];
      const last = this.speedSamples[this.speedSamples.length - 1];
      const dt = (last.t - first.t) / 1000;
      if (dt > 0) {
        this.speedTestResultEl.textContent = formatRate((last.b - first.b) / dt);
      }
    }, 1000);

    try {
      const res = await fetch(cacheBust('cgi-bin/randomdata.sh'), {
        signal: controller.signal,
      });
      const reader = res.body?.getReader();
      if (!reader) throw new Error('Stream unavailable');
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        this.speedBytes += value.length;
      }
      const elapsedSec = Math.max(0.001, (performance.now() - this.speedStartAt) / 1000);
      if (this.speedBytes > 0) {
        this.speedTestResultEl.textContent = formatRate(this.speedBytes / elapsedSec);
      }
    } catch (err) {
      if (err.name !== 'AbortError') {
        this.speedTestResultEl.textContent = 'Speed test failed';
      }
    } finally {
      if (this.speedAbort === controller) {
        this.stopSpeedTest(false);
      }
    }
  }

  stopSpeedTest(clearText = true) {
    if (this.speedAbort) {
      this.speedAbort.abort();
      this.speedAbort = null;
    }
    clearInterval(this.speedTimer);
    this.speedTestBtn.textContent = 'Run Speed Test';
    if (clearText) {
      this.speedTestResultEl.textContent = '';
    }
  }

  async handlePairBle() {
    this.bleBtn.disabled = true;
    this.bleMsgEl.textContent = 'Initiating BLE pairing request...';
    try {
      const res = await fetch(cacheBust('cgi-bin/pairBLEkey.sh'), { cache: 'no-store' });
      const html = await res.text();
      if (res.ok) {
        this.bleMsgEl.textContent = 'Pairing started. Tap keycard on center console to confirm.';
        this.pollBleStatus(0);
      } else {
        const m = html.match(/<p>(.*?)<\/p>/is);
        const msg = m ? m[1].trim() : 'Pairing failed. Please try again.';
        this.bleMsgEl.textContent = msg.includes('maximum number of BLE devices')
          ? 'Too many BLE devices active; disable nearby phone Bluetooth and retry.'
          : msg;
        this.bleBtn.disabled = false;
      }
    } catch {
      this.bleMsgEl.textContent = 'Pairing request failed.';
      this.bleBtn.disabled = false;
    }
  }

  pollBleStatus(attempt) {
    clearTimeout(this.bleTimer);
    this.bleTimer = setTimeout(async () => {
      try {
        const html = await fetchText('cgi-bin/checkBLEstatus.sh');
        if (html.includes('<p>paired</p>')) {
          this.bleMsgEl.textContent = 'Successfully paired with vehicle.';
          this.bleBtn.disabled = false;
          return;
        }
      } catch {
        // Keep polling until timeout.
      }
      if (attempt >= 12) {
        this.bleMsgEl.textContent = 'Pairing timed out. Please try again.';
        this.bleBtn.disabled = false;
      } else {
        this.pollBleStatus(attempt + 1);
      }
    }, 5000);
  }

  async handleReboot() {
    const ok = await this.confirmDialog({
      title: 'Restart Device?',
      message:
        'The dashcam USB device will reboot and temporarily disconnect from Wi-Fi and the vehicle.',
      confirmLabel: 'Restart Device',
      dangerous: true,
    });
    if (!ok) return;

    this.rebootBtn.disabled = true;
    this.toggleDrivesBtn.disabled = true;
    this.syncBtn.disabled = true;
    this.rebootMsgEl.textContent = 'Rebooting device...';

    try {
      await fetchText('cgi-bin/reboot.sh');
    } catch {
      // Connection may drop immediately on reboot.
    }

    setTimeout(() => this.waitForDeviceBack(), 4000);
  }

  waitForDeviceBack() {
    clearTimeout(this.rebootTimer);
    this.rebootTimer = setTimeout(async () => {
      try {
        const res = await fetch(cacheBust('cgi-bin/config.sh'), { cache: 'no-store' });
        if (res.ok) {
          this.rebootMsgEl.textContent = 'Device is back online.';
          this.rebootBtn.disabled = false;
          this.toggleDrivesBtn.disabled = false;
          this.syncBtn.disabled = false;
          this.refreshStatus();
          setTimeout(() => {
            this.rebootMsgEl.textContent = '';
          }, 5000);
          return;
        }
      } catch {
        // Still rebooting.
      }
      this.waitForDeviceBack();
    }, 1500);
  }
}
