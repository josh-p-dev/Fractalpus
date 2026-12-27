import assert from "node:assert/strict";
import { registerHooks } from "node:module";
import { DatabaseSync } from "node:sqlite";
import { after, before, describe, it } from "node:test";

// Register a synchronous module hook before importing TypeScript modules that import "cloudflare:workers".
const CLOUDFLARE_WORKERS_STUB =
  "export class DurableObject { constructor(ctx, env) { this.ctx = ctx; this.env = env; } }\n";
const CLOUDFLARE_WORKERS_URL =
  `data:text/javascript;base64,${Buffer.from(CLOUDFLARE_WORKERS_STUB, "utf8").toString("base64")}`;

registerHooks({
  resolve(specifier, context, nextResolve) {
    if (specifier === "cloudflare:workers") {
      return { shortCircuit: true, url: CLOUDFLARE_WORKERS_URL };
    }
    return nextResolve(specifier, context);
  },
});

const workerModule = await import("../src/index.ts");
const coordinatorModule = await import("../src/coordinator_do.ts");

const worker = workerModule.default;
const {
  ExorcismCoordinatorDO,
  SEVEN_NOULS,
  emitStructuredLog,
  evaluateSpendGuard,
  redactPreEgress,
} = coordinatorModule;

const RESULT_QUERY_RE = /^\s*(SELECT|PRAGMA|WITH|EXPLAIN)\b/i;

function round2(value) {
  return Math.round(value * 100) / 100;
}

class FakeWebSocket {
  constructor() {
    this.readyState = 1;
    this.accepted = false;
    this.peer = null;
    this.received = [];
    this.sent = [];
    this.closeInfo = null;
  }

  accept() {
    this.accepted = true;
  }

  send(data) {
    if (this.readyState !== 1) {
      throw new Error("WebSocket is not open");
    }
    const payload = typeof data === "string" ? data : String(data);
    this.sent.push(payload);
    if (this.peer && this.peer.readyState === 1) {
      this.peer.received.push(payload);
    }
  }

  close(code = 1000, reason = "") {
    if (this.readyState === 3) {
      return;
    }
    this.readyState = 3;
    this.closeInfo = { code, reason };
  }

  parseReceived() {
    return this.received.map((frame) => JSON.parse(frame));
  }
}

class FakeWebSocketPair {
  constructor() {
    const client = new FakeWebSocket();
    const server = new FakeWebSocket();
    client.peer = server;
    server.peer = client;
    this[0] = client;
    this[1] = server;
  }
}

function createSqlAdapter(db) {
  return {
    exec(sql, ...params) {
      const stmt = db.prepare(sql);
      const hasResultSet = RESULT_QUERY_RE.test(sql) || stmt.columns().length > 0;
      const rows = hasResultSet ? stmt.all(...params) : (stmt.run(...params), []);
      return {
        toArray: () => rows,
        one: () => {
          if (rows.length !== 1) {
            throw new Error(`Expected exactly 1 row from query, got ${rows.length}`);
          }
          return rows[0];
        },
        [Symbol.iterator]: () => rows[Symbol.iterator](),
      };
    },
  };
}

