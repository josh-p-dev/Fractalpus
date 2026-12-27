import { emitStructuredLog } from "./coordinator_do.ts";
import type { Env, ExorciseRequest } from "./types.ts";

export { ExorcismCoordinatorDO } from "./coordinator_do.ts";

const SERVICE_NAME = "exorcist-cloud" as const;
const COMPATIBILITY_DATE = "2026-12-27";
const DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214";
const DEFAULT_JEV_MODEL = "jev-1.16.0";
const DEFAULT_TENANT_ID = "public-demo";

const GITHUB_OWNER_RE = /^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$/;
const GITHUB_REPO_NAME_RE = /^[A-Za-z0-9._-]+$/;
const ENCODED_TRAVERSAL_RE = /%(?:2f|5c|2e)/i;
const CONTROL_CHAR_RE = /[\u0000-\u001f\u007f]/;
const JOB_ROUTE_RE = /^\/api\/jobs\/([^/]+)$/;
const JOB_WS_ROUTE_RE = /^\/api\/jobs\/([^/]+)\/ws$/;

const KNOWN_API_ENDPOINTS = [
  "GET /health",
  "POST /api/exorcise",
  "GET /api/jobs/:id",
  "GET /api/jobs/:id/ws",
  "GET /api/scorecard",
  "GET /api/metabolic-roi",
  "GET /api/capsules",
] as const;

export interface RepoUrlValidationResult {
  ok: boolean;
  normalized?: string;
  message?: string;
}

export function sanitizeTenant(raw: string | null): string {
  const cleaned = (raw ?? "")
    .toLowerCase()
    .replace(/[^a-z0-9_-]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 64)
    .replace(/^-+|-+$/g, "");
  return cleaned.length > 0 ? cleaned : DEFAULT_TENANT_ID;
}

export function validateGithubRepoUrl(raw: string): RepoUrlValidationResult {
  if (CONTROL_CHAR_RE.test(raw)) {
    return { ok: false, message: "repoUrl must not contain control characters." };
  }
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return { ok: false, message: "repoUrl must be a non-empty https://github.com/<owner>/<repo> URL." };
  }
  if (trimmed.includes("?") || trimmed.includes("#")) {
    return { ok: false, message: "repoUrl must not contain query strings or fragments." };
  }
  if (trimmed.includes("@")) {
    return { ok: false, message: "repoUrl must not include userinfo credentials." };
  }
  if (trimmed.includes("\\") || ENCODED_TRAVERSAL_RE.test(trimmed)) {
    return { ok: false, message: "repoUrl must not contain backslashes or percent-encoded path characters." };
  }
  if (!trimmed.toLowerCase().startsWith("https://")) {
    return { ok: false, message: "repoUrl must use https: protocol." };
  }
  const authorityEnd = trimmed.indexOf("/", 8);
  const authority = authorityEnd === -1 ? trimmed.slice(8) : trimmed.slice(8, authorityEnd);
  if (authority.toLowerCase() !== "github.com") {
    return { ok: false, message: "repoUrl authority must be strictly github.com without ports or userinfo." };
  }

  let parsed: URL;
  try {
    parsed = new URL(trimmed);
  } catch {
    return { ok: false, message: "repoUrl is not a valid URL." };
  }

  if (parsed.protocol !== "https:") {
    return { ok: false, message: "repoUrl must use https: protocol." };
  }
  if (parsed.hostname.toLowerCase() !== "github.com") {
    return { ok: false, message: "repoUrl hostname must be github.com." };
  }
  if (parsed.port !== "") {
    return { ok: false, message: "repoUrl must not specify an explicit port." };
  }
  if (parsed.username !== "" || parsed.password !== "") {
    return { ok: false, message: "repoUrl must not include userinfo credentials." };
  }
  if (parsed.search !== "" || parsed.hash !== "") {
    return { ok: false, message: "repoUrl must not contain query strings or fragments." };
  }

  const withoutLeading = parsed.pathname.startsWith("/") ? parsed.pathname.slice(1) : parsed.pathname;
  const withoutTrailing = withoutLeading.endsWith("/") ? withoutLeading.slice(0, -1) : withoutLeading;
  const segments = withoutTrailing.split("/");
  if (segments.length !== 2) {
    return { ok: false, message: "repoUrl path must contain exactly <owner>/<repo>." };
  }

  const owner = segments[0];
  const rawRepo = segments[1];
  if (!owner || !rawRepo || owner === "." || owner === ".." || rawRepo === "." || rawRepo === "..") {
    return { ok: false, message: "repoUrl owner and repo segments must be valid identifiers." };
  }
  if (!GITHUB_OWNER_RE.test(owner)) {
    return { ok: false, message: "repoUrl owner segment is invalid." };
  }

  const repo = rawRepo.endsWith(".git") ? rawRepo.slice(0, -4) : rawRepo;
  if (
    repo.length === 0 ||
    repo === "." ||
    repo === ".." ||
    repo.includes("..") ||
    repo.endsWith(".") ||
    repo.endsWith(".git") ||
    !GITHUB_REPO_NAME_RE.test(repo)
  ) {
    return { ok: false, message: "repoUrl repo segment is invalid." };
  }

  return { ok: true, normalized: `https://github.com/${owner}/${repo}` };
}

