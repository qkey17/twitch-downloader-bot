// Disposable Serverless task. Never import or read a real credential.
import { fetch } from 'sdk';

const base = 'https://seventelegram.duckdns.org/internal/otinel-test/v1/';
const testToken = 'Bearer otinel-synthetic-transport-v1';
const cases = {
  valid: [base + 'auth', testToken],
  missing: [base + 'auth', null],
  wrong: [base + 'auth', 'Bearer otinel-intentionally-wrong'],
  same: [base + 'same', testToken],
  cross: [base + 'cross', testToken],
  downgrade: [base + 'downgrade', testToken],
  invalidTls: ['https://seventelegram.duckdns.org:9443/internal/otinel-test/v1/invalid-tls-target', testToken],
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
