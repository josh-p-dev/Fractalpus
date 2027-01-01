"""Sovereign Investigative Humanizer — 100% standalone outside Antigravity.

Composes a 5-stage SmartScript-of-SmartScripts pipeline using pure Python
stdlib + OpenRouter (``deepseek/deepseek-v4.1-flash-1214``) with parallel
read-only tool calling and deterministic S0 fail-open fallbacks:

1. Portal 1 — ``anchor_factual_claims`` (Blood S0, $0)
2. Portal 2 — ``run_readonly_investigation`` (OpenRouter parallel tool calls)
3. Portal 3 — ``triage_audience_and_metaphor`` (Jev 1.16 S1 + S0 fallback)
4. Portal 4 — ``compose_narrative_prose`` (Specialized storyteller prompt)
5. Portal 5 — ``verify_claim_preservation`` (Blood S0 fidelity & leak gate)
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    _redact_messages,
    select_provider_route,
)
from fractalpus.quality.deliverable_qa_gate import (
    validate_deliverable_qa_receipt,
    verify_deliverable_qa,
    write_deliverable_qa_receipt,
)

__all__ = [
    "AudienceProfile",
    "ClaimAnchor",
    "ENGINE_OFFLINE_DETERMINISTIC",
    "ENGINE_OPENROUTER_INVESTIGATIVE",
    "InvestigationDossier",
    "InvestigativeHumanizeReceipt",
    "OPENROUTER_CHAT_URL",
    "OPENROUTER_MODEL",
    "anchor_factual_claims",
    "compose_narrative_prose",
    "detect_secret_or_path_leaks",
    "git_recent_commits",
    "investigate_and_humanize",
    "read_mission_state",
    "read_repo_excerpt",
    "run_readonly_investigation",
    "scrub_egress_text",
    "search_repo_pattern",
    "triage_audience_and_metaphor",
    "verify_claim_preservation",
]

OPENROUTER_CHAT_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214"
ENGINE_OPENROUTER_INVESTIGATIVE = "standalone_openrouter_investigative_deepseek_v4_1_1214"
ENGINE_OFFLINE_DETERMINISTIC = "standalone_offline_deterministic_s0"

_METAPHOR_DESCRIPTIONS: dict[str, str] = {
    "kitchen": "a busy restaurant kitchen brigade (head chef, line cooks, prep stations, ticket rail)",
    "pit_crew": "a Formula 1 pit crew (race engineer, wheel-gun specialists, pit bays, lollipop release)",
    "organism": "a living biological organism (nervous system, specialized cells, immune gates, reflexes)",
}

_SENSITIVE_FILENAME_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\.env($|\.)", re.IGNORECASE),
    re.compile(r".*key.*\.txt$", re.IGNORECASE),
    re.compile(r".*apikey.*", re.IGNORECASE),
    re.compile(r".*\.(pem|key|p12|pfx)$", re.IGNORECASE),
    re.compile(r"^secrets?\.json$", re.IGNORECASE),
    re.compile(r"^id_(rsa|ed25519|ecdsa)(\.pub)?$", re.IGNORECASE),
)

_SECRET_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openrouter_key", re.compile(r"\bsk-or-v1-[A-Za-z0-9_-]{8,}\b")),
    ("api_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{12,}\b")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._-]{12,}\b")),
    ("windows_user_path", re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`]+", re.IGNORECASE)),
    ("unix_user_path", re.compile(r"/(?:Users|home)/[^/\s\"'`]+")),
)

_METRIC_RE = re.compile(
    r"(?:\$\d+(?:,\d{3})*(?:\.\d+)?(?:\s*[kKmMbB])?\b|\b\d+(?:\.\d+)?\s*(?:ms|s|sec|min|%|x)\b|\b\d+/\d+\b)"
)
_PR_ISSUE_RE = re.compile(r"(?<!\w)#\d+\b")
_HONESTY_STATE_RE = re.compile(
    r"\b(?:LIVE_VERIFIED|VERIFIED_LIVE|MERGED|TESTED|IMPLEMENTED|PLANNED|INTENDED)\b"
)
_JARGON_TERMS: tuple[str, ...] = (
    "orchestrator",
    "subagent",
    "worktree",
    "smartscript",
    "merge train",
    "circuit breaker",
    "telemetry",
    "stigmergic",
    "pheromone",
    "fail-closed",
    "idempotent",
    "backpressure",
    "conformal",
    "autophagy",
    "monorepo",
    "heuristic",
    "deterministic",
    "ephemeral",
)

_INVESTIGATION_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_repo_excerpt",
            "description": "Read a bounded line range from a repository file (read-only, sandboxed).",
            "parameters": {
                "type": "object",
                "properties": {
                    "rel_path": {"type": "string", "description": "Repo-relative file path."},
                    "start_line": {"type": "integer", "default": 1},
                    "max_lines": {"type": "integer", "default": 80},
                },
                "required": ["rel_path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_recent_commits",
            "description": "List recent git commit subjects and short hashes in this repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "default": 10},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_mission_state",
            "description": "Read a sanitized summary of .ops/CURRENT.md and .ops/MISSION.json.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_repo_pattern",
            "description": "Search for a text or regex pattern within a repo subdirectory (read-only).",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex or literal substring."},
                    "subdir": {"type": "string", "default": "fractalpus"},
                    "max_hits": {"type": "integer", "default": 15},
                },
                "required": ["pattern"],
            },
        },
    },
]

STORYTELLER_SYSTEM_PROMPT = """You are a master technical storyteller and investigative journalist.
Your job is NOT to do a robotic paragraph-by-paragraph synonym swap.
Instead, you synthesize the verified repository investigation and factual anchors into warm, vivid,
human-centered prose with:
- Genuine warmth, dry humor, and natural rapport tailored to the reader's fatigue level.
- One extensible metaphor woven coherently across the whole piece (with callbacks, never mixed metaphors).
- Crystal-clear explanation of WHY the work matters in the real world.
- STRICT Honesty Ladder fidelity: preserve every anchored metric, PR/issue number, and verification state
  (e.g., MERGED, LIVE_VERIFIED, PLANNED) verbatim. Never invent wins, numbers, or claims.
