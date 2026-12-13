// Tests the report and nightly scripts inside .github/workflows/agent-evals.yaml
// (the "BEGIN/END agent-evals <name>" blocks) as committed, with the workflow's
// own threshold and profile lists, fixture artifacts and a fake GitHub API.
//
// Usage: make agent-evals-test
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { fileURLToPath } from 'node:url';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..');
const WORKFLOW = fs.readFileSync(path.join(ROOT, '.github/workflows/agent-evals.yaml'), 'utf8');
const AsyncFunction = Object.getPrototypeOf(async () => {}).constructor;

function script(name) {
  const lines = WORKFLOW.split('\n');
  const begin = lines.findIndex((l) => l.includes(`// BEGIN agent-evals ${name}`));
  const end = lines.findIndex((l) => l.includes(`// END agent-evals ${name}`));
  assert.ok(begin >= 0 && end > begin, `no ${name} block in the workflow`);
  return lines.slice(begin, end + 1).join('\n');
}

// A quoted workflow-level env value, or undefined.
const setting = (name) => WORKFLOW.match(new RegExp(`^  ${name}: (["'])(.*)\\1$`, 'm'))?.[2];

const THRESHOLD = setting('EVAL_THRESHOLD');
const PROFILES = JSON.parse(setting('EVAL_PROFILES'));
const REPORT_ONLY = setting('REPORT_ONLY_PROFILES');
const BEDROCK = 'kei-bedrock-qwen3-coder';
const GATING = ['kei-gemini-flash', 'kei-glm-5.3-flash', 'kei-qwen3.8-27b'];
// Workers AI profiles: report-only until they pass in CI.
const CLOUDFLARE = ['kei-cf-glm-5.3', 'kei-cf-qwen3.8-27b'];

async function run(name, env, { github, payload = {} }) {
  const calls = { failed: null, outputs: {} };
  const core = {
    info() {},
    setFailed: (msg) => { calls.failed = msg; },
    setOutput: (k, v) => { calls.outputs[k] = v; },
    summary: { addRaw() { return this; }, async write() {} },
  };
  const context = { repo: { owner: 'o', repo: 'r' }, sha: 'deadbeefcafe', ref: 'refs/heads/main',
    runId: 7, serverUrl: 'https://github.com', payload };
  const saved = { ...process.env };
  for (const [k, v] of Object.entries(env)) {
    if (v === undefined) delete process.env[k];
    else process.env[k] = v;
  }
  try {
    await new AsyncFunction('github', 'context', 'core', 'require', script(name))(
      github, context, core, createRequire(import.meta.url));
  } finally {
    process.env = saved;
  }
  return calls;
}

