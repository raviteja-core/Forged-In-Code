import http from 'k6/http';
import crypto from 'k6/crypto';
import { Counter, Rate, Trend } from 'k6/metrics';

export const SUPPORTED_LANGUAGES = ['python', 'cpp', 'java', 'rust'];
export const TERMINAL_STATUSES = new Set(['COMPLETED', 'FAILED']);
export const VALID_SCENARIOS = [
  'normal_100',
  'burst_1000',
  'mixed_languages',
  'slow_queue',
  'duplicate_requests',
  'scheduler_restart',
  'worker_drain',
];

// Real valid Two Sum solutions matching problems/catalog/two_sum.json.
export const TWO_SUM_SOLUTIONS = {
  python: [
    'import sys',
    '',
    'def solve() -> None:',
    '    lines = sys.stdin.read().splitlines()',
    '    if len(lines) < 2:',
    '        return',
    '    nums = list(map(int, lines[0].split()))',
    '    target = int(lines[1].strip())',
    '    seen: dict[int, int] = {}',
    '    for idx, val in enumerate(nums):',
    '        need = target - val',
    '        if need in seen:',
    '            print(f"{seen[need]} {idx}")',
    '            return',
    '        seen[val] = idx',
    '',
    'if __name__ == "__main__":',
    '    solve()',
    '',
  ].join('\n'),

  cpp: [
    '#include <iostream>',
    '#include <sstream>',
    '#include <string>',
    '#include <unordered_map>',
    '#include <vector>',
    '',
    'int main() {',
    '    std::string line;',
    '    if (!std::getline(std::cin, line)) return 0;',
    '    std::istringstream iss(line);',
    '    std::vector<long long> nums;',
    '    long long x;',
    '    while (iss >> x) nums.push_back(x);',
    '    long long target = 0;',
    '    std::cin >> target;',
    '',
    '    std::unordered_map<long long, int> seen;',
    '    for (int i = 0; i < static_cast<int>(nums.size()); ++i) {',
    '        long long need = target - nums[i];',
    '        if (auto it = seen.find(need); it != seen.end()) {',
    '            std::cout << it->second << " " << i << "\\n";',
    '            return 0;',
    '        }',
    '        seen[nums[i]] = i;',
    '    }',
    '    return 0;',
    '}',
    '',
  ].join('\n'),

  java: [
    'import java.io.*;',
    'import java.util.*;',
    '',
    'public class Solution {',
    '    public static void main(String[] args) throws Exception {',
    '        BufferedReader br = new BufferedReader(new InputStreamReader(System.in));',
    '        String line1 = br.readLine();',
    '        String line2 = br.readLine();',
    '        if (line1 == null || line2 == null) return;',
    '        String[] parts = line1.trim().split("\\\\s+");',
    '        long target = Long.parseLong(line2.trim());',
    '        Map<Long, Integer> seen = new HashMap<>();',
    '        for (int i = 0; i < parts.length; i++) {',
    '            long val = Long.parseLong(parts[i]);',
    '            long need = target - val;',
    '            if (seen.containsKey(need)) {',
    '                System.out.println(seen.get(need) + " " + i);',
    '                return;',
    '            }',
    '            seen.put(val, i);',
    '        }',
    '    }',
    '}',
    '',
  ].join('\n'),

  rust: [
    'use std::collections::HashMap;',
    'use std::io::{self, Read};',
    '',
    'fn main() {',
    '    let mut input = String::new();',
    '    io::stdin().read_to_string(&mut input).unwrap();',
    '    let mut lines = input.lines();',
    '    let nums: Vec<i64> = match lines.next() {',
    '        Some(l) => l.split_whitespace().map(|s| s.parse().unwrap()).collect(),',
    '        None => return,',
    '    };',
    '    let target: i64 = lines.next().unwrap().trim().parse().unwrap();',
    '    let mut seen: HashMap<i64, usize> = HashMap::new();',
    '    for (i, &val) in nums.iter().enumerate() {',
    '        let need = target - val;',
    '        if let Some(&j) = seen.get(&need) {',
    '            println!("{} {}", j, i);',
    '            return;',
    '        }',
    '        seen.insert(val, i);',
    '    }',
    '}',
    '',
  ].join('\n'),
};

