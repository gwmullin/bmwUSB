import { fetchJson, fetchText, formatDateHeading, formatDurationMs } from './api.js';
import { buildClipCatalog, CATEGORY_META, encodePath } from './clips.js';
import { TelemetryOverlay } from './telemetry.js';
import {
  compositeGrid,
  guessCompositeTiles,
  tileAt,
  tileRect,
  MAX_SCALE,
  TileZoom,
} from './zoom.js';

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

const RATES = [0.25, 0.5, 1, 1.5, 2, 4];
const FRAME_MS = 1000 / 30;
const ZOOM_STEP = 1.5;

// Names for the tiles of a composite with no layout note (row by row).
const GUESSED_TILE_LABELS = {
  1: ['Composite'],
  2: ['Left side', 'Right side'],
  4: ['Top left', 'Top right', 'Bottom left', 'Bottom right'],
};

// The composite's tiles as [{ index, role, label }], blank tiles left out.
// layout: roles row by row (null for a black tile) as clips.js gives it, or
// null to guess the grid from the picture's shape.
export function compositeTiles(layout, mediaW, mediaH) {
  if (Array.isArray(layout) && layout.length > 0) {
    return {
      grid: compositeGrid(layout.length),
      tiles: layout
        .map((role, index) => ({ index, role, label: role ? ROLE_LABELS[role] || role : null }))
        .filter((t) => t.role),
    };
  }
  const n = guessCompositeTiles(mediaW, mediaH);
  return {
    grid: compositeGrid(n),
    tiles: GUESSED_TILE_LABELS[n].map((label, index) => ({ index, role: null, label })),
  };
}