- Zero raw secrets, API tokens, or local machine user paths.
"""

ClientFn = Callable[[dict[str, Any]], dict[str, Any]]
JevFn = Callable[[str, Mapping[str, Any]], Mapping[str, Any]]


@dataclass(frozen=True)
class ClaimAnchor:
    """A deterministic factual anchor extracted before narrative composition."""

    kind: str
    raw: str
    normalized: str

    def to_dict(self) -> dict[str, str]:
        return {"kind": self.kind, "raw": self.raw, "normalized": self.normalized}


@dataclass(frozen=True)
class InvestigationDossier:
    """Grounded context gathered by read-only repository investigation."""

    topic: str
    facts_verified: list[str]
    files_inspected: list[str]
    tool_calls_made: int
    why_it_matters: str
    rounds_used: int = 0
    used_openrouter: bool = False
    estimated_cost_usd: float = 0.0
    verified_tool_evidence: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "facts_verified": list(self.facts_verified),
            "files_inspected": list(self.files_inspected),
            "tool_calls_made": self.tool_calls_made,
            "why_it_matters": self.why_it_matters,
            "rounds_used": self.rounds_used,
            "used_openrouter": self.used_openrouter,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
        }


@dataclass(frozen=True)
class AudienceProfile:
    """Audience fatigue, jargon density, and extensible metaphor selection."""

    audience: str
    jargon_score: float
    fatigue_level: str
    metaphor: str
    tone_guidance: str
    triage_engine: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "audience": self.audience,
            "jargon_score": round(self.jargon_score, 2),
            "fatigue_level": self.fatigue_level,
            "metaphor": self.metaphor,
            "tone_guidance": self.tone_guidance,
            "triage_engine": self.triage_engine,
        }


@dataclass(frozen=True)
class InvestigativeHumanizeReceipt:
    """Full receipt emitted by Portal 5 after fidelity and leak verification."""

    prose: str
    metaphor: str
    files_inspected: list[str]
    tool_calls_made: int
    claims_anchored: list[dict[str, str]]
    claims_preserved_ratio: float
    secret_leak_count: int
    engine: str
    standalone_outside_harness: bool
    estimated_cost_usd: float
    audience_profile: dict[str, Any]
    dossier: dict[str, Any]
    ok: bool = True
    deliverable_qa_ok: bool = True
    deliverable_qa_status: str = "pass"
    deliverable_qa_errors: tuple[str, ...] | list[str] = ()
    offending_spans: tuple[dict[str, Any], ...] | list[dict[str, Any]] = ()
    deliverable_qa_receipt: dict[str, Any] | None = None
    blocked: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "prose": self.prose,
            "metaphor": self.metaphor,
            "files_inspected": list(self.files_inspected),
            "tool_calls_made": self.tool_calls_made,
            "claims_anchored": list(self.claims_anchored),
            "claims_preserved_ratio": round(self.claims_preserved_ratio, 4),
            "secret_leak_count": self.secret_leak_count,
            "engine": self.engine,
            "standalone_outside_harness": self.standalone_outside_harness,
            "estimated_cost_usd": round(self.estimated_cost_usd, 6),
            "audience_profile": dict(self.audience_profile),
            "dossier": dict(self.dossier),
            "ok": bool(self.ok),
            "deliverable_qa_ok": bool(self.deliverable_qa_ok),
            "deliverable_qa_status": self.deliverable_qa_status,
            "deliverable_qa_errors": list(self.deliverable_qa_errors),
            "offending_spans": list(self.offending_spans),
            "deliverable_qa_receipt": (
                dict(self.deliverable_qa_receipt)
                if isinstance(self.deliverable_qa_receipt, Mapping)
                else self.deliverable_qa_receipt
            ),
            "blocked": bool(self.blocked),
            "error": self.error,
        }


def detect_secret_or_path_leaks(text: str) -> list[str]:
    """Return labels of any secret tokens or local user paths found in ``text``."""
    hits: list[str] = []
    for label, pattern in _SECRET_LEAK_PATTERNS:
        if pattern.search(text or ""):
            hits.append(label)
    return hits


def scrub_egress_text(text: str) -> str:
    """Scrub secret tokens and machine-local user paths before external egress."""
    cleaned = text or ""
    for label, pattern in _SECRET_LEAK_PATTERNS:
        replacement = "<REDACTED_USER_PATH>" if "path" in label else "<REDACTED_SECRET>"
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def _is_sensitive_filename(name: str) -> bool:
    return any(pat.match(name) for pat in _SENSITIVE_FILENAME_PATTERNS)


def _validate_safe_repo_path(repo_root: Path, rel_path: str) -> Path:
    """Validate that ``rel_path`` stays strictly inside ``repo_root`` and is non-sensitive."""
    raw = (rel_path or "").strip()
    if not raw:
        raise ValueError("rel_path must not be empty")
    candidate_rel = Path(raw)
    if candidate_rel.is_absolute() or ".." in candidate_rel.parts:
        raise PermissionError(f"Path traversal or absolute path blocked: {raw}")

    root_resolved = repo_root.resolve()
    target = (root_resolved / candidate_rel).resolve()
    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"Path escapes repo_root: {raw}") from exc

    for part in target.relative_to(root_resolved).parts:
        if _is_sensitive_filename(part):
            raise PermissionError(f"Access to sensitive file blocked: {raw}")
    return target


def read_repo_excerpt(
    repo_root: Path | str,
    rel_path: str,
    start_line: int = 1,
    max_lines: int = 80,
) -> dict[str, Any]:
    """Read-only, sandboxed file excerpt reader with secret/path scrubbing."""
    root = Path(repo_root)
    try:
        target = _validate_safe_repo_path(root, rel_path)
    except (PermissionError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "rel_path": rel_path}

    if not target.is_file():
        return {"ok": False, "error": f"File not found: {rel_path}", "rel_path": rel_path}

    start = max(1, int(start_line))
    limit = max(1, min(200, int(max_lines)))
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as exc:
        return {"ok": False, "error": str(exc), "rel_path": rel_path}

    chunk = lines[start - 1 : start - 1 + limit]
    excerpt = scrub_egress_text("\n".join(chunk))
    return {
        "ok": True,
        "rel_path": str(target.relative_to(root.resolve())).replace("\\", "/"),
        "start_line": start,
        "end_line": start + len(chunk) - 1 if chunk else start,
        "total_lines": len(lines),
        "excerpt": excerpt,
    }


def git_recent_commits(repo_root: Path | str, limit: int = 10) -> dict[str, Any]:
    """Read recent git commit subjects in ``repo_root`` (read-only, scrubbed)."""
    root = Path(repo_root).resolve()
    capped = max(1, min(30, int(limit)))
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "log", f"-n{capped}", "--oneline"],
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"ok": False, "error": str(exc), "commits": []}

    if proc.returncode != 0:
        return {"ok": False, "error": scrub_egress_text(proc.stderr.strip()), "commits": []}

    commits = [scrub_egress_text(line.strip()) for line in proc.stdout.splitlines() if line.strip()]
    return {"ok": True, "commits": commits}


def read_mission_state(repo_root: Path | str) -> dict[str, Any]:
    """Read a sanitized summary of ``.ops/CURRENT.md`` and ``.ops/MISSION.json``."""
    root = Path(repo_root).resolve()
    out: dict[str, Any] = {"ok": True, "current_md_excerpt": "", "mission_json": {}}

    current_md = root / ".ops" / "CURRENT.md"
    if current_md.is_file():
        try:
            lines = current_md.read_text(encoding="utf-8", errors="replace").splitlines()[:40]
            out["current_md_excerpt"] = scrub_egress_text("\n".join(lines))
        except OSError:
            pass

    mission_json = root / ".ops" / "MISSION.json"
    if mission_json.is_file():
        try:
            raw = json.loads(mission_json.read_text(encoding="utf-8", errors="replace"))
            if isinstance(raw, Mapping):
                sanitized = {
                    k: scrub_egress_text(str(v))
                    for k, v in raw.items()
                    if k in {"mission", "status", "phase", "goal", "active_shift", "updated_at"}
                }
                out["mission_json"] = sanitized
        except (OSError, json.JSONDecodeError):
            pass

    return out


def search_repo_pattern(
    repo_root: Path | str,
    pattern: str,
    subdir: str = "fractalpus",
    max_hits: int = 15,
) -> dict[str, Any]:
    """Search for a regex or literal pattern within a sandboxed repo subdirectory."""
    root = Path(repo_root).resolve()
    if not (pattern or "").strip():
        return {"ok": False, "error": "pattern must not be empty", "hits": []}
    try:
        base = _validate_safe_repo_path(root, subdir) if subdir and subdir != "." else root
    except (PermissionError, ValueError) as exc:
        return {"ok": False, "error": str(exc), "hits": []}

    if not base.exists():
        return {"ok": False, "error": f"Directory not found: {subdir}", "hits": []}

    try:
        compiled = re.compile(pattern, re.IGNORECASE)
    except re.error:
        compiled = re.compile(re.escape(pattern), re.IGNORECASE)

    capped = max(1, min(50, int(max_hits)))
    hits: list[dict[str, Any]] = []
    skip_dirs = {".git", ".venv", "venv", "node_modules", "__pycache__", ".ops"}

    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs and not d.startswith(".")]
        for fname in filenames:
            if _is_sensitive_filename(fname):
                continue
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in {".py", ".md", ".json", ".toml", ".yaml", ".yml", ".rs", ".ts"}:
                continue
            try:
                content = fpath.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for idx, line in enumerate(content.splitlines(), start=1):
                if compiled.search(line):
                    hits.append(
                        {
                            "rel_path": str(fpath.relative_to(root)).replace("\\", "/"),
                            "line": idx,
                            "text": scrub_egress_text(line.strip()[:200]),
                        }
                    )
                    if len(hits) >= capped:
                        return {"ok": True, "hits": hits, "truncated": True}

    return {"ok": True, "hits": hits, "truncated": False}


def _resolve_openrouter_key(explicit_key: str | None = None) -> str | None:
    if explicit_key and explicit_key.strip():
        return explicit_key.strip()
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                key = str(data.get("openrouter_api_key") or "").strip()
                if key:
                    return key
        except (OSError, json.JSONDecodeError):
            return None
    return None


def _http_openrouter_call(
    payload: dict[str, Any],
    *,
    api_url: str = OPENROUTER_CHAT_URL,
    api_key: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Execute an OpenRouter chat completion via the unified ``OpenRouterClient``.

    Preserves PR #3087 ``sort="price"`` ``:floor`` routing, persistent disk cache,
    egress redaction, and zero invented caps.
    """
    key = _resolve_openrouter_key(api_key)
    if not key:
        raise RuntimeError("No OpenRouter API key configured")

    is_loopback = api_url.startswith(("http://127.0.0.1", "http://localhost"))
    client = OpenRouterClient(
        api_key=key,
        endpoint=api_url,
        default_model=str(payload.get("model") or OPENROUTER_MODEL),
        auto_provider_routing=True,
        cache_enabled=not is_loopback,
        redact_egress=True,
        fail_open=False,
        timeout_seconds=timeout_s,
    )
    messages = payload.get("messages") or []
    model = str(payload.get("model") or OPENROUTER_MODEL)
    temperature = float(payload.get("temperature", 0.2))
    max_tokens = payload.get("max_tokens")
    tools = payload.get("tools")
    provider = payload.get("provider")
    response_format = payload.get("response_format")
    reasoning = payload.get("reasoning")
    if isinstance(tools, Sequence) and len(tools) > 0:
        outbound_messages = _redact_messages(messages)
        outbound_provider = (
            dict(provider)
            if isinstance(provider, Mapping)
            else select_provider_route(
                daily_budget_usd=None,
                auto_provider_routing=True,
                require_parameters=True,
            )["provider"]
        )
        outbound_payload: dict[str, Any] = {
            "model": model,
            "messages": outbound_messages,
            "temperature": temperature,
            "tools": [dict(t) for t in tools],
            "provider": outbound_provider,
        }
        if max_tokens is not None:
            outbound_payload["max_tokens"] = int(max_tokens)
        if "parallel_tool_calls" in payload:
            outbound_payload["parallel_tool_calls"] = bool(payload["parallel_tool_calls"])
        if "tool_choice" in payload and payload["tool_choice"] is not None:
            outbound_payload["tool_choice"] = payload["tool_choice"]
        if isinstance(response_format, Mapping):
            outbound_payload["response_format"] = dict(response_format)
        if isinstance(reasoning, Mapping):
            outbound_payload["reasoning"] = dict(reasoning)
        return client._post_chat_completions(outbound_payload, api_key=key)

    res, raw_resp = client._execute_completion(
        messages,
        model=model,
        temperature=temperature,
        max_tokens=int(max_tokens) if max_tokens is not None else None,
        response_format=response_format if isinstance(response_format, Mapping) else None,
        tools=None,
        provider=provider if isinstance(provider, Mapping) else None,
        reasoning=reasoning if isinstance(reasoning, Mapping) else None,
    )
    if isinstance(raw_resp, dict):
        return raw_resp
    return {
        "model": res.model,
        "choices": [{"message": {"role": "assistant", "content": res.text}}],
        "usage": {
            "prompt_tokens": res.input_tokens,
            "completion_tokens": res.output_tokens,
        },
        "cache_hit": res.cache_hit,
    }


