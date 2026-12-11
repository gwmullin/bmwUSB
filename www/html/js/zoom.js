// Zoom and pan for the viewer's video tiles: wheel, pinch, drag, double
// tap, and zooming straight to one camera of a composite video.
//
// The geometry functions at the top are pure so they can be tested in Node.
// A view is { scale, x, y }: the video is drawn scaled by `scale` about the
// centre of its tile, then moved by (x, y) pixels. That is exactly what the
// CSS `scale` and `translate` properties do with the default
// transform-origin, and leaves the `transform` property free for mirroring.

export const MIN_SCALE = 1;
export const MAX_SCALE = 8;
export const IDENTITY = Object.freeze({ scale: 1, x: 0, y: 0 });

const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));

// Where the picture is inside a box with object-fit: contain (centred).
export function containRect(boxW, boxH, mediaW, mediaH) {
  if (!mediaW || !mediaH || !boxW || !boxH) return { x: 0, y: 0, w: boxW, h: boxH };
  const s = Math.min(boxW / mediaW, boxH / mediaH);
  const w = mediaW * s;
  const h = mediaH * s;
  return { x: (boxW - w) / 2, y: (boxH - h) / 2, w, h };
}

// The smallest scale at which rect (box pixels, unzoomed) fills the box
// along one side.
export function fitScale(rect, box) {
  return clamp(Math.min(box.w / rect.w, box.h / rect.h), MIN_SCALE, MAX_SCALE);
}

// One axis of clampView: the picture spans [lo, hi] unzoomed, the box [0, size].
function clampAxis(t, scale, lo, hi, size) {
  const half = size / 2;
  if (scale * (hi - lo) <= size) return -scale * ((lo + hi) / 2 - half); // centre it
  const max = -half - scale * (lo - half); // left/top edge at 0
  const min = half - scale * (hi - half); // right/bottom edge at size
  return clamp(t, min, max);
}

// Keep `rect` (the part of the picture that may be shown: all of it, or one
// tile of a composite) covering the box where it's bigger than the box,
// and centred where it's smaller; scale stays within [minScale, MAX_SCALE].
export function clampView(view, box, rect, minScale = MIN_SCALE) {
  const scale = clamp(view.scale, Math.max(MIN_SCALE, minScale), MAX_SCALE);
  return {
    scale,
    x: clampAxis(view.x, scale, rect.x, rect.x + rect.w, box.w) || 0,
    y: clampAxis(view.y, scale, rect.y, rect.y + rect.h, box.h) || 0,
  };
}

// Zoom to `scale` keeping the point (px, py) of the box (pixels from its
// top-left corner) over the same spot of the video.
export function zoomAt(view, scale, px, py, box, rect, minScale = MIN_SCALE) {
  const s = clamp(scale, Math.max(MIN_SCALE, minScale), MAX_SCALE);
  const cx = px - box.w / 2;
  const cy = py - box.h / 2;
  const qx = (cx - view.x) / view.scale;
  const qy = (cy - view.y) / view.scale;
  return clampView({ scale: s, x: cx - s * qx, y: cy - s * qy }, box, rect, minScale);
}

export function panBy(view, dx, dy, box, rect, minScale = MIN_SCALE) {
  return clampView({ scale: view.scale, x: view.x + dx, y: view.y + dy }, box, rect, minScale);
}

// The view that fills the box with rect (box pixels, unzoomed), centred.
export function fitRect(rect, box) {
  const s = fitScale(rect, box);
  const rx = rect.x + rect.w / 2 - box.w / 2;
  const ry = rect.y + rect.h / 2 - box.h / 2;
  return clampView({ scale: s, x: -s * rx, y: -s * ry }, box, rect, s);
}

// Where a box point is on the unzoomed tile.
export function unproject(view, px, py, box) {
  return {
    x: (px - box.w / 2 - view.x) / view.scale + box.w / 2,
    y: (py - box.h / 2 - view.y) / view.scale + box.h / 2,
  };
}

// Grid of a composite with n tiles: bmwcam.py makes a 2x2 grid (3 or 4
// cameras), two side by side, or a single picture.
export function compositeGrid(n) {
  if (n >= 3) return { cols: 2, rows: 2 };
  if (n === 2) return { cols: 2, rows: 1 };
  return { cols: 1, rows: 1 };
}

// Box rectangle of tile i of a composite whose picture is at `content`.
export function tileRect(i, grid, content) {
  const w = content.w / grid.cols;
  const h = content.h / grid.rows;
  return { x: content.x + (i % grid.cols) * w, y: content.y + Math.floor(i / grid.cols) * h, w, h };
}

// Which tile of the composite an unzoomed box point is on, or -1.
export function tileAt(px, py, grid, content) {
  const col = Math.floor(((px - content.x) / content.w) * grid.cols);
  const row = Math.floor(((py - content.y) / content.h) * grid.rows);
  if (col < 0 || row < 0 || col >= grid.cols || row >= grid.rows) return -1;
  return row * grid.cols + col;
}

