import { createLogTailer, fetchText } from './api.js';

export class LogsController {
  constructor(root) {
    this.root = root;
    this.activeTab = 'archive'; // 'archive' | 'setup' | 'diagnostics' | 'raw'
    this.viewActive = false;
    this.autoScroll = true;
    this.filterText = '';

    this.rawLogs = {
      archive: '',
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
    this.tailers = {
      archive: createLogTailer({
        url: 'archiveloop.log',
        shouldPoll: () => this.viewActive && this.activeTab === 'archive',
        onReset: (text) => {
          this.rawLogs.archive = text;
          if (this.activeTab === 'archive') this.renderCurrentLog(true);
        },
        onAppend: (delta) => {
          this.rawLogs.archive += delta;
          if (this.activeTab === 'archive') this.appendLogDelta(delta);
        },
        onError: () => {
          if (!this.rawLogs.archive && this.activeTab === 'archive') {
            this.preEl.textContent = 'archiveloop.log is not available yet.';
          }
        },
      }),
      setup: createLogTailer({
        url: 'teslausb-headless-setup.log',
        shouldPoll: () => this.viewActive && this.activeTab === 'setup',
        onReset: (text) => {
          this.rawLogs.setup = text;
          if (this.activeTab === 'setup') this.renderCurrentLog(true);
        },
        onAppend: (delta) => {
          this.rawLogs.setup += delta;
          if (this.activeTab === 'setup') this.appendLogDelta(delta);
        },
        onError: () => {
          if (!this.rawLogs.setup && this.activeTab === 'setup') {
            this.preEl.textContent = 'teslausb-headless-setup.log is not available yet.';
          }
        },
      }),
    };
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

    this.tailers.archive.start();
    this.tailers.setup.start();
  }

  setHasCam(hasCam) {
    const rawBtn = this.root.querySelector('.logs-seg-btn[data-log-tab="raw"]');
    if (rawBtn) rawBtn.hidden = !hasCam;
  }

  setActive(active) {
    this.viewActive = active;
    if (active) {
      if (this.activeTab === 'archive' || this.activeTab === 'setup') {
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