function isTypingTarget(el) {
  if (!el) return false;
  if (el.isContentEditable) return true;
  const tag = el.tagName;
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT';
}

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
    if (!RATES.includes(this.playbackRate)) this.playbackRate = 1;
    this.compositeFocus = null; // tile index of the composite zoomed to
    this.lastZoomRole = null;
    this.fullscreenSolo = false; // solo was set by a tile's full screen button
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
    this.cameraPickerEl = q('#cameraPicker');
    this.mapBtn = q('#clipMapBtn');
    this.stageColEl = q('.viewer-stage-col');

    this.layoutSelect = q('#layoutSelect');
    this.mirrorBtn = q('#mirrorToggleBtn');
    this.muteBtn = q('#muteToggleBtn');
    this.rateSelect = q('#rateSelect');
    this.zoomInBtn = q('#zoomInBtn');
    this.zoomOutBtn = q('#zoomOutBtn');
    this.zoomResetBtn = q('#zoomResetBtn');
    this.fullscreenBtn = q('#fullscreenBtn');

    this.playPauseBtn = q('#playPauseBtn');
    this.skipBackBtn = q('#skipBackBtn');
    this.skipFwdBtn = q('#skipFwdBtn');
    this.sliderEl = q('#timelineSlider');
    this.sliderWrapEl = q('#timelineWrap');
    this.sliderHoverEl = q('#timelineHover');
    this.ticksEl = q('#timelineTicks');
    this.timeNowEl = q('#timeCurrent');
    this.timeTotalEl = q('#timeTotal');

    this.tiles = {};
    this.videos = {};
    this.labels = {};
    this.zooms = {};
    this.zoomBadges = {};
    for (const role of ALL_ROLES) {
      const tile = q(`.cam-tile[data-role="${role}"]`);
      this.tiles[role] = tile;
      this.videos[role] = tile ? tile.querySelector('video') : null;
      if (!tile) continue;
      this.labels[role] = tile.querySelector('.cam-label');
      this.buildTileControls(role, tile);
    }
    this.compositeLabelsEl = document.createElement('div');
    this.compositeLabelsEl.className = 'composite-labels';
    this.compositeLabelsEl.hidden = true;
    this.tiles.front?.append(this.compositeLabelsEl);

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

    this.playPauseBtn.addEventListener('click', () => this.togglePlay());
    this.skipBackBtn.addEventListener('click', () => this.seekRelative(-10000));
    this.skipFwdBtn.addEventListener('click', () => this.seekRelative(10000));

    this.sliderEl.addEventListener('input', () => {
      this.seekToMs(Number(this.sliderEl.value));
    });

    this.rateSelect.addEventListener('change', () => {
      this.playbackRate = Number(this.rateSelect.value) || 1;
      localStorage.setItem('dashcam_rate', String(this.playbackRate));
      this.applyPlaybackRate();
    });

    this.zoomInBtn.addEventListener('click', () => this.zoomTargetBy(ZOOM_STEP));
    this.zoomOutBtn.addEventListener('click', () => this.zoomTargetBy(1 / ZOOM_STEP));
    this.zoomResetBtn.addEventListener('click', () => this.resetTargetZoom());
    this.fullscreenBtn.addEventListener('click', () => this.toggleFullscreen());
    for (const ev of ['fullscreenchange', 'webkitfullscreenchange']) {
      document.addEventListener(ev, () => this.onFullscreenChange());
    }

    this.bindTimelineHover();
    document.addEventListener('keydown', (e) => this.onKeyDown(e));

    this.updateSortButton();
    this.applyVideoPresentation();
    this.applyAudioState();
    this.applyPlaybackRate();
  }

  // ---- tiles: zoom, tap, full screen -------------------------------------

  buildTileControls(role, tile) {
    const video = this.videos[role];
    const zoom = new TileZoom(tile, video, {
      onChange: () => this.onZoomChange(role),
      onTap: (e, at) => this.onTileTap(role, at),
    });
    this.zooms[role] = zoom;

    const badge = document.createElement('button');
    badge.type = 'button';
    badge.className = 'tile-zoom-badge';
    badge.hidden = true;
    badge.title = 'Reset zoom';
    badge.innerHTML =
      '<span class="zb-text">1×</span><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4.5 12a7.5 7.5 0 1 0 2.2-5.3"/><path d="M4 3.5v4h4"/></svg>';
    badge.addEventListener('click', () => zoom.unzoom());
    this.zoomBadges[role] = badge;

    const fsBtn = document.createElement('button');
    fsBtn.type = 'button';
    fsBtn.className = 'tile-fs-btn';
    fsBtn.setAttribute('aria-label', `Full screen: ${ROLE_LABELS[role]}`);
    fsBtn.title = 'Full screen';
    fsBtn.innerHTML =
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/></svg>';
    fsBtn.addEventListener('click', () => this.fullscreenTile(role));

    tile.append(badge, fsBtn);
  }

  onZoomChange(role) {
    const zoom = this.zooms[role];
    if (zoom.zoomed) this.lastZoomRole = role;
    if (role === 'front' && !zoom.focused) this.compositeFocus = null;
    const badge = this.zoomBadges[role];
    if (badge) {
      // a composite zoomed to one camera reads as that camera at 1x
      badge.hidden = !(zoom.relativeScale > 1.001);
      badge.querySelector('.zb-text').textContent = `${zoom.relativeScale.toFixed(1)}×`;
    }
    this.updateTileLabels();
    this.renderCameraPicker();
    this.updateZoomControls();
  }

  onTileTap(role, at) {
    if (!this.currentSeq) return;
    if (this.playbackMode === 'composed') {
      if (role !== 'front') return;
      if (this.compositeFocus !== null) {
        this.focusCompositeTile(null);
        return;
      }
      const zoom = this.zooms.front;
      if (zoom.zoomed) return;
      const { grid, tiles } = this.compositeInfo();
      if (tiles.length < 2) return;
      const idx = tileAt(at.x, at.y, grid, zoom.content);
      if (tiles.some((t) => t.index === idx)) this.focusCompositeTile(idx);
      return;
    }
    const activeCount = this.activeTileCount();
    if (activeCount <= 1 && this.soloRole === null) return;
    this.setSoloRole(this.soloRole === role ? null : role);
  }

  compositeInfo() {
    const v = this.videos.front;
    return compositeTiles(this.currentSeq?.compositeLayout ?? null, v?.videoWidth, v?.videoHeight);
  }

  // Zoom the composite to one camera's tile (null: show them all again).
  focusCompositeTile(index) {
    const zoom = this.zooms.front;
    if (!zoom) return;
    if (index === null) {
      this.compositeFocus = null;
      zoom.reset();
    } else {
      const { grid } = this.compositeInfo();
      this.compositeFocus = index;
      zoom.focus((box, content) => tileRect(index, grid, content));
    }
    this.updateTileLabels();
    this.renderCameraPicker();
  }

  resetZooms() {
    this.compositeFocus = null;
    for (const zoom of Object.values(this.zooms)) zoom.reset({ animate: false });
  }

  // The tile the zoom buttons and keys act on: the only one on screen, else
  // the one zoomed last, else the front camera.
  zoomTarget() {
    if (!this.currentSeq) return null;
    const visible = ALL_ROLES.filter((r) => this.tiles[r] && !this.tiles[r].hidden);
    if (visible.length === 1) return visible[0];
    if (this.lastZoomRole && visible.includes(this.lastZoomRole)) return this.lastZoomRole;
    return visible.includes('front') ? 'front' : (visible[0] ?? null);
  }

  zoomTargetBy(factor) {
    const role = this.zoomTarget();
    if (!role) return;
    this.lastZoomRole = role;
    this.zooms[role].zoomBy(factor, null, { animate: true });
  }

  // Back to the whole picture (a composite zoomed to one camera goes back
  // to that whole camera first).
  resetTargetZoom() {
    const role = this.zoomTarget();
    if (role) this.zooms[role].unzoom();
  }

  updateZoomControls() {
    const role = this.zoomTarget();
    const zoom = role ? this.zooms[role] : null;
    const rel = zoom ? zoom.relativeScale : 1;
    const zoomedIn = rel > 1.001;
    this.zoomResetBtn.textContent = zoomedIn ? `${rel.toFixed(1)}×` : '1×';
    this.zoomResetBtn.disabled = !zoomedIn;
    this.zoomOutBtn.disabled = !zoomedIn;
    this.zoomInBtn.disabled = !zoom || zoom.view.scale >= MAX_SCALE - 0.01;
  }

  updateTileLabels() {
    const composed = this.playbackMode === 'composed';
    for (const role of ALL_ROLES) {
      const label = this.labels[role];
      if (!label) continue;
      if (role === 'front' && composed) {
        const { tiles } = this.compositeInfo();
        const focused = tiles.find((t) => t.index === this.compositeFocus);
        label.textContent = focused ? focused.label : 'Composite';
        label.hidden = !focused && tiles.length > 1;
      } else {
        label.textContent = ROLE_LABELS[role];
        label.hidden = false;
      }
    }
    this.renderCompositeLabels();
  }

  // Name each camera of an unzoomed composite where its tile is.
  renderCompositeLabels() {
    const el = this.compositeLabelsEl;
    const zoom = this.zooms.front;
    const video = this.videos.front;
    const show =
      this.playbackMode === 'composed' && zoom && !zoom.zoomed && video?.videoWidth > 0;
    const { grid, tiles } = show ? this.compositeInfo() : { tiles: [] };
    if (!show || tiles.length < 2) {
      el.hidden = true;
      return;
    }
    const content = zoom.content;
    el.replaceChildren(
      ...tiles.map((t) => {
        const r = tileRect(t.index, grid, content);
        const span = document.createElement('span');
        span.className = 'cam-label';
        span.textContent = t.label;
        span.style.left = `${r.x + 6}px`;
        span.style.top = `${r.y + 6}px`;
        return span;
      })
    );
    el.hidden = false;
  }

  // ---- camera picker -----------------------------------------------------

  cameraOptions() {
    if (!this.currentSeq) return { options: [], active: null };
    if (this.playbackMode === 'composed') {
      const { tiles } = this.compositeInfo();
      if (tiles.length < 2) return { options: [], active: null };
      return {
        options: [
          { value: 'all', label: 'All' },
          ...tiles.map((t) => ({ value: String(t.index), label: t.label })),
        ],
        active: this.compositeFocus === null ? 'all' : String(this.compositeFocus),
      };
    }
    const roles = ALL_ROLES.filter((r) => this.videos[r]?.getAttribute('src'));
    if (roles.length < 2) return { options: [], active: null };
    return {
      options: [{ value: 'all', label: 'All' }, ...roles.map((r) => ({ value: r, label: ROLE_LABELS[r] }))],
      active: this.soloRole ?? 'all',
    };
  }

  renderCameraPicker() {
    const el = this.cameraPickerEl;
    const { options, active } = this.cameraOptions();
    const sig = `${this.playbackMode}|${options.map((o) => `${o.value}:${o.label}`).join(',')}`;
    if (sig !== this.cameraPickerSig) {
      this.cameraPickerSig = sig;
      el.replaceChildren(
        ...options.map((o, i) => {
          const btn = document.createElement('button');
          btn.type = 'button';
          btn.className = 'camera-chip';
          btn.dataset.value = o.value;
          btn.textContent = o.label;
          btn.title = `${o.value === 'all' ? 'All cameras' : o.label} (${i})`;
          btn.addEventListener('click', () => this.pickCamera(i));
          return btn;
        })
      );
    }
    el.hidden = options.length === 0;
    for (const btn of el.children) {
      btn.setAttribute('aria-pressed', String(btn.dataset.value === active));
    }
  }

  // Choose camera n of the picker (0 = all of them).
  pickCamera(n) {
    const { options } = this.cameraOptions();
    const opt = options[n];
    if (!opt) return false;
    if (this.playbackMode === 'composed') {
      this.focusCompositeTile(opt.value === 'all' ? null : Number(opt.value));
    } else {
      this.setSoloRole(opt.value === 'all' ? null : opt.value);
    }
    return true;
  }

  // ---- full screen -------------------------------------------------------

  isFullscreen() {
    const el = this.stageColEl;
    return (
      document.fullscreenElement === el ||
      document.webkitFullscreenElement === el ||
      el.classList.contains('is-pseudo-fullscreen')
    );
  }

  toggleFullscreen() {
    if (this.isFullscreen()) {
      this.exitFullscreen();
      return;
    }
    const el = this.stageColEl;
    const request = el.requestFullscreen || el.webkitRequestFullscreen;
    if (!request) {
      // iPhone Safari: no element full screen, so fill the window instead
      this.setPseudoFullscreen(true);
      return;
    }
    // fall back if the request is refused, or never answered
    const token = (this.fullscreenRequest = {});
    const fallback = () => {
      if (this.fullscreenRequest !== token) return;
      this.fullscreenRequest = null;
      if (!this.isFullscreen()) this.setPseudoFullscreen(true);
    };
    try {
      const p = request.call(el);
      if (p && p.catch) p.catch(fallback);
      setTimeout(fallback, 1500);
    } catch {
      fallback();
    }
  }

  exitFullscreen() {
    if (this.stageColEl.classList.contains('is-pseudo-fullscreen')) {
      this.setPseudoFullscreen(false);
    } else if (document.exitFullscreen) {
      document.exitFullscreen().catch(() => {});
    } else if (document.webkitExitFullscreen) {
      document.webkitExitFullscreen();
    }
  }

  setPseudoFullscreen(on) {
    this.stageColEl.classList.toggle('is-pseudo-fullscreen', on);
    document.documentElement.classList.toggle('viewer-fullscreen-lock', on);
    this.onFullscreenChange();
  }

  onFullscreenChange() {
    this.fullscreenRequest = null;
    const on = this.isFullscreen();
    this.stageColEl.classList.toggle('is-fullscreen', on);
    this.fullscreenBtn.setAttribute('aria-pressed', String(on));
    this.fullscreenBtn.setAttribute('aria-label', on ? 'Exit full screen' : 'Full screen');
    this.fullscreenBtn.title = on ? 'Exit full screen (F)' : 'Full screen (F)';
    if (!on && this.fullscreenSolo) {
      this.setSoloRole(null);
    }
  }

  // A tile's own full screen button: that camera alone, full screen.
  fullscreenTile(role) {
    if (this.isFullscreen()) {
      this.exitFullscreen();
      return;
    }
    if (this.playbackMode !== 'composed' && this.activeTileCount() > 1 && this.soloRole !== role) {
      this.setSoloRole(role);
      this.fullscreenSolo = true;
    }
    this.toggleFullscreen();
  }

  // ---- timeline and keys -------------------------------------------------

  setSliderValue(ms) {
    this.sliderEl.value = String(ms);
    const max = Number(this.sliderEl.max) || 1;
    const pct = Math.min(100, Math.max(0, (Number(this.sliderEl.value) / max) * 100));
    this.sliderEl.style.setProperty('--pct', `${pct}%`);
  }

  // Show the time under the mouse (or, on touch, under the dragged thumb).
  bindTimelineHover() {
    const tip = this.sliderHoverEl;
    const thumb = 7; // half the thumb: the track's usable ends
    const showAt = (x) => {
      if (!this.currentSeq) return;
      const r = this.sliderEl.getBoundingClientRect();
      const ratio = Math.min(1, Math.max(0, (x - thumb) / Math.max(1, r.width - 2 * thumb)));
      tip.textContent = formatDurationMs(ratio * Number(this.sliderEl.max));
      tip.style.left = `${Math.min(r.width - 20, Math.max(20, thumb + ratio * (r.width - 2 * thumb)))}px`;
      tip.hidden = false;
    };
    let touching = false;
    this.sliderWrapEl.addEventListener('pointermove', (e) => {
      if (e.pointerType === 'mouse') showAt(e.clientX - this.sliderEl.getBoundingClientRect().left);
    });
    this.sliderWrapEl.addEventListener('pointerleave', () => {
      if (!touching) tip.hidden = true;
    });
    this.sliderEl.addEventListener('pointerdown', (e) => {
      touching = e.pointerType !== 'mouse';
    });
    this.sliderEl.addEventListener('input', () => {
      if (!touching) return;
      const r = this.sliderEl.getBoundingClientRect();
      const ratio = Number(this.sliderEl.value) / (Number(this.sliderEl.max) || 1);
      showAt(thumb + ratio * (r.width - 2 * thumb));
    });
    const end = () => {
      if (touching) tip.hidden = true;
      touching = false;
    };
    this.sliderEl.addEventListener('change', end);
    this.sliderEl.addEventListener('pointerup', end);
    this.sliderEl.addEventListener('pointercancel', end);
  }

  stepFrame(direction) {
    if (!this.currentSeq) return;
    this.pause();
    this.seekToMs((Number(this.sliderEl.value) || 0) + direction * FRAME_MS);
  }

  onEscape() {
    const zooms = Object.values(this.zooms);
    if (zooms.some((z) => z.relativeScale > 1.001)) {
      for (const zoom of zooms) zoom.unzoom();
      return true;
    }
    if (zooms.some((z) => z.zoomed)) {
      for (const zoom of zooms) zoom.reset();
      return true;
    }
    if (this.stageColEl.classList.contains('is-pseudo-fullscreen')) {
      this.setPseudoFullscreen(false);
      return true;
    }
    if (this.soloRole !== null) {
      this.setSoloRole(null);
      return true;
    }
    return false;
  }

  onKeyDown(e) {
    if (this.root.hidden || e.defaultPrevented || !this.currentSeq) return;
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const target = e.target;
    const onSlider = target === this.sliderEl;
    if (!onSlider && isTypingTarget(target)) return;
    if (document.querySelector('dialog[open]')) return;
    const onButton = Boolean(target?.closest?.('button, a, summary'));
    let handled = true;
    switch (e.key) {
      case ' ':
      case 'k':
      case 'K':
        if (e.key === ' ' && onButton) {
          handled = false; // the button's own action
          break;
        }
        this.togglePlay();
        break;
      case 'ArrowLeft':
        this.seekRelative(e.shiftKey ? -1000 : -10000);
        break;
      case 'ArrowRight':
        this.seekRelative(e.shiftKey ? 1000 : 10000);
        break;
      case ',':
        this.stepFrame(-1);
        break;
      case '.':
        this.stepFrame(1);
        break;
      case 'm':
      case 'M':
        this.muteBtn.click();
        break;
      case 'f':
      case 'F':
        this.toggleFullscreen();
        break;
      case '+':
      case '=':
        this.zoomTargetBy(ZOOM_STEP);
        break;
      case '-':
      case '_':
        this.zoomTargetBy(1 / ZOOM_STEP);
        break;
      case 'Escape':
        handled = this.onEscape();
        break;
      default:
        handled = /^[0-9]$/.test(e.key) && this.pickCamera(Number(e.key));
    }
    if (handled) e.preventDefault();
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
    this.sliderEl.max = '1000';
    this.setSliderValue(0);
    this.resetZooms();
    this.renderCameraPicker();
  }

  selectSequence(seq) {
    this.pause();
    this.currentSeq = seq;
    this.currentSegIdx = -1;
    this.soloRole = null;
    this.fullscreenSolo = false;
    this.resetZooms();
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
    this.resetZooms();
    this.clearError();
    this.updateHeaderMeta();
    this.loadSegment(Math.max(0, this.currentSegIdx), posMs, wasPlaying);
  }

  setSoloRole(role) {
    this.soloRole = role;
    if (role === null) this.fullscreenSolo = false;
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
    this.renderCameraPicker();
    this.updateTileLabels();
    this.updateZoomControls();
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
    this.muteBtn.setAttribute('aria-label', this.muted ? 'Sound off' : 'Sound on');
  }

  applyPlaybackRate() {
    for (const role of ALL_ROLES) {
      const v = this.videos[role];
      if (v) v.playbackRate = this.playbackRate;
    }
    this.rateSelect.value = String(this.playbackRate);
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
    this.setSliderValue(Number(this.sliderEl.value) || 0);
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
    this.setSliderValue(globalMs);
    this.timeNowEl.textContent = formatDurationMs(globalMs);
    this.telemetry.update(globalMs / 1000);
  }

  seekToMs(globalMs) {
    const seq = this.currentSeq;
    if (!seq) return;
    const total = this.sequenceDurationMs(seq);
    const clamped = Math.min(Math.max(0, globalMs), total);
    this.setSliderValue(clamped);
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
    this.setSliderValue(globalMs);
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
    const label = this.isPlaying ? 'Pause' : 'Play';
    this.playPauseBtn.setAttribute('aria-label', label);
    this.playPauseBtn.title = `${label} (Space)`;
    this.playPauseBtn.setAttribute('aria-pressed', String(this.isPlaying));
  }
}
