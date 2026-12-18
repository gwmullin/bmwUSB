import { fetchJson, formatBytes } from './api.js';
import { ViewerController } from './viewer.js';
import { SystemController } from './system.js';
import { FilesController } from './files.js';
import { LogsController } from './logs.js';
import { TelemetrySettingsController } from './telemetry.js';
import { SettingsController } from './settings.js';
import { BoardStatsController } from './boardstats.js';
import { ObdLiveController } from './obdlive.js';
import { Heartbeat } from './heartbeat.js';
import { UpgradeMonitor } from './upgrade.js';

const VIEWS = ['viewer', 'system', 'board', 'obd', 'files', 'logs', 'settings'];

// '#settings?group=network' -> 'settings'
const hashView = () => location.hash.replace('#', '').split('?')[0];

function setupLightDismissFallback(dialog) {
  if ('closedBy' in HTMLDialogElement.prototype) return;
  const isOutside = (e) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  let downOutside = false;
  dialog.addEventListener('pointerdown', (e) => {
    downOutside = isOutside(e);
  });
  dialog.addEventListener('pointerup', (e) => {
    if (downOutside && isOutside(e)) dialog.close();
  });
}

function createDialogHelpers() {
  const confirmEl = document.getElementById('confirmDialog');
  const confirmTitleEl = document.getElementById('confirmDialogTitle');
  const confirmMsgEl = document.getElementById('confirmDialogMessage');
  const confirmOkBtn = document.getElementById('confirmDialogOkBtn');

  const promptEl = document.getElementById('promptDialog');
  const promptTitleEl = document.getElementById('promptDialogTitle');
  const promptLabelEl = document.getElementById('promptDialogLabel');
  const promptInputEl = document.getElementById('promptDialogInput');
  const promptOkBtn = document.getElementById('promptDialogOkBtn');

  for (const d of document.querySelectorAll('dialog[closedby="any"]')) {
    setupLightDismissFallback(d);
  }

  function confirmDialog({ title, message, confirmLabel = 'Confirm', dangerous = false }) {
    return new Promise((resolve) => {
      confirmTitleEl.textContent = title;
      confirmMsgEl.textContent = message;
      confirmOkBtn.textContent = confirmLabel;
      confirmOkBtn.classList.toggle('btn-danger', dangerous);
      confirmEl.returnValue = '';

      const onClose = () => {
        confirmEl.removeEventListener('close', onClose);
        const accepted = confirmEl.returnValue === 'confirm';
        confirmEl.returnValue = '';
        resolve(accepted);
      };
      confirmEl.addEventListener('close', onClose);
      confirmEl.showModal();
    });
  }

  function promptDialog({ title, label, defaultValue = '', confirmLabel = 'Save' }) {
    return new Promise((resolve) => {
      promptTitleEl.textContent = title;
      promptLabelEl.textContent = label;
      promptInputEl.value = defaultValue;
      promptOkBtn.textContent = confirmLabel;
      promptEl.returnValue = '';

      const onClose = () => {
        promptEl.removeEventListener('close', onClose);
        const val = promptEl.returnValue === 'confirm' ? promptInputEl.value : null;
        promptEl.returnValue = '';
        resolve(val);
      };
      promptEl.addEventListener('close', onClose);
      promptEl.showModal();
      promptInputEl.select();
    });
  }

  return { confirmDialog, promptDialog };
}

class DashcamApp {
  constructor() {
    this.config = {
      has_cam: 'yes',
      has_music: 'no',
      has_lightshow: 'no',
      has_boombox: 'no',
      uses_ble: 'no',
    };
    this.activeView = 'viewer';

    this.themeBtn = document.getElementById('themeToggleBtn');
    this.headerPillEl = document.getElementById('headerStatusPill');
    this.navButtons = Array.from(document.querySelectorAll('[data-nav-view]'));
    this.panels = new Map(
      VIEWS.map((v) => [v, document.getElementById(`view-${v}`)])
    );

    const { confirmDialog, promptDialog } = createDialogHelpers();

    this.heartbeat = new Heartbeat(document.getElementById('connIndicator'));
    this.heartbeat.start();
    this.upgrade = new UpgradeMonitor(document.getElementById('upgradeDialog'), {
      heartbeat: this.heartbeat,
    });

    this.viewer = new ViewerController(this.panels.get('viewer'));
    this.system = new SystemController(this.panels.get('system'), {
      confirmDialog,
      onStatusUpdate: (s) => this.updateHeaderPill(s),
      upgrade: this.upgrade,
    });
    this.files = new FilesController(this.panels.get('files'), {
      confirmDialog,
      promptDialog,
    });
    this.logs = new LogsController(this.panels.get('logs'));
    this.board = new BoardStatsController(this.panels.get('board'));
    this.obd = new ObdLiveController(this.panels.get('obd'));
    this.telemetrySettings = new TelemetrySettingsController(document.getElementById('obdSettings'), {
      confirmDialog,
      promptDialog,
    });
    this.settings = new SettingsController(this.panels.get('settings'), {
      confirmDialog,
      promptDialog,
      obdSettings: this.telemetrySettings,
      onSetupStarted: () => this.upgrade.follow({ title: 'Running setup', doneTitle: 'Setup complete' }),
    });

    this.initTheme();
    this.bindNav();
    this.bootstrap();
  }

