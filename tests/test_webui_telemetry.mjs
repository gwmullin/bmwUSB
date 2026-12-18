import test from 'node:test';
import assert from 'node:assert/strict';

import { diagText, displayValue, sampleIndexAt, valuesAt } from '../www/html/js/telemetry.js';

const sidecar = {
  columns: ['t', 'speed', 'rpm', 'braking'],
  samples: [
    [0, 10, 900, null],
    [0.5, 12, null, 0],
    [1.0, 15, 1500, 1],
    [9.0, 40, null, null],
  ],
};

test('sampleIndexAt finds the newest sample at or before a time', () => {
  assert.equal(sampleIndexAt(sidecar.samples, -1), -1);
  assert.equal(sampleIndexAt(sidecar.samples, 0), 0);
  assert.equal(sampleIndexAt(sidecar.samples, 0.7), 1);
  assert.equal(sampleIndexAt(sidecar.samples, 100), 3);
});

test('valuesAt carries each value forward until it is stale', () => {
  assert.deepEqual(valuesAt(sidecar, 0.7), { speed: 12, rpm: 900, braking: 0 });
  assert.deepEqual(valuesAt(sidecar, 1.2), { speed: 15, rpm: 1500, braking: 1 });
  // 5 s without a new rpm/braking value: they're no longer shown
  assert.deepEqual(valuesAt(sidecar, 9.5), { speed: 40 });
  assert.deepEqual(valuesAt(sidecar, 20), {});
  assert.deepEqual(valuesAt(null, 1), {});
});

test('displayValue converts units', () => {
  const speed = { unit: 'km/h', decimals: 0, imperial: { unit: 'mph', factor: 0.621371, offset: 0 } };
  const temp = { unit: '°C', decimals: 0, imperial: { unit: '°F', factor: 1.8, offset: 32 } };
  assert.deepEqual(displayValue(speed, 100, 'metric'), { text: '100', unit: 'km/h' });
  assert.deepEqual(displayValue(speed, 100, 'imperial'), { text: '62', unit: 'mph' });
  assert.deepEqual(displayValue(temp, 90, 'imperial'), { text: '194', unit: '°F' });
  assert.deepEqual(displayValue({ unit: '°', decimals: 1 }, -0.01, 'metric'), { text: '0.0', unit: '°' });
  assert.equal(displayValue(speed, null, 'metric'), null);
});

test('diagText puts the latest failed pairing before the fresh probe', () => {
  const text = diagText({ report_name: 'pair_1.txt', report: 'result: FAILED\n', probe: '====== system ======\n' });
  assert.ok(text.indexOf('Latest failure report (pair_1.txt)') < text.indexOf('The Bluetooth setup now'));
  assert.match(text, /result: FAILED/);
  assert.match(diagText({ probe: 'x' }), /No failed pairing or connection report has been recorded/);
  assert.equal(diagText(null), 'No failed pairing or connection report has been recorded.\n');
});
