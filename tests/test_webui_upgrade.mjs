import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { existsSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

import { connectionState, describeAge } from '../www/html/js/heartbeat.js';
import {
  formatClock, looksLikeReboot, lostMeansReboot, readSetupLog, setupOutcome,
} from '../www/html/js/upgrade.js';

test('connectionState waits for a second miss before saying disconnected', () => {
  assert.equal(connectionState(0, false), 'connecting');
  assert.equal(connectionState(0, true), 'online');
  assert.equal(connectionState(1, true), 'unstable');
  assert.equal(connectionState(2, true), 'offline');
  assert.equal(connectionState(1, false), 'offline'); // never reached it
});

test('describeAge', () => {
  assert.equal(describeAge(800), 'just now');
  assert.equal(describeAge(12_000), '12 s ago');
  assert.equal(describeAge(5 * 60_000), '5 min ago');
  assert.equal(describeAge(3 * 3600_000), '3 h ago');
});

test('looksLikeReboot matches what setup prints before rebooting, not its advice', () => {
  for (const line of ['Rebooting', 'rebooting for changes to take effect',
    'rebooting in 3 seconds to apply changes, press ctrl-c to abort',
    'rebooting to apply dwc2 overlay change', 'rebooting to run updated rc.local']) {
    assert.ok(looksLikeReboot(line), line);
  }
  for (const line of ['please reboot for changes to take effect',
    '(reboot now for changes to take effect)', 'configuring nginx']) {
    assert.ok(!looksLikeReboot(line), line);
  }
});

test('setupOutcome reads the end of the log', () => {
  assert.equal(setupOutcome(['x', "dashcam-usb-websetup.service: Failed with result 'exit-code'."]), 'failed');
  assert.equal(setupOutcome(['Main process exited, code=exited, status=1/FAILURE']), 'failed');
  assert.equal(setupOutcome(['STOP: previous setup didn\'t finish']), 'failed');
  assert.equal(setupOutcome(['All done.']), 'finished');
  assert.equal(setupOutcome(['dashcam-usb-websetup.service: Deactivated successfully.']), 'finished');
  assert.equal(setupOutcome(['configuring nginx']), 'unknown');
  assert.equal(setupOutcome([]), 'unknown');
});

test('formatClock', () => {
  assert.equal(formatClock(0), '0:00');
  assert.equal(formatClock(-4), '0:00');
  assert.equal(formatClock(59.2), '1:00');
  assert.equal(formatClock(125), '2:05');
});

test('readSetupLog tells a reboot from a stop', () => {
  const ctx = { bootId: 'a', sawReboot: false };
  assert.equal(readSetupLog({ running: true, boot_id: 'a', system: 'running' }, ctx), 'running');
  assert.equal(readSetupLog({ running: true, boot_id: 'b', system: 'running' }, ctx), 'rebooted');
  assert.equal(readSetupLog({ running: true, boot_id: 'a', system: 'stopping' }, ctx), 'rebooting');
  assert.equal(readSetupLog({ running: false, boot_id: 'a', system: 'running' }, ctx), 'stopped');
  assert.equal(readSetupLog({ running: false, boot_id: 'a', system: 'running' },
    { ...ctx, sawReboot: true }), 'rebooting');
  // no boot ID known yet: can't tell a reboot from it
  assert.equal(readSetupLog({ running: true, boot_id: 'b' }, { bootId: null, sawReboot: false }), 'running');
});

test('lostMeansReboot: right away after a reboot line, else after a minute', () => {
  assert.ok(lostMeansReboot({ sawReboot: true, lostForMs: 0 }));
  assert.ok(!lostMeansReboot({ sawReboot: false, lostForMs: 5000 }));
  assert.ok(lostMeansReboot({ sawReboot: false, lostForMs: 60000 }));
});

const CGI_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', 'www', 'html', 'cgi-bin');

test('heartbeat.sh answers with the boot ID and uptime', { skip: !existsSync('/proc/uptime') }, () => {
  const out = execFileSync('bash', [join(CGI_DIR, 'heartbeat.sh')], { encoding: 'utf8' });
  const [head, body] = out.split(/\r?\n\r?\n/);
  assert.match(head, /^HTTP\/1\.0 200 OK/);
  assert.match(head, /Cache-Control: no-store/);
  const data = JSON.parse(body);
  assert.match(data.boot_id, /^[0-9a-f-]{36}$/);
  assert.ok(data.uptime > 0);
});
