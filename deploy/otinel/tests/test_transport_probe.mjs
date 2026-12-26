import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { SourceTextModule, SyntheticModule, createContext } from 'node:vm';

const source = readFileSync(new URL('../serverless_transport_probe.js', import.meta.url), 'utf8');
const token = 'Bearer otinel-synthetic-transport-v1';

async function load(fetch) {
  const context = createContext({});
  const dependency = new SyntheticModule(['fetch'], function () {
    this.setExport('fetch', fetch);
  }, { context });
  const module = new SourceTextModule(source, { context });
  await module.link((name) => {
    assert.equal(name, 'sdk');
    return dependency;
  });
  await module.evaluate();
  return module.namespace.default;
}

test('valid-invalid-valid cases use exactly the same URL and fetch options', async () => {
  const calls = [];
  const invoke = await load(async (url, options) => {
    calls.push(JSON.stringify([url, options]));
    return { status: 200, url };
  });
  for (const id of ['tlsValidBefore', 'invalidTls', 'tlsValidAfter']) {
    const reply = await invoke({ case: id, url: 'https://ignored.invalid', token: 'ignored' });
    assert.equal(reply.outcome, 'response');
    assert.equal(reply.sameUrl, true);
  }
  assert.equal(calls.length, 3);
  assert.equal(new Set(calls).size, 1);
  const [url, options] = JSON.parse(calls[0]);
  assert.equal(url, 'https://seventelegram.duckdns.org:9443/internal/otinel-test/v1/invalid-tls-target');
  assert.equal(options.redirect, 'error');
  assert.equal(options.headers.Authorization, token);
});

test('direct target controls and fixed redirect routes cannot be replaced by input', async () => {
  const calls = [];
  const invoke = await load(async (url, options) => {
    calls.push([url, options]);
    throw new Error('private exception');
  });
  const expected = {
    same: 'https://seventelegram.duckdns.org/internal/otinel-test/v1/same',
    sameTarget: 'https://seventelegram.duckdns.org/internal/otinel-test/v1/same-target',
    cross: 'https://seventelegram.duckdns.org/internal/otinel-test/v1/cross',
    crossTarget: 'https://daremote.duckdns.org/internal/otinel-test/v1/cross-target',
    downgrade: 'https://seventelegram.duckdns.org/internal/otinel-test/v1/downgrade',
    httpTarget: 'http://seventelegram.duckdns.org/internal/otinel-test/v1/http-target',
  };
  for (const [id, url] of Object.entries(expected)) {
    const reply = await invoke({ case: id, url: 'https://ignored.invalid' });
    assert.equal(reply.outcome, 'rejected');
    assert.equal(JSON.stringify(reply).includes('private exception'), false);
    const [actual, options] = calls.at(-1);
    assert.equal(actual, url);
    assert.equal(options.redirect, 'error');
    assert.equal(options.headers.Authorization, token);
  }
  assert.equal((await invoke({ case: 'https://ignored.invalid' })).outcome, 'invalid_case');
  assert.equal(calls.length, 6);
});
