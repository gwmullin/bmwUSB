import { fetchJson, fetchText, formatDateHeading, formatDurationMs } from './api.js';
import { buildClipCatalog, CATEGORY_META, encodePath } from './clips.js';
import { TelemetryOverlay } from './telemetry.js';

const ALL_ROLES = ['front', 'back', 'left', 'right', 'left_pillar', 'right_pillar'];
const ROLE_LABELS = {
  front: 'Front',
  back: 'Rear',
  left: 'Left',
  right: 'Right',
  left_pillar: 'L Pillar',
  right_pillar: 'R Pillar',
};

const MIRRORABLE_ROLES = new Set(['back', 'left', 'right']);

export class ViewerController {
  constructor(root, { onCatalogLoaded } = {}) {
    this.root = root;
    this.onCatalogLoaded = onCatalogLoaded;
    this.sequences = [];
    this.filtered = [];
    this.currentSeq = null;
    this.currentSegIdx = 0;
    this.isPlaying = false;
    this.playbackMode = 'raw'; // 'raw' | 'composed'
    this.soloRole = null;
    this.layoutMode = localStorage.getItem('dashcam_layout') || 'auto';
    this.mirrored = localStorage.getItem('dashcam_mirror') === 'true';
    this.muted = localStorage.getItem('dashcam_muted') !== 'false';
    this.playbackRate = Number(localStorage.getItem('dashcam_rate') || '1') || 1;
    this.sortOrder = localStorage.getItem('dashcam_sort') || 'newest';
    this.activeCategory = 'all';
    this.searchQuery = '';
    this.onlyComposed = false;

    this.activeVideos = [];
    this.primaryVideo = null;
    this.readyToPlay = false;
    this.pendingPlay = false;
    this.pendingSeekSec = null;
    this.eventJsonCache = new Map();

    this.bindElements();
    this.bindEvents();
  }

  bindElements() {
    const q = (sel) => this.root.querySelector(sel);
    this.searchInput = q('#clipSearchInput');
    this.sortBtn = q('#clipSortBtn');
    this.refreshBtn = q('#clipRefreshBtn');
    this.categoryRow = q('#clipCategoryPills');
    this.clipListEl = q('#clipList');
    this.clipCountEl = q('#clipCount');

    this.stageEl = q('#videoStage');
    this.gridEl = q('#videoGrid');
    this.emptyStageEl = q('#viewerEmptyState');
    this.errorBannerEl = q('#viewerErrorBanner');
    this.errorMsgEl = q('#viewerErrorMsg');
    this.errorDownloadEl = q('#viewerErrorDownload');

    this.clipTitleEl = q('#activeClipTitle');
    this.clipMetaEl = q('#activeClipMeta');
    this.modeSwitchEl = q('#playbackModeSwitch');
    this.modeRawBtn = q('#modeRawBtn');
    this.modeComposedBtn = q('#modeComposedBtn');
    this.downloadComposedLink = q('#downloadComposedLink');
    this.soloResetBtn = q('#soloResetBtn');
    this.mapBtn = q('#clipMapBtn');

    this.layoutSelect = q('#layoutSelect');
    this.mirrorBtn = q('#mirrorToggleBtn');
    this.muteBtn = q('#muteToggleBtn');
    this.rateBtn = q('#rateToggleBtn');

    this.playPauseBtn = q('#playPauseBtn');
    this.skipBackBtn = q('#skipBackBtn');
    this.skipFwdBtn = q('#skipFwdBtn');
    this.sliderEl = q('#timelineSlider');
    this.ticksEl = q('#timelineTicks');
    this.timeNowEl = q('#timeCurrent');
    this.timeTotalEl = q('#timeTotal');

    this.tiles = {};
    this.videos = {};
    for (const role of ALL_ROLES) {
      const tile = q(`.cam-tile[data-role="${role}"]`);
      this.tiles[role] = tile;
      this.videos[role] = tile ? tile.querySelector('video') : null;
    }

    this.telemetry = new TelemetryOverlay(this.stageEl, q('#telemetryToggleBtn'));
    this.telemetryFrame = null;

    this.mapDialog = document.getElementById('mapDialog');
    this.mapFrame = document.getElementById('mapFrame');
    this.mapExternalLink = document.getElementById('mapExternalLink');
    this.mapTitleEl = document.getElementById('mapDialogTitle');
  }