// Without a layout note, guess the grid from the picture's shape: two
// 16:9 tiles side by side are 32:9, a 2x2 grid of them is 16:9 again.
export function guessCompositeTiles(mediaW, mediaH) {
  if (!mediaW || !mediaH) return 1;
  return mediaW / mediaH >= 2.5 ? 2 : 4;
}

const DOUBLE_TAP_MS = 300;
const TAP_SLOP_PX = 8;

// Zoom state and gestures for one tile (a .cam-tile with a <video>).
//
// onTap(event, point) is called for a single click/tap that wasn't part of a
// drag, pinch or double tap, `point` being where it landed on the unzoomed
// tile. It's delayed by the double-tap window so the two can be told apart.
//
// focus(boundsFn) shows just one part of the picture (a camera of a
// composite) as if it were the whole video: the rest is clipped away, and
// zoom and pan stay inside it. boundsFn(box, content) gives that part's
// rectangle, so it follows the tile when it's resized.
export class TileZoom {
  constructor(tile, video, { onChange, onTap } = {}) {
    this.tile = tile;
    this.video = video;
    this.onChange = onChange;
    this.onTap = onTap;
    this.view = { ...IDENTITY };
    this.pointers = new Map();
    this.gesture = null;
    this.lastTap = null;
    this.tapTimer = null;
    this.size = { w: 0, h: 0, min: 1 };
    this.boundsFn = null;

    tile.addEventListener('wheel', (e) => this.onWheel(e), { passive: false });
    tile.addEventListener('pointerdown', (e) => this.onPointerDown(e));
    tile.addEventListener('pointermove', (e) => this.onPointerMove(e));
    tile.addEventListener('pointerup', (e) => this.onPointerUp(e));
    tile.addEventListener('pointercancel', (e) => this.onPointerUp(e, true));
    video.addEventListener('loadedmetadata', () => this.relayout());

    if (typeof ResizeObserver !== 'undefined') {
      this.resizer = new ResizeObserver(() => this.relayout());
      this.resizer.observe(tile);
    }
  }

  get box() {
    return { w: this.video.clientWidth, h: this.video.clientHeight };
  }

  get content() {
    const b = this.box;
    return containRect(b.w, b.h, this.video.videoWidth, this.video.videoHeight);
  }

  get focused() {
    return this.boundsFn !== null;
  }

  // The part of the picture that may be shown, and the scale that fills
  // the tile with it.
  get limits() {
    const box = this.box;
    const content = this.content;
    if (!this.boundsFn) return { box, content, rect: content, min: MIN_SCALE };
    const rect = this.boundsFn(box, content);
    return { box, content, rect, min: fitScale(rect, box) };
  }

  get zoomed() {
    return this.view.scale > 1.001;
  }

  // Zoom relative to the focused part (or the whole picture).
  get relativeScale() {
    return this.view.scale / this.limits.min;
  }

  // Event position in the video's unzoomed box. Not the video's own
  // bounding rect: that's the zoomed one. The video fills the tile.
  point(e) {
    const r = this.tile.getBoundingClientRect();
    return {
      x: e.clientX - r.left - (r.width - this.video.clientWidth) / 2,
      y: e.clientY - r.top - (r.height - this.video.clientHeight) / 2,
    };
  }

  set(view, { animate = false } = {}) {
    const { box, rect, min } = this.limits;
    const next = clampView(view, box, rect, min);
    // snap back to exactly 1x so the tile reads as unzoomed
    this.view = !this.boundsFn && next.scale < 1.01 ? { ...IDENTITY } : next;
    this.tile.classList.toggle('is-animating', animate);
    this.apply();
    if (this.onChange) this.onChange(this);
  }

  reset({ animate = true } = {}) {
    this.boundsFn = null;
    this.set(IDENTITY, { animate });
  }

  // Back to the whole focused part, or the whole picture.
  unzoom(opts = { animate: true }) {
    if (!this.boundsFn) {
      this.reset(opts);
      return;
    }
    const { box, rect } = this.limits;
    this.set(fitRect(rect, box), opts);
  }

  zoomBy(factor, at = null, opts = {}) {
    const { box, rect, min } = this.limits;
    const p = at || { x: box.w / 2, y: box.h / 2 };
    this.set(zoomAt(this.view, this.view.scale * factor, p.x, p.y, box, rect, min), opts);
  }

  focus(boundsFn, opts = { animate: true }) {
    this.boundsFn = boundsFn;
    this.unzoom(opts);
  }

  apply() {
    const { scale, x, y } = this.view;
    const s = this.video.style;
    if (scale === 1 && x === 0 && y === 0) {
      s.removeProperty('scale');
      s.removeProperty('translate');
    } else {
      s.scale = String(scale);
      s.translate = `${x}px ${y}px`;
    }
    // clip-path works in the video's own (unzoomed) coordinates; a pixel
    // more is cut so the neighbouring tile's edge doesn't bleed in
    const { box, rect } = this.limits;
    if (this.boundsFn && box.w && box.h) {
      const top = rect.y + 1;
      const left = rect.x + 1;
      const right = box.w - rect.x - rect.w + 1;
      const bottom = box.h - rect.y - rect.h + 1;
      s.clipPath = `inset(${top}px ${right}px ${bottom}px ${left}px)`;
    } else if (s.clipPath) {
      s.clipPath = 'inset(0px 0px 0px 0px)';
    }
    this.tile.classList.toggle('is-zoomed', this.zoomed);
  }

