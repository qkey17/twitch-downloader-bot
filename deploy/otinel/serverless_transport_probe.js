// Disposable Serverless task. Never import or read a real credential.
import { fetch } from 'sdk';

const base = 'https://seventelegram.duckdns.org/internal/otinel-test/v1/';
const tlsTarget = 'https://seventelegram.duckdns.org:9443/internal/otinel-test/v1/invalid-tls-target';
const testToken = 'Bearer otinel-synthetic-transport-v1';
const cases = {
  valid: [base + 'auth', testToken],
  missing: [base + 'auth', null],
  wrong: [base + 'auth', 'Bearer otinel-intentionally-wrong'],
  same: [base + 'same', testToken],
  sameTarget: [base + 'same-target', testToken],
  cross: [base + 'cross', testToken],
  crossTarget: ['https://daremote.duckdns.org/internal/otinel-test/v1/cross-target', testToken],
  downgrade: [base + 'downgrade', testToken],
  httpTarget: ['http://seventelegram.duckdns.org/internal/otinel-test/v1/http-target', testToken],
  tlsValidBefore: [tlsTarget, testToken],
  invalidTls: [tlsTarget, testToken],
  tlsValidAfter: [tlsTarget, testToken],
};

export default async function (input) {
  const id = input?.case;
  if (!Object.hasOwn(cases, id)) return { outcome: 'invalid_case' };
  const [url, authorization] = cases[id];
  const headers = { Accept: 'application/json', 'Cache-Control': 'no-store' };
  if (authorization !== null) headers.Authorization = authorization;
  try {
    const response = await fetch(url, { method: 'GET', redirect: 'error', headers });
    return { case: id, outcome: 'response', status: response.status, sameUrl: response.url === url };
  } catch {
    return { case: id, outcome: 'rejected' };
  }
}
