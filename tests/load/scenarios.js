import { check, sleep } from 'k6';
import {
  SUPPORTED_LANGUAGES,
  TWO_SUM_SOLUTIONS,
  VALID_SCENARIOS,
  authenticatePool,
  buildSlowTwoSumPython,
  checkHealth,
  duplicateIdMatchRate,
  duplicateLogicalErrorTotal,
  fetchProblems,
  loadConfig,
  pickToken,
  pollSubmission,
  randomThinkSeconds,
  resolveSourceCode,
  submitSolution,
  uuidv4,
} from './lib/common.js';
import { buildSummaryOutputs } from './summary.js';

const CONFIG = loadConfig(__ENV);

if (!VALID_SCENARIOS.includes(CONFIG.scenario)) {
  throw new Error(
    `Unsupported SCENARIO="${CONFIG.scenario}". Valid scenarios: ${VALID_SCENARIOS.join(', ')}`
  );
}

const SLOW_PYTHON_SOURCE = buildSlowTwoSumPython(CONFIG.slowIterations);

// VU-local state for duplicate_requests (stores keys sent by this VU+token).
const seenRequestsByVu = [];
const MAX_CACHED_KEYS_PER_VU = 200;

function getExternalFaultNote(scenario) {
  if (scenario === 'scheduler_restart') {
    return (
      'Operator triggers scheduler kill/restart externally during this run ' +
      '(e.g. docker compose restart scheduler or kubectl rollout restart).'
    );
  }
  if (scenario === 'worker_drain') {
    return (
      'Operator triggers runner node drain or execution-controller kill externally during this run ' +
      '(e.g. kubectl drain <node> --ignore-daemonsets or docker stop).'
    );
  }
  return null;
}

function buildScenarioSpec(config) {
  switch (config.scenario) {
    case 'normal_100': {
      const peakVus = config.vus || 100;
      const holdDuration = config.duration || '2m';
      return {
        scenario: {
          executor: 'ramping-vus',
          exec: 'runNormal100',
          startVUs: 0,
          stages: [
            { duration: '30s', target: peakVus },
            { duration: holdDuration, target: peakVus },
            { duration: '15s', target: 0 },
          ],
          gracefulRampDown: '30s',
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.05'],
          forgerun_http_submit_ms: ['p(95)<2000'],
          ...(config.pollResults ? { forgerun_poll_completion_rate: ['rate>0.90'] } : {}),
        },
      };
    }

    case 'burst_1000': {
      return {
        scenario: {
          executor: 'shared-iterations',
          exec: 'runBurst1000',
          vus: config.burstVus,
          iterations: config.burstIterations,
          maxDuration: config.duration || '2m',
        },
        // HTTP 429 is an expected queue/rate-limit protection response in bursts;
        // measure 429 vs 201 explicitly instead of failing on 429.
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.05'],
          forgerun_http_submit_ms: ['p(95)<3000'],
        },
      };
    }

    case 'mixed_languages': {
      return {
        scenario: {
          executor: 'constant-vus',
          exec: 'runMixedLanguages',
          vus: config.vus || 20,
          duration: config.duration || '2m',
          gracefulStop: '30s',
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.05'],
          forgerun_http_submit_ms: ['p(95)<2000'],
          ...(config.pollResults ? { forgerun_poll_completion_rate: ['rate>0.85'] } : {}),
        },
      };
    }

    case 'slow_queue': {
      return {
        scenario: {
          executor: 'constant-vus',
          exec: 'runSlowQueue',
          vus: config.vus || 30,
          duration: config.duration || '2m',
          gracefulStop: '30s',
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.05'],
          forgerun_http_submit_ms: ['p(95)<2000'],
          ...(config.pollResults ? { forgerun_fast_queue_wait_ms: ['p(95)<15000'] } : {}),
        },
      };
    }

    case 'duplicate_requests': {
      return {
        scenario: {
          executor: 'constant-vus',
          exec: 'runDuplicateRequests',
          vus: config.vus || 20,
          duration: config.duration || '1m',
          gracefulStop: '15s',
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.05'],
          forgerun_duplicate_id_match_rate: ['rate==1'],
          forgerun_duplicate_logical_error_total: ['count==0'],
        },
      };
    }

    case 'scheduler_restart': {
      const rate = config.arrivalRate || 5;
      return {
        scenario: {
          executor: 'constant-arrival-rate',
          exec: 'runSchedulerRestart',
          rate,
          timeUnit: '1s',
          duration: config.duration || '3m',
          preAllocatedVUs: Math.max(20, rate * 4),
          maxVUs: Math.max(100, rate * 30),
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.15'],
          forgerun_poll_completion_rate: ['rate>0.80'],
        },
      };
    }

    case 'worker_drain': {
      const rate = config.arrivalRate || 4;
      return {
        scenario: {
          executor: 'constant-arrival-rate',
          exec: 'runWorkerDrain',
          rate,
          timeUnit: '1s',
          duration: config.duration || '3m',
          preAllocatedVUs: Math.max(20, rate * 4),
          maxVUs: Math.max(100, rate * 30),
        },
        thresholds: {
          forgerun_submit_unexpected_error_rate: ['rate<0.15'],
          forgerun_poll_completion_rate: ['rate>0.75'],
        },
      };
    }

    default:
      throw new Error(`Unhandled scenario: ${config.scenario}`);
  }
}