def _estimate_cost_from_usage(body: Mapping[str, Any]) -> float:
    usage = body.get("usage")
    if not isinstance(usage, Mapping):
        return 0.0
    prompt_toks = float(usage.get("prompt_tokens") or 0)
    comp_toks = float(usage.get("completion_tokens") or 0)
    # Approximate DeepSeek Flash OpenRouter rate ($0.14/M in, $0.28/M out)
    return (prompt_toks * 0.14 + comp_toks * 0.28) / 1_000_000.0


# ---------------------------------------------------------------------------
# Portal 1 — Blood S0 ($0): Deterministic Factual Claim Anchoring
# ---------------------------------------------------------------------------
def anchor_factual_claims(source_text: str) -> list[ClaimAnchor]:
    """Deterministically extract numerical metrics, PR/issue IDs, and Honesty Ladder states."""
    text = source_text or ""
    anchors: list[ClaimAnchor] = []
    seen: set[tuple[str, str]] = set()

    for kind, pattern in (
        ("metric", _METRIC_RE),
        ("pr_issue", _PR_ISSUE_RE),
        ("honesty_state", _HONESTY_STATE_RE),
    ):
        for match in pattern.finditer(text):
            raw = match.group(0).strip()
            norm = raw.lower()
            key = (kind, norm)
            if key not in seen:
                seen.add(key)
                anchors.append(ClaimAnchor(kind=kind, raw=raw, normalized=norm))
    return anchors


