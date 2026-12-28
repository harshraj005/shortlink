import { doRedirectRequest } from './common.js';

const RATE = parseInt(__ENV.RATE || '1200', 10);
const DURATION = __ENV.DURATION || '10m';

export const options = {
  scenarios: {
    steady: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: Math.min(Math.max(RATE / 4, 50), 400),
      maxVUs: 800,
    },
  },
  thresholds: {
    'http_req_duration{name:redirect}': ['p(99)<50'],
    'checks': ['rate==1.0'],
  },
  // 302/404 are expected responses; count unexpected statuses via checks and custom error metric.
  noConnectionReuse: false,
};

export default function () {
  doRedirectRequest(false);
}
