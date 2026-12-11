import test from 'node:test';
import assert from 'node:assert/strict';

import {
  clampView,
  compositeGrid,
  containRect,
  fitRect,
  fitScale,
  guessCompositeTiles,
  IDENTITY,
  MAX_SCALE,
  panBy,
  tileAt,
  tileRect,
  unproject,
  zoomAt,
} from '../www/html/js/zoom.js';
import { compositeTiles } from '../www/html/js/viewer.js';

const near = (a, b, msg) => assert.ok(Math.abs(a - b) < 1e-6, `${msg}: ${a} != ${b}`);

// Where a point of the unzoomed tile ends up on screen.
function project(view, p, box) {
  return {
    x: box.w / 2 + view.x + view.scale * (p.x - box.w / 2),
    y: box.h / 2 + view.y + view.scale * (p.y - box.h / 2),
  };
}

// 16:9 video letterboxed in a 4:3 tile
const box = { w: 800, h: 600 };
const content = containRect(800, 600, 1920, 1080);

test('containRect centres the picture', () => {
  assert.deepEqual(content, { x: 0, y: 75, w: 800, h: 450 });
  assert.deepEqual(containRect(800, 600, 0, 0), { x: 0, y: 0, w: 800, h: 600 });
});

test('clampView keeps the picture covering the tile, or centred', () => {
  assert.deepEqual(clampView({ scale: 1, x: 50, y: 50 }, box, content), IDENTITY);
  assert.equal(clampView({ scale: 0.5, x: 0, y: 0 }, box, content).scale, 1);
  assert.equal(clampView({ scale: 99, x: 0, y: 0 }, box, content).scale, MAX_SCALE);
  // 2x: 1600x900 picture, 400 px spare each side, 150 px up and down
  assert.deepEqual(clampView({ scale: 2, x: 999, y: -999 }, box, content), { scale: 2, x: 400, y: -150 });
});

test('zoomAt keeps the point under the cursor still', () => {
  const p = { x: 600, y: 200 };
  const view = zoomAt(IDENTITY, 2, p.x, p.y, box, content);
  const q = project(view, p, box);
  near(q.x, p.x, 'x');
  near(q.y, p.y, 'y');
  // and zooming back out at the same spot returns to the start
  assert.deepEqual(zoomAt(view, 1, p.x, p.y, box, content), IDENTITY);
  // unproject is the inverse of project
  const u = unproject(view, p.x, p.y, box);
  near(u.x, p.x, 'unproject x');
  near(u.y, p.y, 'unproject y');
});

test('panBy stops at the edge of the picture', () => {
  const view = { scale: 2, x: 0, y: 0 };
  assert.deepEqual(panBy(view, 100, 50, box, content), { scale: 2, x: 100, y: 50 });
  assert.deepEqual(panBy(view, 1000, 1000, box, content), { scale: 2, x: 400, y: 150 });
});

test('composite grids and tiles', () => {
  assert.deepEqual(compositeGrid(4), { cols: 2, rows: 2 });
  assert.deepEqual(compositeGrid(3), { cols: 2, rows: 2 });
  assert.deepEqual(compositeGrid(2), { cols: 2, rows: 1 });
  assert.deepEqual(compositeGrid(1), { cols: 1, rows: 1 });
  const grid = compositeGrid(4);
  assert.deepEqual(tileRect(3, grid, content), { x: 400, y: 300, w: 400, h: 225 });
  assert.equal(tileAt(100, 100, grid, content), 0);
  assert.equal(tileAt(700, 100, grid, content), 1);
  assert.equal(tileAt(100, 500, grid, content), 2);
  assert.equal(tileAt(700, 500, grid, content), 3);
  assert.equal(tileAt(100, 50, grid, content), -1); // in the letterbox
  assert.equal(guessCompositeTiles(1920, 1080), 4);
  assert.equal(guessCompositeTiles(1920, 540), 2);
});

test('fitRect shows exactly one tile, centred, and clamps inside it', () => {
  const grid = compositeGrid(4);
  const rear = tileRect(1, grid, content); // top right
  const view = fitRect(rear, box);
  assert.equal(view.scale, fitScale(rear, box));
  assert.equal(view.scale, 2); // 400x225 tile into 800x600: width-bound
  const tl = project(view, { x: rear.x, y: rear.y }, box);
  const br = project(view, { x: rear.x + rear.w, y: rear.y + rear.h }, box);
  near(tl.x, 0, 'left edge');
  near(br.x, 800, 'right edge');
  near((tl.y + br.y) / 2, 300, 'centred vertically'); // the rest is clipped away
  // panning a focused tile can't reach its neighbours
  assert.deepEqual(panBy(view, -300, 0, box, rear, view.scale), view);
  // zooming further in stays inside the tile
  const z = zoomAt(view, 4, 0, 300, box, rear, view.scale);
  const left = project(z, { x: rear.x, y: rear.y }, box);
  near(left.x, 0, 'still at the tile edge');
  // and can't zoom out past the whole tile
  assert.equal(zoomAt(view, 1, 400, 300, box, rear, view.scale).scale, 2);
});

test('compositeTiles names tiles from the layout, or guesses', () => {
  const four = compositeTiles(['front', 'back', null, 'right'], 1920, 1080);
  assert.deepEqual(four.grid, { cols: 2, rows: 2 });
  assert.deepEqual(
    four.tiles.map((t) => [t.index, t.label]),
    [
      [0, 'Front'],
      [1, 'Rear'],
      [3, 'Right'],
    ]
  );
  const guessed = compositeTiles(null, 1920, 540);
  assert.deepEqual(guessed.grid, { cols: 2, rows: 1 });
  assert.deepEqual(
    guessed.tiles.map((t) => t.label),
    ['Left side', 'Right side']
  );
  assert.equal(compositeTiles(null, 0, 0).tiles.length, 1);
});