  bindEvents() {
    this.searchInput.addEventListener('input', () => {
      this.searchQuery = this.searchInput.value.trim().toLowerCase();
      this.renderClipList();
    });
    this.searchInput.addEventListener('keydown', (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === 'Escape') {
        this.searchInput.value = '';
        this.searchQuery = '';
        this.renderClipList();
      }
    });

    this.sortBtn.addEventListener('click', () => {
      this.sortOrder = this.sortOrder === 'newest' ? 'oldest' : 'newest';
      localStorage.setItem('dashcam_sort', this.sortOrder);
      this.updateSortButton();
      this.renderClipList();
    });

    this.refreshBtn.addEventListener('click', () => this.loadCatalog());

    this.modeRawBtn.addEventListener('click', () => this.setPlaybackMode('raw'));
    this.modeComposedBtn.addEventListener('click', () => this.setPlaybackMode('composed'));

    this.soloResetBtn.addEventListener('click', () => this.setSoloRole(null));
    this.mapBtn.addEventListener('click', () => this.openMapDialog());

    this.layoutSelect.value = this.layoutMode;
    this.layoutSelect.addEventListener('change', () => {
      this.layoutMode = this.layoutSelect.value;
      localStorage.setItem('dashcam_layout', this.layoutMode);
      this.applyGridLayout();
    });

    this.mirrorBtn.addEventListener('click', () => {
      this.mirrored = !this.mirrored;
      localStorage.setItem('dashcam_mirror', String(this.mirrored));
      this.applyVideoPresentation();
    });

    this.muteBtn.addEventListener('click', () => {
      this.muted = !this.muted;
      localStorage.setItem('dashcam_muted', String(this.muted));
      this.applyAudioState();
    });

    this.rateBtn.addEventListener('click', () => {
      const rates = [1, 1.5, 2, 0.5];
      const next = rates[(rates.indexOf(this.playbackRate) + 1) % rates.length];
      this.playbackRate = next;
      localStorage.setItem('dashcam_rate', String(next));
      this.applyPlaybackRate();
    });

    this.playPauseBtn.addEventListener('click', () => this.togglePlay());
    this.skipBackBtn.addEventListener('click', () => this.seekRelative(-10000));
    this.skipFwdBtn.addEventListener('click', () => this.seekRelative(10000));

    this.sliderEl.addEventListener('input', () => {
      this.seekToMs(Number(this.sliderEl.value));
    });

    for (const role of ALL_ROLES) {
      const tile = this.tiles[role];
      if (!tile) continue;
      tile.addEventListener('click', (e) => {
        if (e.target.closest('.tile-fs-btn')) return;
        if (this.playbackMode === 'composed') return;
        const activeCount = this.activeTileCount();
        if (activeCount <= 1 && this.soloRole === null) return;
        this.setSoloRole(this.soloRole === role ? null : role);
      });
      const fsBtn = tile.querySelector('.tile-fs-btn');
      if (fsBtn) {
        fsBtn.addEventListener('click', (e) => {
          e.stopPropagation();
          const v = this.videos[role];
          if (v && v.requestFullscreen) {
            v.requestFullscreen().catch(() => {});
          }
        });
      }
    }

