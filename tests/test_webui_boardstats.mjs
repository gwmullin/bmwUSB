import test from 'node:test';
import assert from 'node:assert/strict';

import {
  fmtTick,
  fmtValue,
  groupColumns,
  mergeData,
  nearestIndex,
  niceTicks,
  segments,
  summarize,
  timeTicks,
  trimData,
} from '../www/html/js/boardstats.js';

test('mergeData joins columns and drops repeated samples', () => {
  const a = { columns: ['t', 'cpu'], samples: [[10, 1], [15, 2]] };
  const b = { columns: ['t', 'cpu', 'temp_soc'], samples: [[15, 3, 50], [20, 4, 51]] };
  assert.deepEqual(mergeData(a, b), {
    columns: ['t', 'cpu', 'temp_soc'],
    samples: [[10, 1, null], [15, 3, 50], [20, 4, 51]],
  });
  assert.deepEqual(mergeData(null, b), { columns: b.columns, samples: b.samples });
  assert.equal(mergeData(a, null), a);
});

test('trimData keeps samples from a time on', () => {
  const d = { columns: ['t', 'x'], samples: [[1, 0], [5, 0], [9, 0]] };
  assert.deepEqual(trimData(d, 5).samples, [[5, 0], [9, 0]]);
  assert.deepEqual(trimData(d, 10).samples, []);
});

test('nearestIndex snaps to the closest sample', () => {
  const s = [[0], [5], [10], [15]];
  assert.equal(nearestIndex(s, -3), 0);
  assert.equal(nearestIndex(s, 6), 1);
  assert.equal(nearestIndex(s, 8), 2);
  assert.equal(nearestIndex(s, 99), 3);
  assert.equal(nearestIndex([], 1), -1);
});

test('segments break at gaps and missing values', () => {
  const s = [[0, 1], [5, 2], [10, null], [15, 3], [100, 4], [105, 5]];
  assert.deepEqual(segments(s, 1, 15), [[[0, 1], [5, 2]], [[15, 3]], [[100, 4], [105, 5]]]);
});

test('niceTicks covers the range with round steps', () => {
  assert.deepEqual(niceTicks(0, 100, 4), { lo: 0, hi: 100, step: 25, ticks: [0, 25, 50, 75, 100] });
  const t = niceTicks(43.2, 66.9, 4);
  assert.ok(t.lo <= 43.2 && t.hi >= 66.9);
  assert.equal(t.step, 10);
});

test('timeTicks land on whole local minutes/hours', () => {
  const from = Date.UTC(2026, 11, 11, 9, 7, 13) / 1000;
  const { step, ticks } = timeTicks(from, from + 3 * 3600, 6, 0);
  assert.equal(step, 1800);
  assert.equal(ticks[0], Date.UTC(2026, 11, 11, 9, 30) / 1000);
  // with a UTC+5:30 zone the ticks sit on that zone's half hours
  const ist = timeTicks(from, from + 3 * 3600, 6, -330);
  assert.equal((ist.ticks[0] + 330 * 60) % 1800, 0);
});

test('fmtTick and fmtValue', () => {
  assert.equal(fmtTick(75, 25), '75');
  assert.equal(fmtTick(5, 2.5), '5.0');
  assert.equal(fmtTick(0.25, 0.25), '0.25');
  assert.equal(fmtValue(123.4), '123');
  assert.equal(fmtValue(12.34), '12.3');
  assert.equal(fmtValue(2.5), '2.5');
  assert.equal(fmtValue(2), '2');
  assert.equal(fmtValue(0), '0');
  assert.equal(fmtValue(null), '–');
});

const meta = {
  cpu: { group: 'cpu' },
  iowait: { group: 'cpu' },
  temp_soc: { group: 'temp' },
  temp_gpu: { group: 'temp' },
  mpp_rkvenc_util: { group: 'encoder' },
  ffmpeg_cpu: { group: 'encoder' },
  dvf_dmc_load: { group: 'accel' },
  io_mmcblk0_await: { group: 'disk_await' },
  usb_host: { group: 'status' },
};

test('groupColumns skips columns with no values', () => {
  const d = { columns: ['t', 'cpu', 'iowait', 'temp_soc'], samples: [[1, 5, null, 40], [2, 6, null, 41]] };
  assert.deepEqual(groupColumns(d, meta, 'cpu').map((x) => x.c), ['cpu']);
  assert.deepEqual(groupColumns(d, meta, 'temp').map((x) => x.i), [3]);
  const z = { columns: ['t', 'dvf_dmc_load', 'temp_soc'], samples: [[1, 0, 40], [2, 0, 41]] };
  assert.deepEqual(groupColumns(z, meta, 'accel'), [{ c: 'dvf_dmc_load', i: 1, idle: true }]);
  assert.equal(groupColumns(z, meta, 'temp')[0].idle, false);
});

test('summarize picks the newest values for the tiles', () => {
  const d = {
    columns: ['t', 'cpu', 'temp_soc', 'temp_gpu', 'mpp_rkvenc_util', 'ffmpeg_cpu', 'io_mmcblk0_await', 'usb_host'],
    samples: [[1, 1, 1, 1, 1, 1, 1, 0], [2, 40, 55, 57, 30, 12, 9, 1]],
  };
  const s = summarize(d, meta);
  assert.equal(s.cpu, 40);
  assert.equal(s.temp, 57);
  assert.equal(s.encoder, 30);
  assert.equal(s.encoderIsCpu, false);
  assert.equal(s.await, 9);
  assert.equal(s.usb, 1);
  // no encoder counter: ffmpeg's CPU use stands in
  const noMpp = { columns: ['t', 'ffmpeg_cpu'], samples: [[1, 12]] };
  assert.equal(summarize(noMpp, meta).encoder, 12);
  assert.equal(summarize(noMpp, meta).encoderIsCpu, true);
  // an idle encoder reads 0, not ffmpeg's number
  const idle = { columns: ['t', 'mpp_rkvenc_util', 'ffmpeg_cpu'], samples: [[1, 0, 3]] };
  assert.equal(summarize(idle, meta).encoder, 0);
  assert.deepEqual(summarize(null, meta), {});
});