# ---------------------------------------------------------------------------
# Portal 2 — OpenRouter Parallel Read-Only Investigation (+ Offline S0 Fallback)
# ---------------------------------------------------------------------------
def _execute_readonly_tool(
    repo_root: Path,
    name: str,
    arguments: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    inspected: list[str] = []
    if name == "read_repo_excerpt":
        res = read_repo_excerpt(
            repo_root,
            str(arguments.get("rel_path") or ""),
            start_line=int(arguments.get("start_line") or 1),
            max_lines=int(arguments.get("max_lines") or 80),
        )
        if res.get("ok") and res.get("rel_path"):
            inspected.append(str(res["rel_path"]))
        return res, inspected
    if name == "git_recent_commits":
        res = git_recent_commits(repo_root, limit=int(arguments.get("limit") or 10))
        return res, inspected
    if name == "read_mission_state":
        res = read_mission_state(repo_root)
        return res, inspected
    if name == "search_repo_pattern":
        res = search_repo_pattern(
            repo_root,
            str(arguments.get("pattern") or ""),
            subdir=str(arguments.get("subdir") or "fractalpus"),
            max_hits=int(arguments.get("max_hits") or 15),
        )
        if res.get("ok"):
            for hit in res.get("hits") or []:
                rp = hit.get("rel_path")
                if rp and rp not in inspected:
                    inspected.append(str(rp))
        return res, inspected
    return {"ok": False, "error": f"Unknown read-only tool: {name}"}, inspected


def _resolve_tool_pool_workers(call_count: int) -> int:
    """Derive tool pool concurrency from CPU count and call count."""
    return max(1, min(max(1, call_count), (os.cpu_count() or 4) * 2))


def run_readonly_investigation(
    topic: str,
    source_text: str,
    repo_root: Path | str,
    *,
    client_fn: ClientFn | None = None,
    max_rounds: int = 4,
    api_url: str | None = None,
    api_key: str | None = None,
    deterministic: bool = False,
) -> InvestigationDossier:
    """Gather grounded repo context via parallel OpenRouter tool calls (or offline S0 fallback)."""
    root = Path(repo_root).resolve()
    safe_topic = scrub_egress_text(topic or "engineering update")
    safe_source = scrub_egress_text(source_text or "")

    caller: ClientFn | None = None
    if not deterministic:
        if client_fn is not None:
            caller = client_fn
        elif _resolve_openrouter_key(api_key):
            target_url = api_url or OPENROUTER_CHAT_URL
            caller = lambda payload: _http_openrouter_call(  # noqa: E731
                payload, api_url=target_url, api_key=api_key
            )

    if caller is None:
        # Clean fail-open offline deterministic investigation fallback
        mission = read_mission_state(root)
        commits = git_recent_commits(root, limit=5)
        facts: list[str] = []
        verified_evidence: list[str] = []
        if commits.get("ok") and commits.get("commits"):
            commits_line = f"Recent commits: {'; '.join(commits['commits'][:3])}"
            facts.append(commits_line)
            verified_evidence.append(commits_line)
        if mission.get("mission_json"):
            mission_line = f"Mission state: {json.dumps(mission['mission_json'], sort_keys=True)}"
            facts.append(mission_line)
            verified_evidence.append(mission_line)
        if mission.get("current_md_excerpt"):
            verified_evidence.append(str(mission["current_md_excerpt"]))
        if not facts:
            facts.append(f"Grounded directly in provided source brief for '{safe_topic}'.")
        return InvestigationDossier(
            topic=safe_topic,
            facts_verified=facts,
            files_inspected=[],
            tool_calls_made=0,
            why_it_matters=f"Explains {safe_topic} clearly using verified local state without inventing claims.",
            rounds_used=0,
            used_openrouter=False,
            estimated_cost_usd=0.0,
            verified_tool_evidence=tuple(verified_evidence),
        )

    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "You are a read-only investigative researcher. Use the provided tools in parallel "
                "to verify facts in the repository before writing a concise investigation dossier. "
                "When done, return a short summary explaining verified facts and why this work matters."
            ),
        },
        {
            "role": "user",
            "content": f"Topic: {safe_topic}\n\nSource notes:\n{safe_source}",
        },
    ]

    files_inspected: list[str] = []
    facts_verified: list[str] = []
    verified_tool_evidence: list[str] = []
    tool_calls_made = 0
    total_cost = 0.0
    rounds_used = 0
    final_summary = ""

    for _round in range(max(1, int(max_rounds))):
        rounds_used += 1
        payload: dict[str, Any] = {
            "model": OPENROUTER_MODEL,
            "messages": messages,
            "tools": _INVESTIGATION_TOOLS,
            "parallel_tool_calls": True,
            "temperature": 0.2,
        }
        try:
            resp = caller(payload)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
            break

        total_cost += _estimate_cost_from_usage(resp)
        choices = resp.get("choices") or []
        if not choices or not isinstance(choices[0], Mapping):
            break
        msg = dict(choices[0].get("message") or {})
        messages.append(msg)

        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_summary = str(msg.get("content") or "").strip()
            break

        parsed_calls: list[tuple[str, str, dict[str, Any]]] = []
        for tc in tool_calls:
            tc_id = str(tc.get("id") or f"call_{tool_calls_made}")
            fn = tc.get("function") or {}
            fn_name = str(fn.get("name") or "")
            raw_args = fn.get("arguments") or "{}"
            try:
                args_dict = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
            except (json.JSONDecodeError, TypeError):
                args_dict = {}
            parsed_calls.append((tc_id, fn_name, args_dict))

        tool_calls_made += len(parsed_calls)
        with ThreadPoolExecutor(max_workers=_resolve_tool_pool_workers(len(parsed_calls))) as pool:
            futures = [
                (tc_id, fn_name, pool.submit(_execute_readonly_tool, root, fn_name, args_dict))
                for tc_id, fn_name, args_dict in parsed_calls
            ]
            for tc_id, fn_name, fut in futures:
                result_dict, inspected = fut.result()
                for fpath in inspected:
                    if fpath not in files_inspected:
                        files_inspected.append(fpath)
                if result_dict.get("ok"):
                    facts_verified.append(f"{fn_name}: ok ({len(inspected)} files)")
                    verified_tool_evidence.append(
                        scrub_egress_text(json.dumps(result_dict, sort_keys=True))
                    )
                else:
                    facts_verified.append(f"{fn_name}: blocked/error ({result_dict.get('error', '')})")
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": fn_name,
                        "content": scrub_egress_text(json.dumps(result_dict)),
                    }
                )

    if final_summary:
        facts_verified.append(scrub_egress_text(final_summary[:400]))

    return InvestigationDossier(
        topic=safe_topic,
        facts_verified=facts_verified or [f"Investigated topic '{safe_topic}'."],
        files_inspected=files_inspected,
        tool_calls_made=tool_calls_made,
        why_it_matters=scrub_egress_text(final_summary)
        or f"Connects {safe_topic} to concrete repository evidence.",
        rounds_used=rounds_used,
        used_openrouter=True,
        estimated_cost_usd=total_cost,
        verified_tool_evidence=tuple(verified_tool_evidence),
    )


