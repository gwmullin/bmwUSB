import test from 'node:test';
import assert from 'node:assert/strict';

import {
  APPLY_INFO, conditionMet, dongleAddress, fieldMatches, groupFromHash, isRiskyEdit, isUnchanged,
} from '../www/html/js/settings.js';

test('conditionMet checks every key of a show_if', () => {
  const values = { ARCHIVE_SYSTEM: 'rsync', BMW_LIVE: 'true' };
  const get = (k) => values[k];
  assert.equal(conditionMet(null, get), true);
  assert.equal(conditionMet({ ARCHIVE_SYSTEM: ['rsync'] }, get), true);
  assert.equal(conditionMet({ ARCHIVE_SYSTEM: ['cifs', 'nfs'] }, get), false);
  assert.equal(conditionMet({ ARCHIVE_SYSTEM: ['rsync'], BMW_LIVE: ['false'] }, get), false);
  // an unset value counts as ''
  assert.equal(conditionMet({ SNAPSHOT_MODE: [''] }, get), true);
});

test('fieldMatches searches label, key, help and context, all words', () => {
  const f = { key: 'AP_PASS', label: 'Access point password', help: 'At least 8 characters' };
  assert.equal(fieldMatches(f, ''), true);
  assert.equal(fieldMatches(f, 'password'), true);
  assert.equal(fieldMatches(f, 'ap_pass'), true);
  assert.equal(fieldMatches(f, 'access characters'), true);
  assert.equal(fieldMatches(f, 'network', 'Network Access point'), true);
  assert.equal(fieldMatches(f, 'bluetooth'), false);
});

test('dongleAddress prefixes Classic and LE devices', () => {
  assert.equal(dongleAddress({ address: 'AA:BB:CC:DD:EE:FF', ble: false }), 'bt:AA:BB:CC:DD:EE:FF');
  assert.equal(dongleAddress({ address: 'AA:BB:CC:DD:EE:FF', ble: true }), 'ble:AA:BB:CC:DD:EE:FF');
});

test('isRiskyEdit asks for danger fields unless the value is a safe one', () => {
  assert.equal(isRiskyEdit(undefined, 'x'), false);
  assert.equal(isRiskyEdit({ key: 'A' }, 'x'), false);
  const size = { key: 'CAM_SIZE', danger: true };
  assert.equal(isRiskyEdit(size, '50G'), true);
  assert.equal(isRiskyEdit(size, null), true); // clearing a drive size deletes the drive
  const del = { key: 'BMW_DELETE_RAW', danger: true, safe_values: ['false'] };
  assert.equal(isRiskyEdit(del, 'true'), true);
  assert.equal(isRiskyEdit(del, 'false'), false);
  const snaps = { key: 'SNAPSHOTS_ENABLED', danger: true, safe_values: ['true'] };
  assert.equal(isRiskyEdit(snaps, 'false'), true);
  assert.equal(isRiskyEdit(snaps, 'true'), false);
});

test('isUnchanged compares an edit with what is in effect', () => {
  // set in the file
  assert.equal(isUnchanged('home', { value: 'home' }, undefined), true);
  assert.equal(isUnchanged('work', { value: 'home' }, undefined), false);
  assert.equal(isUnchanged(null, { value: 'home' }, undefined), false);
  // not in the file: clearing, or picking the default, changes nothing
  assert.equal(isUnchanged(null, undefined, 'true'), true);
  assert.equal(isUnchanged('true', undefined, 'true'), true);
  assert.equal(isUnchanged('false', undefined, 'true'), false);
  assert.equal(isUnchanged('x', undefined, undefined), false);
  // arrays
  assert.equal(isUnchanged(['--a', '--b'], { value: ['--a', '--b'] }), true);
  assert.equal(isUnchanged(['--a'], { value: ['--a', '--b'] }), false);
  assert.equal(isUnchanged(['--a'], undefined), false);
  // secrets only say whether they're set
  assert.equal(isUnchanged(null, { set: false }), true);
  assert.equal(isUnchanged(null, { set: true }), false);
  assert.equal(isUnchanged('new', { set: true }), false);
});

test('every apply tag the backend uses has a label', () => {
  for (const tag of ['now', 'restart', 'setup', 'initial']) {
    assert.ok(APPLY_INFO[tag]?.label, tag);
  }
});

test('groupFromHash reads the group of a settings link', () => {
  assert.equal(groupFromHash('#settings?group=network'), 'network');
  assert.equal(groupFromHash('#settings?group=a%20b'), 'a b');
  assert.equal(groupFromHash('#settings'), null);
  assert.equal(groupFromHash(''), null);
  assert.equal(groupFromHash('#settings?other=1'), null);
});