const SELECTED = buildScenarioSpec(CONFIG);

export const options = {
  scenarios: {
    [CONFIG.scenario]: SELECTED.scenario,
  },
  thresholds: SELECTED.thresholds,
  summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
};

export function setup() {
  console.log(`[setup] Scenario=${CONFIG.scenario} BaseURL=${CONFIG.baseUrl}`);
  checkHealth(CONFIG.baseUrl);
  const tokens = authenticatePool(CONFIG);
  const { problems, primary } = fetchProblems(CONFIG.baseUrl, CONFIG.problemSlug);

  const note = getExternalFaultNote(CONFIG.scenario);
  if (note) {
    console.log(`[MARKER] ${CONFIG.scenario} started :: ${note}`);
  }

  console.log(
    `[setup] Ready: tokens=${tokens.length} problems=${problems.length} primary=${primary.slug} pollResults=${CONFIG.pollResults}`
  );
  return {
    tokens,
    problems,
    primaryProblem: primary,
    startedAt: new Date().toISOString(),
    scenario: CONFIG.scenario,
  };
}

function submitAndMaybePoll(data, tokenEntry, payload, opts) {
  const submitTags = Object.assign({ problem_slug: opts.problemSlug || '' }, opts.tags || {});
  const result = submitSolution(CONFIG.baseUrl, tokenEntry.token, payload, submitTags);

  check(result.res, {
    'submit returned 201, 200 (dup), or 429': (r) => r.status === 201 || r.status === 200 || r.status === 429,
  });

  if (result.ok && result.body && CONFIG.pollResults && opts.allowPoll !== false) {
    const polled = pollSubmission(CONFIG.baseUrl, tokenEntry.token, result.body.submission_id, {
      maxDurationMs: CONFIG.maxDurationMs,
      pollIntervalMs: CONFIG.pollIntervalMs,
      sleepFn: sleep,
      workloadClass: opts.workloadClass || '',
      tags: submitTags,
    });
    check(polled, {
      'submission reached terminal state before timeout': (p) => p.completed === true,
    });
    return { result, polled };
  }

  if (result.rateLimited && opts.backoffOn429 !== false) {
    sleep(result.retryAfterSec);
  }
  return { result, polled: null };
}

export function runNormal100(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const payload = {
    problem_id: problem.id,
    language: 'python',
    source_code: resolveSourceCode(problem, 'python') || TWO_SUM_SOLUTIONS.python,
    client_request_id: uuidv4(),
  };

  submitAndMaybePoll(data, tokenEntry, payload, {
    problemSlug: problem.slug,
    tags: { scenario: 'normal_100' },
  });

  sleep(randomThinkSeconds(CONFIG.thinkMinS, CONFIG.thinkMaxS));
}