# ---------------------------------------------------------------------------
# Portal 3 — Jev 1.16 S1 + S0 Fallback: Audience & Metaphor Triage
# ---------------------------------------------------------------------------
def _jargon_score_s0(text: str) -> float:
    words = re.findall(r"[A-Za-z0-9_'-]+", text or "")
    low = (text or "").lower()
    hits = sum(len(re.findall(rf"\b{re.escape(t)}\b", low)) for t in _JARGON_TERMS)
    density = (hits / max(1, len(words))) * 100.0
    return round(min(100.0, density * 12.0), 2)


def triage_audience_and_metaphor(
    dossier: InvestigationDossier,
    *,
    source_text: str = "",
    communication_profile: Mapping[str, Any] | None = None,
    audience: str = "exhausted_founder",
    metaphor: str | None = None,
    jev_fn: JevFn | None = None,
) -> AudienceProfile:
    """Score jargon density, audience fatigue, and select the active extensible metaphor."""
    combined = f"{dossier.topic}\n{source_text}\n{dossier.why_it_matters}"
    jargon_score = _jargon_score_s0(combined)

    profile_metaphor = (communication_profile or {}).get("metaphor")
    chosen_metaphor = (metaphor or profile_metaphor or "kitchen").strip() or "kitchen"

    fatigue_map = {
        "exhausted_founder": "high",
        "executive": "medium",
        "downstream_dev": "low",
    }
    fatigue_level = fatigue_map.get(audience, "medium")
    tone_map = {
        "exhausted_founder": "Warm, reassuring, brisk, with light humor and clear bottom-line impact.",
        "executive": "Crisp, outcome-focused, plain English with zero unnecessary plumbing.",
        "downstream_dev": "Collegial, concrete, honest about trade-offs, with vivid mental models.",
    }
    tone_guidance = tone_map.get(audience, tone_map["exhausted_founder"])
    triage_engine = "blood_s0_deterministic"

    if jev_fn is not None:
        try:
            jev_res = jev_fn(
                "triage_audience_and_metaphor",
                {
                    "audience": audience,
                    "jargon_score": jargon_score,
                    "preferred_metaphor": chosen_metaphor,
                },
            )
            if isinstance(jev_res, Mapping):
                chosen_metaphor = str(jev_res.get("metaphor") or chosen_metaphor)
                fatigue_level = str(jev_res.get("fatigue_level") or fatigue_level)
                tone_guidance = str(jev_res.get("tone_guidance") or tone_guidance)
                triage_engine = "hosted_jev_1_16_s1"
        except Exception:  # noqa: BLE001 — fail-open to S0
            pass

    return AudienceProfile(
        audience=audience,
        jargon_score=jargon_score,
        fatigue_level=fatigue_level,
        metaphor=chosen_metaphor,
        tone_guidance=tone_guidance,
        triage_engine=triage_engine,
    )


