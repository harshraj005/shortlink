import http from 'k6/http';
import { check } from 'k6';
import { BASE_URL, doRedirectRequest } from './common.js';

// Seeded by loadtest/seed_mixed_users.py (tokens + emails; password read from LOADTEST_MIXED_PW).
const USERS = JSON.parse(open(__ENV.MIXED_USERS_FILE || '/metrics/mixed_users.json'));
const MIXED_PW = __ENV.LOADTEST_MIXED_PW || '';
const RATE = parseInt(__ENV.RATE || '600', 10);
const DURATION = __ENV.DURATION || '2m';

export const options = {
  scenarios: {
    mixed: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: 150,
      maxVUs: 600,
    },
  },
  thresholds: {
    'http_req_duration{name:redirect}': ['p(99)<50'],
    'checks': ['rate>0.99'],
  },
  noConnectionReuse: false,
};

export default function () {
  const r = Math.random();
  if (r < 0.98) {
    doRedirectRequest(false);
    return;
  }

  const user = USERS[Math.floor(Math.random() * USERS.length)];
  if (r < 0.995) {
    // 1.5%: create short URL via Bearer token (respects real 30/hr/user rate limit).
    const payload = JSON.stringify({
      long_url: `https://example.com/mixed/${__VU}/${__ITER}/${Date.now()}`,
    });
    const res = http.post(`${BASE_URL}/api/v1/urls`, payload, {
      headers: {
        'Content-Type': 'application/json',
        Authorization: `Bearer ${user.token}`,
      },
      tags: { name: 'create' },
    });
    check(res, {
      'create ok': (resp) => resp.status === 201,
    });
    return;
  }

  // 0.5%: login + dashboard list API (uses Bearer token for API read over HTTP with Secure cookies).
  const loginRes = http.post(
    `${BASE_URL}/api/v1/auth/login`,
    JSON.stringify({ email: user.email, password: MIXED_PW }),
    {
      headers: { 'Content-Type': 'application/json' },
      tags: { name: 'login' },
    },
  );
  check(loginRes, {
    'login ok': (resp) => resp.status === 200,
  });

  const listRes = http.get(`${BASE_URL}/api/v1/urls?page=1`, {
    headers: { Authorization: `Bearer ${user.token}` },
    tags: { name: 'dashboard_list' },
  });
  check(listRes, {
    'dashboard list ok': (resp) => resp.status === 200,
  });
}