function createTestHarness(envOverrides = {}) {
  const tenants = new Map();

  const createTenantRecord = (tenantName) => {
    const db = new DatabaseSync(":memory:");
    const acceptedSockets = [];
    const ctx = {
      storage: {
        sql: createSqlAdapter(db),
      },
      blockConcurrencyWhile(fn) {
        return fn();
      },
      acceptWebSocket(ws, tags = []) {
        ws.accept();
        acceptedSockets.push({ ws, tags: [...tags] });
      },
      getWebSockets(tag) {
        return acceptedSockets
          .filter((entry) => entry.ws.readyState === 1)
          .filter((entry) => (tag ? entry.tags.includes(tag) : true))
          .map((entry) => entry.ws);
      },
    };
    const instance = new ExorcismCoordinatorDO(ctx, env);
    const record = { name: tenantName, db, ctx, instance, acceptedSockets };
    tenants.set(tenantName, record);
    return record;
  };

  const env = {
    OPENROUTER_MODEL: "deepseek/deepseek-v4.1-flash-1214",
    JEV_MODEL: "jev-1.16.0",
    DEFAULT_SPEND_GUARD_USD: "0.25",
    TARGET_AUDIT_COST_USD: "0.03",
    PRODUCT_PRICE_LOW_USD: "9",
    PRODUCT_PRICE_HIGH_USD: "29",
    ...envOverrides,
    EXORCISM_COORDINATOR: {
      getByName(name) {
        const existing = tenants.get(name);
        if (existing) {
          return existing.instance;
        }
        return createTenantRecord(name).instance;
      },
    },
  };

  const execCtx = {
    waitUntil() {},
    passThroughOnException() {},
  };

  const fetch = (path, init = {}, tenantId = null) => {
    const headers = new Headers(init.headers);
    if (tenantId) {
      headers.set("X-Tenant-Id", tenantId);
    }
    const url = path.startsWith("http") ? path : `https://exorcist.example${path}`;
    const request = new Request(url, { ...init, headers });
    return worker.fetch(request, env, execCtx);
  };

  const getTenant = (name) => {
    env.EXORCISM_COORDINATOR.getByName(name);
    return tenants.get(name);
  };

  const closeAll = () => {
    for (const record of tenants.values()) {
      record.db.close();
    }
    tenants.clear();
  };

  return { env, execCtx, fetch, getTenant, closeAll };
}

function buildSyntheticVectors() {
  return {
    openaiKey: ["sk", "test", "1234567890abcdef1234"].join("-"),
    githubToken: ["ghp", "1234567890abcdef1234567890abcdef"].join("_"),
    awsKey: ["AKIA", "1234567890ABCDEF"].join(""),
    googleKey: ["AIza", "SyA1234567890abcdefghijk"].join(""),
    slackToken: ["xoxb", "1234567890", "abcdef123456"].join("-"),
    bearerToken: ["Bearer", "eyJhbGciOiJIUzI1NiJ9.payload.sig"].join(" "),
    pemBlock: [
      ["-----BEGIN", "RSA", ["PRIV", "ATE"].join(""), "KEY-----"].join(" "),
      "MIIEfakekeymaterial0123456789",
      ["-----END", "RSA", ["PRIV", "ATE"].join(""), "KEY-----"].join(" "),
    ].join("\n"),
    windowsPath: ["C:", "Users", "alice", "app.ts"].join("\\"),
    macPath: ["", "Users", "bob", "key.pem"].join("/"),
    linuxPath: ["", "home", "carol", ".env"].join("/"),
  };
}

let originalResponse;
let originalWebSocketPair;

before(() => {
  originalResponse = globalThis.Response;
  originalWebSocketPair = globalThis.WebSocketPair;

  globalThis.WebSocketPair = FakeWebSocketPair;
  globalThis.Response = class ShimResponse extends originalResponse {
    constructor(body, init) {
      if (init && init.status === 101 && init.webSocket) {
        const headers = new Headers(init.headers);
        return {
          status: 101,
          statusText: init.statusText ?? "Switching Protocols",
          ok: false,
          headers,
          webSocket: init.webSocket,
          body: null,
          json: async () => {
            throw new Error("101 Switching Protocols response has no body");
          },
          text: async () => "",
        };
      }
      super(body, init);
    }
  };
});

after(() => {
  globalThis.Response = originalResponse;
  globalThis.WebSocketPair = originalWebSocketPair;
});

function captureConsoleLogs(fn) {
  const originalLog = console.log;
  const lines = [];
  console.log = (...args) => {
    lines.push(args.join(" "));
  };
  const restore = () => {
    console.log = originalLog;
  };
  try {
    const result = fn();
    if (result && typeof result.then === "function") {
      return result.finally(restore).then((value) => ({ value, lines }));
    }
    restore();
    return { value: result, lines };
  } catch (error) {
    restore();
    throw error;
  }
}