export function buildSlowTwoSumPython(iterations) {
  const safeIterations = Math.max(1000, Math.min(Math.floor(iterations), 200000000));
  return [
    'import sys',
    '',
    'def bounded_work(n: int) -> int:',
    '    acc = 0',
    '    for i in range(n):',
    '        acc = (acc + i) & 0xFFFF',
    '    return acc',
    '',
    'def solve() -> None:',
    `    _ = bounded_work(${safeIterations})`,
    '    lines = sys.stdin.read().splitlines()',
    '    if len(lines) < 2:',
    '        return',
    '    nums = list(map(int, lines[0].split()))',
    '    target = int(lines[1].strip())',
    '    seen: dict[int, int] = {}',
    '    for idx, val in enumerate(nums):',
    '        need = target - val',
    '        if need in seen:',
    '            print(f"{seen[need]} {idx}")',
    '            return',
    '        seen[val] = idx',
    '',
    'if __name__ == "__main__":',
    '    solve()',
    '',
  ].join('\n');
}

// --- Custom ForgeRun Metrics (Architecture Spec §20.4 & §21.3) ---

export const httpSubmitMs = new Trend('forgerun_http_submit_ms', true);
export const queueWaitMs = new Trend('forgerun_queue_wait_ms', true);
export const startupMs = new Trend('forgerun_startup_ms', true);
export const executionMs = new Trend('forgerun_execution_ms', true);
export const runWallMs = new Trend('forgerun_run_wall_ms', true);
export const totalE2eMs = new Trend('forgerun_total_e2e_ms', true);
export const pollWallMs = new Trend('forgerun_poll_wall_ms', true);

export const fastQueueWaitMs = new Trend('forgerun_fast_queue_wait_ms', true);
export const slowQueueWaitMs = new Trend('forgerun_slow_queue_wait_ms', true);
export const fastE2eMs = new Trend('forgerun_fast_e2e_ms', true);
export const slowE2eMs = new Trend('forgerun_slow_e2e_ms', true);
export const attemptRetryCount = new Trend('forgerun_attempt_retry_count', false);

export const submitCreatedTotal = new Counter('forgerun_submit_201_created_total');
export const submitDuplicateTotal = new Counter('forgerun_submit_200_duplicate_total');
export const submitRateLimitedTotal = new Counter('forgerun_submit_429_rate_limited_total');
export const submitErrorTotal = new Counter('forgerun_submit_error_total');

export const submitRateLimitedRate = new Rate('forgerun_submit_429_rate');
export const submitSuccessRate = new Rate('forgerun_submit_success_rate');
export const submitUnexpectedErrorRate = new Rate('forgerun_submit_unexpected_error_rate');

export const duplicateIdMatchRate = new Rate('forgerun_duplicate_id_match_rate');
export const duplicateLogicalErrorTotal = new Counter('forgerun_duplicate_logical_error_total');

export const pollCompletedTotal = new Counter('forgerun_poll_completed_total');
export const pollTimeoutTotal = new Counter('forgerun_poll_timeout_total');
export const pollErrorTotal = new Counter('forgerun_poll_error_total');
export const pollCompletionRate = new Rate('forgerun_poll_completion_rate');

export const verdictAcceptedTotal = new Counter('forgerun_verdict_accepted_total');
export const verdictNonAcceptedTotal = new Counter('forgerun_verdict_non_accepted_total');
export const verdictInfraFailureTotal = new Counter('forgerun_verdict_infra_failure_total');
export const retryObservedTotal = new Counter('forgerun_retry_observed_total');

// --- Environment Parsing ---

function parseBool(value, fallback) {
  if (value === undefined || value === null || value === '') {
    return fallback;
  }
  const normalized = String(value).trim().toLowerCase();
  return normalized === '1' || normalized === 'true' || normalized === 'yes' || normalized === 'on';
}

function parseIntEnv(value, fallback, minVal) {
  if (value === undefined || value === null || value === '') {
    return fallback;
  }
  const parsed = parseInt(String(value), 10);
  if (Number.isNaN(parsed)) {
    throw new Error(`Invalid integer value: "${value}"`);
  }
  return minVal !== undefined ? Math.max(minVal, parsed) : parsed;
}

function parseFloatEnv(value, fallback, minVal, maxVal) {
  if (value === undefined || value === null || value === '') {
    return fallback;
  }
  const parsed = parseFloat(String(value));
  if (Number.isNaN(parsed)) {
    throw new Error(`Invalid numeric value: "${value}"`);
  }
  let result = parsed;
  if (minVal !== undefined) result = Math.max(minVal, result);
  if (maxVal !== undefined) result = Math.min(maxVal, result);
  return result;
}

