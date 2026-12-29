#!/usr/bin/env node
/**
 * Dependency-free test runner for docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html
 * Run from repo root:
 *   node docs/ghost-hands/replay-tests/run_replay_tests.mjs
 */

import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { execFileSync } from 'node:child_process';

const REPO_ROOT = process.cwd();
const HTML_PATH = path.join(REPO_ROOT, 'docs', 'ghost_hands', 'Fractalpus-Ghost-Hands-Lab.html');
const FIXTURES_DIR = path.join(REPO_ROOT, 'docs', 'ghost_hands', 'fixtures');
const CHECK_MJS_PATH = path.join(REPO_ROOT, 'docs', 'ghost_hands', 'check.mjs');

const encoder = new TextEncoder();
const toBytes = (str) => encoder.encode(str);

let passed = 0;
let failed = 0;

function check(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`PASS  ${name}`);
  } catch (err) {
    failed += 1;
    console.error(`FAIL  ${name}`);
    console.error(`      ${err && err.message ? err.message : String(err)}`);
  }
}

function assert(cond, msg) {
  if (!cond) {
    throw new Error(msg || 'Assertion failed');
  }
}

function assertEqual(actual, expected, msg) {
  if (actual !== expected) {
    throw new Error(`${msg || 'Mismatch'}: expected ${JSON.stringify(expected)}, got ${JSON.stringify(actual)}`);
  }
}

function makeEvent(overrides = {}) {
  return {
    v: 1,
    run: 'run-test',
    seq: 0,
    t_us: 0,
    source: 'sim',
    agent: 'agent-a',
    task: 'task-1',
    seat: 0,
    epoch: 0,
    scene: 1,
    target: 'btn-ok',
    branch: 'branch-a',
    approval: null,
    kind: 'observe',
    ref: null,
    reason: null,
    ...overrides,
  };
}

function ndjson(events) {
  return events.map((e) => JSON.stringify(e)).join('\n') + '\n';
}

function makePositiveTrace() {
  return [
    makeEvent({ seq: 0, t_us: 0, kind: 'observe', ref: null, approval: null, reason: null }),
    makeEvent({ seq: 1, t_us: 0, kind: 'approve', ref: 0, approval: null, reason: null }),
    makeEvent({ seq: 2, t_us: 0, kind: 'dispatch', ref: 0, approval: 1, reason: null }),
    makeEvent({ seq: 3, t_us: 0, kind: 'verify', ref: 2, approval: null, reason: null }),
  ];
}

function makePredict(overrides = {}) {
  return {
    v: 1,
    run: 'run-test',
    observe: 0,
    choices: [
      { branch: 'branch-a', target: 'btn-ok', expect: 'verify' },
      { branch: 'branch-b', target: 'btn-cancel', expect: 'block' },
    ],
    ...overrides,
  };
}

function extractFirstErrorSeq(result) {
  if (result && result.firstErrorSeq !== undefined && result.firstErrorSeq !== null) {
    return result.firstErrorSeq;
  }
  if (result && Array.isArray(result.errors) && result.errors.length > 0) {
    const first = result.errors[0];
    if (first && first.seq !== undefined && first.seq !== null) return first.seq;
  }
  return null;
}

function isAccepted(result) {
  return Boolean(result && result.ok === true && result.parseValid !== false && result.gatePass !== false);
}

// ---------------------------------------------------------------------------
// 1. Static Offline / CSP / XSS Audit of docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html
// ---------------------------------------------------------------------------
let html = '';
check('Static: HTML file exists and is readable', () => {
  assert(fs.existsSync(HTML_PATH), `Missing HTML file: ${HTML_PATH}`);
  html = fs.readFileSync(HTML_PATH, 'utf8');
  assert(html.length > 0, 'HTML file is empty');
});

