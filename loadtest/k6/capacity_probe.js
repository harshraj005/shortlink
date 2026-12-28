import { doRedirectRequest } from './common.js';

const RATE = parseInt(__ENV.RATE || '500', 10);
const DURATION = __ENV.DURATION || '30s';

export const options = {
  scenarios: {
    probe: {
      executor: 'constant-arrival-rate',
      rate: RATE,
      timeUnit: '1s',
      duration: DURATION,
      preAllocatedVUs: Math.min(Math.max(Math.ceil(RATE / 3), 50), 600),
      maxVUs: 1000,
    },
  },
  thresholds: {
    'checks': ['rate>0.999'],
  },
  noConnectionReuse: false,
};

export default function () {
  doRedirectRequest(false);
}