export function runBurst1000(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const payload = {
    problem_id: problem.id,
    language: 'python',
    source_code: resolveSourceCode(problem, 'python') || TWO_SUM_SOLUTIONS.python,
    client_request_id: uuidv4(),
  };

  submitAndMaybePoll(data, tokenEntry, payload, {
    problemSlug: problem.slug,
    tags: { scenario: 'burst_1000' },
    allowPoll: CONFIG.pollResults,
    backoffOn429: false,
  });
}

export function runMixedLanguages(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.problems[(__VU + __ITER) % data.problems.length];
  const langPool = problem.supportedLanguages.filter((l) => SUPPORTED_LANGUAGES.includes(l));
  const languages = langPool.length > 0 ? langPool : ['python'];
  const language = languages[(__VU * 7 + __ITER) % languages.length];
  const sourceCode = resolveSourceCode(problem, language);

  if (!sourceCode) {
    // Fallback to primary two-sum problem for languages without catalog starter code.
    const fallback = data.primaryProblem;
    submitAndMaybePoll(
      data,
      tokenEntry,
      {
        problem_id: fallback.id,
        language,
        source_code: TWO_SUM_SOLUTIONS[language] || TWO_SUM_SOLUTIONS.python,
        client_request_id: uuidv4(),
      },
      {
        problemSlug: fallback.slug,
        tags: { scenario: 'mixed_languages', language },
      }
    );
  } else {
    submitAndMaybePoll(
      data,
      tokenEntry,
      {
        problem_id: problem.id,
        language,
        source_code: sourceCode,
        client_request_id: uuidv4(),
      },
      {
        problemSlug: problem.slug,
        tags: { scenario: 'mixed_languages', language },
      }
    );
  }

  sleep(randomThinkSeconds(0.5, 1.5));
}

export function runSlowQueue(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const isSlow = Math.random() < CONFIG.slowRatio;
  const workloadClass = isSlow ? 'slow' : 'fast';
  const sourceCode = isSlow
    ? SLOW_PYTHON_SOURCE
    : resolveSourceCode(problem, 'python') || TWO_SUM_SOLUTIONS.python;

  const payload = {
    problem_id: problem.id,
    language: 'python',
    source_code: sourceCode,
    client_request_id: uuidv4(),
  };

  submitAndMaybePoll(data, tokenEntry, payload, {
    problemSlug: problem.slug,
    workloadClass,
    tags: { scenario: 'slow_queue', workload_class: workloadClass },
  });

  sleep(randomThinkSeconds(0.2, 0.8));
}