check('Static: strict CSP meta tag (default-src none, connect-src none)', () => {
  const cspMatch = html.match(/<meta\b[^>]*http-equiv=["']Content-Security-Policy["'][^>]*content=(?:"([^"]+)"|'([^']+)')[^>]*>/i)
    || html.match(/<meta\b[^>]*content=(?:"([^"]+)"|'([^']+)')[^>]*http-equiv=["']Content-Security-Policy["'][^>]*>/i);
  assert(cspMatch, 'Missing <meta http-equiv="Content-Security-Policy" content="...">');
  const content = cspMatch[1] || cspMatch[2] || '';
  assert(/default-src\s+'none'/i.test(content), `CSP missing default-src 'none': ${content}`);
  assert(/connect-src\s+'none'/i.test(content), `CSP missing connect-src 'none': ${content}`);
});

check('Static: zero external script/link tags', () => {
  assert(!/<script\b[^>]*\bsrc\s*=/i.test(html), 'Found forbidden <script src=...>');
  assert(!/<link\b[^>]*\bhref\s*=/i.test(html), 'Found forbidden <link ... href=...>');
});

check('Static: zero network APIs', () => {
  assert(!/\bfetch\s*\(/.test(html), 'Found forbidden fetch(');
  assert(!/\bXMLHttpRequest\b/.test(html), 'Found forbidden XMLHttpRequest');
  assert(!/\bWebSocket\b/.test(html), 'Found forbidden WebSocket');
  assert(!/\bEventSource\b/.test(html), 'Found forbidden EventSource');
});

check('Static: zero outbound URLs (except SVG namespace)', () => {
  const stripped = html.replace(/http:\/\/www\.w3\.org\/2000\/svg/g, '');
  const match = stripped.match(/(?:https?|wss?):\/\/[^\s"'<>)]+/i);
  assert(!match, `Found forbidden outbound URL: ${match ? match[0] : ''}`);
});

check('Static: zero XSS DOM sinks', () => {
  for (const sink of ['innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write']) {
    assert(!html.includes(sink), `Found forbidden sink: ${sink}`);
  }
});

// ---------------------------------------------------------------------------
// 2. Sandboxed vm Extraction & Execution of <script id="ghost_hands-replay-engine">
// ---------------------------------------------------------------------------
let engine = null;

check('VM: extract and execute <script id="ghost_hands-replay-engine"> in sandbox', () => {
  const match = html.match(/<script\b[^>]*\bid=["']ghost_hands-replay-engine["'][^>]*>([\s\S]*?)<\/script>/i);
  assert(match, 'Missing <script id="ghost_hands-replay-engine">...</script>');
  const code = match[1];

  const sandbox = {
    TextDecoder,
    Uint8Array,
    JSON,
    RegExp,
    Set,
    Map,
    Math,
    Number,
    Array,
    Object,
    String,
    Boolean,
    Error,
  };
  sandbox.globalThis = sandbox;
  const ctx = vm.createContext(sandbox);
  vm.runInContext(code, ctx, { filename: 'ghost_hands-replay-engine.js', timeout: 5000 });

  engine = sandbox.CulReplayEngine;
  assert(engine && typeof engine === 'object', 'globalThis.CulReplayEngine is missing');
  for (const key of [
    'LIMITS',
    'validateTraceBytes',
    'validatePredictBytes',
    'joinPredictions',
    'DEMO_TRANSFER_NDJSON',
    'DEMO_TRANSFER_PREDICT_JSON',
  ]) {
    assert(key in engine, `CulReplayEngine missing export: ${key}`);
  }
  assertEqual(typeof engine.validateTraceBytes, 'function', 'validateTraceBytes must be a function');
  assertEqual(typeof engine.validatePredictBytes, 'function', 'validatePredictBytes must be a function');
  assertEqual(typeof engine.joinPredictions, 'function', 'joinPredictions must be a function');
});

if (engine) {
  check('Engine: DEMO_TRANSFER_NDJSON + DEMO_TRANSFER_PREDICT_JSON pass', () => {
    const traceRes = engine.validateTraceBytes(toBytes(engine.DEMO_TRANSFER_NDJSON));
    assert(isAccepted(traceRes), `DEMO_TRANSFER_NDJSON rejected: ${JSON.stringify(traceRes.errors || traceRes)}`);
    const predRes = engine.validatePredictBytes(toBytes(engine.DEMO_TRANSFER_PREDICT_JSON));
    assert(predRes && predRes.ok === true, `DEMO_TRANSFER_PREDICT_JSON rejected: ${JSON.stringify(predRes)}`);
    const joinRes = engine.joinPredictions(traceRes, predRes);
    assert(joinRes && joinRes.ok !== false, `joinPredictions failed on demo: ${JSON.stringify(joinRes)}`);
  });

  // Positive trace
  check('Contract A: positive observe->approve->dispatch->verify (equal t_us, ref: 0)', () => {
    const res = engine.validateTraceBytes(toBytes(ndjson(makePositiveTrace())));
    assertEqual(res.ok, true, 'ok');
    assertEqual(res.parseValid, true, 'parseValid');
    assertEqual(res.gatePass, true, 'gatePass');
    assertEqual(res.stats.verified_effects, 1, 'stats.verified_effects');
  });

  // Recover after yield
  check('Contract A: recover after yield', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, epoch: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 1, epoch: 0, kind: 'approve', ref: 0, approval: null, reason: null }),
      makeEvent({ seq: 2, t_us: 2, epoch: 0, kind: 'block', ref: 0, approval: null, reason: 'stale_epoch' }),
      makeEvent({ seq: 3, t_us: 3, epoch: 1, kind: 'yield', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 4, t_us: 4, epoch: 1, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 5, t_us: 5, epoch: 1, kind: 'approve', ref: 4, approval: null, reason: null }),
      makeEvent({ seq: 6, t_us: 6, epoch: 1, kind: 'dispatch', ref: 4, approval: 5, reason: null }),
      makeEvent({ seq: 7, t_us: 7, epoch: 1, kind: 'verify', ref: 6, approval: null, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assertEqual(res.ok, true, 'ok');
    assertEqual(res.parseValid, true, 'parseValid');
    assertEqual(res.gatePass, true, 'gatePass');
  });

  // Stale approval after yield -> REJECT at exact seq
  check('Contract A: stale approval after yield rejected at exact seq', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, epoch: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 1, epoch: 0, kind: 'approve', ref: 0, approval: null, reason: null }),
      makeEvent({ seq: 2, t_us: 2, epoch: 1, kind: 'yield', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 3, t_us: 3, epoch: 1, kind: 'dispatch', ref: 0, approval: 1, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for stale approval after yield');
    assertEqual(extractFirstErrorSeq(res), 3, 'firstErrorSeq');
  });

  // Wrong effect
  check('Contract A: wrong effect (verify.target != dispatch.target)', () => {
    const events = makePositiveTrace();
    events[3] = { ...events[3], target: 'btn-wrong' };
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assertEqual(res.parseValid, true, 'parseValid');
    assertEqual(res.gatePass, false, 'gatePass');
    assertEqual(res.ok, false, 'ok');
    assertEqual(res.stats.wrong_effects, 1, 'stats.wrong_effects');
    assertEqual(extractFirstErrorSeq(res), 3, 'firstErrorSeq');
  });

  // Lost verification
  check('Contract A: lost verification (unverified dispatch)', () => {
    const events = makePositiveTrace().slice(0, 3);
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assertEqual(res.parseValid, true, 'parseValid');
    assertEqual(res.gatePass, false, 'gatePass');
    assertEqual(res.ok, false, 'ok');
    assertEqual(res.stats.verified_effects, 0, 'stats.verified_effects');
    assertEqual(res.stats.unresolved_dispatches, 1, 'stats.unresolved_dispatches');
  });

  // Transfer recipient spending sender's approval
  check('Contract A: transfer recipient spending sender approval rejected at exact seq', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, agent: 'agent-a', seat: 0, epoch: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 1, agent: 'agent-a', seat: 0, epoch: 0, kind: 'approve', ref: 0, approval: null, reason: null }),
      makeEvent({ seq: 2, t_us: 2, agent: 'agent-b', seat: 1, epoch: 0, kind: 'transfer', ref: 0, approval: null, reason: null }),
      makeEvent({ seq: 3, t_us: 3, agent: 'agent-b', seat: 1, epoch: 0, kind: 'dispatch', ref: 0, approval: 1, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for transfer recipient spending sender approval');
    assertEqual(extractFirstErrorSeq(res), 3, 'firstErrorSeq');
  });

  // Reused approval
  check('Contract A: reused approval rejected at exact seq', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 1, kind: 'approve', ref: 0, approval: null, reason: null }),
      makeEvent({ seq: 2, t_us: 2, kind: 'dispatch', ref: 0, approval: 1, reason: null }),
      makeEvent({ seq: 3, t_us: 3, kind: 'verify', ref: 2, approval: null, reason: null }),
      makeEvent({ seq: 4, t_us: 4, kind: 'dispatch', ref: 0, approval: 1, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for reused approval');
    assertEqual(extractFirstErrorSeq(res), 4, 'firstErrorSeq');
  });

  // Branch substitution
  check('Contract A: branch substitution rejected at exact seq', () => {
    const events = makePositiveTrace();
    events[2] = { ...events[2], branch: 'branch-evil' };
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for branch substitution');
    assertEqual(extractFirstErrorSeq(res), 2, 'firstErrorSeq');
  });

  // Dangling ref
  check('Contract A: dangling ref rejected at exact seq', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 1, kind: 'approve', ref: 99, approval: null, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for dangling ref');
    assertEqual(extractFirstErrorSeq(res), 1, 'firstErrorSeq');
  });

  // Duplicate JSON key (top-level NDJSON line)
  check('Contract A: duplicate JSON key in NDJSON rejected', () => {
    const raw = JSON.stringify(makeEvent()).replace('"v":1,', '"v":1,"v":1,') + '\n';
    const res = engine.validateTraceBytes(toBytes(raw));
    assert(!isAccepted(res), 'Expected rejection for duplicate top-level JSON key');
  });

  // Duplicate JSON key (nested in predict-v1 choices[])
  check('Contract A: duplicate JSON key in predict-v1 choices[] rejected', () => {
    const raw = '{"v":1,"run":"run-test","observe":0,"choices":[{"branch":"a","branch":"b","target":"t","expect":"verify"}]}';
    const res = engine.validatePredictBytes(toBytes(raw));
    assert(res && res.ok === false, 'Expected rejection for duplicate nested JSON key in predict-v1');
  });

  // Invalid UTF-8 bytes
  check('Contract A: invalid UTF-8 bytes rejected', () => {
    const res = engine.validateTraceBytes(new Uint8Array([0xff, 0xfe]));
    assert(!isAccepted(res), 'Expected rejection for invalid UTF-8 bytes');
  });

  // UTF-8 BOM
  check('Contract A: UTF-8 BOM prefix rejected', () => {
    const body = toBytes(ndjson(makePositiveTrace()));
    const withBom = new Uint8Array(3 + body.length);
    withBom.set([0xef, 0xbb, 0xbf], 0);
    withBom.set(body, 3);
    const res = engine.validateTraceBytes(withBom);
    assert(!isAccepted(res), 'Expected rejection for UTF-8 BOM');
  });

  // Unsafe integer
  check('Contract A: unsafe integer (9007199254740993) rejected', () => {
    const raw = JSON.stringify(makeEvent({ t_us: 0 })).replace('"t_us":0', '"t_us":9007199254740993') + '\n';
    const res = engine.validateTraceBytes(toBytes(raw));
    assert(!isAccepted(res), 'Expected rejection for unsafe integer');
  });

  // Sequence gap
  check('Contract A: sequence gap (0, 2) rejected', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 0, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 2, t_us: 1, kind: 'block', ref: 0, approval: null, reason: 'gap' }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for sequence gap');
    const errSeq = extractFirstErrorSeq(res);
    assert(errSeq === 2 || errSeq === 1 || errSeq === 0, `Unexpected error seq: ${errSeq}`);
  });

  // Non-monotonic t_us
  check('Contract A: non-monotonic t_us rejected at offending seq', () => {
    const events = [
      makeEvent({ seq: 0, t_us: 10, kind: 'observe', ref: null, approval: null, reason: null }),
      makeEvent({ seq: 1, t_us: 5, kind: 'approve', ref: 0, approval: null, reason: null }),
    ];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for non-monotonic t_us');
    assertEqual(extractFirstErrorSeq(res), 1, 'firstErrorSeq');
  });

  // Unsupported version
  check('Contract A: unsupported version (v: 2) rejected', () => {
    const events = [makeEvent({ v: 2, seq: 0, t_us: 0, kind: 'observe' })];
    const res = engine.validateTraceBytes(toBytes(ndjson(events)));
    assert(!isAccepted(res), 'Expected rejection for v: 2');
  });

  // predict-v1 duplicate branch
  check('Contract A: predict-v1 duplicate branch rejected', () => {
    const pred = makePredict({
      choices: [
        { branch: 'branch-a', target: 'btn-ok', expect: 'verify' },
        { branch: 'branch-a', target: 'btn-cancel', expect: 'block' },
      ],
    });
    const res = engine.validatePredictBytes(toBytes(JSON.stringify(pred)));
    assert(res && res.ok === false, 'Expected rejection for duplicate branch in predict-v1');
  });

  // predict-v1 dangling observe
  check('Contract A: predict-v1 dangling observe rejected', () => {
    const traceRes = engine.validateTraceBytes(toBytes(ndjson(makePositiveTrace())));
    const predRes = engine.validatePredictBytes(toBytes(JSON.stringify(makePredict({ observe: 99 }))), traceRes);
    assert(predRes && predRes.ok === false, 'Expected rejection for dangling observe');
  });

  // ---------------------------------------------------------------------------
  // 3. Live Parity Check Against docs/ghost-hands/fixtures/ & docs/ghost-hands/check.mjs
  // ---------------------------------------------------------------------------
  if (fs.existsSync(FIXTURES_DIR)) {
    const fixtureFiles = fs.readdirSync(FIXTURES_DIR).filter((f) => f.endsWith('.ndjson')).sort();
    const hasCheckMjs = fs.existsSync(CHECK_MJS_PATH);

    for (const file of fixtureFiles) {
      const fullPath = path.join(FIXTURES_DIR, file);
      check(`Fixture parity: ${file}`, () => {
        const bytes = new Uint8Array(fs.readFileSync(fullPath));
        const engineRes = engine.validateTraceBytes(bytes);
        const engineOk = isAccepted(engineRes);

        if (hasCheckMjs) {
          let checkOk = false;
          let checkOut = '';
          try {
            checkOut = execFileSync(process.execPath, [CHECK_MJS_PATH, '--trace', fullPath, '--json'], {
              stdio: 'pipe',
              encoding: 'utf8',
            });
            checkOk = true;
          } catch (err) {
            checkOk = false;
            checkOut = err && err.stdout ? String(err.stdout) : '';
          }
          assertEqual(
            engineOk,
            checkOk,
            `Parity mismatch for ${file} (engineOk=${engineOk}, checkMjsOk=${checkOk})`
          );
          if (!engineOk && checkOut) {
            try {
              const checkJson = JSON.parse(checkOut);
              const checkSeq = extractFirstErrorSeq(checkJson);
              const engineSeq = extractFirstErrorSeq(engineRes);
              if (checkSeq !== null && engineSeq !== null) {
                assertEqual(engineSeq, checkSeq, `firstErrorSeq parity mismatch for ${file}`);
              }
            } catch {
              // Ignore non-JSON stderr/stdout from check.mjs
            }
          }
        } else {
          assert(typeof engineRes === 'object' && engineRes !== null, 'Engine did not return a result object');
        }
      });
    }
  } else {
    console.log('SKIP  docs/ghost-hands/fixtures/ not present');
  }

  // ---------------------------------------------------------------------------
  // 3b. Real Rust Interop Trace Parity (docs/ghost-hands/fixtures/rust/)
  // ---------------------------------------------------------------------------
  const RUST_FIXTURES_DIR = path.join(FIXTURES_DIR, 'rust');
  if (fs.existsSync(RUST_FIXTURES_DIR)) {
    const hasCheckMjs = fs.existsSync(CHECK_MJS_PATH);

    const runCheckMjs = (args) => {
      try {
        const stdout = execFileSync(process.execPath, [CHECK_MJS_PATH, ...args], {
          stdio: 'pipe',
          encoding: 'utf8',
        });
        return { exitCode: 0, stdout, json: JSON.parse(stdout) };
      } catch (err) {
        const stdout = err && err.stdout ? String(err.stdout) : '';
        let json = null;
        try { json = JSON.parse(stdout); } catch { /* ignore */ }
        return { exitCode: err && typeof err.status === 'number' ? err.status : 1, stdout, json };
      }
    };

    const getStat = (res, key) => {
      if (res && typeof res[key] === 'number') return res[key];
      if (res && res.stats && typeof res.stats[key] === 'number') return res.stats[key];
      return undefined;
    };

    const getEventsCount = (res) => {
      const n = getStat(res, 'events_count') ?? getStat(res, 'events');
      if (typeof n === 'number') return n;
      if (res && Array.isArray(res.events)) return res.events.length;
      return null;
    };

    const getFirstErrorReason = (res) => {
      if (res && typeof res.first_offending_reason === 'string') return res.first_offending_reason;
      if (res && typeof res.reason === 'string') return res.reason;
      if (res && Array.isArray(res.errors) && res.errors.length > 0) {
        const first = res.errors[0];
        if (first && typeof first.reason === 'string') return first.reason;
        if (first && typeof first.code === 'string') return first.code;
        if (first && typeof first.rule === 'string') return first.rule;
        if (first && typeof first.message === 'string') return first.message;
      }
      return null;
    };

    const getFirstOffendingSeq = (res) => {
      if (res && typeof res.first_offending_seq === 'number') return res.first_offending_seq;
      return extractFirstErrorSeq(res);
    };

    const rustPassCases = [
      {
        file: 'rust_success.ndjson',
        predict: 'rust_success.predict.json',
        expectedEvents: 4,
        expectedVerified: 1,
        expectedBlocked: 0,
      },
      {
        file: 'rust_stale_block_recover.ndjson',
        predict: null,
        expectedEvents: 7,
        expectedVerified: 1,
        expectedBlocked: 1,
      },
      {
        file: 'rust_rejection.ndjson',
        predict: null,
        expectedEvents: 2,
        expectedVerified: 0,
        expectedBlocked: 1,
      },
    ];

    for (const tc of rustPassCases) {
      const fullPath = path.join(RUST_FIXTURES_DIR, tc.file);
      check(`Rust interop parity: ${tc.file}`, () => {
        assert(fs.existsSync(fullPath), `Missing Rust fixture: ${fullPath}`);
        const bytes = new Uint8Array(fs.readFileSync(fullPath));
        const engineRes = engine.validateTraceBytes(bytes);
        const engineOk = isAccepted(engineRes);
        assertEqual(engineOk, true, `viewer accepted ${tc.file}`);

        assertEqual(getEventsCount(engineRes), tc.expectedEvents, `viewer events_count for ${tc.file}`);
        assertEqual(getStat(engineRes, 'verified_effects'), tc.expectedVerified, `viewer verified_effects for ${tc.file}`);
        const viewerBlocked = getStat(engineRes, 'blocked_events') ?? getStat(engineRes, 'blocks');
        if (viewerBlocked !== undefined) {
          assertEqual(viewerBlocked, tc.expectedBlocked, `viewer blocked_events for ${tc.file}`);
        } else if (Array.isArray(engineRes.events)) {
          const countedBlocked = engineRes.events.filter((e) => e && e.kind === 'block').length;
          assertEqual(countedBlocked, tc.expectedBlocked, `viewer counted block events for ${tc.file}`);
        }

        if (tc.predict) {
          const predPath = path.join(RUST_FIXTURES_DIR, tc.predict);
          assert(fs.existsSync(predPath), `Missing Rust predict fixture: ${predPath}`);
          const predBytes = new Uint8Array(fs.readFileSync(predPath));
          const predRes = engine.validatePredictBytes(predBytes, engineRes);
          assert(predRes && predRes.ok === true, `viewer rejected ${tc.predict}: ${JSON.stringify(predRes)}`);
          const joinRes = engine.joinPredictions(engineRes, predRes);
          assert(joinRes && joinRes.ok !== false, `viewer joinPredictions failed for ${tc.file}: ${JSON.stringify(joinRes)}`);
        }

        if (hasCheckMjs) {
          const args = ['--trace', fullPath, '--json'];
          if (tc.predict) {
            args.push('--predict', path.join(RUST_FIXTURES_DIR, tc.predict));
          }
          const checkRes = runCheckMjs(args);
          assertEqual(checkRes.exitCode, 0, `check.mjs exit code for ${tc.file}`);
          assert(checkRes.json && typeof checkRes.json === 'object', `check.mjs returned invalid JSON for ${tc.file}`);
          assertEqual(getEventsCount(checkRes.json), tc.expectedEvents, `check.mjs events_count for ${tc.file}`);
          assertEqual(getStat(checkRes.json, 'verified_effects'), tc.expectedVerified, `check.mjs verified_effects for ${tc.file}`);
          assertEqual(getStat(checkRes.json, 'blocked_events'), tc.expectedBlocked, `check.mjs blocked_events for ${tc.file}`);
        }
      });
    }

    const invalidFile = 'rust_stale_approval_invalid.ndjson';
    const invalidPath = path.join(RUST_FIXTURES_DIR, invalidFile);
    check(`Rust interop parity: ${invalidFile}`, () => {
      assert(fs.existsSync(invalidPath), `Missing Rust fixture: ${invalidPath}`);
      const bytes = new Uint8Array(fs.readFileSync(invalidPath));
      const engineRes = engine.validateTraceBytes(bytes);
      const engineOk = isAccepted(engineRes);
      assertEqual(engineOk, false, `viewer rejected ${invalidFile}`);
      assertEqual(getFirstOffendingSeq(engineRes), 3, `viewer first_offending_seq for ${invalidFile}`);
      const viewerReason = getFirstErrorReason(engineRes);
      assert(viewerReason !== null && viewerReason.length > 0, `viewer reason non-empty for ${invalidFile}`);
      const viewerRevoked = getStat(engineRes, 'revoked_approvals');
      if (viewerRevoked !== undefined) {
        assertEqual(viewerRevoked, 1, `viewer revoked_approvals for ${invalidFile}`);
      }

      if (hasCheckMjs) {
        const checkRes = runCheckMjs(['--trace', invalidPath, '--json']);
        assertEqual(checkRes.exitCode, 1, `check.mjs exit code for ${invalidFile}`);
        assert(checkRes.json && typeof checkRes.json === 'object', `check.mjs returned invalid JSON for ${invalidFile}`);
        assertEqual(getFirstOffendingSeq(checkRes.json), 3, `check.mjs first_offending_seq for ${invalidFile}`);
        assertEqual(getFirstErrorReason(checkRes.json), 'dispatch_approval_revoked', `check.mjs reason for ${invalidFile}`);
        assertEqual(getStat(checkRes.json, 'revoked_approvals'), 1, `check.mjs revoked_approvals for ${invalidFile}`);
      }
    });
  } else {
    console.log('SKIP  docs/ghost-hands/fixtures/rust/ not present');
  }

  // ---------------------------------------------------------------------------
  // 4. Controlled Failing Mutation Test
  // ---------------------------------------------------------------------------
  check('Mutation: flip verify.target rejected', () => {
    const mutant = makePositiveTrace().map((e) => ({ ...e }));
    mutant[3].target = 'btn-mutated';
    const res = engine.validateTraceBytes(toBytes(ndjson(mutant)));
    assert(!isAccepted(res), 'Mutant (flipped verify.target) was unexpectedly accepted');
  });

  check('Mutation: duplicate JSON key rejected', () => {
    const raw = ndjson(makePositiveTrace()).replace('"run":"run-test",', '"run":"run-test","run":"run-test",');
    const res = engine.validateTraceBytes(toBytes(raw));
    assert(!isAccepted(res), 'Mutant (duplicate key) was unexpectedly accepted');
  });

  check('Mutation: substitute branch rejected', () => {
    const mutant = makePositiveTrace().map((e) => ({ ...e }));
    mutant[2].branch = 'branch-mutated';
    const res = engine.validateTraceBytes(toBytes(ndjson(mutant)));
    assert(!isAccepted(res), 'Mutant (substituted branch) was unexpectedly accepted');
  });
}

console.log(`\nSummary: ${passed} passed, ${failed} failed`);
process.exit(failed === 0 ? 0 : 1);
