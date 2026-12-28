import http from 'k6/http';
import { check } from 'k6';

export const BASE_URL = __ENV.BASE_URL || 'http://host.docker.internal:8080';
export const NUM_CODES = parseInt(__ENV.LOADTEST_NUM_CODES || '5000', 10);
export const ZIPF_S = parseFloat(__ENV.LOADTEST_ZIPF_S || '1.2');
export const UNKNOWN_RATIO = parseFloat(__ENV.LOADTEST_UNKNOWN_RATIO || '0.02');

// Precompute Zipf CDF once per VU init for O(log N) hot-key sampling.
const ZIPF_CDF = (() => {
  const weights = new Float64Array(NUM_CODES);
  let total = 0;
  for (let i = 0; i < NUM_CODES; i++) {
    const w = 1 / Math.pow(i + 1, ZIPF_S);
    weights[i] = w;
    total += w;
  }
  const cdf = new Float64Array(NUM_CODES);
  let acc = 0;
  for (let i = 0; i < NUM_CODES; i++) {
    acc += weights[i] / total;
    cdf[i] = acc;
  }
  cdf[NUM_CODES - 1] = 1.0;
  return cdf;
})();

export function pickHotCode() {
  const r = Math.random();
  let lo = 0;
  let hi = NUM_CODES - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (ZIPF_CDF[mid] < r) {
      lo = mid + 1;
    } else {
      hi = mid;
    }
  }
  return `lt_${String(lo).padStart(4, '0')}`;
}

export function doRedirectRequest(expected429 = false) {
  const isUnknown = Math.random() < UNKNOWN_RATIO;
  if (isUnknown) {
    const missCode = `lt_miss${Math.floor(Math.random() * 100000)}`;
    const res = http.get(`${BASE_URL}/${missCode}`, {
      redirects: 0,
      tags: { name: 'unknown' },
    });
    check(res, {
      'unknown status ok': (r) => (expected429 ? r.status === 404 || r.status === 429 : r.status === 404),
    });
    return res;
  }

  const code = pickHotCode();
  const res = http.get(`${BASE_URL}/${code}`, {
    redirects: 0,
    tags: { name: 'redirect' },
  });
  check(res, {
    'redirect status ok': (r) => (expected429 ? r.status === 302 || r.status === 429 : r.status === 302),
  });
  return res;
}