export function loadConfig(env) {
  const scenario = (env.SCENARIO || 'normal_100').trim();
  const baseUrl = (env.BASE_URL || 'http://localhost:8000').trim().replace(/\/+$/, '');
  const defaultPollResults = scenario !== 'burst_1000';

  return {
    baseUrl,
    scenario,
    authEmail: (env.AUTH_EMAIL || '').trim(),
    authPassword: env.AUTH_PASSWORD || '',
    registerUsers: parseBool(env.REGISTER_USERS, false),
    registerUserCount: parseIntEnv(env.REGISTER_USER_COUNT, 1, 1),
    problemSlug: (env.PROBLEM_SLUG || 'two-sum').trim(),
    maxDurationMs: parseIntEnv(env.MAX_DURATION_MS, 60000, 1000),
    pollIntervalMs: parseIntEnv(env.POLL_INTERVAL_MS, 500, 100),
    pollResults: parseBool(env.POLL_RESULTS, defaultPollResults),
    burstVus: parseIntEnv(env.BURST_VUS, 100, 1),
    burstIterations: parseIntEnv(env.BURST_ITERATIONS, 1000, 1),
    vus: parseIntEnv(env.VUS, 0, 0),
    duration: (env.DURATION || '').trim(),
    arrivalRate: parseIntEnv(env.ARRIVAL_RATE, 0, 0),
    slowRatio: parseFloatEnv(env.SLOW_RATIO, 0.3, 0.0, 1.0),
    slowIterations: parseIntEnv(env.SLOW_ITERATIONS, 15000000, 1000),
    duplicateRate: parseFloatEnv(env.DUPLICATE_RATE, 0.7, 0.0, 1.0),
    thinkMinS: parseFloatEnv(env.USER_THINK_MIN_S, 1.0, 0.0, 60.0),
    thinkMaxS: parseFloatEnv(env.USER_THINK_MAX_S, 3.0, 0.0, 60.0),
    summaryPath: (env.SUMMARY_PATH || `tests/load/results/${scenario}-summary.json`).trim(),
  };
}

// --- Pure Helpers ---

export function uuidv4() {
  const bytes = new Uint8Array(crypto.randomBytes(16));
  bytes[6] = (bytes[6] & 0x0f) | 0x40; // version 4
  bytes[8] = (bytes[8] & 0x3f) | 0x80; // variant RFC 4122
  const hex = [];
  for (let i = 0; i < 16; i += 1) {
    hex.push((bytes[i] + 0x100).toString(16).slice(1));
  }
  return (
    `${hex[0]}${hex[1]}${hex[2]}${hex[3]}-` +
    `${hex[4]}${hex[5]}-` +
    `${hex[6]}${hex[7]}-` +
    `${hex[8]}${hex[9]}-` +
    `${hex[10]}${hex[11]}${hex[12]}${hex[13]}${hex[14]}${hex[15]}`
  );
}

export function randomPassword() {
  return `fr-${uuidv4().replace(/-/g, '')}`;
}

export function parseIsoMs(isoStr) {
  if (!isoStr || typeof isoStr !== 'string') {
    return null;
  }
  const parsed = Date.parse(isoStr);
  return Number.isNaN(parsed) ? null : parsed;
}

export function authHeaders(token) {
  return {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
    Accept: 'application/json',
  };
}

export function safeJson(res) {
  try {
    return res.json();
  } catch (_) {
    return null;
  }
}

export function randomThinkSeconds(minS, maxS) {
  const lo = Math.min(minS, maxS);
  const hi = Math.max(minS, maxS);
  return lo + Math.random() * (hi - lo);
}

export function parseRetryAfterSec(res, fallbackSec) {
  if (!res || !res.headers) {
    return fallbackSec;
  }
  const raw = res.headers['Retry-After'] || res.headers['retry-after'];
  if (!raw) {
    return fallbackSec;
  }
  const parsed = parseFloat(String(raw));
  if (Number.isNaN(parsed) || parsed <= 0) {
    return fallbackSec;
  }
  return Math.min(parsed, 10);
}

// --- Setup Helpers ---