export function runDuplicateRequests(data) {
  // Pin VU to a single token so (user_id, client_request_id) uniquely identifies logical submissions.
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const shouldDuplicate = seenRequestsByVu.length > 0 && Math.random() < CONFIG.duplicateRate;

  if (shouldDuplicate) {
    const prior = seenRequestsByVu[Math.floor(Math.random() * seenRequestsByVu.length)];
    const dupResult = submitSolution(
      CONFIG.baseUrl,
      tokenEntry.token,
      {
        problem_id: problem.id,
        language: 'python',
        source_code: prior.sourceCode,
        client_request_id: prior.clientRequestId,
      },
      { scenario: 'duplicate_requests', request_kind: 'duplicate', problem_slug: problem.slug }
    );

    if (dupResult.ok && dupResult.body) {
      const idMatches =
        dupResult.status === 200 &&
        dupResult.body.duplicate === true &&
        dupResult.body.submission_id === prior.submissionId &&
        dupResult.body.attempt_id === prior.attemptId;

      duplicateIdMatchRate.add(idMatches);
      if (!idMatches) {
        duplicateLogicalErrorTotal.add(1);
      }

      check(dupResult, {
        'duplicate returned 200 with duplicate=true': (r) => r.status === 200 && r.body.duplicate === true,
        'duplicate returned identical submission_id': (r) => r.body.submission_id === prior.submissionId,
        'duplicate returned identical attempt_id': (r) => r.body.attempt_id === prior.attemptId,
      });
    } else if (dupResult.malformedBody && dupResult.status === 200) {
      duplicateIdMatchRate.add(false);
      duplicateLogicalErrorTotal.add(1);
      check(dupResult, {
        'duplicate returned valid JSON body': () => false,
      });
    } else if (dupResult.rateLimited) {
      sleep(dupResult.retryAfterSec);
    }
    sleep(0.1);
    return;
  }

  const clientRequestId = uuidv4();
  const sourceCode = resolveSourceCode(problem, 'python') || TWO_SUM_SOLUTIONS.python;
  const firstResult = submitSolution(
    CONFIG.baseUrl,
    tokenEntry.token,
    {
      problem_id: problem.id,
      language: 'python',
      source_code: sourceCode,
      client_request_id: clientRequestId,
    },
    { scenario: 'duplicate_requests', request_kind: 'original', problem_slug: problem.slug }
  );

  check(firstResult.res, {
    'original submit returned 201 or 429': (r) => r.status === 201 || r.status === 429,
  });

  if (firstResult.created && firstResult.body && firstResult.body.submission_id) {
    seenRequestsByVu.push({
      clientRequestId,
      submissionId: firstResult.body.submission_id,
      attemptId: firstResult.body.attempt_id,
      sourceCode,
    });
    if (seenRequestsByVu.length > MAX_CACHED_KEYS_PER_VU) {
      seenRequestsByVu.shift();
    }
  } else if (firstResult.rateLimited) {
    sleep(firstResult.retryAfterSec);
  }

  sleep(0.1);
}

export function runSchedulerRestart(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const payload = {
    problem_id: problem.id,
    language: 'python',
    source_code: resolveSourceCode(problem, 'python') || TWO_SUM_SOLUTIONS.python,
    client_request_id: uuidv4(),
  };

  submitAndMaybePoll(data, tokenEntry, payload, {
    problemSlug: problem.slug,
    tags: { scenario: 'scheduler_restart' },
  });
}

export function runWorkerDrain(data) {
  const tokenEntry = pickToken(data, __VU);
  const problem = data.primaryProblem;
  const lang = SUPPORTED_LANGUAGES[__ITER % SUPPORTED_LANGUAGES.length];
  const payload = {
    problem_id: problem.id,
    language: lang,
    source_code: resolveSourceCode(problem, lang) || TWO_SUM_SOLUTIONS[lang],
    client_request_id: uuidv4(),
  };

  submitAndMaybePoll(data, tokenEntry, payload, {
    problemSlug: problem.slug,
    tags: { scenario: 'worker_drain', language: lang },
  });
}

export function teardown(data) {
  const note = getExternalFaultNote(data.scenario);
  if (note) {
    console.log(`[MARKER] ${data.scenario} finished (started=${data.startedAt})`);
  }
}

export function handleSummary(data) {
  return buildSummaryOutputs(data, {
    scenario: CONFIG.scenario,
    base_url: CONFIG.baseUrl,
    problem_slug: CONFIG.problemSlug,
    register_users: CONFIG.registerUsers,
    register_user_count: CONFIG.registerUserCount,
    max_duration_ms: CONFIG.maxDurationMs,
    poll_interval_ms: CONFIG.pollIntervalMs,
    poll_results: CONFIG.pollResults,
    slow_ratio: CONFIG.scenario === 'slow_queue' ? CONFIG.slowRatio : null,
    slow_iterations: CONFIG.scenario === 'slow_queue' ? CONFIG.slowIterations : null,
    duplicate_rate: CONFIG.scenario === 'duplicate_requests' ? CONFIG.duplicateRate : null,
    burst_vus: CONFIG.scenario === 'burst_1000' ? CONFIG.burstVus : null,
    burst_iterations: CONFIG.scenario === 'burst_1000' ? CONFIG.burstIterations : null,
    summary_path: CONFIG.summaryPath,
    executor_config: SELECTED.scenario,
    thresholds_configured: SELECTED.thresholds,
    external_fault_note: getExternalFaultNote(CONFIG.scenario),
  });
}
