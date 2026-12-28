import { doRedirectRequest } from './common.js';

const BASE_RPS = parseInt(__ENV.BASE_RPS || '1200', 10);
const SPIKE_RPS = parseInt(__ENV.SPIKE_RPS || '5000', 10);

export const options = {
  scenarios: {
    spike: {
      executor: 'ramping-arrival-rate',
      startRate: BASE_RPS,
      timeUnit: '1s',
      preAllocatedVUs: 200,
      maxVUs: 1200,
      stages: [
        { target: BASE_RPS, duration: '30s' },
        { target: SPIKE_RPS, duration: '15s' },
        { target: SPIKE_RPS, duration: '45s' },
        { target: BASE_RPS, duration: '15s' },
        { target: BASE_RPS, duration: '45s' },
      ],
    },
  },
  thresholds: {
    'http_req_duration{name:redirect}': ['p(99)<50'],
    'checks': ['rate>0.999'],
  },
  noConnectionReuse: false,
};

export default function () {
  doRedirectRequest(false);
}
