"""Local-first scaffold and validator for the ``exorcist-cloud`` Cloudflare Worker demo.

Strictly enforces a ``$0.0`` cloud-spend contract:
- Generates a self-contained Worker (`src/index.ts`) configured solely for local
  ``wrangler dev --local`` execution.
- Never runs ``wrangler deploy`` / ``wrangler publish`` or makes outbound network calls.
- Applies Bucket-A sanitization (redacting local host paths and secret tokens) and
  HTML escaping before rendering any evidence payload.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CLOUD_SPEND_USD: float = 0.0
DEPLOY_POLICY: str = "tier_b_human_gate_required"
FORBIDDEN_AUTO_DEPLOY_COMMANDS: tuple[str, ...] = (
    "wrangler deploy",
    "wrangler publish",
    "npx wrangler deploy",
    "npx wrangler publish",
)
REQUIRED_SCAFFOLD_FILES: tuple[str, ...] = (
    "wrangler.jsonc",
    "src/index.ts",
    "exorcise_evidence.json",
    "package.json",
)
FORBIDDEN_WRANGLER_KEYS: tuple[str, ...] = (
    "routes",
    "triggers",
    "account_id",
)

_WINDOWS_PATH_RE = re.compile(r"\b[A-Za-z]:[\\/][^\s\"'`<>|),;]+")
_POSIX_HOME_RE = re.compile(r"/(?:Users|home)/[^\s\"'`<>|),;]+")
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-or-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{12,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{8,}"),
    re.compile(r"(?i)\b(api[_-]?key|token|secret)\s*=\s*['\"]?[A-Za-z0-9._\-]{6,}['\"]?"),
)

_REDACTED_PATH = "[REDACTED_LOCAL_PATH]"
_REDACTED_SECRET = "[REDACTED_SECRET]"


@dataclass(frozen=True)
class ScaffoldResult:
    """Receipt returned by :func:`scaffold_exorcist_cloud`."""

    target_dir: Path
    files_written: list[str]
    cloud_spend_usd: float = CLOUD_SPEND_USD
    deploy_policy: str = DEPLOY_POLICY
    auto_deploy_executed: bool = False


@dataclass(frozen=True)
class ValidationResult:
    """Receipt returned by :func:`validate_scaffold`."""

    ok: bool
    target_dir: Path
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    cloud_spend_usd: float = CLOUD_SPEND_USD
    deploy_commands_found: list[str] = field(default_factory=list)


def sanitize_text(text: str) -> str:
    """Redact local host paths and common secret/token formats from ``text``."""
    sanitized = _WINDOWS_PATH_RE.sub(_REDACTED_PATH, text)
    sanitized = _POSIX_HOME_RE.sub(_REDACTED_PATH, sanitized)
    for pattern in _SECRET_PATTERNS:
        sanitized = pattern.sub(_REDACTED_SECRET, sanitized)
    return sanitized


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        return sanitize_text(value)
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    if isinstance(value, dict):
        return {
            sanitize_text(str(k)): _sanitize_value(v)
            for k, v in value.items()
        }
    return value


def sanitize_evidence_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Recursively sanitize a JSON-compatible evidence payload."""
    result = _sanitize_value(payload)
    if not isinstance(result, dict):
        raise TypeError("evidence payload must be a dict")
    return result


def build_sample_evidence() -> dict[str, Any]:
    """Return a Bucket-A-clean sample ``exorcise_evidence.json`` payload."""
    return {
        "schema_version": "1.0",
        "demo": "exorcist-cloud-demo",
        "cloud_spend_usd": CLOUD_SPEND_USD,
        "deploy_policy": DEPLOY_POLICY,
        "summary": {
            "files_scanned": 142,
            "cruft_removed": 11,
            "invariants_preserved": 28,
            "bucket_a_clean": True,
        },
        "findings": [
            {
                "id": "EX-001",
                "severity": "info",
                "category": "dead-shim",
                "path": "legacy/compat_wrapper.py",
                "action": "removed",
                "note": "Replaced deprecated compatibility shim with direct import.",
            },
            {
                "id": "EX-002",
                "severity": "info",
                "category": "stale-doc",
                "path": "docs/archived_checklist.md",
                "action": "archived",
                "note": "Consolidated superseded release checklist into docs/RELEASE.md.",
            },
            {
                "id": "EX-003",
                "severity": "guard",
                "category": "safety-invariant",
                "path": "guards/public_hygiene.py",
                "action": "preserved",
                "note": "Active Bucket-A secret and local-path gate retained intact.",
            },
        ],
    }