function applySecurityHeaders(headers: Headers, traceId: string): void {
  headers.set("X-Content-Type-Options", "nosniff");
  headers.set("Referrer-Policy", "strict-origin-when-cross-origin");
  headers.set("X-Trace-Id", traceId);
}

function jsonResponse(
  body: unknown,
  status: number,
  traceId: string,
  extraHeaders?: Record<string, string>,
): Response {
  const headers = new Headers({
    "content-type": "application/json; charset=utf-8",
  });
  if (extraHeaders) {
    for (const [key, value] of Object.entries(extraHeaders)) {
      headers.set(key, value);
    }
  }
  applySecurityHeaders(headers, traceId);
  return new Response(JSON.stringify(body), { status, headers });
}

function methodNotAllowed(method: string, allowed: readonly string[], traceId: string): Response {
  return jsonResponse(
    {
      error: "method_not_allowed",
      method,
      allowed: [...allowed],
    },
    405,
    traceId,
    { Allow: allowed.join(", ") },
  );
}

function withSecurityHeaders(response: Response, traceId: string): Response {
  const hasWebSocket =
    response.status === 101 ||
    (typeof response === "object" && response !== null && "webSocket" in response && Boolean((response as { webSocket?: unknown }).webSocket));

  if (hasWebSocket) {
    try {
      applySecurityHeaders(response.headers, traceId);
    } catch {
      // Preserve immutable 101 WebSocket upgrade responses without reconstruction.
    }
    return response;
  }

  const headers = new Headers(response.headers);
  applySecurityHeaders(headers, traceId);
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers,
  });
}

function fallbackDashboardHtml(): string {
  const listItems = KNOWN_API_ENDPOINTS.map((endpoint) => `<li><code>${endpoint}</code></li>`).join("\n      ");
  return `<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Exorcist Cloud</title>
</head>
<body>
  <main>
    <h1>Exorcist Cloud</h1>
    <p>Dashboard asset binding is unavailable. Open <a href="/dashboard.html">/dashboard.html</a> when assets are mounted.</p>
    <h2>API Endpoints</h2>
    <ul>
      ${listItems}
    </ul>
  </main>
</body>
</html>`;
}

function decodePathSegment(segment: string): string | null {
  try {
    return decodeURIComponent(segment);
  } catch {
    return null;
  }
}