// results[profile] = { status, passed } (10 runs of one suite); null uploads
// nothing. Profiles not named score 10/10.
async function report(results = {}, env = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-evals-'));
  const comments = [];
  try {
    for (const profile of PROFILES) {
      const r = results[profile] === undefined ? { status: 'ok', passed: 10 } : results[profile];
      if (!r) continue;
      const out = path.join(dir, `agent-evals-agent-${profile}-shard-1`);
      fs.mkdirSync(out, { recursive: true });
      fs.writeFileSync(path.join(out, 'status.json'), JSON.stringify({ status: r.status, message: r.message }));
      if (r.raw || r.passed !== undefined) {
        fs.writeFileSync(path.join(out, 'benchmark.json'), r.raw ?? JSON.stringify({
          schema: 'haikei.eval-benchmark.v1',
          results: [{ suite: 'tools', passed: r.passed, total: 10, errors: 0, cases: [] }] }));
      }
    }
    const calls = await run('report', {
      RESULTS_DIR: dir, EVAL_KIND: 'agent', EVAL_REPEATS: '1', EVAL_THRESHOLD: THRESHOLD,
      PROFILES: JSON.stringify(PROFILES), REPORT_ONLY_PROFILES: REPORT_ONLY, SAME_REPO: 'true',
      SCOPE_RESULT: 'success', SCOPE_MODE: 'changed', SCOPE_SUITES: 'evals/suites/tools.json',
      SCOPE_REASON: '', SCOPE_SHARDS: '1', ...env,
    }, {
      payload: { pull_request: { number: 1, head: { sha: 'abc1234def' } } },
      github: { paginate: async () => [],
        rest: { issues: { createComment: async ({ body }) => comments.push(body) } } },
    });
    assert.equal(comments.length, 1);
    return { ...calls, body: comments[0] };
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
}

test('the gate is 0.90, and only Bedrock and the Workers AI profiles are report-only', () => {
  assert.equal(THRESHOLD, '0.90');
  assert.deepEqual(JSON.parse(REPORT_ONLY ?? '[]'), [BEDROCK, ...CLOUDFLARE]);
  assert.deepEqual(PROFILES.filter((p) => p !== BEDROCK && !CLOUDFLARE.includes(p)).sort(), GATING);
});

test('the eval job accepts the threshold', () => {
  const check = WORKFLOW.split('\n').find((l) => l.includes('[[ "$EVAL_THRESHOLD" =~'));
  const accepts = (value) => {
    try {
      execFileSync('bash', ['-c', `fail() { exit 1; }\n${check}`], { env: { ...process.env, EVAL_THRESHOLD: value } });
      return true;
    } catch {
      return false;
    }
  };
  assert.equal(accepts(THRESHOLD), true);
  assert.equal(accepts('90'), false);
});

for (const profile of GATING) {
  test(`${profile} passes at exactly 90% and fails below it`, async () => {
    const at = await report({ [profile]: { status: 'ok', passed: 9 } });
    assert.equal(at.failed, null);
    assert.match(at.body, /Threshold 90\.0%/);
    assert.match(at.body, /✅ 90\.0% \(9\/10 runs\)/);

    const below = await report({ [profile]: { status: 'below', passed: 8 } });
    assert.ok(below.failed?.includes(`\`tools\` is below 90.0% on \`${profile}\``), below.failed);
    assert.equal(below.outputs.passed, 'false');
    assert.match(below.body, /❌ 80\.0%/);
  });
}

test('a report-only profile below the threshold passes and is shown as informational', async () => {
  const { failed, outputs, body } = await report({ [BEDROCK]: { status: 'below', passed: 5 } });
  assert.equal(failed, null);
  assert.equal(outputs.passed, 'true');
  assert.match(body, /Agent evals \(agent\): passed/);
  assert.ok(body.includes(`\`${BEDROCK}\` (informational)`), body);
  assert.match(body, /ℹ️ 50\.0% \(5\/10 runs\)/);
  assert.match(body, /\*\*Informational[^\n]*\n- `tools` is below 90\.0% on `kei-bedrock-qwen3-coder`/);
  assert.doesNotMatch(body, /❌|\*\*Failing:\*\*/);
});

for (const [what, result] of Object.entries({
  errored: { status: 'error', message: 'the runner exited 3' },
  unreachable: { status: 'unreachable' },
  incomplete: { status: 'incomplete' },
  'without an artifact': null,
  'with an unreadable benchmark': { status: 'ok', raw: '{' },
})) {
  test(`a shard ${what} fails a gating profile but not a report-only one`, async () => {
    const informational = await report({ [BEDROCK]: result });
    assert.equal(informational.failed, null);
    assert.match(informational.body, /\*\*Informational[^\n]*\n- [^\n]*kei-bedrock-qwen3-coder/);

    const gating = await report({ 'kei-gemini-flash': result });
    assert.match(gating.failed, /kei-gemini-flash/);
  });
}

test('only the gating profile is listed as failing when both are below', async () => {
  const { failed, body } = await report({
    [BEDROCK]: { status: 'below', passed: 1 }, 'kei-glm-5.3-flash': { status: 'below', passed: 8 } });
  assert.match(failed, /kei-glm-5\.3-flash/);
  assert.doesNotMatch(failed, /bedrock/);
  assert.match(body, /\*\*Failing:\*\*\n- [^\n]*kei-glm-5\.3-flash/);
  assert.match(body, /\*\*Informational[^\n]*\n- [^\n]*kei-bedrock-qwen3-coder/);
});

test('an empty, unset or misspelled report-only list gates every profile', async () => {
  for (const list of ['[]', undefined, '["kei-bedrock"]']) {
    const { failed } = await report({ [BEDROCK]: { status: 'below', passed: 5 } }, { REPORT_ONLY_PROFILES: list });
    assert.match(failed ?? '', /kei-bedrock-qwen3-coder/);
  }
});

test('a malformed report-only list, or one that leaves nothing gating, fails', async () => {
  assert.match((await report({}, { REPORT_ONLY_PROFILES: '[' })).failed ?? '', /report error/);
  assert.match((await report({}, { REPORT_ONLY_PROFILES: JSON.stringify(PROFILES) })).failed ?? '', /no gating profile/);
});

async function nightly(passed, issues) {
  const writes = [];
  await run('nightly', { EVAL_THRESHOLD: THRESHOLD, NIGHTLY_PASSED: String(passed), NIGHTLY_BODY: 'the report' }, {
    github: { paginate: async () => issues, rest: { issues: {
      create: async (a) => { writes.push(['create', a]); return { data: { number: 9 } }; },
      update: async (a) => { writes.push(['update', a]); },
      createComment: async (a) => { writes.push(['comment', a]); },
    } } },
  });
  return writes;
}

test('a failing sweep opens an issue that names the threshold', async () => {
  const [[call, args], ...rest] = await nightly(false, [{ number: 3, title: 'Something else' }]);
  assert.equal(call, 'create');
  assert.equal(args.title, 'Nightly agent evals below 90%');
  assert.match(args.body, /below 90% on a gating model/);
  assert.equal(rest.length, 0);
});

test('the issue opened under an earlier threshold is reused and closed', async () => {
  const old = [{ number: 4, title: 'Nightly agent evals below 95%' }];
  const [[call, args]] = await nightly(false, old);
  assert.deepEqual([call, args.issue_number, args.title], ['update', 4, 'Nightly agent evals below 90%']);

  const [[, comment], [, close]] = await nightly(true, old);
  assert.match(comment.body, /at or above 90% on every gating model/);
  assert.deepEqual([close.issue_number, close.state], [4, 'closed']);
});

// A serial profile (EVAL_SERIAL_PROFILES) runs every selected suite in one job,
// at all repeats, so its requests never overlap across shards.
const SERIAL = JSON.parse(setting('EVAL_SERIAL_PROFILES') ?? '[]');

test('the Workers AI GLM profile runs serially, one eval at a time', () => {
  assert.deepEqual(SERIAL, ['kei-cf-glm-5.3']);
  const profiles = fs.readFileSync(path.join(ROOT, 'evals/model-profiles.yaml'), 'utf8');
  const block = profiles.split(/\n(?=  [a-z0-9][a-z0-9._-]*:\n)/).find((b) => b.startsWith('  kei-cf-glm-5.3:'));
  assert.match(block ?? '', /\n    concurrency: 1\n/);
});

test('the nightly gives a serial profile one shard with every suite at all repeats', async () => {
  const { failed, outputs } = await run('scope', {
    EVAL_KIND: 'agent', REPO_DIR: ROOT, EVENT_NAME: 'schedule', TUNING: 'false',
    EVAL_SUITES: 'evals/suites/*.json', EVAL_REPEATS: '3', EVAL_SHARD_RUNS: '30',
    EVAL_PROFILES: JSON.stringify(PROFILES), EVAL_SERIAL_PROFILES: JSON.stringify(SERIAL),
    CF_EVAL_RUNNER: 'cf-runner',
  }, {});
  assert.equal(failed, null);
  const include = JSON.parse(outputs.matrix).include;
  const shards = Number(outputs.shards);
  assert.ok(shards > 1, `expected several shards, got ${shards}`);
  const suites = outputs.suites.split(' ').sort().join(' ');
  for (const profile of PROFILES) {
    const jobs = include.filter((j) => j.profile === profile);
    if (SERIAL.includes(profile)) {
      assert.deepEqual(jobs.map((j) => [j.shard, j.shards, j.repeats, j.suites]), [[1, 1, 3, suites]]);
    } else {
      assert.equal(jobs.length, shards);
      assert.ok(jobs.every((j) => j.shards === shards));
    }
  }
  assert.deepEqual(JSON.parse(outputs.profile_shards),
    Object.fromEntries(PROFILES.map((p) => [p, SERIAL.includes(p) ? 1 : shards])));
});

test('the report expects one shard from a serial profile', async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-evals-'));
  const comments = [];
  const counts = Object.fromEntries(PROFILES.map((p) => [p, p === 'kei-gemini-flash' ? 1 : 2]));
  try {
    for (const profile of PROFILES) {
      for (let k = 1; k <= counts[profile]; k++) {
        const out = path.join(dir, `agent-evals-agent-${profile}-shard-${k}`);
        fs.mkdirSync(out, { recursive: true });
        fs.writeFileSync(path.join(out, 'status.json'), JSON.stringify({ status: 'ok' }));
        // One shard holds every suite; two shards hold one suite each.
        const suites = counts[profile] === 1 ? ['tools-1', 'tools-2'] : [`tools-${k}`];
        fs.writeFileSync(path.join(out, 'benchmark.json'), JSON.stringify({ schema: 'haikei.eval-benchmark.v1',
          results: suites.map((suite) => ({ suite, passed: 10, total: 10, errors: 0, cases: [] })) }));
      }
    }
    const env = {
      RESULTS_DIR: dir, EVAL_KIND: 'agent', EVAL_REPEATS: '1', EVAL_THRESHOLD: THRESHOLD,
      PROFILES: JSON.stringify(PROFILES), REPORT_ONLY_PROFILES: REPORT_ONLY, SAME_REPO: 'true',
      SCOPE_RESULT: 'success', SCOPE_MODE: 'all', SCOPE_SUITES: 'evals/suites/tools.json',
      SCOPE_REASON: '', SCOPE_SHARDS: '2',
    };
    const github = { paginate: async () => [],
      rest: { issues: { createComment: async ({ body }) => comments.push(body) } } };
    const payload = { pull_request: { number: 1, head: { sha: 'abc1234def' } } };
    const without = await run('report', env, { github, payload });
    assert.match(without.failed ?? '', /kei-gemini-flash/);
    const withMap = await run('report', { ...env, SCOPE_PROFILE_SHARDS: JSON.stringify(counts) }, { github, payload });
    assert.equal(withMap.failed, null);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// On a runner without its own AWS identity (the Cloudflare pool), the eval
// runner reads the Workers AI model key by reference with the role session
// that the kei-cf-* job assumed; no other profile gets it.
test('the run step reads kei-cf model keys with the assumed role session', () => {
  const start = WORKFLOW.indexOf('      - name: Run agent suites');
  const end = WORKFLOW.indexOf('\n      - name: ', start + 10);
  assert.ok(start > 0 && end > start, 'no Run agent suites step');
  const step = WORKFLOW.slice(start, end);
  for (const [name, output] of [['CF_AWS_ACCESS_KEY_ID', 'aws-access-key-id'],
    ['CF_AWS_SECRET_ACCESS_KEY', 'aws-secret-access-key'], ['CF_AWS_SESSION_TOKEN', 'aws-session-token']]) {
    assert.ok(step.includes(`${name}: \${{ steps.cf-aws.outputs.${output} }}`), name);
  }
  const guard = step.indexOf('if [[ "$PROFILE" == kei-cf-* && -n "${CF_AWS_ACCESS_KEY_ID:-}" ]]; then');
  assert.ok(guard > 0, 'the session is exported only for kei-cf-* profiles');
  assert.ok(step.indexOf('export AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN', guard) > guard);
});
