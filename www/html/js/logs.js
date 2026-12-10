import { createLogTailer, fetchText } from './api.js';

export class LogsController {
  constructor(root) {
    this.root = root;
    this.activeTab = 'archive'; // 'archive' | 'bmw' | 'setup' | 'diagnostics' | 'raw'
    this.viewActive = false;
    this.autoScroll = true;
    this.filterText = '';

    this.rawLogs = {
      archive: '',
      bmw: '',
      setup: '',
      diagnostics: '',
    };

    this.bindElements();
    this.setupTailers();
    this.bindEvents();
  }

  bindElements() {
    const q = (sel) => this.root.querySelector(sel);
    this.tabButtons = Array.from(this.root.querySelectorAll('.logs-seg-btn'));
    this.filterInput = q('#logsFilterInput');
    this.autoScrollBtn = q('#logsAutoScrollBtn');
    this.runDiagBtn = q('#logsRunDiagBtn');
    this.copyBtn = q('#logsCopyBtn');
    this.downloadBtn = q('#logsDownloadBtn');
    this.preEl = q('#logsPre');
    this.rawPanelEl = q('#logsRawPanel');
    this.rawFrameEl = q('#logsRawFrame');
    this.rawSourceSelect = q('#logsRawSourceSelect');
    this.rawOpenExternal = q('#logsRawOpenExternal');
  }

  setupTailers() {
    // Text logs tailed while their tab is showing.
    const sources = {
      archive: {
        url: 'archiveloop.log',
        missing: 'archiveloop.log is not available yet.',
      },
      bmw: {
        url: 'bmw.log',
        missing:
          'bmw.log is not available yet. It is written by BMW composing, live composing and uploads.',
      },
      setup: {
        url: 'dashcam-usb-headless-setup.log',
        missing: 'dashcam-usb-headless-setup.log is not available yet.',
      },
    };
    this.tailers = {};
    for (const [tab, { url, missing }] of Object.entries(sources)) {
      this.tailers[tab] = createLogTailer({
        url,
        shouldPoll: () => this.viewActive && this.activeTab === tab,
        onReset: (text) => {
          this.rawLogs[tab] = text;
          if (this.activeTab === tab) this.renderCurrentLog(true);
        },
        onAppend: (delta) => {
          this.rawLogs[tab] += delta;
          if (this.activeTab === tab) this.appendLogDelta(delta);
        },
        onError: () => {
          if (!this.rawLogs[tab] && this.activeTab === tab) {
            this.preEl.textContent = missing;
          }
        },
      });
    }
  }

  bindEvents() {
    for (const btn of this.tabButtons) {
      btn.addEventListener('click', () => this.selectTab(btn.dataset.logTab));
    }

    this.filterInput.addEventListener('input', () => {
      this.filterText = this.filterInput.value.trim().toLowerCase();
      this.renderCurrentLog(false);
    });
    this.filterInput.addEventListener('keydown', (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Escape') {
        this.filterInput.value = '';
        this.filterText = '';
        this.renderCurrentLog(false);
      }
    });

    this.autoScrollBtn.addEventListener('click', () => {
      this.autoScroll = !this.autoScroll;
      this.autoScrollBtn.setAttribute('aria-pressed', String(this.autoScroll));
      if (this.autoScroll) {
        this.preEl.scrollTop = this.preEl.scrollHeight;
      }
    });

    this.runDiagBtn.addEventListener('click', () => this.runDiagnostics());

    this.copyBtn.addEventListener('click', async () => {
      const text = this.rawLogs[this.activeTab] || '';
      if (!text) return;
      try {
        await navigator.clipboard.writeText(text);
        const orig = this.copyBtn.textContent;
        this.copyBtn.textContent = 'Copied';
        setTimeout(() => {
          this.copyBtn.textContent = orig;
        }, 2000);
      } catch {
        // Clipboard API unavailable on insecure origins.
      }
    });

    this.downloadBtn.addEventListener('click', () => {
      const filenames = {
        archive: 'archiveloop.log',
        bmw: 'bmw.log',
        setup: 'setup.log',
        diagnostics: 'diagnostics.txt',
      };
      const text = this.rawLogs[this.activeTab] || '';
      const blob = new Blob([text], { type: 'text/plain;charset=utf-8' });
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filenames[this.activeTab] || 'log.txt';
      a.click();
      URL.revokeObjectURL(url);
    });

