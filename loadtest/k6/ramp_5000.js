import { doRedirectRequest } from './common.js';

const PEAK = parseInt(__ENV.PEAK_RPS || '5000', 10);
const STEP_DUR = __ENV.STEP_DUR || '30s';

export const options = {
  scenarios: {
    ramp: {
      executor: 'ramping-arrival-rate',
      startRate: 500,
      timeUnit: '1s',
      preAllocatedVUs: 200,
      maxVUs: 1200,
      stages: [
        { target: 500, duration: STEP_DUR },
        { target: 1200, duration: STEP_DUR },
        { target: 2500, duration: STEP_DUR },
        { target: 3500, duration: STEP_DUR },
        { target: PEAK, duration: STEP_DUR },
        { target: PEAK, duration: STEP_DUR },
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