  initTheme() {
    const saved = localStorage.getItem('dashcam_theme') || 'auto';
    this.applyTheme(saved);
    this.themeBtn.addEventListener('click', () => {
      const order = ['auto', 'dark', 'light'];
      const cur = document.documentElement.dataset.theme || 'auto';
      const next = order[(order.indexOf(cur) + 1) % order.length];
      localStorage.setItem('dashcam_theme', next);
      this.applyTheme(next);
    });
  }

  applyTheme(mode) {
    const valid = mode === 'dark' || mode === 'light' ? mode : 'auto';
    document.documentElement.dataset.theme = valid;
    const meta = document.querySelector('meta[name="color-scheme"]');
    if (meta) {
      meta.setAttribute('content', valid === 'auto' ? 'light dark' : valid);
    }
    const labels = { auto: 'Theme: Auto', dark: 'Theme: Dark', light: 'Theme: Light' };
    this.themeBtn.textContent = labels[valid];
    this.themeBtn.setAttribute('aria-label', `${labels[valid]}. Click to switch theme.`);
  }

  bindNav() {
    for (const btn of this.navButtons) {
      btn.addEventListener('click', () => this.switchView(btn.dataset.navView));
    }
    window.addEventListener('hashchange', () => {
      const view = hashView();
      if (VIEWS.includes(view) && this.isViewAvailable(view)) {
        this.switchView(view, false);
      }
    });
  }

  isViewAvailable(view) {
    if (view === 'viewer') return this.config.has_cam === 'yes';
    if (view === 'files') {
      return (
        this.config.has_music === 'yes' ||
        this.config.has_lightshow === 'yes' ||
        this.config.has_boombox === 'yes'
      );
    }
    return true;
  }

  switchView(view, updateHash = true) {
    if (!this.isViewAvailable(view)) {
      view = this.isViewAvailable('viewer')
        ? 'viewer'
        : this.isViewAvailable('files')
          ? 'files'
          : 'system';
    }

    this.activeView = view;
    if (updateHash && hashView() !== view) {
      history.replaceState(null, '', `#${view}`);
    }

    for (const [v, panel] of this.panels.entries()) {
      panel.hidden = v !== view;
    }

    for (const btn of this.navButtons) {
      const active = btn.dataset.navView === view;
      btn.classList.toggle('is-active', active);
      if (active) btn.setAttribute('aria-current', 'page');
      else btn.removeAttribute('aria-current');
    }

    if (view !== 'viewer') this.viewer.pause();
    this.system.setActive(view === 'system');
    this.logs.setActive(view === 'logs');
    this.board.setActive(view === 'board');
    this.obd.setActive(view === 'obd');
    this.settings.setActive(view === 'settings');
  }

  updateHeaderPill(s) {
    const active = s.drives_active === 'yes';
    const total = Number(s.total_space) || 0;
    const free = Number(s.free_space) || 0;
    const freeStr = total > 0 ? `${formatBytes(free)} free` : '';
    const dot = this.headerPillEl.querySelector('.status-dot');
    const txt = this.headerPillEl.querySelector('.status-pill-text');
    dot.dataset.state = active ? 'ok' : 'muted';
    txt.textContent = [active ? 'USB On' : 'USB Off', freeStr].filter(Boolean).join(' • ');
    this.headerPillEl.hidden = false;
  }

  async bootstrap() {
    try {
      this.config = await fetchJson('cgi-bin/config.sh');
    } catch {
      // Keep permissive defaults if config.sh is temporarily unreachable.
    }

    const hasCam = this.config.has_cam === 'yes';
    const hasFiles = this.isViewAvailable('files');

    const driveCount = ['has_music', 'has_lightshow', 'has_boombox'].filter(
      (k) => this.config[k] === 'yes'
    ).length;

    for (const btn of this.navButtons) {
      if (btn.dataset.navView === 'viewer') btn.hidden = !hasCam;
      if (btn.dataset.navView === 'files') {
        btn.hidden = !hasFiles;
        if (driveCount === 1 && this.config.has_music === 'yes') {
          const span = btn.querySelector('.nav-label');
          if (span) span.textContent = 'Music';
        }
      }
    }

    this.system.setConfig(this.config);
    this.logs.setHasCam(hasCam);
    if (hasFiles) this.files.configure(this.config);
    if (hasCam) this.viewer.loadCatalog();
    this.system.startPolling();
    this.system.updates.resumeIfRunning();

    const fromHash = hashView();
    const initial = VIEWS.includes(fromHash) && this.isViewAvailable(fromHash)
      ? fromHash
      : hasCam
        ? 'viewer'
        : hasFiles
          ? 'files'
          : 'system';
    this.switchView(initial, false);
  }
}

new DashcamApp();