    this.updateSortButton();
    this.applyVideoPresentation();
    this.applyAudioState();
    this.applyPlaybackRate();
  }

  async loadCatalog() {
    this.refreshBtn.disabled = true;
    try {
      const [bmwResult, listResult] = await Promise.allSettled([
        fetchJson('cgi-bin/bmwclips.sh'),
        fetchText('cgi-bin/videolist.sh'),
      ]);

      const bmwRecordings =
        bmwResult.status === 'fulfilled' && Array.isArray(bmwResult.value?.recordings)
          ? bmwResult.value.recordings
          : null;
      const videoListText = listResult.status === 'fulfilled' ? listResult.value : '';

      const catalog = buildClipCatalog({ bmwRecordings, videoListText });
      this.sequences = catalog.sequences;
      this.renderCategoryPills();
      this.renderClipList();

      if (this.onCatalogLoaded) {
        this.onCatalogLoaded(catalog);
      }

      if (this.sequences.length > 0) {
        const currentExists =
          this.currentSeq && this.sequences.some((s) => s.id === this.currentSeq.id);
        if (!currentExists) {
          this.selectSequence(this.sequences[0]);
        }
      } else {
        this.showEmptyState();
      }
    } catch {
      this.showEmptyState();
    } finally {
      this.refreshBtn.disabled = false;
    }
  }

  updateSortButton() {
    this.sortBtn.textContent = this.sortOrder === 'newest' ? 'Newest' : 'Oldest';
    this.sortBtn.setAttribute(
      'aria-label',
      `Sort order: ${this.sortOrder === 'newest' ? 'newest first' : 'oldest first'}`
    );
  }

  renderCategoryPills() {
    const counts = new Map();
    let composedCount = 0;
    for (const seq of this.sequences) {
      counts.set(seq.category, (counts.get(seq.category) || 0) + 1);
      if (seq.composedUrl) composedCount++;
    }

    const pills = [
      { id: 'all', label: 'All', count: this.sequences.length, type: 'cat' },
      ...Object.values(CATEGORY_META)
        .filter((m) => (counts.get(m.id) || 0) > 0)
        .sort((a, b) => a.order - b.order)
        .map((m) => ({ id: m.id, label: m.label, count: counts.get(m.id), type: 'cat' })),
    ];

    if (composedCount > 0) {
      pills.push({ id: '__composed', label: 'Composed', count: composedCount, type: 'composed' });
    }

    const nodes = pills.map((p) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'pill-btn';
      const active =
        p.type === 'composed'
          ? this.onlyComposed
          : !this.onlyComposed && this.activeCategory === p.id;
      btn.setAttribute('aria-pressed', String(active));
      btn.textContent = `${p.label} (${p.count})`;
      btn.addEventListener('click', () => {
        if (p.type === 'composed') {
          this.onlyComposed = !this.onlyComposed;
          if (this.onlyComposed) this.activeCategory = 'all';
        } else {
          this.onlyComposed = false;
          this.activeCategory = p.id;
        }
        this.renderCategoryPills();
        this.renderClipList();
      });
      return btn;
    });

    this.categoryRow.replaceChildren(...nodes);
  }

  renderClipList() {
    const query = this.searchQuery;
    let items = this.sequences.filter((seq) => {
      if (this.onlyComposed && !seq.composedUrl) return false;
      if (!this.onlyComposed && this.activeCategory !== 'all' && seq.category !== this.activeCategory) {
        return false;
      }
      if (!query) return true;
      const hay = `${seq.date} ${seq.time} ${seq.eventLabel} ${seq.categoryLabel}`.toLowerCase();
      return hay.includes(query);
    });

    if (this.sortOrder === 'oldest') {
      items = items.toReversed();
    }
    this.filtered = items;
    this.clipCountEl.textContent = `${items.length} ${items.length === 1 ? 'clip' : 'clips'}`;

    if (items.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'clip-list-empty';
      empty.textContent =
        this.sequences.length === 0
          ? 'No recordings found on device yet.'
          : 'No recordings match your filter.';
      this.clipListEl.replaceChildren(empty);
      return;
    }

    const fragment = document.createDocumentFragment();
    let currentDay = null;

    for (const seq of items) {
      if (seq.date !== currentDay) {
        currentDay = seq.date;
        const heading = document.createElement('div');
        heading.className = 'clip-day-heading';
        heading.textContent = formatDateHeading(currentDay);
        fragment.appendChild(heading);
      }

      const row = document.createElement('button');
      row.type = 'button';
      row.className = 'clip-item';
      row.dataset.seqId = seq.id;
      if (this.currentSeq && this.currentSeq.id === seq.id) {
        row.classList.add('is-selected');
        row.setAttribute('aria-current', 'true');
      }

      const topLine = document.createElement('div');
      topLine.className = 'clip-item-top';

      const timeSpan = document.createElement('span');
      timeSpan.className = 'clip-item-time';
      timeSpan.textContent = seq.time || seq.stamp;

      const badge = document.createElement('span');
      badge.className = `clip-badge cat-${seq.category}`;
      badge.textContent =
        seq.category === 'drive_recorder' ? seq.eventLabel : seq.categoryLabel;

      topLine.append(timeSpan, badge);

      const subLine = document.createElement('div');
      subLine.className = 'clip-item-sub';

      const camCount = seq.segments[0] ? Object.keys(seq.segments[0].angles).length : 0;
      const durSpan = document.createElement('span');
      durSpan.className = 'clip-item-meta';
      const totalMs = this.sequenceDurationMs(seq);
      const camText = camCount > 0 ? `${camCount} cam` : 'Composed only';
      durSpan.textContent = `${camText} • ${formatDurationMs(totalMs)}`;
      subLine.appendChild(durSpan);

      if (seq.composedUrl) {
        const compBadge = document.createElement('span');
        compBadge.className = 'clip-composed-pill';
        compBadge.textContent = seq.compositeUploaded ? 'Composed ✓' : 'Composed';
        subLine.appendChild(compBadge);
      }

      row.append(topLine, subLine);
      row.addEventListener('click', () => this.selectSequence(seq));
      fragment.appendChild(row);
    }

    this.clipListEl.replaceChildren(fragment);
  }

  sequenceDurationMs(seq) {
    return seq.segments.reduce((acc, s) => acc + (s.durationMs || 0), 0);
  }

  segmentStartMs(seq, segIdx) {
    let total = 0;
    for (let i = 0; i < segIdx && i < seq.segments.length; i++) {
      total += seq.segments[i].durationMs || 0;
    }
    return total;
  }

  segmentIndexAtMs(seq, ms) {
    let acc = 0;
    for (let i = 0; i < seq.segments.length; i++) {
      acc += seq.segments[i].durationMs || 0;
      if (ms < acc) return i;
    }
    return Math.max(0, seq.segments.length - 1);
  }

  showEmptyState() {
    this.currentSeq = null;
    this.telemetry.clear();
    this.emptyStageEl.hidden = false;
    this.gridEl.hidden = true;
    this.clipTitleEl.textContent = 'No recording selected';
    this.clipMetaEl.textContent = '';
    this.modeSwitchEl.hidden = true;
    this.downloadComposedLink.hidden = true;
    this.mapBtn.hidden = true;
    this.timeNowEl.textContent = '00:00';
    this.timeTotalEl.textContent = '00:00';
    this.sliderEl.value = '0';
    this.sliderEl.max = '1000';
  }

  selectSequence(seq) {
    this.pause();
    this.currentSeq = seq;
    this.currentSegIdx = -1;
    this.soloRole = null;
    this.soloResetBtn.hidden = true;
    this.clearError();

    if (!seq.hasRaw && seq.composedUrl) {
      this.playbackMode = 'composed';
    } else if (this.playbackMode === 'composed' && !seq.composedUrl) {
      this.playbackMode = 'raw';
    }

    this.emptyStageEl.hidden = true;
    this.gridEl.hidden = false;

    this.updateClipSelectionUI();
    this.updateHeaderMeta();
    this.renderTimelineTicks();
    this.loadSegment(0, 0, false);
    this.loadEventJson(seq);
    this.telemetry.load(seq.telemetryUrl || null);
  }

  updateClipSelectionUI() {
    for (const btn of this.clipListEl.querySelectorAll('.clip-item')) {
      const selected = this.currentSeq && btn.dataset.seqId === this.currentSeq.id;
      btn.classList.toggle('is-selected', Boolean(selected));
      if (selected) btn.setAttribute('aria-current', 'true');
      else btn.removeAttribute('aria-current');
    }
  }

  updateHeaderMeta() {
    const seq = this.currentSeq;
    if (!seq) return;

    this.clipTitleEl.textContent = `${seq.date} ${seq.time}`.trim();
    const parts = [seq.category === 'drive_recorder' ? seq.eventLabel : seq.categoryLabel];
    if (seq.segments.length > 1) {
      parts.push(`${seq.segments.length} segments`);
    }
    const meta = this.eventJsonCache.get(seq.id);
    if (meta?.city) parts.push(meta.city);
    if (meta?.reason) parts.push(meta.reason.replaceAll('_', ' '));
    this.clipMetaEl.textContent = parts.join(' • ');

    const hasComposed = Boolean(seq.composedUrl);
    this.modeSwitchEl.hidden = !hasComposed;
    this.modeRawBtn.disabled = !seq.hasRaw;
    this.modeRawBtn.setAttribute('aria-pressed', String(this.playbackMode === 'raw'));
    this.modeComposedBtn.setAttribute('aria-pressed', String(this.playbackMode === 'composed'));

    if (hasComposed) {
      this.downloadComposedLink.hidden = false;
      this.downloadComposedLink.href = seq.composedUrl;
      this.downloadComposedLink.download = seq.composedFilename || 'composite.mp4';
      this.downloadComposedLink.textContent = seq.compositeUploaded
        ? 'Download Composed (Uploaded)'
        : 'Download Composed';
    } else {
      this.downloadComposedLink.hidden = true;
    }

    const hasCoords = meta && meta.est_lat != null && meta.est_lon != null;
    this.mapBtn.hidden = !hasCoords;
  }

  async loadEventJson(seq) {
    if (!seq.eventJsonUrls || seq.eventJsonUrls.length === 0) return;
    if (this.eventJsonCache.has(seq.id)) {
      this.updateHeaderMeta();
      this.renderTimelineTicks();
      return;
    }
    try {
      const data = await fetchJson(seq.eventJsonUrls[0]);
      if (this.currentSeq?.id !== seq.id) return;
      this.eventJsonCache.set(seq.id, data);
      this.updateHeaderMeta();
      this.renderTimelineTicks();
    } catch {
      // Optional sidecar metadata; ignore if unreadable.
    }
  }

  openMapDialog() {
    const seq = this.currentSeq;
    if (!seq) return;
    const meta = this.eventJsonCache.get(seq.id);
    if (!meta || meta.est_lat == null || meta.est_lon == null) return;
    const lat = Number(meta.est_lat);
    const lon = Number(meta.est_lon);
    if (!Number.isFinite(lat) || !Number.isFinite(lon)) return;
    this.mapTitleEl.textContent = meta.city ? `Location — ${meta.city}` : 'Recording Location';
    const delta = 0.003;
    const bbox = `${lon - delta},${lat - delta},${lon + delta},${lat + delta}`;
    this.mapFrame.src = `https://www.openstreetmap.org/export/embed.html?bbox=${encodeURIComponent(
      bbox
    )}&layer=mapnik&marker=${encodeURIComponent(`${lat},${lon}`)}`;
    this.mapExternalLink.href = `https://www.openstreetmap.org/?mlat=${lat}&mlon=${lon}#map=17/${lat}/${lon}`;
    this.mapDialog.showModal();
  }

  setPlaybackMode(mode) {
    if (!this.currentSeq) return;
    if (mode === 'raw' && !this.currentSeq.hasRaw) return;
    if (mode === 'composed' && !this.currentSeq.composedUrl) return;
    if (this.playbackMode === mode) return;
    const wasPlaying = this.isPlaying;
    const posMs = Number(this.sliderEl.value) || 0;
    this.pause();
    this.playbackMode = mode;
    this.soloRole = null;
    this.soloResetBtn.hidden = true;
    this.clearError();
    this.updateHeaderMeta();
    this.loadSegment(Math.max(0, this.currentSegIdx), posMs, wasPlaying);
  }

  setSoloRole(role) {
    this.soloRole = role;
    this.soloResetBtn.hidden = role === null;
    this.applyGridLayout();
  }

  activeTileCount() {
    let count = 0;
    for (const role of ALL_ROLES) {
      if (this.tiles[role] && !this.tiles[role].hidden) count++;
    }
    return count;
  }

  applyGridLayout() {
    let visibleCount = 0;
    let hasPillar = false;

    for (const role of ALL_ROLES) {
      const tile = this.tiles[role];
      const video = this.videos[role];
      if (!tile || !video) continue;
      const hasSource = Boolean(video.getAttribute('src'));
      const show = hasSource && (this.soloRole === null || this.soloRole === role);
      tile.hidden = !show;
      tile.classList.toggle('is-solo', this.soloRole === role);
      if (show) {
        visibleCount++;
        if (role === 'left_pillar' || role === 'right_pillar') hasPillar = true;
      }
    }

    let resolved = this.layoutMode;
    if (this.soloRole !== null || this.playbackMode === 'composed' || visibleCount <= 1) {
      resolved = 'single';
    } else if (resolved === 'auto') {
      if (hasPillar) resolved = 'six';
      else if (visibleCount === 2) resolved = 'dual';
      else resolved = 'quad';
    }

    this.gridEl.dataset.layout = resolved;
  }

  applyVideoPresentation() {
    for (const role of ALL_ROLES) {
      const v = this.videos[role];
      if (!v) continue;
      const shouldMirror =
        this.mirrored && this.playbackMode === 'raw' && MIRRORABLE_ROLES.has(role);
      v.classList.toggle('is-mirrored', shouldMirror);
    }
    this.mirrorBtn.setAttribute('aria-pressed', String(this.mirrored));
  }

  applyAudioState() {
    for (const v of this.activeVideos) {
      v.muted = this.muted || v !== this.primaryVideo;
    }
    this.muteBtn.setAttribute('aria-pressed', String(!this.muted));
    this.muteBtn.textContent = this.muted ? 'Muted' : 'Sound On';
  }

  applyPlaybackRate() {
    for (const role of ALL_ROLES) {
      const v = this.videos[role];
      if (v) v.playbackRate = this.playbackRate;
    }
    this.rateBtn.textContent = `${this.playbackRate}×`;
  }

  renderTimelineTicks() {
    if (!this.currentSeq) {
      this.ticksEl.replaceChildren();
      return;
    }
    const seq = this.currentSeq;
    const total = this.sequenceDurationMs(seq);
    if (total <= 0) {
      this.ticksEl.replaceChildren();
      return;
    }

    const marks = [];
    for (let i = 1; i < seq.segments.length; i++) {
      if (seq.segments[i].gapBefore) {
        const pct = (this.segmentStartMs(seq, i) / total) * 100;
        const tick = document.createElement('span');
        tick.className = 'timeline-gap';
        tick.style.left = `${pct}%`;
        tick.title = 'Time gap between segments';
        marks.push(tick);
      }
    }

    const meta = this.eventJsonCache.get(seq.id);
    if (meta?.timestamp && seq.segments.length > 0) {
      const eventMs = Date.parse(meta.timestamp);
      const startMs = seq.segments[0].timestampMs;
      if (Number.isFinite(eventMs) && Number.isFinite(startMs)) {
        const rel = eventMs - startMs;
        if (rel >= 0 && rel <= total) {
          const marker = document.createElement('span');
          marker.className = 'timeline-event';
          marker.style.left = `${(rel / total) * 100}%`;
          marker.title = `Event at ${meta.timestamp}`;
          marks.push(marker);
        }
      }
    }

    this.ticksEl.replaceChildren(...marks);
  }

  clearError() {
    this.errorBannerEl.hidden = true;
    this.errorMsgEl.textContent = '';
    this.errorDownloadEl.hidden = true;
  }

  showError(msg, downloadHref = null) {
    this.errorMsgEl.textContent = msg;
    if (downloadHref) {
      this.errorDownloadEl.href = downloadHref;
      this.errorDownloadEl.hidden = false;
    } else {
      this.errorDownloadEl.hidden = true;
    }
    this.errorBannerEl.hidden = false;
  }

  resetAllVideos() {
    for (const role of ALL_ROLES) {
      const v = this.videos[role];
      if (!v) continue;
      v.pause();
      v.onloadedmetadata = null;
      v.ondurationchange = null;
      v.ontimeupdate = null;
      v.onended = null;
      v.onerror = null;
      v.dataset.startOffsetSec = '0';
      v.dataset.errored = '';
      v.removeAttribute('src');
      v.load();
    }
    this.activeVideos = [];
    this.primaryVideo = null;
    this.readyToPlay = false;
  }

  loadSegment(segIdx, targetGlobalMs, autoplay) {
    const seq = this.currentSeq;
    if (!seq || !seq.segments[segIdx]) return;

    this.resetAllVideos();
    this.currentSegIdx = segIdx;
    this.pendingPlay = autoplay;
    this.pendingSeekSec = Math.max(0, (targetGlobalMs - this.segmentStartMs(seq, segIdx)) / 1000);

    const seg = seq.segments[segIdx];
    const sources = [];

    if (this.playbackMode === 'composed' && seq.composedUrl) {
      sources.push({
        role: 'front',
        url: seq.composedUrl,
        startOffsetSec: 0,
      });
    } else {
      for (const role of ALL_ROLES) {
        const angle = seg.angles[role];
        if (angle) {
          sources.push({
            role,
            url: angle.url,
            startOffsetSec: angle.startOffsetSec || 0,
          });
        }
      }
    }

    if (sources.length === 0) {
      this.applyGridLayout();
      return;
    }

    const expectedCount = sources.length;
    const loadedSet = new Set();

    const finishSetupIfReady = () => {
      if (loadedSet.size < expectedCount) return;
      if (this.activeVideos.length === 0) {
        if (this.playbackMode === 'composed') {
          this.showError(
            'This composed H.265 video cannot be decoded by your browser. Download it or switch to Multi-View.',
            seq.composedUrl
          );
        } else if (segIdx + 1 < seq.segments.length) {
          this.loadSegment(segIdx + 1, this.segmentStartMs(seq, segIdx + 1), this.pendingPlay);
        } else {
          this.showError('Unable to play this recording segment in the browser.');
        }
        return;
      }

      // Choose primary timing reference: earliest startOffsetSec (or longest duration).
      this.primaryVideo = this.activeVideos.reduce((best, cur) => {
        const bestOff = Number(best.dataset.startOffsetSec || 0);
        const curOff = Number(cur.dataset.startOffsetSec || 0);
        if (curOff !== bestOff) return curOff < bestOff ? cur : best;
        const bd = Number.isFinite(best.duration) ? best.duration : 0;
        const cd = Number.isFinite(cur.duration) ? cur.duration : 0;
        return cd > bd ? cur : best;
      }, this.activeVideos[0]);

      // Update segment duration from real media metadata.
      let maxEndSec = 0;
      for (const v of this.activeVideos) {
        const off = Number(v.dataset.startOffsetSec || 0);
        if (Number.isFinite(v.duration) && v.duration > 0) {
          maxEndSec = Math.max(maxEndSec, off + v.duration);
        }
      }
      if (maxEndSec > 0) {
        seg.durationMs = Math.round(maxEndSec * 1000);
        seg.durationKnown = true;
      }

      this.readyToPlay = true;
      this.syncTimelineRange();
      this.applyAudioState();
      this.applyPlaybackRate();

      this.primaryVideo.ontimeupdate = () => this.onPrimaryTimeUpdate();
      for (const v of this.activeVideos) {
        v.onended = () => this.onAnyVideoEnded();
        v.onerror = () => {
          v.dataset.errored = '1';
          this.onAnyVideoEnded();
        };
      }

      if (this.pendingSeekSec !== null) {
        this.applySeekWithinSegment(this.pendingSeekSec);
        this.pendingSeekSec = null;
      }
      if (this.pendingPlay) {
        this.pendingPlay = false;
        this.play();
      }
    };

    for (const src of sources) {
      const v = this.videos[src.role];
      if (!v) continue;
      v.dataset.startOffsetSec = String(src.startOffsetSec);
      v.src = src.url;
      v.playbackRate = this.playbackRate;

      const onMeta = () => {
        if (loadedSet.has(v)) return;
        loadedSet.add(v);
        this.activeVideos.push(v);
        finishSetupIfReady();
      };

      v.onloadedmetadata = onMeta;
      v.ondurationchange = () => {
        if (this.readyToPlay && Number.isFinite(v.duration) && v.duration > 0) {
          const off = Number(v.dataset.startOffsetSec || 0);
          const candidateMs = Math.round((off + v.duration) * 1000);
          if (candidateMs > seg.durationMs) {
            seg.durationMs = candidateMs;
            this.syncTimelineRange();
          }
        }
      };
      v.onerror = () => {
        if (loadedSet.has(v)) return;
        loadedSet.add(v);
        v.removeAttribute('src');
        this.applyGridLayout();
        finishSetupIfReady();
      };
    }

    this.applyGridLayout();
    this.applyVideoPresentation();
    this.syncTimelineRange();
  }

  syncTimelineRange() {
    if (!this.currentSeq) return;
    const totalMs = Math.max(1000, this.sequenceDurationMs(this.currentSeq));
    this.sliderEl.max = String(totalMs);
    this.timeTotalEl.textContent = formatDurationMs(totalMs);
    const activeRow = Array.from(this.clipListEl.querySelectorAll('.clip-item')).find(
      (btn) => btn.dataset.seqId === this.currentSeq.id
    );
    const metaEl = activeRow?.querySelector('.clip-item-meta');
    if (metaEl) {
      const camCount = this.currentSeq.segments[0]
        ? Object.keys(this.currentSeq.segments[0].angles).length
        : 0;
      const camText = camCount > 0 ? `${camCount} cam` : 'Composed only';
      metaEl.textContent = `${camText} • ${formatDurationMs(totalMs)}`;
    }
  }

  startDelaySec(vid, ref) {
    const seq = this.currentSeq;
    const vOff = Number(vid.dataset.startOffsetSec || 0);
    const rOff = Number(ref.dataset.startOffsetSec || 0);
    if (seq?.category === 'drive_recorder' || vOff !== rOff) {
      return Math.max(0, vOff - rOff);
    }
    if (Number.isFinite(ref.duration) && Number.isFinite(vid.duration)) {
      return Math.max(0, ref.duration - vid.duration);
    }
    return 0;
  }

  applySeekWithinSegment(sec) {
    if (!this.primaryVideo) return;
    const clamped = Math.max(0, sec);
    for (const v of this.activeVideos) {
      const delay = this.startDelaySec(v, this.primaryVideo);
      const localTarget = Math.max(0, clamped - delay);
      try {
        if (!Number.isFinite(v.duration) || localTarget <= v.duration) {
          v.currentTime = localTarget;
        }
      } catch {
        // Ignore seek before readyState settles.
      }
    }
    const globalMs =
      this.segmentStartMs(this.currentSeq, this.currentSegIdx) + Math.round(clamped * 1000);
    this.sliderEl.value = String(globalMs);
    this.timeNowEl.textContent = formatDurationMs(globalMs);
    this.telemetry.update(globalMs / 1000);
  }

  seekToMs(globalMs) {
    const seq = this.currentSeq;
    if (!seq) return;
    const total = this.sequenceDurationMs(seq);
    const clamped = Math.min(Math.max(0, globalMs), total);
    this.sliderEl.value = String(clamped);
    this.timeNowEl.textContent = formatDurationMs(clamped);
    this.telemetry.update(clamped / 1000);

    const idx = this.segmentIndexAtMs(seq, clamped);
    if (idx !== this.currentSegIdx) {
      this.loadSegment(idx, clamped, this.isPlaying);
      return;
    }

    const sec = (clamped - this.segmentStartMs(seq, idx)) / 1000;
    if (this.readyToPlay) {
      this.applySeekWithinSegment(sec);
    } else {
      this.pendingSeekSec = sec;
    }
  }

  seekRelative(deltaMs) {
    const cur = Number(this.sliderEl.value) || 0;
    this.seekToMs(cur + deltaMs);
  }

  onPrimaryTimeUpdate() {
    if (!this.currentSeq || !this.primaryVideo) return;
    const seq = this.currentSeq;
    const globalMs =
      this.segmentStartMs(seq, this.currentSegIdx) +
      Math.round(this.primaryVideo.currentTime * 1000);
    this.sliderEl.value = String(globalMs);
    this.timeNowEl.textContent = formatDurationMs(globalMs);
    this.telemetry.update(globalMs / 1000);

    if (this.isPlaying) {
      for (const v of this.activeVideos) {
        if (v !== this.primaryVideo && v.paused && !v.ended && !v.dataset.errored) {
          const delay = this.startDelaySec(v, this.primaryVideo);
          if (this.primaryVideo.currentTime >= delay) {
            this.safePlay(v);
          }
        }
      }
    }
  }

  onAnyVideoEnded() {
    const allDone = this.activeVideos.every((v) => v.ended || v.dataset.errored === '1');
    if (!allDone || !this.currentSeq) return;
    if (this.currentSegIdx + 1 < this.currentSeq.segments.length) {
      const nextIdx = this.currentSegIdx + 1;
      this.loadSegment(nextIdx, this.segmentStartMs(this.currentSeq, nextIdx), true);
    } else {
      this.pause();
    }
  }

  safePlay(vid) {
    const p = vid.play();
    if (!p) return;
    p.catch((err) => {
      if (err.name === 'AbortError') return;
      if (err.name === 'NotAllowedError' && !vid.muted) {
        this.muted = true;
        localStorage.setItem('dashcam_muted', 'true');
        this.applyAudioState();
        vid.play().catch(() => {});
      }
    });
  }

  // timeupdate only fires ~4 times a second; follow the video frame by frame
  // so the telemetry overlay keeps up with it
  startTelemetryFrames() {
    if (this.telemetryFrame !== null) return;
    const tick = () => {
      this.telemetryFrame = null;
      if (!this.isPlaying || !this.currentSeq || !this.primaryVideo) return;
      const ms =
        this.segmentStartMs(this.currentSeq, this.currentSegIdx) +
        this.primaryVideo.currentTime * 1000;
      this.telemetry.update(ms / 1000);
      this.telemetryFrame = requestAnimationFrame(tick);
    };
    this.telemetryFrame = requestAnimationFrame(tick);
  }

  play() {
    if (!this.currentSeq) return;
    this.isPlaying = true;
    this.updatePlayButton();
    this.startTelemetryFrames();
    if (!this.readyToPlay) {
      this.pendingPlay = true;
      return;
    }
    this.safePlay(this.primaryVideo);
    for (const v of this.activeVideos) {
      if (v !== this.primaryVideo && !v.ended && !v.dataset.errored) {
        const delay = this.startDelaySec(v, this.primaryVideo);
        if (this.primaryVideo.currentTime >= delay - 0.15) {
          this.safePlay(v);
        }
      }
    }
  }

  pause() {
    this.isPlaying = false;
    this.pendingPlay = false;
    for (const v of this.activeVideos) {
      v.pause();
    }
    this.updatePlayButton();
  }

  togglePlay() {
    if (this.isPlaying) {
      this.pause();
    } else {
      if (
        this.primaryVideo &&
        this.primaryVideo.ended &&
        this.currentSegIdx >= (this.currentSeq?.segments.length || 1) - 1
      ) {
        this.seekToMs(0);
      }
      this.play();
    }
  }

  updatePlayButton() {
    this.playPauseBtn.textContent = this.isPlaying ? 'Pause' : 'Play';
    this.playPauseBtn.setAttribute('aria-pressed', String(this.isPlaying));
  }
}