export function checkHealth(baseUrl) {
  const res = http.get(`${baseUrl}/healthz`, {
    tags: { name: 'GET /healthz', endpoint: 'healthz' },
    timeout: '10s',
  });
  if (res.status !== 200) {
    throw new Error(
      `Health check failed: GET ${baseUrl}/healthz returned HTTP ${res.status} (${res.body || 'empty body'})`
    );
  }
}

export function loginUser(baseUrl, email, password) {
  const res = http.post(
    `${baseUrl}/api/v1/auth/login`,
    JSON.stringify({ email, password }),
    {
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      tags: { name: 'POST /api/v1/auth/login', endpoint: 'auth_login' },
      timeout: '15s',
    }
  );
  if (res.status !== 200) {
    throw new Error(
      `Login failed for ${email}: HTTP ${res.status} (${res.body || 'empty body'}). ` +
        'Check AUTH_EMAIL, AUTH_PASSWORD, and RATE_LIMIT_AUTH_IP_MAX.'
    );
  }
  const body = safeJson(res);
  if (!body || !body.access_token || !body.user || !body.user.id) {
    throw new Error(`Login response missing access_token or user.id for ${email}`);
  }
  return {
    token: body.access_token,
    userId: body.user.id,
    email: body.user.email,
  };
}

export function registerUser(baseUrl, email, password) {
  const res = http.post(
    `${baseUrl}/api/v1/auth/register`,
    JSON.stringify({ email, password }),
    {
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      tags: { name: 'POST /api/v1/auth/register', endpoint: 'auth_register' },
      timeout: '15s',
    }
  );
  if (res.status === 429) {
    throw new Error(
      `Registration rate-limited (HTTP 429) for ${email}. ` +
        'ForgeRun defaults to RATE_LIMIT_AUTH_IP_MAX=20 per 60s per IP. ' +
        'Raise RATE_LIMIT_AUTH_IP_MAX on the target API or lower REGISTER_USER_COUNT.'
    );
  }
  if (res.status !== 201) {
    throw new Error(`Registration failed for ${email}: HTTP ${res.status} (${res.body || 'empty body'})`);
  }
  const body = safeJson(res);
  if (!body || !body.access_token || !body.user || !body.user.id) {
    throw new Error(`Register response missing access_token or user.id for ${email}`);
  }
  return {
    token: body.access_token,
    userId: body.user.id,
    email: body.user.email,
  };
}

export function authenticatePool(config) {
  const tokens = [];
  if (config.registerUsers) {
    const runTag = uuidv4().slice(0, 8);
    if (config.registerUserCount > 20) {
      console.warn(
        `[setup] REGISTER_USER_COUNT=${config.registerUserCount} exceeds default API ` +
          'RATE_LIMIT_AUTH_IP_MAX=20/60s. Ensure the target environment raised this limit.'
      );
    }
    for (let i = 0; i < config.registerUserCount; i += 1) {
      const email = `k6-${config.scenario}-${runTag}-${i}@load.forgerun.local`;
      const password = randomPassword();
      tokens.push(registerUser(config.baseUrl, email, password));
    }
    return tokens;
  }

  if (!config.authEmail || !config.authPassword) {
    throw new Error(
      'Missing credentials. Either set AUTH_EMAIL and AUTH_PASSWORD (no secrets are hard-coded) ' +
        'or set REGISTER_USERS=true to register ephemeral synthetic user(s) in setup().'
    );
  }

  tokens.push(loginUser(config.baseUrl, config.authEmail, config.authPassword));
  console.warn(
    '[setup] Using a single authenticated user token. Default API limits are ' +
      'RATE_LIMIT_USER_MAX=30/60s and RATE_LIMIT_IP_MAX=60/60s; expect HTTP 429 responses above those rates.'
  );
  return tokens;
}

