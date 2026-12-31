function fmtMs(value) {
  if (value === undefined || value === null || Number.isNaN(value)) {
    return 'n/a';
  }
  return `${Number(value).toFixed(2)}`;
}

function fmtPct(value) {
  if (value === undefined || value === null || Number.isNaN(value)) {
    return 'n/a';
  }
  return `${(Number(value) * 100).toFixed(2)}%`;
}

function padRight(text, width) {
  const s = String(text);
  return s.length >= width ? s : s + ' '.repeat(width - s.length);
}

function padLeft(text, width) {
  const s = String(text);
  return s.length >= width ? s : ' '.repeat(width - s.length) + s;
}

function getMetric(metrics, name) {
  return metrics && metrics[name] ? metrics[name] : null;
}

function getCount(metrics, name) {
  const m = getMetric(metrics, name);
  if (!m || !m.values || m.values.count === undefined) {
    return null;
  }
  return m.values.count;
}

function getRate(metrics, name) {
  const m = getMetric(metrics, name);
  if (!m || !m.values || m.values.rate === undefined) {
    return null;
  }
  return m.values.rate;
}

function collectThresholds(metrics) {
  const results = {};
  if (!metrics) {
    return results;
  }
  for (const [metricName, metricObj] of Object.entries(metrics)) {
    if (!metricObj || !metricObj.thresholds) {
      continue;
    }
    for (const [expr, outcome] of Object.entries(metricObj.thresholds)) {
      results[`${metricName} :: ${expr}`] = Boolean(outcome && outcome.ok);
    }
  }
  return results;
}

function collectChecks(group, prefix, out) {
  if (!group) {
    return out;
  }
  const path = prefix ? `${prefix} > ${group.name}` : group.name;
  if (Array.isArray(group.checks)) {
    for (const chk of group.checks) {
      out.push({
        group: path || 'root',
        name: chk.name,
        passes: chk.passes,
        fails: chk.fails,
      });
    }
  }
  if (Array.isArray(group.groups)) {
    for (const child of group.groups) {
      collectChecks(child, path, out);
    }
  }
  return out;
}

