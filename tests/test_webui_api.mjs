import test from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, writeFileSync, existsSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

import { fetchText } from '../teslausb-www/html/js/api.js';

const CGI_DIR = join(dirname(fileURLToPath(import.meta.url)), '..', 'teslausb-www', 'html', 'cgi-bin');

// Capture the URL fetchText() requests instead of hitting the network.
async function requestedUrl(url, options) {
  const realFetch = globalThis.fetch;
  let seen = null;
  globalThis.fetch = async (u) => {
    seen = u;
    return new Response('OK\n', { status: 200 });
  };
  try {
    await fetchText(url, options);
  } finally {
    globalThis.fetch = realFetch;
  }
  return seen;
}

// Run a CGI script the way fcgiwrap would and return its body (after the headers).
function runCgi(script, url, docroot) {
  const query = url.split('?')[1] ?? '';
  const out = execFileSync('bash', [join(CGI_DIR, script)], {
    env: { ...process.env, DOCUMENT_ROOT: docroot, QUERY_STRING: query },
    encoding: 'utf8',
  });
  return out.split('\n\n').slice(1).join('\n\n').trim();
}

test('fetchText does not append extra query arguments by default', async () => {
  const url = 'cgi-bin/mv.sh?fs%2FMusic&a.mp3&b.mp3';
  assert.equal(await requestedUrl(url), url);
});

test('fetchText cache-busting is opt-in', async () => {
  const url = await requestedUrl('archiveloop.log', { bust: true });
  assert.match(url, /^archiveloop\.log\?_=\d+$/);
});

test('file actions issued through fetchText work against the real CGI scripts', async () => {
  const docroot = mkdtempSync(join(tmpdir(), 'webui-cgi-'));
  try {
    const music = join(docroot, 'fs', 'Music');
    mkdirSync(join(music, 'Old Dir'), { recursive: true });
    writeFileSync(join(music, 'song 50% & more.mp3'), 'x');
    const enc = (...args) => args.map(encodeURIComponent).join('&');

    const ls = runCgi('ls.sh', await requestedUrl(`cgi-bin/ls.sh?${enc('fs/Music', '.')}`), docroot);
    assert.match(ls, /^f:song 50% & more\.mp3:1$/m);
    assert.match(ls, /^d:Old Dir$/m);

    const mkdirUrl = await requestedUrl(`cgi-bin/mkdir.sh?${enc('fs/Music', 'New + Folder')}`);
    assert.equal(runCgi('mkdir.sh', mkdirUrl, docroot), 'OK');

    const mvUrl = await requestedUrl(`cgi-bin/mv.sh?${enc('fs/Music', 'song 50% & more.mp3', 'renamed.mp3')}`);
    assert.equal(runCgi('mv.sh', mvUrl, docroot), 'OK');

    const rmUrl = await requestedUrl(`cgi-bin/rm.sh?${enc('fs/Music', 'Old Dir')}`);
    assert.equal(runCgi('rm.sh', rmUrl, docroot), 'OK');

    assert.deepEqual(readdirSync(music).sort(), ['New + Folder', 'renamed.mp3']);
    assert.ok(!existsSync(join(music, 'Old Dir')));
  } finally {
    rmSync(docroot, { recursive: true, force: true });
  }
});
