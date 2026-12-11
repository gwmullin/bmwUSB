import test from 'node:test';
import assert from 'node:assert/strict';

import {
  APPLY_INFO, apStatus, channelText, conditionMet, dongleAddress, fieldMatches, groupFromHash, isRiskyEdit,
  isUnchanged, networkRows,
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

const RADXA = {
  stack: 'netplan-networkd',
  stack_label: 'netplan with systemd-networkd',
  iface: 'wlan0',
  driver: 'aic8800_fdrv',
  bands: ['2.4 GHz', '5 GHz'],
  concurrent: { supported: true, channels: 3 },
  link: { ssid: 'adrift', freq: 5240, channel: 48, band: '5 GHz' },
  wifi: { kind: 'netplan', store: '/etc/netplan/60-dashcam-usb-wifi.yaml', reason: '' },
  packages: { iw: true, wpa_supplicant: true, netplan: true, hostapd: false },
  ap: {
    method: 'hostapd-networkd', method_label: 'hostapd on ap0, addresses from systemd-networkd',
    supported: true, reason: '', configured: false, running: false, iface: 'ap0',
    ssid: null, channel: null, freq: null, missing_packages: ['hostapd'], notes: [],
  },
};

test('channelText names the band', () => {
  assert.equal(channelText(48, 5240), 'channel 48 (5 GHz)');
  assert.equal(channelText(6, 2437), 'channel 6 (2.4 GHz)');
  assert.equal(channelText(5, null), 'channel 5');
  assert.equal(channelText(null, 2437), '');
});

test('networkRows describes the board', () => {
  const rows = Object.fromEntries(networkRows(RADXA));
  assert.equal(rows['Network software'], 'netplan with systemd-networkd');
  assert.equal(rows['Wi-Fi interface'], 'wlan0 (aic8800_fdrv)');
  assert.equal(rows['Connected to'], 'adrift, channel 48 (5 GHz)');
  assert.equal(rows['Saved networks kept in'], '/etc/netplan/60-dashcam-usb-wifi.yaml');
  assert.equal(rows['Access point alongside Wi-Fi'], 'Yes, on up to 3 channels');
  assert.equal(rows['Tools installed'], 'iw, wpa_supplicant, netplan');
  const none = Object.fromEntries(networkRows({
    stack: 'connman', stack_label: 'ConnMan', iface: null, wifi: { kind: 'none', reason: 'ConnMan manages Wi-Fi here' },
    concurrent: {}, ap: { supported: false }, packages: {},
  }));
  assert.equal(none['Wi-Fi interface'], 'None found');
  assert.match(none['Saved networks kept in'], /ConnMan/);
  assert.equal(none['Access point built with'], 'Not available');
  assert.equal('Connected to' in none, false);
});

test('apStatus covers each state', () => {
  const off = apStatus(RADXA, '');
  assert.equal(off.label, 'Off');
  assert.match(off.detail, /re-run setup.*hostapd on ap0.*Setup installs hostapd/);
  const pending = apStatus(RADXA, 'dashcam');
  assert.deepEqual([pending.state, pending.label], ['warn', 'Not set up yet']);
  const stopped = apStatus({ ...RADXA, ap: { ...RADXA.ap, configured: true } }, 'dashcam');
  assert.deepEqual([stopped.state, stopped.label], ['warn', 'Set up, not running']);
  assert.match(stopped.detail, /journalctl -u dashcam-usb-ap/);
  const up = apStatus({ ...RADXA, ap: { ...RADXA.ap, configured: true, running: true, ssid: 'dashcam', channel: 48, freq: 5240 } }, 'dashcam');
  assert.deepEqual([up.state, up.label], ['ok', 'Running']);
  assert.equal(up.detail, '“dashcam”, on ap0, channel 48 (5 GHz).');
  const no = apStatus({ ...RADXA, ap: { supported: false, reason: 'iwd manages the Wi-Fi chip' } }, 'dashcam');
  assert.deepEqual([no.state, no.label, no.detail], ['danger', 'Not available on this board', 'iwd manages the Wi-Fi chip']);
  assert.equal(apStatus(null, '').label, 'Unknown');
});