function buildTextTable(payload) {
  const metrics = payload.metrics || {};
  const meta = payload.metadata || {};
  const lines = [];

  lines.push('');
  lines.push('==============================================================================');
  lines.push(`ForgeRun k6 Load Test Summary :: ${meta.scenario || 'unknown'}`);
  lines.push('==============================================================================');
  lines.push(`Base URL         : ${meta.base_url || 'n/a'}`);
  lines.push(`Generated At     : ${payload.generated_at}`);
  lines.push(`Test Duration ms : ${fmtMs(payload.test_run_duration_ms)}`);
  lines.push(`Problem Slug     : ${meta.problem_slug || 'n/a'}`);
  lines.push(`Poll Results     : ${meta.poll_results}`);
  lines.push(`Register Users   : ${meta.register_users} (count=${meta.register_user_count})`);
  lines.push(`Summary JSON     : ${meta.summary_path || 'n/a'}`);
  if (meta.external_fault_note) {
    lines.push(`Operator Note    : ${meta.external_fault_note}`);
  }

  lines.push('');
  lines.push('--- Submission HTTP Outcomes ---');
  lines.push(`  201 Created      : ${getCount(metrics, 'forgerun_submit_201_created_total') ?? 0}`);
  lines.push(`  200 Duplicate    : ${getCount(metrics, 'forgerun_submit_200_duplicate_total') ?? 0}`);
  lines.push(`  429 Rate Limited : ${getCount(metrics, 'forgerun_submit_429_rate_limited_total') ?? 0}`);
  lines.push(`  Unexpected Error : ${getCount(metrics, 'forgerun_submit_error_total') ?? 0}`);
  lines.push(`  Success Rate     : ${fmtPct(getRate(metrics, 'forgerun_submit_success_rate'))} (201 + 200)`);
  lines.push(`  429 Rate         : ${fmtPct(getRate(metrics, 'forgerun_submit_429_rate'))}`);
  lines.push(`  Error Rate       : ${fmtPct(getRate(metrics, 'forgerun_submit_unexpected_error_rate'))}`);

  if (getMetric(metrics, 'forgerun_duplicate_id_match_rate')) {
    lines.push('');
    lines.push('--- Duplicate Idempotency ---');
    lines.push(`  ID Match Rate    : ${fmtPct(getRate(metrics, 'forgerun_duplicate_id_match_rate'))}`);
    lines.push(`  Logical Errors   : ${getCount(metrics, 'forgerun_duplicate_logical_error_total') ?? 0}`);
  }

  if (getMetric(metrics, 'forgerun_poll_completion_rate')) {
    lines.push('');
    lines.push('--- End-to-End Polling & Verdicts ---');
    lines.push(`  Completed        : ${getCount(metrics, 'forgerun_poll_completed_total') ?? 0}`);
    lines.push(`  Timed Out        : ${getCount(metrics, 'forgerun_poll_timeout_total') ?? 0}`);
    lines.push(`  Poll Errors      : ${getCount(metrics, 'forgerun_poll_error_total') ?? 0}`);
    lines.push(`  Completion Rate  : ${fmtPct(getRate(metrics, 'forgerun_poll_completion_rate'))}`);
    lines.push(`  Verdict ACCEPTED : ${getCount(metrics, 'forgerun_verdict_accepted_total') ?? 0}`);
    lines.push(`  Other Verdicts   : ${getCount(metrics, 'forgerun_verdict_non_accepted_total') ?? 0}`);
    lines.push(`  Infra Failures   : ${getCount(metrics, 'forgerun_verdict_infra_failure_total') ?? 0}`);
    lines.push(`  Retries Observed : ${getCount(metrics, 'forgerun_retry_observed_total') ?? 0}`);
  }

  const trendRows = [
    ['http_submit_ms', 'forgerun_http_submit_ms'],
    ['queue_wait_ms', 'forgerun_queue_wait_ms'],
    ['startup_ms', 'forgerun_startup_ms'],
    ['execution_ms', 'forgerun_execution_ms'],
    ['run_wall_ms', 'forgerun_run_wall_ms'],
    ['total_e2e_ms', 'forgerun_total_e2e_ms'],
    ['poll_wall_ms', 'forgerun_poll_wall_ms'],
    ['fast_queue_wait_ms', 'forgerun_fast_queue_wait_ms'],
    ['slow_queue_wait_ms', 'forgerun_slow_queue_wait_ms'],
    ['fast_e2e_ms', 'forgerun_fast_e2e_ms'],
    ['slow_e2e_ms', 'forgerun_slow_e2e_ms'],
  ];

  const presentTrends = trendRows.filter(([, metricName]) => getMetric(metrics, metricName) !== null);
  if (presentTrends.length > 0) {
    lines.push('');
    lines.push('--- Latency Breakdown (ms) ---');
    lines.push(
      `  ${padRight('Metric', 20)} ${padLeft('avg', 10)} ${padLeft('p50', 10)} ${padLeft('p95', 10)} ${padLeft('p99', 10)} ${padLeft('max', 10)}`
    );
    lines.push(`  ${'-'.repeat(74)}`);
    for (const [label, metricName] of presentTrends) {
      const vals = getMetric(metrics, metricName).values || {};
      lines.push(
        `  ${padRight(label, 20)} ${padLeft(fmtMs(vals.avg), 10)} ${padLeft(fmtMs(vals.med), 10)} ${padLeft(fmtMs(vals['p(95)']), 10)} ${padLeft(fmtMs(vals['p(99)']), 10)} ${padLeft(fmtMs(vals.max), 10)}`
      );
    }
  }

  const thresholdEntries = Object.entries(payload.thresholds || {});
  if (thresholdEntries.length > 0) {
    lines.push('');
    lines.push('--- Thresholds ---');
    for (const [label, passed] of thresholdEntries) {
      lines.push(`  [${passed ? 'PASS' : 'FAIL'}] ${label}`);
    }
  }

  if (Array.isArray(payload.checks) && payload.checks.length > 0) {
    lines.push('');
    lines.push('--- Checks ---');
    for (const chk of payload.checks) {
      lines.push(`  ${padRight(chk.name, 42)} pass=${chk.passes} fail=${chk.fails}`);
    }
  }

  lines.push('==============================================================================');
  lines.push('');
  return lines.join('\n');
}

export function buildSummaryOutputs(data, meta) {
  const metrics = (data && data.metrics) || {};
  const payload = {
    schema_version: '1.0',
    generated_at: new Date().toISOString(),
    test_run_duration_ms: data && data.state ? data.state.testRunDurationMs : null,
    metadata: meta,
    thresholds: collectThresholds(metrics),
    checks: collectChecks(data ? data.root_group : null, '', []),
    metrics,
  };

  const outputs = {
    stdout: buildTextTable(payload),
  };
  if (meta && meta.summary_path) {
    outputs[meta.summary_path] = `${JSON.stringify(payload, null, 2)}\n`;
  }
  return outputs;
}
