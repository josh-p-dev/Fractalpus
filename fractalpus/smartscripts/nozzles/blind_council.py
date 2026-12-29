"""Blind parallel research council nozzle (DeepSeek :floor + optional Codex Astra + a_1->a_2 synthesis)."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.budget.ledger import OPENROUTER_DEEPSEEK_V41_1214_MODEL
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    redact_egress_text,
    resolve_openrouter_key,
)
try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:  # pragma: no cover - defensive standalone fallback
    def windows_silent_subprocess_kwargs(
        creationflags: int = 0, *, platform: str | None = None
    ) -> dict[str, Any]:
        return {"creationflags": int(creationflags)} if creationflags else {}

try:
    from smartscript_depot.core.algebra import (
        AlgebraicResult,
        Comb,
        ExecContext,
        FanOut,
        Map,
        Pipe,
    )

    HAS_SMARTSCRIPT_DEPOT = True
except ImportError:
    HAS_SMARTSCRIPT_DEPOT = False
    AlgebraicResult = None  # type: ignore[assignment,misc]
    Comb = None  # type: ignore[assignment,misc]
    ExecContext = None  # type: ignore[assignment,misc]
    FanOut = None  # type: ignore[assignment,misc]
    Map = None  # type: ignore[assignment,misc]
    Pipe = None  # type: ignore[assignment,misc]

NOZZLE_ID = "depot://org/blind-council"
NOZZLE_CLI_NAME = "blind-council"
NOZZLE_SUMMARY = (
    "Run N blind parallel research lenses (<30s, 0 tabs) with DeepSeek :floor "
    "+ optional Codex gpt-6.3-astra + a_1->a_2 synthesis"
)

SCHEMA_VERSION = "CrossExamSynthesisV1"
RECEIPT_SCHEMA = "do.receipt.v1"
ASTRA_MODEL_NAME = "gpt-6.3-astra"
_DEFAULT_FALLBACK_HMAC_KEY = "fractalpus-blind-council-receipt-key-v1"

DEFAULT_LENSES: tuple[dict[str, str], ...] = (
    {
        "id": "architect",
        "role": "Systems Architect",
        "focus": (
            "Evaluate module boundaries, coupling, data flow, API contracts, "
            "maintainability, and long-term architectural trade-offs."
        ),
    },
    {
        "id": "perf-forensics",
        "role": "Performance & Forensics Engineer",
        "focus": (
            "Identify latency bottlenecks, I/O and memory overhead, concurrency "
            "hazards, failure modes, and measurable verification probes."
        ),
    },
    {
        "id": "skeptic-redteam",
        "role": "Skeptic & Red-Team Reviewer",
        "focus": (
            "Challenge hidden assumptions, surface security/privacy/egress risks, "
            "spot edge cases and blind spots, and propose falsifying counterexamples."
        ),
        "backend": "astra",
    },
)

_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    ".env",
    "secrets.json",
    "keystore",
    "id_rsa",
    "id_ed25519",
    ".pem",
    ".key",
    ".pfx",
    ".p12",
    "credentials.json",
    ".fractalpus/secrets",
    "/.ops/captures/",
    ".cul-capture.png",
    ".cul-capture.mp4",
)

_FORBIDDEN_FILENAME_RE = re.compile(
    r"(?i)(?:^\.env(?:\..+)?$|secrets?\.json$|credentials?\.json$|id_rsa|id_ed25519|keystore|\.(?:pem|key|pfx|p12)$)"
)


_INLINE_ENV_SECRET_RE = re.compile(
    r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*)([^\s#,;\"']+|\"[^\"]*\"|'[^']*')"
)


def _redact_text(text: str) -> str:
    """Apply repo redact_egress_text plus inline KEY=VALUE secret scrubbing."""
    cleaned = redact_egress_text(text)
    if not cleaned:
        return cleaned
    return _INLINE_ENV_SECRET_RE.sub(r"\1[REDACTED_ENV]", cleaned)


def _resolve_hmac_secret(secret: str | None = None) -> bytes:
    raw = (
        secret
        or os.environ.get("FRACTALPUS_RECEIPT_HMAC_KEY")
        or _DEFAULT_FALLBACK_HMAC_KEY
    )
    return raw.encode("utf-8")


def _canonical_payload_without_signature(receipt: Mapping[str, Any]) -> bytes:
    payload = {k: v for k, v in receipt.items() if k != "signature"}
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def compute_receipt_signature(
    receipt: Mapping[str, Any], *, secret: str | None = None
) -> str:
    """Compute HMAC-SHA256 hex signature over canonical JSON excluding 'signature'."""
    key = _resolve_hmac_secret(secret)
    canonical = _canonical_payload_without_signature(receipt)
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()


def verify_receipt_signature(
    receipt: Mapping[str, Any], *, secret: str | None = None
) -> bool:
    """Verify HMAC-SHA256 signature on a blind-council receipt."""
    provided = receipt.get("signature")
    if not isinstance(provided, str) or not provided:
        return False
    expected = compute_receipt_signature(receipt, secret=secret)
    return hmac.compare_digest(provided, expected)


def check_context_airlock(path: Path) -> tuple[bool, str]:
    """Return (allowed, reason) for a candidate context file before reading or egress."""
    norm = str(path).replace("\\", "/").lower()
    name = path.name.lower()

    if _FORBIDDEN_FILENAME_RE.search(name):
        return False, f"forbidden_filename:{path.name}"
    for token in _FORBIDDEN_PATH_TOKENS:
        if token in norm:
            return False, f"forbidden_path_token:{token}"
    return True, "ok"


def _normalize_lenses(
    lenses: Sequence[Mapping[str, Any] | str] | None,
) -> list[dict[str, str]]:
    if not lenses:
        return [dict(item) for item in DEFAULT_LENSES]

    default_by_id = {item["id"]: dict(item) for item in DEFAULT_LENSES}
    normalized: list[dict[str, str]] = []
    for raw in lenses:
        if isinstance(raw, str):
            lens_id = raw.strip()
            if not lens_id:
                continue
            if lens_id in default_by_id:
                normalized.append(default_by_id[lens_id])
            else:
                normalized.append(
                    {
                        "id": lens_id,
                        "role": f"Independent Specialist ({lens_id})",
                        "focus": (
                            f"Analyze the question strictly through the '{lens_id}' lens "
                            "with concrete evidence, risks, and actionable recommendations."
                        ),
                    }
                )
        elif isinstance(raw, Mapping):
            lens_id = str(raw.get("id") or "").strip()
            if not lens_id:
                continue
            base = default_by_id.get(lens_id, {})
            entry: dict[str, str] = {
                "id": lens_id,
                "role": str(raw.get("role") or base.get("role") or f"Specialist ({lens_id})"),
                "focus": str(
                    raw.get("focus")
                    or base.get("focus")
                    or f"Analyze the question strictly through the '{lens_id}' lens."
                ),
            }
            backend = raw.get("backend") or base.get("backend")
            if backend:
                entry["backend"] = str(backend)
            normalized.append(entry)
    return normalized or [dict(item) for item in DEFAULT_LENSES]


def _find_codex_binary() -> str | None:
    which_hit = shutil.which("codex")
    if which_hit:
        return which_hit
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        bin_root = Path(local_app_data) / "OpenAI" / "Codex" / "bin"
        if bin_root.is_dir():
            candidates = sorted(
                bin_root.glob("*/codex.exe"),
                key=lambda p: p.stat().st_mtime if p.exists() else 0.0,
                reverse=True,
            )
            if candidates:
                return str(candidates[0])
    return None


def _is_astra_lens(lens: Mapping[str, str]) -> bool:
    return lens.get("backend") == "astra" or lens.get("id") == "skeptic-redteam"


def _load_context_files(
    context_files: Sequence[str | Path] | None,
    repo_root: Path,
) -> tuple[str, list[str], list[str]]:
    if not context_files:
        return "", [], []

    used: list[str] = []
    blocked: list[str] = []
    sections: list[str] = []

    for raw in context_files:
        p = Path(raw)
        candidate = p if p.is_absolute() else (repo_root / p)
        allowed, reason = check_context_airlock(candidate)
        if not allowed:
            blocked.append(f"{raw} ({reason})")
            continue
        if not candidate.is_file():
            blocked.append(f"{raw} (missing_file)")
            continue
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            blocked.append(f"{raw} (read_error:{exc})")
            continue
        redacted = _redact_text(text)
        used.append(str(raw))
        sections.append(f"### Context File: {raw}\n```\n{redacted}\n```")

    return "\n\n".join(sections), used, blocked


def _build_lens_prompt(
    lens: Mapping[str, str],
    question: str,
    context_blob: str,
) -> tuple[str, str]:
    system = (
        f"You are the '{lens['id']}' lens ({lens['role']}) in a strictly blind "
        "parallel research council. You have ZERO access to sibling lenses. "
        "Be rigorous, concrete, and concise."
    )
    parts = [
        f"Lens ID: {lens['id']}",
        f"Role: {lens['role']}",
        f"Focus Mandate: {lens['focus']}",
        "",
        "Question:",
        question,
    ]
    if context_blob:
        parts.extend(["", "Read-Only Shared Context (redacted):", context_blob])
    parts.extend(
        [
            "",
            "Deliver a concise blind memo covering:",
            "1. Key findings & claims",
            "2. Risks, failure modes, or counterexamples",
            "3. Concrete recommended actions",
        ]
    )
    return system, "\n".join(parts)


def _extract_response_metrics(response: Any) -> tuple[str, int, int, float, bool, str | None, str | None]:
    """Normalize text, usage metrics, ok flag, error, and model from IntelResult / dict / str."""
    if isinstance(response, str):
        return response, 0, 0, 0.0, True, None, None
    if isinstance(response, Mapping):
        text = str(response.get("text") or response.get("content") or "")
        usage = response.get("usage") if isinstance(response.get("usage"), Mapping) else {}
        prompt_tokens = int(
            response.get("prompt_tokens")
            or response.get("input_tokens")
            or usage.get("prompt_tokens")
            or usage.get("input_tokens")
            or 0
        )
        completion_tokens = int(
            response.get("completion_tokens")
            or response.get("output_tokens")
            or usage.get("completion_tokens")
            or usage.get("output_tokens")
            or 0
        )
        cost_usd = float(
            response.get("cost_usd")
            or response.get("estimated_cost_usd")
            or response.get("cost")
            or 0.0
        )
        ok = bool(response.get("ok", True))
        error = str(response["error"]) if response.get("error") is not None else None
        model = str(response["model"]) if response.get("model") else None
        return text, prompt_tokens, completion_tokens, cost_usd, ok, error, model
    text = str(
        getattr(response, "text", None)
        or getattr(response, "content", None)
        or ""
    )
    prompt_tokens = int(
        getattr(response, "prompt_tokens", None)
        or getattr(response, "input_tokens", 0)
        or 0
    )
    completion_tokens = int(
        getattr(response, "completion_tokens", None)
        or getattr(response, "output_tokens", 0)
        or 0
    )
    cost_usd = float(
        getattr(response, "cost_usd", None)
        or getattr(response, "estimated_cost_usd", 0.0)
        or 0.0
    )
    ok = bool(getattr(response, "ok", True))
    raw_err = getattr(response, "error", None)
    error = str(raw_err) if raw_err is not None else None
    raw_model = getattr(response, "model", None)
    model = str(raw_model) if raw_model else None
    return text, prompt_tokens, completion_tokens, cost_usd, ok, error, model


def _digest_memo(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _resolve_astra_script_path(repo_root: Path) -> Path | None:
    """Resolve `invoke_astra_portable.py` for both repo-local and downstream runs.

    Priority order:
      1. `repo_root / "scripts" / "invoke_astra_portable.py"` (local override / checkout)
      2. Installed `fractalpus` package / plugin scripts dir (`get_scripts_dir()`, `get_plugin_root()`)
      3. Package-relative fallbacks (`_plugin_root/scripts/` and checkout `scripts/`)
    """
    candidates: list[Path] = [repo_root / "scripts" / "invoke_astra_portable.py"]
    try:
        import fractalpus

        scripts_dir = fractalpus.get_scripts_dir()
        if scripts_dir is not None:
            candidates.append(Path(scripts_dir) / "invoke_astra_portable.py")
        plugin_root = fractalpus.get_plugin_root()
        if plugin_root is not None:
            candidates.append(Path(plugin_root) / "scripts" / "invoke_astra_portable.py")
    except Exception:
        pass

    here = Path(__file__).resolve()
    if len(here.parents) > 2:
        candidates.append(here.parents[2] / "_plugin_root" / "scripts" / "invoke_astra_portable.py")
    if len(here.parents) > 3:
        candidates.append(here.parents[3] / "scripts" / "invoke_astra_portable.py")

    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if resolved in seen:
            continue
        seen.add(resolved)
        if candidate.is_file():
            return candidate
    return None


def _invoke_astra_subprocess(
    script_path: Path,
    prompt: str,
    repo_root: Path,
    timeout_seconds: float,
) -> dict[str, Any]:
    prompt_path: Path | None = None
    out_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".md",
            prefix="blind-council-astra-prompt-",
            delete=False,
            encoding="utf-8",
        ) as p_tmp:
            p_tmp.write(prompt)
            prompt_path = Path(p_tmp.name)
        with tempfile.NamedTemporaryFile(
            mode="w+",
            suffix=".md",
            prefix="blind-council-astra-",
            delete=False,
            encoding="utf-8",
        ) as tmp:
            out_path = Path(tmp.name)
        cmd = [
            sys.executable,
            str(script_path),
            "--mode",
            "audit",
            "--prompt-file",
            str(prompt_path),
            "--cwd",
            str(repo_root),
            "--output",
            str(out_path),
            "--summary",
        ]
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            stderr_snip = (proc.stderr or proc.stdout or "").strip()[:240]
            raise RuntimeError(f"exit_{proc.returncode}:{stderr_snip}")
        memo = out_path.read_text(encoding="utf-8", errors="replace").strip() if out_path.is_file() else ""
        if not memo:
            memo = (proc.stdout or "").strip()
        return {
            "text": memo,
            "model": ASTRA_MODEL_NAME,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
        }
    finally:
        for path in (out_path, prompt_path):
            if path is not None:
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass


def _run_single_lens(
    lens: Mapping[str, str],
    question: str,
    context_blob: str,
    repo_root: Path,
    client: Any,
    include_astra: bool,
    astra_runner: Callable[..., dict[str, Any]] | None,
    codex_available: bool | None,
    timeout_seconds: float,
) -> tuple[dict[str, Any], str]:
    t0 = time.perf_counter()
    lens_id = lens["id"]
    role = lens["role"]
    system, prompt = _build_lens_prompt(lens, question, context_blob)
    fallback_reason: str | None = None

    # Optional cross-family Astra execution for designated lens
    if _is_astra_lens(lens):
        if not include_astra:
            fallback_reason = "astra_disabled_by_flag"
        else:
            script_path = _resolve_astra_script_path(repo_root)
            if astra_runner is not None:
                try:
                    res = astra_runner(
                        prompt=prompt,
                        system=system,
                        lens=dict(lens),
                        repo_root=repo_root,
                        timeout_seconds=timeout_seconds,
                    )
                    memo, pt, ct, cost, ok_flag, err_msg, resp_model = _extract_response_metrics(res)
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    rec_astra: dict[str, Any] = {
                        "lens_id": lens_id,
                        "role": role,
                        "backend": "astra",
                        "model": resp_model or ASTRA_MODEL_NAME,
                        "elapsed_ms": elapsed_ms,
                        "prompt_tokens": pt,
                        "completion_tokens": ct,
                        "cost_usd": cost,
                        "ok": ok_flag,
                        "memo_digest": _digest_memo(memo),
                    }
                    if err_msg:
                        rec_astra["error"] = err_msg
                    return rec_astra, memo
                except Exception as exc:  # pragma: no cover - defensive fallback
                    fallback_reason = f"astra_execution_failed:{exc}"
            else:
                codex_ok = (
                    codex_available
                    if codex_available is not None
                    else bool(_find_codex_binary())
                )
                if script_path is None or not script_path.is_file():
                    fallback_reason = "astra_script_missing"
                elif not codex_ok:
                    fallback_reason = "codex_unavailable"
                else:
                    try:
                        res = _invoke_astra_subprocess(
                            script_path,
                            f"{system}\n\n{prompt}",
                            repo_root,
                            timeout_seconds,
                        )
                        memo, pt, ct, cost, ok_flag, err_msg, resp_model = _extract_response_metrics(res)
                        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        rec_sub: dict[str, Any] = {
                            "lens_id": lens_id,
                            "role": role,
                            "backend": "astra",
                            "model": resp_model or ASTRA_MODEL_NAME,
                            "elapsed_ms": elapsed_ms,
                            "prompt_tokens": pt,
                            "completion_tokens": ct,
                            "cost_usd": cost,
                            "ok": ok_flag,
                            "memo_digest": _digest_memo(memo),
                        }
                        if err_msg:
                            rec_sub["error"] = err_msg
                        return rec_sub, memo
                    except Exception as exc:
                        fallback_reason = f"astra_execution_failed:{exc}"

    # Primary / fallback backend: OpenRouter DeepSeek V4.1-1214 (:floor routing)
    if client is None:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rec: dict[str, Any] = {
            "lens_id": lens_id,
            "role": role,
            "backend": "openrouter",
            "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "elapsed_ms": elapsed_ms,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "ok": False,
            "memo_digest": _digest_memo(""),
            "error": "openrouter_key_missing",
        }
        if fallback_reason:
            rec["backend_fallback_reason"] = fallback_reason
        return rec, ""

    try:
        response = client.ask_text(
            prompt,
            system=system,
            model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            temperature=0.2,
        )
        memo, pt, ct, cost, ok_flag, err_msg, resp_model = _extract_response_metrics(response)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rec = {
            "lens_id": lens_id,
            "role": role,
            "backend": "openrouter",
            "model": resp_model or OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "elapsed_ms": elapsed_ms,
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "cost_usd": cost,
            "ok": ok_flag,
            "memo_digest": _digest_memo(memo),
        }
        if err_msg:
            rec["error"] = err_msg
        if fallback_reason:
            rec["backend_fallback_reason"] = fallback_reason
        return rec, memo
    except Exception as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        rec = {
            "lens_id": lens_id,
            "role": role,
            "backend": "openrouter",
            "model": OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "elapsed_ms": elapsed_ms,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "cost_usd": 0.0,
            "ok": False,
            "memo_digest": _digest_memo(""),
            "error": str(exc),
        }
        if fallback_reason:
            rec["backend_fallback_reason"] = fallback_reason
        return rec, ""


def _fallback_synthesis(
    question: str,
    memos: Mapping[str, str],
    lens_receipts: Sequence[Mapping[str, Any]],
    synthesis_error: str | None = None,
) -> tuple[dict[str, list[str]], str]:
    agreements: list[str] = []
    conflicts: list[str] = []
    skeptic_challenges: list[str] = []
    recommended_actions: list[str] = []

    for rec in lens_receipts:
        lens_id = str(rec.get("lens_id", ""))
        memo = memos.get(lens_id, "").strip()
        if not memo:
            continue
        first_line = next((line.strip() for line in memo.splitlines() if line.strip()), "")
        summary = f"[{lens_id}] {first_line[:180]}" if first_line else f"[{lens_id}] completed"
        if lens_id == "skeptic-redteam":
            skeptic_challenges.append(summary)
        else:
            agreements.append(summary)
        recommended_actions.append(f"Review full memo from {lens_id}.")

    lines = [
        f"# Blind Council Synthesis ({SCHEMA_VERSION})",
        "",
        f"**Question:** {question}",
        "",
    ]
    if synthesis_error:
        lines.extend([f"> Note: Synthesis fallback used (`{synthesis_error}`).", ""])
    lines.append("## Blind Lens Memos")
    for rec in lens_receipts:
        lid = str(rec.get("lens_id", ""))
        status = "ok" if rec.get("ok") else f"error: {rec.get('error', 'unknown')}"
        lines.append(f"### `{lid}` ({rec.get('backend')}/{rec.get('model')}, {status})")
        body = memos.get(lid, "").strip()
        lines.append(body if body else "_No memo returned._")
        lines.append("")

    synthesis = {
        "agreements": agreements,
        "conflicts": conflicts,
        "skeptic_challenges": skeptic_challenges,
        "recommended_actions": recommended_actions,
    }
    return synthesis, "\n".join(lines).strip()


def _run_synthesis(
    question: str,
    memos: Mapping[str, str],
    lens_receipts: Sequence[Mapping[str, Any]],
    client: Any,
) -> tuple[dict[str, list[str]], str, str | None, int, float]:
    if client is None or not any(memos.get(str(r.get("lens_id", ""))).strip() for r in lens_receipts):
        syn, md = _fallback_synthesis(question, memos, lens_receipts, None)
        return syn, md, None, 0, 0.0

    memo_blocks = []
    for rec in lens_receipts:
        lid = str(rec.get("lens_id", ""))
        body = memos.get(lid, "").strip()
        if body:
            memo_blocks.append(f"## Lens `{lid}` ({rec.get('role')})\n{body}")

    prompt = (
        "You are executing the a_1 -> a_2 adversarial cross-examination synthesis step.\n"
        f"Question: {question}\n\n"
        "Compare the following blind lens memos and return STRICT JSON with keys:\n"
        "- agreements: list of concise strings\n"
        "- conflicts: list of concise strings\n"
        "- skeptic_challenges: list of concise strings\n"
        "- recommended_actions: list of concise strings\n"
        "- markdown: full synthesized markdown report\n\n"
        + "\n\n".join(memo_blocks)
    )
    system = (
        "Return ONLY valid JSON matching CrossExamSynthesisV1 keys: "
        "agreements, conflicts, skeptic_challenges, recommended_actions, markdown."
    )
    try:
        raw = client.ask_json(
            prompt,
            system=system,
            model=OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            temperature=0.0,
        )
        syn_tokens = 0
        syn_cost = 0.0
        if not isinstance(raw, Mapping) and hasattr(raw, "parsed_json"):
            if not bool(getattr(raw, "ok", False)):
                raise ValueError(str(getattr(raw, "error", None) or "synthesis_call_failed"))
            syn_tokens = int(getattr(raw, "input_tokens", 0) or 0) + int(
                getattr(raw, "output_tokens", 0) or 0
            )
            syn_cost = float(getattr(raw, "estimated_cost_usd", 0.0) or 0.0)
            payload = getattr(raw, "parsed_json", None)
        else:
            payload = raw
        if not isinstance(payload, Mapping):
            raise ValueError("synthesis_response_not_mapping")
        required = ("agreements", "conflicts", "skeptic_challenges", "recommended_actions")
        if not all(isinstance(payload.get(k), list) for k in required):
            raise ValueError("synthesis_missing_required_list_keys")
        synthesis = {k: [str(item) for item in payload[k]] for k in required}
        markdown = str(payload.get("markdown") or "").strip()
        if not markdown:
            _, markdown = _fallback_synthesis(question, memos, lens_receipts, None)
        return synthesis, markdown, None, syn_tokens, syn_cost
    except Exception as exc:
        err = str(exc)
        syn, md = _fallback_synthesis(question, memos, lens_receipts, err)
        return syn, md, err, 0, 0.0


def _sign_receipt(receipt: dict[str, Any], hmac_secret: str | None) -> dict[str, Any]:
    receipt["signature"] = compute_receipt_signature(receipt, secret=hmac_secret)
    return receipt


def _build_receipt_base(
    *,
    status: str,
    redacted_question: str,
    elapsed_ms: float,
    blocked_files: list[str],
    used_files: list[str],
    lens_receipts: list[dict[str, Any]],
    total_cost: float,
    total_tokens: int,
    synthesis: dict[str, list[str]],
    markdown: str,
    error: str | None = None,
    synthesis_error: str | None = None,
) -> dict[str, Any]:
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "receipt_schema": RECEIPT_SCHEMA,
        "nozzle_id": NOZZLE_ID,
        "status": status,
        "question": redacted_question,
        "sidebar_tabs_spawned": 0,
        "elapsed_ms": elapsed_ms,
        "blocked_context_files": blocked_files,
        "context_files_used": used_files,
        "lens_receipts": lens_receipts,
        "total_cost_usd": total_cost,
        "total_tokens": total_tokens,
        "synthesis": synthesis,
        "markdown": markdown,
    }
    if error:
        receipt["error"] = error
    if synthesis_error:
        receipt["synthesis_error"] = synthesis_error
    return receipt


def build_blind_council_pipeline(
    *,
    redacted_question: str,
    context_blob: str,
    root: Path,
    client: Any,
    include_astra: bool,
    astra_runner: Callable[..., dict[str, Any]] | None,
    codex_available: bool | None,
    hmac_secret: str | None,
    timeout_seconds: float,
    used_files: Sequence[str] = (),
    blocked_files: Sequence[str] = (),
    t_start: float | None = None,
) -> Any:
    """Build the blind-council pipeline (real Comb when smartscript_depot is available)."""
    start_ts = t_start if t_start is not None else time.perf_counter()
    used_list = list(used_files)
    blocked_list = list(blocked_files)

    def _exec_lens(lens: Mapping[str, str]) -> tuple[dict[str, Any], str]:
        return _run_single_lens(
            lens,
            redacted_question,
            context_blob,
            root,
            client,
            include_astra,
            astra_runner,
            codex_available,
            timeout_seconds,
        )

    def _audit_meta(lenses: Sequence[Mapping[str, str]]) -> dict[str, Any]:
        return {
            "lens_order": [str(lens["id"]) for lens in lenses],
            "context_files_used": used_list,
            "blocked_context_files": blocked_list,
            "sidebar_tabs_spawned": 0,
        }

    def _synthesize_stage(
        lens_outputs: Sequence[tuple[dict[str, Any], str]],
        audit_meta: Mapping[str, Any],
    ) -> dict[str, Any]:
        receipt_by_id = {rec["lens_id"]: rec for rec, _ in lens_outputs}
        memos = {rec["lens_id"]: memo for rec, memo in lens_outputs}
        lens_order = list(audit_meta.get("lens_order") or receipt_by_id.keys())
        lens_receipts = [receipt_by_id[lid] for lid in lens_order if lid in receipt_by_id]
        ok_count = sum(1 for r in lens_receipts if r.get("ok"))
        total_cost = round(sum(float(r.get("cost_usd", 0.0)) for r in lens_receipts), 8)
        total_tokens = sum(
            int(r.get("prompt_tokens", 0)) + int(r.get("completion_tokens", 0))
            for r in lens_receipts
        )

        if ok_count == 0 and client is None:
            return _build_receipt_base(
                status="intelligence_unavailable",
                error="openrouter_key_missing",
                redacted_question=redacted_question,
                elapsed_ms=round((time.perf_counter() - start_ts) * 1000.0, 2),
                blocked_files=list(audit_meta.get("blocked_context_files", blocked_list)),
                used_files=list(audit_meta.get("context_files_used", used_list)),
                lens_receipts=lens_receipts,
                total_cost=total_cost,
                total_tokens=total_tokens,
                synthesis={
                    "agreements": [],
                    "conflicts": [],
                    "skeptic_challenges": [],
                    "recommended_actions": [],
                },
                markdown=(
                    "# Blind Council Unavailable\n\n"
                    "**Status:** `intelligence_unavailable` (`openrouter_key_missing`)\n"
                    f"**Question:** {redacted_question}"
                ),
            )

        synthesis, markdown, synthesis_error, syn_tokens, syn_cost = _run_synthesis(
            redacted_question, memos, lens_receipts, client
        )
        total_tokens += syn_tokens
        total_cost = round(total_cost + syn_cost, 8)
        status = "ok" if ok_count == len(lens_receipts) else ("partial" if ok_count > 0 else "error")
        return _build_receipt_base(
            status=status,
            redacted_question=redacted_question,
            elapsed_ms=round((time.perf_counter() - start_ts) * 1000.0, 2),
            blocked_files=list(audit_meta.get("blocked_context_files", blocked_list)),
            used_files=list(audit_meta.get("context_files_used", used_list)),
            lens_receipts=lens_receipts,
            total_cost=total_cost,
            total_tokens=total_tokens,
            synthesis=synthesis,
            markdown=markdown,
            synthesis_error=synthesis_error,
        )

    if HAS_SMARTSCRIPT_DEPOT:
        lens_comb = Comb(
            lambda lens, _ctx: AlgebraicResult(value=_exec_lens(lens), ok=True),
            op="blind_council:lens",
        )
        fanout_stage = FanOut(
            Map(lens_comb, max_workers=None),
            Comb(
                lambda lenses, _ctx: AlgebraicResult(value=_audit_meta(lenses), ok=True),
                op="blind_council:audit_meta",
            ),
        )
        synthesis_stage = Comb(
            lambda paired, _ctx: AlgebraicResult(
                value=_synthesize_stage(paired[0], paired[1]),
                ok=True,
            ),
            op="blind_council:synthesize",
        )
        sign_stage = Comb(
            lambda rec, _ctx: AlgebraicResult(
                value=_sign_receipt(rec, hmac_secret),
                ok=True,
            ),
            op="blind_council:sign",
        )
        return Pipe(Pipe(fanout_stage, synthesis_stage), sign_stage)

    def _stdlib_pipeline(lenses: Sequence[Mapping[str, str]], _ctx: Any = None) -> dict[str, Any]:
        items = list(lenses)
        if len(items) <= 1:
            lens_outputs = [_exec_lens(lens) for lens in items]
        else:
            with ThreadPoolExecutor(max_workers=len(items)) as executor:
                lens_outputs = list(executor.map(_exec_lens, items))
        return _sign_receipt(_synthesize_stage(lens_outputs, _audit_meta(items)), hmac_secret)

    return _stdlib_pipeline


def run_blind_council(
    question: str,
    lenses: Sequence[Mapping[str, Any] | str] | None = None,
    repo_root: Path | str | None = None,
    context_files: Sequence[str | Path] | None = None,
    include_astra: bool = True,
    dry_run: bool = False,
    client: Any = None,
    astra_runner: Callable[..., dict[str, Any]] | None = None,
    codex_available: bool | None = None,
    hmac_secret: str | None = None,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    """Execute N blind parallel research lenses and synthesize via CrossExamSynthesisV1."""
    t_start = time.perf_counter()
    root = Path(repo_root).resolve() if repo_root else Path.cwd().resolve()
    redacted_question = _redact_text(question or "")
    normalized_lenses = _normalize_lenses(lenses)
    redacted_lenses = [
        {
            **lens,
            "role": _redact_text(lens["role"]),
            "focus": _redact_text(lens["focus"]),
        }
        for lens in normalized_lenses
    ]

    context_blob, used_files, blocked_files = _load_context_files(context_files, root)

    if dry_run:
        lens_receipts = [
            {
                "lens_id": lens["id"],
                "role": lens["role"],
                "backend": "astra" if (_is_astra_lens(lens) and include_astra) else "openrouter",
                "model": ASTRA_MODEL_NAME
                if (_is_astra_lens(lens) and include_astra)
                else OPENROUTER_DEEPSEEK_V41_1214_MODEL,
                "elapsed_ms": 0.0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "cost_usd": 0.0,
                "ok": True,
                "memo_digest": _digest_memo(""),
                "dry_run": True,
            }
            for lens in redacted_lenses
        ]
        receipt = _build_receipt_base(
            status="dry_run",
            redacted_question=redacted_question,
            elapsed_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            blocked_files=blocked_files,
            used_files=used_files,
            lens_receipts=lens_receipts,
            total_cost=0.0,
            total_tokens=0,
            synthesis={
                "agreements": [],
                "conflicts": [],
                "skeptic_challenges": [],
                "recommended_actions": [],
            },
            markdown=(
                f"# Blind Council Dry Run ({len(redacted_lenses)} lenses)\n\n"
                f"**Question:** {redacted_question}\n\n"
                f"Lenses: {', '.join(lens['id'] for lens in redacted_lenses)}"
            ),
        )
        return _sign_receipt(receipt, hmac_secret)

    active_client = client
    if active_client is None:
        key = resolve_openrouter_key()
        if key:
            active_client = OpenRouterClient(
                daily_budget_usd=None,
                timeout_seconds=timeout_seconds,
            )

    pipeline = build_blind_council_pipeline(
        redacted_question=redacted_question,
        context_blob=context_blob,
        root=root,
        client=active_client,
        include_astra=include_astra,
        astra_runner=astra_runner,
        codex_available=codex_available,
        hmac_secret=hmac_secret,
        timeout_seconds=timeout_seconds,
        used_files=used_files,
        blocked_files=blocked_files,
        t_start=t_start,
    )
    result = pipeline(redacted_lenses, ExecContext() if HAS_SMARTSCRIPT_DEPOT else None)
    return result.value if (HAS_SMARTSCRIPT_DEPOT and isinstance(result, AlgebraicResult)) else result


def register_subparser(subparsers: Any) -> argparse.ArgumentParser:
    """Register the `blind-council` subparser on a SmartScripts CLI parser."""
    parser = subparsers.add_parser(NOZZLE_CLI_NAME, help=NOZZLE_SUMMARY)
    parser.add_argument("--question", required=True, help="Research question for blind lenses.")
    parser.add_argument(
        "--lenses",
        default="",
        help="Comma-separated lens IDs (default: architect,perf-forensics,skeptic-redteam).",
    )
    parser.add_argument(
        "--lenses-file",
        default="",
        help="Path to a JSON file containing a list of lens definitions.",
    )
    parser.add_argument("--repo-root", default="", help="Repository root for relative context files.")
    parser.add_argument(
        "--context-files",
        nargs="*",
        default=[],
        help="Optional read-only context files (checked against S0 airlock).",
    )
    parser.add_argument(
        "--include-astra",
        action="store_true",
        default=True,
        help="Enable Codex gpt-6.3-astra for skeptic-redteam lens when available (default).",
    )
    parser.add_argument(
        "--no-astra",
        action="store_true",
        default=False,
        help="Disable Codex gpt-6.3-astra and route all lenses via OpenRouter.",
    )
    parser.add_argument("--dry-run", action="store_true", default=False, help="Plan without API calls.")
    parser.add_argument("--json", action="store_true", default=False, help="Print full JSON receipt.")
    parser.add_argument("--output", default="", help="Write JSON receipt to this file path.")
    parser.set_defaults(handler=handle_cli)
    return parser


def handle_cli(args: argparse.Namespace) -> int:
    """Execute the `blind-council` CLI command and return exit code."""
    lenses: list[Mapping[str, Any] | str] | None = None
    lenses_file = getattr(args, "lenses_file", "") or ""
    if lenses_file:
        raw_lenses = json.loads(Path(lenses_file).read_text(encoding="utf-8"))
        if not isinstance(raw_lenses, list):
            print("error: --lenses-file must contain a JSON array", file=sys.stderr)
            return 2
        lenses = raw_lenses
    elif getattr(args, "lenses", ""):
        lenses = [item.strip() for item in str(args.lenses).split(",") if item.strip()]

    include_astra = bool(getattr(args, "include_astra", True)) and not bool(
        getattr(args, "no_astra", False)
    )
    receipt = run_blind_council(
        question=str(args.question),
        lenses=lenses,
        repo_root=getattr(args, "repo_root", "") or None,
        context_files=getattr(args, "context_files", None) or None,
        include_astra=include_astra,
        dry_run=bool(getattr(args, "dry_run", False)),
    )

    output_path = getattr(args, "output", "") or ""
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(receipt, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if getattr(args, "json", False):
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
    else:
        print(receipt.get("markdown", ""))

    status = receipt.get("status")
    if status in {"ok", "dry_run"}:
        return 0
    return 1