export function fetchProblems(baseUrl, preferredSlug) {
  const listRes = http.get(`${baseUrl}/api/v1/problems`, {
    headers: { Accept: 'application/json' },
    tags: { name: 'GET /api/v1/problems', endpoint: 'problems_list' },
    timeout: '15s',
  });
  if (listRes.status !== 200) {
    throw new Error(`GET /api/v1/problems failed: HTTP ${listRes.status} (${listRes.body || 'empty body'})`);
  }
  const summaries = safeJson(listRes);
  if (!Array.isArray(summaries) || summaries.length === 0) {
    throw new Error('GET /api/v1/problems returned no published problems.');
  }

  const problems = [];
  for (const summary of summaries) {
    const detailRes = http.get(`${baseUrl}/api/v1/problems/${encodeURIComponent(summary.slug)}`, {
      headers: { Accept: 'application/json' },
      tags: { name: 'GET /api/v1/problems/{slug}', endpoint: 'problems_detail' },
      timeout: '15s',
    });
    if (detailRes.status !== 200) {
      throw new Error(
        `GET /api/v1/problems/${summary.slug} failed: HTTP ${detailRes.status} (${detailRes.body || 'empty body'})`
      );
    }
    const detail = safeJson(detailRes);
    if (detail && detail.id && detail.slug) {
      problems.push({
        id: detail.id,
        slug: detail.slug,
        supportedLanguages: Array.isArray(detail.supported_languages) && detail.supported_languages.length > 0
          ? detail.supported_languages
          : SUPPORTED_LANGUAGES,
        starterCode: detail.starter_code || {},
        timeLimitMs: detail.time_limit_ms || 2000,
      });
    }
  }

  if (problems.length === 0) {
    throw new Error('Failed to load problem details from /api/v1/problems/{slug}.');
  }

  const primary = problems.find((p) => p.slug === preferredSlug) || problems.find((p) => p.slug === 'two-sum');
  if (!primary) {
    throw new Error(
      `Preferred problem slug "${preferredSlug}" (and fallback "two-sum") not found. ` +
        `Available: ${problems.map((p) => p.slug).join(', ')}`
    );
  }

  return { problems, primary };
}

export function pickToken(data, vuId) {
  const idx = Math.abs((vuId || 1) - 1) % data.tokens.length;
  return data.tokens[idx];
}

export function resolveSourceCode(problem, language) {
  if (problem.starterCode && problem.starterCode[language]) {
    return problem.starterCode[language];
  }
  if (problem.slug === 'two-sum' && TWO_SUM_SOLUTIONS[language]) {
    return TWO_SUM_SOLUTIONS[language];
  }
  return null;
}

// --- Submission & End-to-End Polling Helpers ---

export function submitSolution(baseUrl, token, payload, tags) {
  const mergedTags = Object.assign(
    { name: 'POST /api/v1/submissions', endpoint: 'submissions_create', language: payload.language },
    tags || {}
  );
  const res = http.post(`${baseUrl}/api/v1/submissions`, JSON.stringify(payload), {
    headers: authHeaders(token),
    tags: mergedTags,
    timeout: '30s',
    responseCallback: http.expectedStatuses(200, 201, 429),
  });

  httpSubmitMs.add(res.timings.duration, mergedTags);

  const isCreatedStatus = res.status === 201;
  const isDuplicateStatus = res.status === 200;
  const isRateLimited = res.status === 429;
  const body = isCreatedStatus || isDuplicateStatus ? safeJson(res) : null;
  const hasValidBody = body !== null && typeof body === 'object';
  const isCreated = isCreatedStatus && hasValidBody;
  const isDuplicate = isDuplicateStatus && hasValidBody;
  const isSuccess = isCreated || isDuplicate;
  const isUnexpectedError = !isSuccess && !isRateLimited;

  submitSuccessRate.add(isSuccess, mergedTags);
  submitRateLimitedRate.add(isRateLimited, mergedTags);
  submitUnexpectedErrorRate.add(isUnexpectedError, mergedTags);

  if (isCreated) {
    submitCreatedTotal.add(1, mergedTags);
  } else if (isDuplicate) {
    submitDuplicateTotal.add(1, mergedTags);
  } else if (isRateLimited) {
    submitRateLimitedTotal.add(1, mergedTags);
  } else {
    submitErrorTotal.add(1, mergedTags);
  }

  return {
    res,
    status: res.status,
    ok: isSuccess,
    created: isCreated,
    duplicate: isDuplicate,
    rateLimited: isRateLimited,
    unexpectedError: isUnexpectedError,
    malformedBody: (isCreatedStatus || isDuplicateStatus) && !hasValidBody,
    retryAfterSec: isRateLimited ? parseRetryAfterSec(res, 1) : 0,
    body: isSuccess ? body : null,
    submitDurationMs: res.timings.duration,
  };
}

