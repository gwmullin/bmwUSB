import test from 'node:test';
import assert from 'node:assert/strict';

import { statusLine, tileValue } from '../www/html/js/obdlive.js';

test('tileValue uses the field decimals and drops a minus zero', () => {
  assert.equal(tileValue(52.4, 0), '52');
  assert.equal(tileValue(14.06, 1), '14.1');
  assert.equal(tileValue(-0.02, 1), '0.0');
  assert.equal(tileValue(null, 0), '–');
  assert.equal(tileValue(1234.5), '1235');
});

test('statusLine says what the logger is doing', () => {
  const connected = {
    status: { state: 'connected', elm: 'ELM327 v1.5', protocol: 'ISO 15765-4', queries_per_second: 11.4 },
    obd_enabled: true,
  };
  assert.equal(statusLine(connected), 'ELM327 v1.5 · ISO 15765-4 · 11.4 readings/s');
  assert.equal(statusLine({ ...connected, step: 120 }), 'ELM327 v1.5 · ISO 15765-4 · 11.4 readings/s · averaged over 120 s');
  assert.equal(statusLine({ status: { state: 'error', error: 'BLE connection timed out' } }), 'BLE connection timed out');
  assert.equal(statusLine({ status: { state: 'no-device' } }), 'No dongle chosen yet');
  assert.equal(statusLine({}), 'The telemetry logger isn\'t running');
  assert.match(statusLine({ status: { state: 'connected' }, obd_enabled: false }), /BMW_OBD=false/);
  assert.match(statusLine({ status: { state: 'not-running' } }, Date.now() / 1000 - 30), /last sample/);
});