    this.rawSourceSelect.addEventListener('change', () => {
      const src = this.rawSourceSelect.value;
      this.rawFrameEl.src = src;
      this.rawOpenExternal.href = src;
    });

    for (const tailer of Object.values(this.tailers)) tailer.start();
  }

  setHasCam(hasCam) {
    for (const tab of ['raw', 'bmw']) {
      const btn = this.root.querySelector(`.logs-seg-btn[data-log-tab="${tab}"]`);
      if (btn) btn.hidden = !hasCam;
    }
  }

  setActive(active) {
    this.viewActive = active;
    if (active) {
      if (this.tailers[this.activeTab]) {
        this.tailers[this.activeTab].refresh();
      } else if (this.activeTab === 'diagnostics' && !this.rawLogs.diagnostics) {
        this.loadExistingDiagnostics();
      }
    }
  }

  selectTab(tab) {
    this.activeTab = tab;
    for (const btn of this.tabButtons) {
      const isSelected = btn.dataset.logTab === tab;
      btn.setAttribute('aria-pressed', String(isSelected));
    }

    const isRaw = tab === 'raw';
    this.preEl.hidden = isRaw;
    this.rawPanelEl.hidden = !isRaw;
    this.filterInput.hidden = isRaw;
    this.autoScrollBtn.hidden = isRaw || tab === 'diagnostics';
    this.copyBtn.hidden = isRaw;
    this.downloadBtn.hidden = isRaw;
    this.runDiagBtn.hidden = tab !== 'diagnostics';

    if (isRaw) {
      if (!this.rawFrameEl.getAttribute('src')) {
        this.rawFrameEl.src = this.rawSourceSelect.value;
        this.rawOpenExternal.href = this.rawSourceSelect.value;
      }
      return;
    }

    if (tab === 'diagnostics') {
      if (!this.rawLogs.diagnostics) {
        this.loadExistingDiagnostics();
      } else {
        this.renderCurrentLog(false);
      }
    } else {
      this.renderCurrentLog(true);
      this.tailers[tab].refresh();
    }
  }

  async loadExistingDiagnostics() {
    this.preEl.textContent = 'Loading existing diagnostics...';
    try {
      const text = await fetchText('diagnostics.txt');
      this.rawLogs.diagnostics = text;
      if (this.activeTab === 'diagnostics') this.renderCurrentLog(false);
    } catch {
      if (this.activeTab === 'diagnostics') {
        this.preEl.textContent = 'No diagnostics snapshot yet. Click "Run Diagnostics" to generate one.';
      }
    }
  }

  async runDiagnostics() {
    this.runDiagBtn.disabled = true;
    this.preEl.textContent = 'Generating diagnostics...';
    try {
      await fetchText('cgi-bin/diagnose.sh');
      const text = await fetchText('diagnostics.txt');
      this.rawLogs.diagnostics = text;
      if (this.activeTab === 'diagnostics') this.renderCurrentLog(false);
    } catch {
      if (this.activeTab === 'diagnostics') {
        this.preEl.textContent = 'Failed to run diagnostics.';
      }
    } finally {
      this.runDiagBtn.disabled = false;
    }
  }

  renderCurrentLog(scrollToBottom) {
    const raw = this.rawLogs[this.activeTab] || '';
    if (!raw) {
      this.preEl.textContent = 'Loading...';
      return;
    }
    if (!this.filterText) {
      this.preEl.textContent = raw;
    } else {
      const lines = raw
        .split('\n')
        .filter((line) => line.toLowerCase().includes(this.filterText));
      this.preEl.textContent =
        lines.length > 0 ? lines.join('\n') : 'No log lines match the filter.';
    }
    if (scrollToBottom && this.autoScroll) {
      this.preEl.scrollTop = this.preEl.scrollHeight;
    }
  }

  appendLogDelta(delta) {
    if (this.filterText) {
      this.renderCurrentLog(true);
      return;
    }
    const nearBottom =
      this.preEl.scrollHeight - (this.preEl.scrollTop + this.preEl.clientHeight) < 24;
    this.preEl.appendChild(document.createTextNode(delta));
    if (this.autoScroll && nearBottom) {
      this.preEl.scrollTop = this.preEl.scrollHeight;
    }
  }
}