describe("exorcist-cloud worker & Durable Object suite", () => {
  it("GET /health returns 200 with compatibility date, model metadata, and security headers; non-GET returns 405", async () => {
    const harness = createTestHarness();
    try {
      const res = await harness.fetch("/health");
      assert.equal(res.status, 200);
      assert.equal(res.headers.get("X-Content-Type-Options"), "nosniff");
      assert.equal(res.headers.get("Referrer-Policy"), "strict-origin-when-cross-origin");
      const traceId = res.headers.get("X-Trace-Id");
      assert.ok(traceId && traceId.length > 0, "X-Trace-Id header must be present");

      const body = await res.json();
      assert.equal(body.ok, true);
      assert.equal(body.service, "exorcist-cloud");
      assert.equal(body.compatibilityDate, "2026-12-27");
      assert.equal(body.models.microMind, "deepseek/deepseek-v4.1-flash-1214");
      assert.equal(body.models.jev, "jev-1.16.0");
      assert.ok(!Number.isNaN(Date.parse(body.ts)), "health ts must be ISO-8601");

      const postRes = await harness.fetch("/health", { method: "POST" });
      assert.equal(postRes.status, 405);
      assert.equal(postRes.headers.get("Allow"), "GET");
      const postBody = await postRes.json();
      assert.equal(postBody.error, "method_not_allowed");

      const deleteRes = await harness.fetch("/health", { method: "DELETE" });
      assert.equal(deleteRes.status, 405);
    } finally {
      harness.closeAll();
    }
  });

  it("POST /api/exorcise rejects private, local, non-GitHub, and malformed URLs with 400", async () => {
    const harness = createTestHarness();
    try {
      const invalidUrls = [
        "http://github.com/org/repo",
        "https://localhost/org/repo",
        "https://127.0.0.1/org/repo",
        "https://github.com:8443/org/repo",
        "https://user:pass@github.com/org/repo",
        "https://github.com/org/repo?tab=readme",
        "https://github.com/org/repo#section",
        "https://github.com/org/%2e%2e/secret",
        "https://github.com/org/repo%2fextra",
        "https://github.com/only-owner",
        "https://github.com/org/repo/extra",
        "https://evil.example/org/repo",
        "https://github.com/org/repo\\evil",
        "",
      ];

      for (const repoUrl of invalidUrls) {
        const res = await harness.fetch("/api/exorcise", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ repoUrl }),
        });
        assert.equal(res.status, 400, `Expected 400 for repoUrl=${JSON.stringify(repoUrl)}`);
        const payload = await res.json();
        assert.equal(payload.error, "invalid_repo_url");
      }

      const missingRes = await harness.fetch("/api/exorcise", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({ ref: "main" }),
      });
      assert.equal(missingRes.status, 400);

      const badJsonRes = await harness.fetch("/api/exorcise", {
        method: "POST",
        headers: { "content-type": "application/json" },
        body: "{not-json",
      });
      assert.equal(badJsonRes.status, 400);
      assert.equal((await badJsonRes.json()).error, "invalid_json");

      const wrongMethodRes = await harness.fetch("/api/exorcise", { method: "GET" });
      assert.equal(wrongMethodRes.status, 405);
    } finally {
      harness.closeAll();
    }
  });

  it("POST /api/exorcise persists job, findings, and metabolic ledger rows in SQLite for starter_9 and pro_29 tiers", async () => {
    const harness = createTestHarness();
    const vectors = buildSyntheticVectors();
    try {
      const starterRes = await harness.fetch(
        "/api/exorcise",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            repoUrl: "https://github.com/acme/starter-repo.git",
            ref: "main",
            tier: "starter_9",
            treeFiles: [
              {
                path: "src/config.ts",
                content: `const k = "${vectors.openaiKey}";\nconst p = "${vectors.windowsPath}";\n// TODO: rotate key\n`,
              },
              {
                path: "src/clean.ts",
                content: "export function add(a: number, b: number): number { return a + b; }\n",
              },
            ],
          }),
        },
        "tenant-billing",
      );

      assert.equal(starterRes.status, 201);
      const starterJob = await starterRes.json();
      assert.equal(starterJob.repoUrl, "https://github.com/acme/starter-repo");
      assert.equal(starterJob.status, "completed");
      assert.equal(starterJob.executionMode, "offline_heuristic");
      assert.equal(starterJob.filesScanned, 2);
      assert.equal(starterJob.estimatedRevenueUsd, 9);
      assert.equal(
        starterJob.marginPct,
        round2(((9 - starterJob.tokenCostUsd) / 9) * 100),
      );
      assert.ok(starterJob.redactionsApplied >= 2, "Expected key and path redactions");
      assert.ok(starterJob.findings.length >= 2, "Expected secret_leak and slop_drift findings");

      const serializedJob = JSON.stringify(starterJob);
      assert.ok(!serializedJob.includes(vectors.openaiKey), "Raw secret leaked in job response");
      assert.ok(!serializedJob.includes(vectors.windowsPath), "Raw local path leaked in job response");

      const proRes = await harness.fetch(
        "/api/exorcise",
        {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            repoUrl: "https://github.com/acme/pro-repo",
            tier: "pro_29",
            treeFiles: [
              {
                path: "src/app.ts",
                content: "export const greeting = 'hello';\n",
              },
            ],
          }),
        },
        "tenant-billing",
      );

      assert.equal(proRes.status, 201);
      const proJob = await proRes.json();
      assert.equal(proJob.estimatedRevenueUsd, 29);
      assert.equal(
        proJob.marginPct,
        round2(((29 - proJob.tokenCostUsd) / 29) * 100),
      );

      // Verify SQLite persistence directly inside DatabaseSync.
      const { db } = harness.getTenant("tenant-billing");
      const jobRows = db.prepare("SELECT * FROM exorcism_jobs WHERE job_id = ?").all(starterJob.jobId);
      assert.equal(jobRows.length, 1);
      assert.equal(jobRows[0].estimated_revenue_usd, 9);
      assert.equal(jobRows[0].margin_pct, starterJob.marginPct);
      assert.equal(jobRows[0].redactions_applied, starterJob.redactionsApplied);

      const findingRows = db
        .prepare("SELECT * FROM exorcism_findings WHERE job_id = ?")
        .all(starterJob.jobId);
      assert.equal(findingRows.length, starterJob.findings.length);
      const categories = new Set(findingRows.map((row) => row.category));
      assert.ok(categories.has("secret_leak"));
      assert.ok(categories.has("slop_drift"));

      const ledgerRows = db
        .prepare("SELECT * FROM metabolic_ledger WHERE job_id IN (?, ?)")
        .all(starterJob.jobId, proJob.jobId);
      assert.equal(ledgerRows.length, 2);
      const ledgerByJob = new Map(ledgerRows.map((row) => [row.job_id, row]));
      assert.equal(ledgerByJob.get(starterJob.jobId).earned_usd, 9);
      assert.equal(
        ledgerByJob.get(starterJob.jobId).roi_multiple,
        round2(9 / starterJob.tokenCostUsd),
      );
      assert.equal(ledgerByJob.get(proJob.jobId).earned_usd, 29);
      assert.equal(
        ledgerByJob.get(proJob.jobId).roi_multiple,
        round2(29 / proJob.tokenCostUsd),
      );

      // Verify GET /api/jobs/:id retrieves persisted job and returns 404 for unknown ID.
      const getRes = await harness.fetch(`/api/jobs/${starterJob.jobId}`, {}, "tenant-billing");
      assert.equal(getRes.status, 200);
      const fetched = await getRes.json();
      assert.deepEqual(fetched, starterJob);

      // Tenant isolation: another tenant cannot see tenant-billing's job.
      const otherTenantRes = await harness.fetch(`/api/jobs/${starterJob.jobId}`, {}, "other-tenant");
      assert.equal(otherTenantRes.status, 404);

      const missingJobRes = await harness.fetch("/api/jobs/does-not-exist", {}, "tenant-billing");
      assert.equal(missingJobRes.status, 404);
      assert.equal((await missingJobRes.json()).error, "job_not_found");
    } finally {
      harness.closeAll();
    }
  });

  it("redactPreEgress strips provider keys, bearer tokens, PEM blocks, and local paths while leaving clean code intact", () => {
    const vectors = buildSyntheticVectors();
    const dirtyInput = [
      `const oa = "${vectors.openaiKey}";`,
      `const gh = "${vectors.githubToken}";`,
      `const aws = "${vectors.awsKey}";`,
      `const gcp = "${vectors.googleKey}";`,
      `const slack = "${vectors.slackToken}";`,
      `const hdr = "${vectors.bearerToken}";`,
      vectors.pemBlock,
      `win=${vectors.windowsPath}`,
      `mac=${vectors.macPath}`,
      `lin=${vectors.linuxPath}`,
    ].join("\n");

    const report = redactPreEgress(dirtyInput);
    assert.equal(report.redactionsApplied, 10);
    assert.deepEqual(report.categories, [
      "aws_key",
      "bearer_token",
      "github_token",
      "google_api_key",
      "local_path_posix",
      "local_path_windows",
      "openai_key",
      "private_key",
      "slack_token",
    ]);

    for (const [label, secret] of Object.entries(vectors)) {
      if (label === "bearerToken") {
        assert.ok(
          !report.redactedText.includes("eyJhbGciOiJIUzI1NiJ9"),
          "Bearer token value was not redacted",
        );
      } else {
        assert.ok(!report.redactedText.includes(secret), `${label} was not redacted`);
      }
    }

    const cleanCode = "export function sum(values: number[]): number {\n  return values.reduce((a, b) => a + b, 0);\n}\n";
    const cleanReport = redactPreEgress(cleanCode);
    assert.equal(cleanReport.redactionsApplied, 0);
    assert.deepEqual(cleanReport.categories, []);
    assert.equal(cleanReport.redactedText, cleanCode);

    // Quoted secret assignments must be redacted pre-egress without leaking raw values.
    const quotedAssignments = [
      'const password = "SuperSecret123";',
      'const cfg = { api_key: "secret_val" };',
    ].join("\n");
    const quotedReport = redactPreEgress(quotedAssignments);
    assert.equal(quotedReport.redactionsApplied, 2);
    assert.ok(quotedReport.categories.includes("secret_assignment"));
    assert.ok(!quotedReport.redactedText.includes("SuperSecret123"));
    assert.ok(!quotedReport.redactedText.includes("secret_val"));
    assert.ok(quotedReport.redactedText.includes("[REDACTED:secret_assignment]"));
  });

  it("evaluateSpendGuard fails closed on over-budget and invalid inputs; startExorcism halts cleanly on zero and partial budgets", async () => {
    const allowed = evaluateSpendGuard(0.05, 0.05, 0.25);
    assert.equal(allowed.allowed, true);
    assert.equal(allowed.remainingUsd, 0.2);

    const exactBoundary = evaluateSpendGuard(0.2, 0.05, 0.25);
    assert.equal(exactBoundary.allowed, true);

    const exceeded = evaluateSpendGuard(0.22, 0.05, 0.25);
    assert.equal(exceeded.allowed, false);
    assert.equal(exceeded.reason, "spend_guard_exceeded");
    assert.equal(exceeded.remainingUsd, 0.03);

    const invalidCases = [
      [0, 0.01, 0],
      [0, 0.01, -1],
      [-0.01, 0.01, 1],
      [0, -0.01, 1],
      [Number.NaN, 0.01, 1],
      [0, Number.NaN, 1],
      [0, 0.01, Number.POSITIVE_INFINITY],
    ];
    for (const [spent, projected, limit] of invalidCases) {
      const decision = evaluateSpendGuard(spent, projected, limit);
      assert.equal(decision.allowed, false, `Expected fail-closed for (${spent}, ${projected}, ${limit})`);
      assert.equal(decision.reason, "invalid_budget_parameters");
    }

    const harness = createTestHarness({ TARGET_AUDIT_COST_USD: "0.05" });
    try {
      const tenant = harness.getTenant("tenant-budget");

      // Zero-budget and negative-budget fail-closed halts.
      const zeroJob = await tenant.instance.startExorcism({
        repoUrl: "https://github.com/acme/zero-budget",
        spendGuardUsd: 0,
        treeFiles: [{ path: "a.ts", content: "export const a = 1;" }],
      });
      assert.equal(zeroJob.status, "budget_halted");
      assert.equal(zeroJob.spendGuardUsd, 0);
      assert.equal(zeroJob.filesScanned, 0);
      assert.equal(zeroJob.tokenCostUsd, 0);
      assert.match(zeroJob.error ?? "", /invalid_budget_parameters/);

      const negativeJob = await tenant.instance.startExorcism({
        repoUrl: "https://github.com/acme/negative-budget",
        spendGuardUsd: -0.05,
        treeFiles: [{ path: "a.ts", content: "export const a = 1;" }],
      });
      assert.equal(negativeJob.status, "budget_halted");
      assert.equal(negativeJob.filesScanned, 0);
      assert.equal(negativeJob.tokenCostUsd, 0);
      assert.match(negativeJob.error ?? "", /invalid_budget_parameters/);

      // Exact positive spendGuardUsd (e.g. 0.01) must be preserved, NOT coerced up to 0.05.
      const tightBudgetJob = await tenant.instance.startExorcism({
        repoUrl: "https://github.com/acme/tight-budget",
        spendGuardUsd: 0.01,
        treeFiles: [{ path: "a.ts", content: "export const a = 1;" }],
      });
      assert.equal(tightBudgetJob.spendGuardUsd, 0.01);
      assert.equal(tightBudgetJob.status, "budget_halted");
      assert.equal(tightBudgetJob.filesScanned, 0);
      assert.match(tightBudgetJob.error ?? "", /spend_guard_exceeded/);

      // Partial mid-job halt: 5 files * 0.01 projected each, limit 0.025 -> scans 2 files, halts on 3rd.
      const partialJob = await tenant.instance.startExorcism({
        repoUrl: "https://github.com/acme/partial-budget",
        spendGuardUsd: 0.025,
        treeFiles: [
          { path: "f1.ts", content: "export const f1 = 1;" },
          { path: "f2.ts", content: "export const f2 = 2;" },
          { path: "f3.ts", content: "export const f3 = 3;" },
          { path: "f4.ts", content: "export const f4 = 4;" },
          { path: "f5.ts", content: "export const f5 = 5;" },
        ],
      });
      assert.equal(partialJob.status, "budget_halted");
      assert.equal(partialJob.filesScanned, 2);
      assert.match(partialJob.error ?? "", /spend_guard_exceeded/);

      const ledgerRow = tenant.db
        .prepare("SELECT * FROM metabolic_ledger WHERE job_id = ?")
        .get(partialJob.jobId);
      assert.ok(ledgerRow, "Halted job must still be recorded in metabolic_ledger");
      assert.equal(ledgerRow.earned_usd, 0);
      assert.equal(ledgerRow.roi_multiple, 0);
    } finally {
      harness.closeAll();
    }
  });

  it("GET /api/scorecard returns #368 FOOM scorecard with 24 clusters and valid 0..100 scores", async () => {
    const harness = createTestHarness();
    try {
      const res = await harness.fetch("/api/scorecard");
      assert.equal(res.status, 200);
      const scorecard = await res.json();
      assert.equal(scorecard.issueRef, "#368");
      assert.equal(scorecard.clusters.length, 24);

      const seenIds = new Set();
      let sum = 0;
      for (const cluster of scorecard.clusters) {
        assert.ok(!seenIds.has(cluster.id), `Duplicate cluster id ${cluster.id}`);
        seenIds.add(cluster.id);
        assert.ok(cluster.name.length > 0);
        assert.ok(cluster.domain.length > 0);
        assert.ok(cluster.score >= 0 && cluster.score <= 100);
        assert.ok(["verified_live", "unit_verified", "in_progress"].includes(cluster.status));
        sum += cluster.score;
      }
      assert.equal(scorecard.overallFoomScore, round2(sum / 24));
    } finally {
      harness.closeAll();
    }
  });

  it("GET /api/metabolic-roi reflects persisted exorcism jobs from SQLite with positive ROI and gross margin", async () => {
    const harness = createTestHarness();
    try {
      const initialRes = await harness.fetch("/api/metabolic-roi", {}, "tenant-roi");
      assert.equal(initialRes.status, 200);
      const initial = await initialRes.json();
      assert.equal(initial.totalAudits, 0);
      assert.equal(initial.roiMultiple, 0);
      assert.equal(initial.grossMarginPct, 0);
      assert.deepEqual(initial.pricingRangeUsd, { min: 9, max: 29 });

      const j1 = await (
        await harness.fetch(
          "/api/exorcise",
          {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              repoUrl: "https://github.com/acme/roi-one",
              tier: "starter_9",
            }),
          },
          "tenant-roi",
        )
      ).json();

      const j2 = await (
        await harness.fetch(
          "/api/exorcise",
          {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              repoUrl: "https://github.com/acme/roi-two",
              tier: "pro_29",
            }),
          },
          "tenant-roi",
        )
      ).json();

      const afterRes = await harness.fetch("/api/metabolic-roi", {}, "tenant-roi");
      assert.equal(afterRes.status, 200);
      const roi = await afterRes.json();
      const expectedSpend = Math.round((j1.tokenCostUsd + j2.tokenCostUsd) * 1_000_000) / 1_000_000;
      const expectedEarned = 38;

      assert.equal(roi.totalAudits, 2);
      assert.equal(roi.totalUsdEarned, expectedEarned);
      assert.equal(roi.totalTokenSpendUsd, expectedSpend);
      assert.ok(roi.roiMultiple > 0);
      assert.equal(roi.roiMultiple, round2(expectedEarned / expectedSpend));
      assert.ok(roi.grossMarginPct > 0 && roi.grossMarginPct <= 100);
      assert.equal(
        roi.grossMarginPct,
        round2(((expectedEarned - expectedSpend) / expectedEarned) * 100),
      );
      assert.equal(roi.ledgerEntries.length, 2);
    } finally {
      harness.closeAll();
    }
  });

  it("GET /api/capsules returns valid GeniusCapsuleV1 packs targeting known nouls", async () => {
    const harness = createTestHarness();
    try {
      const res = await harness.fetch("/api/capsules");
      assert.equal(res.status, 200);
      const body = await res.json();
      assert.ok(Array.isArray(body.capsules) && body.capsules.length > 0);

      const allowedNouls = new Set(SEVEN_NOULS);
      for (const capsule of body.capsules) {
        assert.equal(capsule.schema, "GeniusCapsuleV1");
        assert.ok(typeof capsule.id === "string" && capsule.id.length > 0);
        assert.ok(typeof capsule.name === "string" && capsule.name.length > 0);
        assert.ok(typeof capsule.domain === "string" && capsule.domain.length > 0);
        assert.ok(typeof capsule.version === "string" && capsule.version.length > 0);
        assert.ok(typeof capsule.description === "string" && capsule.description.length > 0);
        assert.ok(Array.isArray(capsule.targetNouls) && capsule.targetNouls.length > 0);
        for (const noul of capsule.targetNouls) {
          assert.ok(allowedNouls.has(noul), `Unexpected noul ${noul}`);
        }
        assert.ok(capsule.avgAuditCostUsd > 0);
        assert.ok(Number.isInteger(capsule.verifiedReceipts) && capsule.verifiedReceipts >= 0);
      }
    } finally {
      harness.closeAll();
    }
  });

  it("WebSocket Hibernation handles 426 without Upgrade, 101 connected frame, ping/pong, get_job snapshot, and tagged job isolation", async () => {
    const harness = createTestHarness();
    try {
      const noUpgradeRes = await harness.fetch("/api/jobs/__all__/ws", {}, "tenant-ws");
      assert.equal(noUpgradeRes.status, 426);
      assert.equal((await noUpgradeRes.json()).error, "upgrade_required");

      // Connect global subscriber (/api/jobs/__all__/ws) and targeted subscriber (/api/jobs/job-ws-other/ws).
      const globalUpgradeRes = await harness.fetch(
        "/api/jobs/__all__/ws",
        { headers: { Upgrade: "websocket" } },
        "tenant-ws",
      );
      assert.equal(globalUpgradeRes.status, 101);
      assert.ok(globalUpgradeRes.webSocket instanceof FakeWebSocket);

      const otherUpgradeRes = await harness.fetch(
        "/api/jobs/job-ws-other/ws",
        { headers: { Upgrade: "websocket" } },
        "tenant-ws",
      );
      assert.equal(otherUpgradeRes.status, 101);
      assert.ok(otherUpgradeRes.webSocket instanceof FakeWebSocket);

      const globalClientWs = globalUpgradeRes.webSocket;
      const otherClientWs = otherUpgradeRes.webSocket;
      const tenant = harness.getTenant("tenant-ws");
      assert.equal(tenant.acceptedSockets.length, 2);
      const globalServerWs = tenant.acceptedSockets[0].ws;
      const otherServerWs = tenant.acceptedSockets[1].ws;

      const globalInitialFrames = globalClientWs.parseReceived();
      assert.equal(globalInitialFrames.length, 1);
      assert.equal(globalInitialFrames[0].type, "connected");
      assert.equal(globalInitialFrames[0].jobId, "__all__");

      const otherInitialFrames = otherClientWs.parseReceived();
      assert.equal(otherInitialFrames.length, 1);
      assert.equal(otherInitialFrames[0].type, "connected");
      assert.equal(otherInitialFrames[0].jobId, "job-ws-other");

      // Plain string ping -> pong.
      await tenant.instance.webSocketMessage(globalServerWs, "ping");
      // JSON ping -> pong.
      await tenant.instance.webSocketMessage(globalServerWs, JSON.stringify({ type: "ping" }));
      // Malformed frame must not throw.
      await tenant.instance.webSocketMessage(globalServerWs, "{not-valid-json");

      // Trigger live exorcism while both sockets are connected.
      const job = await tenant.instance.startExorcism({
        repoUrl: "https://github.com/acme/ws-live-repo",
        treeFiles: [{ path: "src/index.ts", content: "export const ok = true;\n" }],
      });

      // Request snapshot via get_job message for persisted job and unknown job.
      await tenant.instance.webSocketMessage(
        globalServerWs,
        JSON.stringify({ type: "get_job", jobId: job.jobId }),
      );
      await tenant.instance.webSocketMessage(
        globalServerWs,
        JSON.stringify({ type: "get_job", jobId: "missing-job" }),
      );

      const globalFrames = globalClientWs.parseReceived();
      const pongFrames = globalFrames.filter((f) => f.type === "pong");
      assert.equal(pongFrames.length, 2);

      const jobEvents = globalFrames.filter((f) => f.jobId === job.jobId);
      const eventTypes = jobEvents.map((f) => f.type);
      assert.ok(eventTypes.includes("job_started"), "Missing job_started event on __all__ subscriber");
      assert.ok(eventTypes.includes("file_triaged"), "Missing file_triaged event on __all__ subscriber");
      assert.ok(eventTypes.includes("spend_update"), "Missing spend_update event on __all__ subscriber");
      assert.ok(eventTypes.includes("job_completed"), "Missing job_completed event on __all__ subscriber");

      // Targeted subscriber for a different jobId must NOT receive leaked events.
      const otherFrames = otherClientWs.parseReceived();
      const leakedEvents = otherFrames.filter((f) => f.jobId === job.jobId);
      assert.equal(leakedEvents.length, 0, "Targeted subscriber must not receive events for a different jobId");
      assert.equal(otherFrames.length, 1, "Targeted subscriber should only have its initial connected frame");

      const snapshots = globalFrames.filter((f) => f.type === "job_snapshot");
      assert.equal(snapshots.length, 2);
      assert.equal(snapshots[0].job.jobId, job.jobId);
      assert.equal(snapshots[1].job, null);

      await tenant.instance.webSocketClose(globalServerWs, 1000, "normal closure", true);
      assert.equal(globalServerWs.readyState, 3);
      assert.deepEqual(globalServerWs.closeInfo, { code: 1000, reason: "normal closure" });
      await tenant.instance.webSocketClose(otherServerWs, 1000, "normal closure", true);
      assert.equal(otherServerWs.readyState, 3);
    } finally {
      harness.closeAll();
    }
  });

  it("emitStructuredLog and HTTP requests emit valid structured JSON logs", async () => {
    const harness = createTestHarness();
    try {
      const direct = captureConsoleLogs(() => {
        emitStructuredLog({
          ts: "2026-12-27T12:00:00.000Z",
          level: "info",
          service: "exorcist-cloud",
          event: "unit_probe",
          meta: { check: true },
        });
      });
      assert.equal(direct.lines.length, 1);
      const directEvent = JSON.parse(direct.lines[0]);
      assert.equal(directEvent.service, "exorcist-cloud");
      assert.equal(directEvent.event, "unit_probe");
      assert.equal(directEvent.ts, "2026-12-27T12:00:00.000Z");

      const httpCapture = await captureConsoleLogs(() => harness.fetch("/health"));
      assert.equal(httpCapture.value.status, 200);
      assert.ok(httpCapture.lines.length >= 1, "HTTP request must emit a structured log line");

      const httpLog = JSON.parse(httpCapture.lines[0]);
      assert.equal(httpLog.service, "exorcist-cloud");
      assert.equal(httpLog.event, "health_check");
      assert.ok(!Number.isNaN(Date.parse(httpLog.ts)));
      assert.equal(httpLog.traceId, httpCapture.value.headers.get("X-Trace-Id"));
      assert.equal(typeof httpLog.durationMs, "number");
      assert.equal(httpLog.meta.status, 200);
    } finally {
      harness.closeAll();
    }
  });
});