const worker: ExportedHandler<Env> = {
  async fetch(request: Request, env: Env, ctx: ExecutionContext): Promise<Response> {
    void ctx;
    const startedAtMs = Date.now();
    const traceId = crypto.randomUUID();
    const url = new URL(request.url);
    const pathname = url.pathname;
    const method = request.method.toUpperCase();
    const tenantId = sanitizeTenant(request.headers.get("X-Tenant-Id"));

    const finish = (response: Response, event: string, meta?: Record<string, unknown>): Response => {
      emitStructuredLog({
        ts: new Date().toISOString(),
        level: response.status >= 500 ? "error" : response.status >= 400 ? "warn" : "info",
        service: SERVICE_NAME,
        event,
        traceId,
        durationMs: Date.now() - startedAtMs,
        meta: {
          method,
          path: pathname,
          status: response.status,
          tenantId,
          ...meta,
        },
      });
      return response;
    };

    try {
      if (pathname === "/health") {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        return finish(
          jsonResponse(
            {
              ok: true,
              service: SERVICE_NAME,
              compatibilityDate: COMPATIBILITY_DATE,
              models: {
                microMind: env.OPENROUTER_MODEL ?? DEFAULT_OPENROUTER_MODEL,
                jev: env.JEV_MODEL ?? DEFAULT_JEV_MODEL,
              },
              ts: new Date().toISOString(),
            },
            200,
            traceId,
          ),
          "health_check",
        );
      }

      if (pathname === "/api/exorcise") {
        if (method !== "POST") {
          return finish(methodNotAllowed(method, ["POST"], traceId), "method_not_allowed");
        }

        let rawBody: unknown;
        try {
          rawBody = await request.json();
        } catch {
          return finish(
            jsonResponse(
              { error: "invalid_json", message: "Request body must be valid JSON." },
              400,
              traceId,
            ),
            "exorcise_invalid_json",
          );
        }

        if (typeof rawBody !== "object" || rawBody === null || Array.isArray(rawBody)) {
          return finish(
            jsonResponse(
              { error: "invalid_repo_url", message: "Request body must be a JSON object with a string repoUrl." },
              400,
              traceId,
            ),
            "exorcise_invalid_body",
          );
        }

        const candidate = rawBody as Record<string, unknown>;
        if (typeof candidate.repoUrl !== "string") {
          return finish(
            jsonResponse(
              { error: "invalid_repo_url", message: "repoUrl must be a string." },
              400,
              traceId,
            ),
            "exorcise_missing_repo_url",
          );
        }

        const validation = validateGithubRepoUrl(candidate.repoUrl);
        if (!validation.ok || !validation.normalized) {
          return finish(
            jsonResponse(
              {
                error: "invalid_repo_url",
                message: validation.message ?? "Invalid GitHub repository URL.",
              },
              400,
              traceId,
            ),
            "exorcise_invalid_repo_url",
          );
        }

        const body: ExorciseRequest = {
          ...(rawBody as ExorciseRequest),
          repoUrl: validation.normalized,
        };
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const job = await stub.startExorcism(body);
        return finish(jsonResponse(job, 201, traceId), "exorcise_started", {
          jobId: job.jobId,
          executionMode: job.executionMode,
        });
      }

      const jobWsMatch = pathname.match(JOB_WS_ROUTE_RE);
      if (jobWsMatch) {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        const jobId = decodePathSegment(jobWsMatch[1]);
        if (jobId === null) {
          return finish(
            jsonResponse(
              { error: "invalid_job_id", message: "Malformed URL encoding in job ID." },
              400,
              traceId,
            ),
            "job_ws_invalid_id",
          );
        }
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const wsRes = await stub.fetch(request);
        return finish(withSecurityHeaders(wsRes, traceId), "job_ws_upgrade", { jobId });
      }

      const jobMatch = pathname.match(JOB_ROUTE_RE);
      if (jobMatch) {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        const jobId = decodePathSegment(jobMatch[1]);
        if (jobId === null) {
          return finish(
            jsonResponse(
              { error: "invalid_job_id", message: "Malformed URL encoding in job ID." },
              400,
              traceId,
            ),
            "job_get_invalid_id",
          );
        }
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const job = await stub.getJob(jobId);
        if (!job) {
          return finish(
            jsonResponse({ error: "job_not_found", jobId }, 404, traceId),
            "job_not_found",
            { jobId },
          );
        }
        return finish(jsonResponse(job, 200, traceId), "job_fetched", { jobId });
      }

      if (pathname === "/api/scorecard") {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const scorecard = await stub.getScorecard();
        return finish(jsonResponse(scorecard, 200, traceId), "scorecard_fetched");
      }

      if (pathname === "/api/metabolic-roi") {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const roi = await stub.getMetabolicRoi();
        return finish(jsonResponse(roi, 200, traceId), "metabolic_roi_fetched");
      }

      if (pathname === "/api/capsules") {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        const stub = env.EXORCISM_COORDINATOR.getByName(tenantId);
        const capsules = await stub.listCapsules();
        return finish(jsonResponse({ capsules }, 200, traceId), "capsules_fetched");
      }

      if (pathname === "/" || pathname === "/dashboard.html") {
        if (method !== "GET") {
          return finish(methodNotAllowed(method, ["GET"], traceId), "method_not_allowed");
        }
        if (env.ASSETS) {
          const assetReq = new Request(new URL("/dashboard.html", request.url), request);
          const assetRes = await env.ASSETS.fetch(assetReq);
          return finish(withSecurityHeaders(assetRes, traceId), "dashboard_asset_served");
        }
        const headers = new Headers({
          "content-type": "text/html; charset=utf-8",
        });
        applySecurityHeaders(headers, traceId);
        return finish(
          new Response(fallbackDashboardHtml(), { status: 200, headers }),
          "dashboard_fallback_served",
        );
      }

      return finish(
        jsonResponse({ error: "not_found", path: pathname }, 404, traceId),
        "route_not_found",
      );
    } catch (error) {
      emitStructuredLog({
        ts: new Date().toISOString(),
        level: "error",
        service: SERVICE_NAME,
        event: "unhandled_error",
        traceId,
        durationMs: Date.now() - startedAtMs,
        meta: {
          method,
          path: pathname,
          tenantId,
          error: error instanceof Error ? error.message : String(error),
        },
      });
      return jsonResponse({ error: "internal_error", traceId }, 500, traceId);
    }
  },
} satisfies ExportedHandler<Env>;

export default worker;