def build_wrangler_jsonc(worker_name: str = "exorcist-cloud-demo") -> str:
    """Generate a local-only ``wrangler.jsonc`` with zero deploy routes or bindings."""
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "-", worker_name).strip("-") or "exorcist-cloud-demo"
    return (
        "// Local-first exorcist-cloud Cloudflare Worker configuration.\n"
        "// Cloud spend policy: $0.0 local-only via `npx wrangler dev --local`.\n"
        "// Tier-B human deployment gate is required before any remote deploy.\n"
        "{\n"
        f'  "name": "{clean_name}",\n'
        '  "main": "src/index.ts",\n'
        '  "compatibility_date": "2026-01-01",\n'
        '  "observability": {\n'
        '    "enabled": false\n'
        "  }\n"
        "}\n"
    )


def build_package_json(worker_name: str = "exorcist-cloud-demo") -> str:
    """Generate ``package.json`` with local-only dev script and blocked deploy script."""
    clean_name = re.sub(r"[^a-zA-Z0-9_-]", "-", worker_name).strip("-") or "exorcist-cloud-demo"
    pkg = {
        "name": clean_name,
        "version": "0.1.0",
        "private": True,
        "type": "module",
        "scripts": {
            "dev": "wrangler dev --local",
            "deploy": (
                "node -e \"console.error('BLOCKED: Tier-B human gate required before remote deploy "
                "(cloud_spend_usd=0.0).'); process.exit(1);\""
            ),
        },
    }
    return json.dumps(pkg, indent=2) + "\n"


def build_worker_ts() -> str:
    """Return a self-contained, XSS-safe, zero-outbound-fetch Cloudflare Worker."""
    return r"""import rawEvidence from "../exorcise_evidence.json";

export interface EvidenceFinding {
  id: string;
  severity: string;
  category: string;
  path: string;
  action: string;
  note: string;
}

export interface EvidencePayload {
  schema_version?: string;
  demo?: string;
  cloud_spend_usd?: number;
  deploy_policy?: string;
  summary?: Record<string, unknown>;
  findings?: EvidenceFinding[];
  [key: string]: unknown;
}

const REDACTED_PATH = "[REDACTED_LOCAL_PATH]";
const REDACTED_SECRET = "[REDACTED_SECRET]";

const WINDOWS_PATH_RE = /\b[A-Za-z]:[\\/][^\s"'`<>|),;]+/g;
const POSIX_HOME_RE = /\/(?:Users|home)\/[^\s"'`<>|),;]+/g;
const SECRET_PATTERNS: RegExp[] = [
  /\bsk-or-[A-Za-z0-9_-]{8,}\b/g,
  /\bsk-[A-Za-z0-9_-]{12,}\b/g,
  /\bghp_[A-Za-z0-9]{12,}\b/g,
  /\bgithub_pat_[A-Za-z0-9_]{12,}\b/g,
  /\bAKIA[0-9A-Z]{12,}\b/g,
  /\bBearer\s+[A-Za-z0-9._\-]{8,}/gi,
  /\b(?:api[_-]?key|token|secret)\s*=\s*['"]?[A-Za-z0-9._\-]{6,}['"]?/gi,
];

export function sanitizeText(input: string): string {
  let out = input.replace(WINDOWS_PATH_RE, REDACTED_PATH);
  out = out.replace(POSIX_HOME_RE, REDACTED_PATH);
  for (const pattern of SECRET_PATTERNS) {
    pattern.lastIndex = 0;
    out = out.replace(pattern, REDACTED_SECRET);
  }
  return out;
}

export function sanitizeEvidence(value: unknown): unknown {
  if (typeof value === "string") {
    return sanitizeText(value);
  }
  if (Array.isArray(value)) {
    return value.map((item) => sanitizeEvidence(item));
  }
  if (value !== null && typeof value === "object") {
    const clean: Record<string, unknown> = {};
    for (const [key, entry] of Object.entries(value as Record<string, unknown>)) {
      clean[sanitizeText(key)] = sanitizeEvidence(entry);
    }
    return clean;
  }
  return value;
}

export function escapeHtml(input: string): string {
  return input
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

export function renderDashboardHtml(payload: EvidencePayload): string {
  const safePayload = sanitizeEvidence(payload) as EvidencePayload;
  const title = escapeHtml(String(safePayload.demo ?? "exorcist-cloud-demo"));
  const policy = escapeHtml(String(safePayload.deploy_policy ?? "tier_b_human_gate_required"));
  const findings = Array.isArray(safePayload.findings) ? safePayload.findings : [];

  const rows = findings
    .map((item) => {
      const id = escapeHtml(String(item.id ?? ""));
      const severity = escapeHtml(String(item.severity ?? ""));
      const category = escapeHtml(String(item.category ?? ""));
      const path = escapeHtml(String(item.path ?? ""));
      const action = escapeHtml(String(item.action ?? ""));
      const note = escapeHtml(String(item.note ?? ""));
      return (
        "<tr>" +
        `<td>${id}</td>` +
        `<td>${severity}</td>` +
        `<td>${category}</td>` +
        `<td><code>${path}</code></td>` +
        `<td>${action}</td>` +
        `<td>${note}</td>` +
        "</tr>"
      );
    })
    .join("\n");

  const summaryJson = escapeHtml(JSON.stringify(safePayload.summary ?? {}, null, 2));

  return (
    "<!doctype html>\n" +
    '<html lang="en">\n' +
    "<head>\n" +
    '  <meta charset="utf-8" />\n' +
    `  <title>${title}</title>\n` +
    "</head>\n" +
    "<body>\n" +
    `  <h1>${title}</h1>\n` +
    `  <p>Local-first demo | cloud_spend_usd: 0.0 | deploy_policy: ${policy}</p>\n` +
    `  <pre>${summaryJson}</pre>\n` +
    "  <table>\n" +
    "    <thead><tr><th>ID</th><th>Severity</th><th>Category</th><th>Path</th><th>Action</th><th>Note</th></tr></thead>\n" +
    `    <tbody>\n${rows}\n    </tbody>\n` +
    "  </table>\n" +
    "</body>\n" +
    "</html>\n"
  );
}

export default {
  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    const evidence = sanitizeEvidence(rawEvidence) as EvidencePayload;

    if (request.method === "GET" && url.pathname === "/health") {
      return new Response(
        JSON.stringify({
          ok: true,
          cloud_spend_usd: 0.0,
          deploy_policy: "tier_b_human_gate_required",
        }),
        { headers: { "content-type": "application/json; charset=utf-8" } },
      );
    }

    if (request.method === "GET" && url.pathname === "/evidence.json") {
      return new Response(JSON.stringify(evidence, null, 2), {
        headers: { "content-type": "application/json; charset=utf-8" },
      });
    }

    if (request.method === "POST" && url.pathname === "/preview") {
      const body = (await request.json()) as EvidencePayload;
      const html = renderDashboardHtml(body);
      return new Response(html, {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    }

    if (request.method === "GET" && url.pathname === "/") {
      const html = renderDashboardHtml(evidence);
      return new Response(html, {
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    }

    return new Response(JSON.stringify({ error: "not_found" }), {
      status: 404,
      headers: { "content-type": "application/json; charset=utf-8" },
    });
  },
};
"""