# ---------------------------------------------------------------------------
# Portal 4 — Specialized Storyteller Composer (OpenRouter + Deterministic S0)
# ---------------------------------------------------------------------------
def compose_narrative_prose(
    source_text: str,
    dossier: InvestigationDossier,
    anchors: Sequence[ClaimAnchor],
    audience_profile: AudienceProfile,
    *,
    client_fn: ClientFn | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    deterministic: bool = False,
) -> tuple[str, bool, float]:
    """Compose grounded, metaphor-coherent narrative prose preserving all ClaimAnchors."""
    safe_source = scrub_egress_text(source_text or "")
    metaphor_desc = _METAPHOR_DESCRIPTIONS.get(
        audience_profile.metaphor,
        f"an extensible '{audience_profile.metaphor}' metaphor",
    )
    anchor_list = ", ".join(a.raw for a in anchors) or "(none)"

    caller: ClientFn | None = None
    if not deterministic:
        if client_fn is not None:
            caller = client_fn
        elif _resolve_openrouter_key(api_key):
            target_url = api_url or OPENROUTER_CHAT_URL
            caller = lambda payload: _http_openrouter_call(  # noqa: E731
                payload, api_url=target_url, api_key=api_key
            )

    if caller is not None:
        user_prompt = (
            f"Topic: {dossier.topic}\n"
            f"Audience: {audience_profile.audience} (fatigue={audience_profile.fatigue_level})\n"
            f"Tone guidance: {audience_profile.tone_guidance}\n"
            f"Metaphor: {audience_profile.metaphor} — {metaphor_desc}\n"
            f"Files inspected: {', '.join(dossier.files_inspected) or 'none'}\n"
            f"Investigation summary: {dossier.why_it_matters}\n"
            f"REQUIRED factual anchors (must appear verbatim): {anchor_list}\n\n"
            f"Source material:\n{safe_source}"
        )
        payload = {
            "model": OPENROUTER_MODEL,
            "messages": [
                {"role": "system", "content": STORYTELLER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.55,
        }
        try:
            resp = caller(payload)
            choices = resp.get("choices") or []
            if choices and isinstance(choices[0], Mapping):
                content = str((choices[0].get("message") or {}).get("content") or "").strip()
                if content:
                    return scrub_egress_text(content), True, _estimate_cost_from_usage(resp)
        except (OSError, RuntimeError, ValueError, json.JSONDecodeError):
            pass

    # Deterministic S0 storyteller fallback
    inspected_note = (
        f"After checking {', '.join(dossier.files_inspected)}, "
        if dossier.files_inspected
        else ""
    )
    anchor_note = f" Verified receipts on the board: {anchor_list}." if anchors else ""
    prose = (
        f"Think of {dossier.topic} like {metaphor_desc}. "
        f"{inspected_note}{dossier.why_it_matters} "
        f"{safe_source.strip()}{anchor_note}"
    ).strip()
    return scrub_egress_text(prose), False, 0.0


# ---------------------------------------------------------------------------
# Portal 5 — Blood S0 Fidelity & Secret-Leak Verification Gate
# ---------------------------------------------------------------------------
def verify_claim_preservation(
    prose: str,
    anchors: Sequence[ClaimAnchor],
    *,
    dossier: InvestigationDossier,
    audience_profile: AudienceProfile,
    engine: str,
    estimated_cost_usd: float = 0.0,
) -> InvestigativeHumanizeReceipt:
    """Verify zero secret/user-path leaks and compute exact claim preservation ratio."""
    leaks_before = detect_secret_or_path_leaks(prose)
    clean_prose = scrub_egress_text(prose)
    leaks_after = detect_secret_or_path_leaks(clean_prose)

    if not anchors:
        ratio = 1.0
    else:
        low_prose = clean_prose.lower()
        preserved = sum(1 for a in anchors if a.normalized in low_prose)
        ratio = preserved / len(anchors)

    return InvestigativeHumanizeReceipt(
        prose=clean_prose,
        metaphor=audience_profile.metaphor,
        files_inspected=list(dossier.files_inspected),
        tool_calls_made=dossier.tool_calls_made,
        claims_anchored=[a.to_dict() for a in anchors],
        claims_preserved_ratio=ratio,
        secret_leak_count=len(leaks_after) if not leaks_before else len(leaks_after),
        engine=engine,
        standalone_outside_harness=True,
        estimated_cost_usd=estimated_cost_usd,
        audience_profile=audience_profile.to_dict(),
        dossier=dossier.to_dict(),
    )


def investigate_and_humanize(
    *,
    topic: str,
    source_text: str,
    repo_root: Path | str = ".",
    metaphor: str | None = None,
    audience: str = "exhausted_founder",
    communication_profile: Mapping[str, Any] | None = None,
    client_fn: ClientFn | None = None,
    jev_fn: JevFn | None = None,
    api_url: str | None = None,
    api_key: str | None = None,
    max_rounds: int = 4,
    deterministic: bool = False,
    output_path: Path | str | None = None,
    qa_receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run all 5 portals of the Sovereign Investigative Humanizer pipeline."""
    # Portal 1: S0 claim anchoring
    anchors = anchor_factual_claims(source_text)

    # Portal 2: Parallel read-only investigation
    dossier = run_readonly_investigation(
        topic,
        source_text,
        repo_root,
        client_fn=client_fn,
        max_rounds=max_rounds,
        api_url=api_url,
        api_key=api_key,
        deterministic=deterministic,
    )

    # Portal 3: Audience & metaphor triage
    audience_profile = triage_audience_and_metaphor(
        dossier,
        source_text=source_text,
        communication_profile=communication_profile,
        audience=audience,
        metaphor=metaphor,
        jev_fn=jev_fn,
    )

    # Portal 4: Storyteller narrative composition
    prose, used_llm_compose, compose_cost = compose_narrative_prose(
        source_text,
        dossier,
        anchors,
        audience_profile,
        client_fn=client_fn,
        api_url=api_url,
        api_key=api_key,
        deterministic=deterministic,
    )

    used_openrouter = dossier.used_openrouter or used_llm_compose
    engine = ENGINE_OPENROUTER_INVESTIGATIVE if used_openrouter else ENGINE_OFFLINE_DETERMINISTIC
    total_cost = dossier.estimated_cost_usd + compose_cost

    # Portal 5: Fidelity & leak verification gate
    receipt = verify_claim_preservation(
        prose,
        anchors,
        dossier=dossier,
        audience_profile=audience_profile,
        engine=engine,
        estimated_cost_usd=total_cost,
    )

    # Fail-closed post-composition Deliverable QA emission gate.
    # NEVER pass LLM-generated dossier.why_it_matters or final_summary into
    # allowed_evidence_text — only verified read-only tool outputs.
    prose_sha256 = hashlib.sha256(receipt.prose.encode("utf-8")).hexdigest()
    allowed_evidence = "\n".join(str(ev) for ev in dossier.verified_tool_evidence).strip() or None
    qa_receipt = verify_deliverable_qa(
        kind="investigative_brief",
        artifact_path=Path(repo_root) / "investigative_brief.md",
        content_text=receipt.prose,
        source_text=source_text,
        repo_root=repo_root,
        allowed_evidence_text=allowed_evidence,
        attested_sha256=prose_sha256,
        reviewer="investigative_engine_qa_gate",
        author="investigative_engine",
        deterministic_only=True,
    )
    qa_ok, qa_errors = validate_deliverable_qa_receipt(
        qa_receipt,
        expected_content_sha256=prose_sha256,
        expected_kind="investigative_brief",
    )
    merged_qa_errors = list(dict.fromkeys([*qa_receipt.errors, *qa_errors]))
    qa_dict = qa_receipt.to_dict()
    offending_spans = list(
        (qa_dict.get("checks") or {}).get("factual_grounding", {}).get("offending_spans") or []
    )

    if qa_receipt_path is not None:
        write_deliverable_qa_receipt(qa_receipt, qa_receipt_path)

    if qa_ok and output_path is not None:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(receipt.prose.encode("utf-8"))

    result = receipt.to_dict()
    result.update(
        {
            "prose": receipt.prose if qa_ok else "",
            "ok": qa_ok,
            "deliverable_qa_ok": qa_ok,
            "deliverable_qa_status": "pass" if qa_ok else "fail",
            "deliverable_qa_errors": merged_qa_errors,
            "offending_spans": offending_spans,
            "deliverable_qa_receipt": qa_dict,
            "blocked": not qa_ok,
            "error": (
                f"deliverable_qa_blocked: {', '.join(merged_qa_errors)}"
                if not qa_ok
                else None
            ),
        }
    )
    return result