export function pollSubmission(baseUrl, token, submissionId, options) {
  const opts = options || {};
  const maxDurationMs = opts.maxDurationMs || 60000;
  const pollIntervalMs = opts.pollIntervalMs || 500;
  const sleepFn = opts.sleepFn;
  const workloadClass = opts.workloadClass || '';
  const tags = Object.assign(
    { name: 'GET /api/v1/submissions/{id}', endpoint: 'submissions_get' },
    opts.tags || {}
  );

  const startedAtMs = Date.now();
  const deadlineMs = startedAtMs + maxDurationMs;
  let lastBody = null;
  let attempts = 0;

  while (Date.now() < deadlineMs) {
    attempts += 1;
    const res = http.get(`${baseUrl}/api/v1/submissions/${submissionId}`, {
      headers: authHeaders(token),
      tags,
      timeout: '15s',
      responseCallback: http.expectedStatuses(200, 429),
    });

    if (res.status === 200) {
      const body = safeJson(res);
      if (body) {
        lastBody = body;
        const isTerminal =
          TERMINAL_STATUSES.has(body.status) || (body.verdict !== null && body.verdict !== undefined);
        if (isTerminal) {
          const wallMs = Date.now() - startedAtMs;
          pollWallMs.add(wallMs, tags);
          pollCompletedTotal.add(1, tags);
          pollCompletionRate.add(true, tags);

          const createdAtMs = parseIsoMs(body.created_at);
          const scheduledAtMs = parseIsoMs(body.scheduled_at);
          const execStartedAtMs = parseIsoMs(body.started_at);
          const finishedAtMs = parseIsoMs(body.finished_at);

          if (createdAtMs !== null && scheduledAtMs !== null && scheduledAtMs >= createdAtMs) {
            const qWait = scheduledAtMs - createdAtMs;
            queueWaitMs.add(qWait, tags);
            if (workloadClass === 'fast') fastQueueWaitMs.add(qWait, tags);
            if (workloadClass === 'slow') slowQueueWaitMs.add(qWait, tags);
          }

          if (scheduledAtMs !== null && execStartedAtMs !== null && execStartedAtMs >= scheduledAtMs) {
            startupMs.add(execStartedAtMs - scheduledAtMs, tags);
          }

          if (typeof body.execution_ms === 'number' && body.execution_ms >= 0) {
            executionMs.add(body.execution_ms, tags);
          }

          if (execStartedAtMs !== null && finishedAtMs !== null && finishedAtMs >= execStartedAtMs) {
            runWallMs.add(finishedAtMs - execStartedAtMs, tags);
          }

          if (createdAtMs !== null && finishedAtMs !== null && finishedAtMs >= createdAtMs) {
            const e2e = finishedAtMs - createdAtMs;
            totalE2eMs.add(e2e, tags);
            if (workloadClass === 'fast') fastE2eMs.add(e2e, tags);
            if (workloadClass === 'slow') slowE2eMs.add(e2e, tags);
          }

          if (typeof body.retry_count === 'number' && body.retry_count >= 0) {
            attemptRetryCount.add(body.retry_count, tags);
            if (body.retry_count > 0) {
              retryObservedTotal.add(1, tags);
            }
          }

          if (body.verdict === 'ACCEPTED') {
            verdictAcceptedTotal.add(1, tags);
          } else if (
            body.verdict === 'INFRASTRUCTURE_FAILURE' ||
            body.verdict === 'SANDBOX_ERROR'
          ) {
            verdictInfraFailureTotal.add(1, tags);
            verdictNonAcceptedTotal.add(1, tags);
          } else {
            verdictNonAcceptedTotal.add(1, tags);
          }

          return {
            completed: true,
            timedOut: false,
            error: false,
            attempts,
            wallMs,
            body,
          };
        }
      }
    } else if (res.status === 429) {
      if (sleepFn) {
        sleepFn(parseRetryAfterSec(res, pollIntervalMs / 1000));
        continue;
      }
    } else if (res.status >= 400 && res.status < 500) {
      pollErrorTotal.add(1, tags);
      pollCompletionRate.add(false, tags);
      return {
        completed: false,
        timedOut: false,
        error: true,
        status: res.status,
        attempts,
        wallMs: Date.now() - startedAtMs,
        body: lastBody,
      };
    }

    if (sleepFn) {
      sleepFn(pollIntervalMs / 1000);
    }
  }

  pollTimeoutTotal.add(1, tags);
  pollCompletionRate.add(false, tags);
  return {
    completed: false,
    timedOut: true,
    error: false,
    attempts,
    wallMs: Date.now() - startedAtMs,
    body: lastBody,
  };
}