def strip_jsonc_comments(text: str) -> str:
    """Strip ``//`` and ``/* ... */`` comments outside JSON string literals."""
    out: list[str] = []
    i = 0
    length = len(text)
    in_string = False
    escaped = False

    while i < length:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < length else ""

        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and nxt == "/":
            i += 2
            while i < length and text[i] != "\n":
                i += 1
            continue

        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < length and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def scaffold_exorcist_cloud(
    target_dir: Path | str,
    *,
    worker_name: str = "exorcist-cloud-demo",
    evidence: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> ScaffoldResult:
    """Write the local-only ``exorcist-cloud`` demo scaffold into ``target_dir``."""
    root = Path(target_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / "src").mkdir(parents=True, exist_ok=True)

    payload = sanitize_evidence_payload(
        evidence if evidence is not None else build_sample_evidence()
    )
    file_contents: dict[str, str] = {
        "wrangler.jsonc": build_wrangler_jsonc(worker_name),
        "src/index.ts": build_worker_ts(),
        "exorcise_evidence.json": json.dumps(payload, indent=2) + "\n",
        "package.json": build_package_json(worker_name),
    }

    written: list[str] = []
    for rel_path, content in file_contents.items():
        dest = root / rel_path
        if dest.exists() and not overwrite:
            raise FileExistsError(f"Refusing to overwrite existing file: {rel_path}")
        dest.write_text(content, encoding="utf-8")
        written.append(rel_path)

    return ScaffoldResult(
        target_dir=root,
        files_written=written,
        cloud_spend_usd=CLOUD_SPEND_USD,
        deploy_policy=DEPLOY_POLICY,
        auto_deploy_executed=False,
    )


def _find_deploy_commands(pkg: dict[str, Any]) -> list[str]:
    scripts = pkg.get("scripts")
    if not isinstance(scripts, dict):
        return []
    found: list[str] = []
    for script_name, cmd in scripts.items():
        if not isinstance(cmd, str):
            continue
        lower = cmd.lower()
        for forbidden in FORBIDDEN_AUTO_DEPLOY_COMMANDS:
            if forbidden in lower:
                found.append(f"{script_name}: {cmd}")
                break
    return found


def validate_scaffold(target_dir: Path | str) -> ValidationResult:
    """Validate an ``exorcist-cloud`` scaffold for zero-spend and Bucket-A safety."""
    root = Path(target_dir)
    errors: list[str] = []
    warnings: list[str] = []
    deploy_commands_found: list[str] = []

    for rel_path in REQUIRED_SCAFFOLD_FILES:
        if not (root / rel_path).is_file():
            errors.append(f"missing required file: {rel_path}")

    wrangler_path = root / "wrangler.jsonc"
    if wrangler_path.is_file():
        raw_wrangler = wrangler_path.read_text(encoding="utf-8")
        try:
            wrangler_data = json.loads(strip_jsonc_comments(raw_wrangler))
        except json.JSONDecodeError as exc:
            errors.append(f"invalid wrangler.jsonc: {exc}")
        else:
            if not isinstance(wrangler_data, dict):
                errors.append("wrangler.jsonc root must be a JSON object")
            else:
                for key in FORBIDDEN_WRANGLER_KEYS:
                    if key in wrangler_data:
                        errors.append(f"forbidden remote-deploy key in wrangler.jsonc: {key}")

    package_path = root / "package.json"
    if package_path.is_file():
        try:
            pkg_data = json.loads(package_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"invalid package.json: {exc}")
        else:
            if isinstance(pkg_data, dict):
                deploy_commands_found = _find_deploy_commands(pkg_data)
                if deploy_commands_found:
                    errors.append(
                        f"runnable deploy command(s) in package.json: {deploy_commands_found}"
                    )
            else:
                errors.append("package.json root must be a JSON object")

    evidence_path = root / "exorcise_evidence.json"
    if evidence_path.is_file():
        raw_evidence = evidence_path.read_text(encoding="utf-8")
        try:
            json.loads(raw_evidence)
        except json.JSONDecodeError as exc:
            errors.append(f"invalid exorcise_evidence.json: {exc}")
        if sanitize_text(raw_evidence) != raw_evidence:
            errors.append("exorcise_evidence.json contains unredacted local paths or secrets")

    worker_path = root / "src/index.ts"
    if worker_path.is_file():
        worker_src = worker_path.read_text(encoding="utf-8")
        if "sanitizeEvidence" not in worker_src or "sanitizeText" not in worker_src:
            errors.append("src/index.ts missing sanitization helpers")
        if "escapeHtml" not in worker_src:
            errors.append("src/index.ts missing HTML escaping helper")
        worker_src_no_handler = re.sub(r"\basync\s+fetch\s*\(", "", worker_src)
        if re.search(r"\bfetch\s*\(", worker_src_no_handler):
            errors.append("src/index.ts must not make outbound fetch() calls")

    return ValidationResult(
        ok=not errors,
        target_dir=root,
        errors=errors,
        warnings=warnings,
        cloud_spend_usd=CLOUD_SPEND_USD,
        deploy_commands_found=deploy_commands_found,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="exorcist_cloud_scaffold",
        description="Local-first ($0 spend) exorcist-cloud Cloudflare Worker scaffold tool.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    scaffold_p = sub.add_parser("scaffold", help="Generate local-only Worker demo files.")
    scaffold_p.add_argument("--target", required=True, help="Output directory for the scaffold.")
    scaffold_p.add_argument(
        "--worker-name",
        default="exorcist-cloud-demo",
        help="Worker name for wrangler.jsonc and package.json.",
    )
    scaffold_p.add_argument(
        "--overwrite",
        action="store_true",
        help="Allow overwriting existing scaffold files.",
    )

    validate_p = sub.add_parser("validate", help="Validate an existing scaffold directory.")
    validate_p.add_argument("--target", required=True, help="Scaffold directory to validate.")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``scaffold`` and ``validate`` (never accepts ``--deploy``)."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "scaffold":
        result = scaffold_exorcist_cloud(
            args.target,
            worker_name=args.worker_name,
            overwrite=args.overwrite,
        )
        print(
            json.dumps(
                {
                    "ok": True,
                    "target_dir": str(result.target_dir),
                    "files_written": result.files_written,
                    "cloud_spend_usd": result.cloud_spend_usd,
                    "deploy_policy": result.deploy_policy,
                    "auto_deploy_executed": result.auto_deploy_executed,
                },
                indent=2,
            )
        )
        return 0

    if args.command == "validate":
        result = validate_scaffold(args.target)
        print(
            json.dumps(
                {
                    "ok": result.ok,
                    "target_dir": str(result.target_dir),
                    "errors": result.errors,
                    "warnings": result.warnings,
                    "cloud_spend_usd": result.cloud_spend_usd,
                    "deploy_commands_found": result.deploy_commands_found,
                },
                indent=2,
            )
        )
        return 0 if result.ok else 1

    return 2


if __name__ == "__main__":
    sys.exit(main())
