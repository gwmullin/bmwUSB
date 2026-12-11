import test from 'node:test';
import assert from 'node:assert/strict';

import { describeCheck, describeInstalled, describeSource, shortSha } from '../www/html/js/update.js';

const source = { repo: 'gwmullin', repo_name: 'bmwUSB', branch: 'main-dev' };
const latest = { sha: 'b'.repeat(40), message: 'Newest change', date: '2026-12-10T10:00:00Z' };

test('shortSha and describeSource', () => {
  assert.equal(shortSha('c4078b55bcab946eca2aa108d3e17456416a6720'), 'c4078b5');
  assert.equal(shortSha(''), '');
  assert.equal(describeSource(source), 'gwmullin/bmwUSB · main-dev');
  assert.equal(describeSource(null), '');
});

test('describeInstalled covers boards set up before versions were recorded', () => {
  assert.match(describeInstalled(null), /Unknown/);
  assert.match(describeInstalled({ commit: '', installed: null }), /unknown commit/);
  const d = describeInstalled({ commit: 'a'.repeat(40), installed: 1765400000 });
  assert.match(d, /^aaaaaaa · installed /);
});

test('describeCheck badges each status', () => {
  assert.deepEqual(
    { ...describeCheck({ status: 'up-to-date', source, latest }), summary: undefined },
    { badge: 'Up to date', state: 'ok', summary: undefined });
  const one = describeCheck({ status: 'available', source, latest, ahead_by: 1, behind_by: 0 });
  assert.equal(one.badge, '1 update');
  assert.equal(one.state, 'warn');
  assert.match(one.summary, /1 new commit on main-dev\. Latest: bbbbbbb — Newest change/);
  const many = describeCheck({ status: 'available', source, latest, ahead_by: 3, behind_by: 2 });
  assert.equal(many.badge, '3 updates');
  assert.match(many.summary, /also has 2 commits/);
  assert.equal(describeCheck({ status: 'unknown', source, latest }).badge, 'Unknown');
});