  // The tile was resized (layout change, solo, fullscreen) or a new video
  // loaded: keep looking at the same part of the picture.
  relayout() {
    const b = this.box;
    if (this.size.w && this.size.h && b.w && b.h && this.zoomed) {
      // a focused tile's fill scale changes with the tile's shape: keep
      // the zoom relative to it
      const min = this.limits.min;
      this.view = {
        scale: (this.view.scale / this.size.min) * min,
        x: (this.view.x * b.w) / this.size.w,
        y: (this.view.y * b.h) / this.size.h,
      };
    }
    this.size = { ...b, min: this.limits.min };
    if (b.w && b.h) this.set(this.view);
  }

  onWheel(e) {
    if (!this.video.getAttribute('src')) return;
    e.preventDefault();
    // trackpad pinches arrive as ctrl+wheel with small deltas
    const unit = e.deltaMode === 1 ? 33 : e.deltaMode === 2 ? 400 : 1;
    const k = e.ctrlKey ? 0.01 : 0.0015;
    this.zoomBy(Math.exp(-e.deltaY * unit * k), this.point(e));
  }

  onPointerDown(e) {
    if (e.target.closest('button, a, input, select')) return;
    if (e.pointerType === 'mouse' && e.button !== 0) return;
    this.pointers.set(e.pointerId, this.point(e));
    try {
      this.tile.setPointerCapture(e.pointerId);
    } catch {
      // not capturable (synthetic event)
    }
    this.startGesture();
  }

  startGesture() {
    const pts = [...this.pointers.values()];
    const g = { view: { ...this.view }, moved: this.gesture?.moved || false, start: pts.map((p) => ({ ...p })) };
    if (pts.length >= 2) {
      g.dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) || 1;
      g.mid = { x: (pts[0].x + pts[1].x) / 2, y: (pts[0].y + pts[1].y) / 2 };
      g.moved = true;
    }
    this.gesture = g;
  }

  onPointerMove(e) {
    if (!this.pointers.has(e.pointerId) || !this.gesture) return;
    this.pointers.set(e.pointerId, this.point(e));
    const g = this.gesture;
    const pts = [...this.pointers.values()];
    const { box: b, rect: c, min } = this.limits;
    if (pts.length >= 2 && g.dist) {
      const dist = Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y);
      const mid = { x: (pts[0].x + pts[1].x) / 2, y: (pts[0].y + pts[1].y) / 2 };
      // zoom about where the pinch started, then follow the fingers
      const zoomed = zoomAt(g.view, (g.view.scale * dist) / g.dist, g.mid.x, g.mid.y, b, c, min);
      this.set({ ...zoomed, x: zoomed.x + mid.x - g.mid.x, y: zoomed.y + mid.y - g.mid.y });
      e.preventDefault();
      return;
    }
    const dx = pts[0].x - g.start[0].x;
    const dy = pts[0].y - g.start[0].y;
    if (!g.moved && Math.hypot(dx, dy) > TAP_SLOP_PX) g.moved = true;
    if (g.moved && this.zoomed) {
      this.tile.classList.add('is-panning');
      this.set(panBy(g.view, dx, dy, b, c, min));
      e.preventDefault();
    }
  }

  onPointerUp(e, cancelled = false) {
    if (!this.pointers.has(e.pointerId)) return;
    const p = this.point(e);
    this.pointers.delete(e.pointerId);
    const g = this.gesture;
    if (this.pointers.size > 0) {
      // one finger of a pinch lifted: carry on panning with the other
      this.startGesture();
      return;
    }
    this.gesture = null;
    this.tile.classList.remove('is-panning');
    if (!g || g.moved || cancelled) {
      this.lastTap = null;
      return;
    }
    this.onTapAt(e, p);
  }

  onTapAt(e, p) {
    const now = performance.now();
    const last = this.lastTap;
    if (last && now - last.t < DOUBLE_TAP_MS && Math.hypot(p.x - last.x, p.y - last.y) < 30) {
      clearTimeout(this.tapTimer);
      this.tapTimer = null;
      this.lastTap = null;
      if (this.relativeScale > 1.001) this.unzoom();
      else this.zoomBy(2.5, p, { animate: true });
      return;
    }
    this.lastTap = { t: now, x: p.x, y: p.y };
    clearTimeout(this.tapTimer);
    const at = unproject(this.view, p.x, p.y, this.box);
    this.tapTimer = setTimeout(() => {
      this.tapTimer = null;
      if (this.onTap) this.onTap(e, at, p);
    }, DOUBLE_TAP_MS);
  }
}
