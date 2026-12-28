"""Bounded 1-pass cross-family Astra framing-challenge audit orchestrator.

Challenges hidden assumptions, proxy substitutions, and architectural framing
blind spots on wave plans and major PRs using the configured SSOT Astra peer
sniper model resolved from ``scripts/config_loader.py`` (never duplicated here).

Key invariants:
- Strict 1-pass budget (``MAX_FRAMING_AUDIT_PASSES = 1``).
- Live Jev System-1 triage defaults to ``"auto"`` (never hardcoded ``False``)
  with graceful offline fallback and honest telemetry.
- Graceful degradation with honest structured receipts when Codex CLI is
  unavailable (never silently claims ``PASS``).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
from typing import Any

from fractalpus._paths import load_plugin_script

__all__ = [
    "DEFAULT_LIVE_JEV_MODE",
    "FRAMING_FINDING_CATEGORIES",
    "MAX_FRAMING_AUDIT_PASSES",
    "FramingAuditFinding",
    "FramingAuditResult",
    "audit_major_pr_framing",
    "audit_wave_plan",
    "build_framing_challenge_prompt",
    "parse_framing_audit_report",
    "resolve_astra_model_slug",
    "run_astra_framing_audit",
    "run_jev_framing_triage",
    "validate_pass_budget",
]

MAX_FRAMING_AUDIT_PASSES: int = 1
DEFAULT_LIVE_JEV_MODE: str = "auto"
DEFAULT_FALLBACK_EFFORT: str = "high"
DEFAULT_TIMEOUT_S: int = 240

FRAMING_FINDING_CATEGORIES: tuple[str, ...] = (
    "hidden_assumption",
    "proxy_substitution",
    "blind_spot",
    "architectural_framing",
    "scope_drift",
    "unverified_claim",
)

_VALID_SEVERITIES: frozenset[str] = frozenset({"P0", "P1", "P2"})
_SEVERITY_LINE_RE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?\[?(P[012])\]?\s*[:\-–—]?\s*(.+)$",
    re.I,
)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S | re.I)
_VERDICT_RE = re.compile(r"^\s*(?:#+\s*)?\*{0,2}verdict\*{0,2}\s*[:\-–—]\s*(PASS|FAIL|CHALLENGE)\b", re.I | re.M)
_CATEGORY_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("proxy_substitution", ("proxy", "regex", "heuristic", "metric substitution", "mock", "theater")),
    ("hidden_assumption", ("assumption", "assumes", "implicit", "premise", "presuppose")),
    ("architectural_framing", ("architecture", "framing", "abstraction", "boundary", "coupling", "layer")),
    ("scope_drift", ("scope", "unrelated", "drift", "expansion")),
    ("unverified_claim", ("unverified", "receipt", "evidence", "claim", "no proof")),
    ("blind_spot", ("blind spot", "missing", "overlook", "edge case", "omitted", "unhandled")),
)
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


@dataclass(frozen=True)
class FramingAuditFinding:
    """Structured finding emitted by a framing-challenge audit."""

    category: str
    severity: str
    title: str
    evidence: str
    reframe: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FramingAuditResult:
    """Honest structured receipt for a single framing-challenge audit run."""

    ok: bool
    status: str
    target_kind: str
    target_ref: str
    model: str
    effort: str
    passes_used: int
    max_passes: int
    verdict: str
    jev_triage: dict[str, Any]
    findings: list[FramingAuditFinding] = field(default_factory=list)
    codex_available: bool = False
    degraded: bool = False
    degradation_reason: str | None = None
    exit_code: int | None = None
    receipt_path: str | None = None
    raw_report: str = ""
    elapsed_ms: float = 0.0
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["findings"] = [f.to_dict() for f in self.findings]
        return payload


def resolve_astra_model_slug(cwd: str | Path | None = None) -> str:
    """Resolve the SSOT Astra peer-sniper model slug from ``scripts/config_loader.py``."""
    cl = load_plugin_script("config_loader")
    exported = getattr(cl, "MODEL_SLUG_GPT_6_3_ASTRA", None)
    if isinstance(exported, str) and exported.strip():
        return exported.strip()
    resolve_fn = getattr(cl, "resolve_model", None)
    if callable(resolve_fn):
        resolved = resolve_fn("peer_sniper", cwd=Path(cwd) if cwd is not None else None)
        if isinstance(resolved, str) and resolved.strip():
            return resolved.strip()
    default_cfg = getattr(cl, "DEFAULT_CONFIG", {}) or {}
    models = default_cfg.get("models") if isinstance(default_cfg, Mapping) else {}
    fallback = models.get("peer_sniper") if isinstance(models, Mapping) else None
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    raise RuntimeError("Unable to resolve Astra peer_sniper model slug from config_loader")


def validate_pass_budget(max_passes: int) -> int:
    """Enforce the strict ``max_passes=1`` framing-challenge audit cap."""
    if isinstance(max_passes, bool) or not isinstance(max_passes, int):
        raise ValueError("max_passes must be an integer")
    if max_passes < 1:
        raise ValueError("max_passes must be >= 1")
    if max_passes > MAX_FRAMING_AUDIT_PASSES:
        raise ValueError(
            f"max_passes={max_passes} exceeds strict framing audit cap of {MAX_FRAMING_AUDIT_PASSES}"
        )
    return max_passes


def _redact_prompt(text: str) -> str:
    try:
        from fractalpus.intel.openrouter_client import redact_egress_text

        return str(redact_egress_text(text))
    except Exception:
        return text


def _infer_category(text: str) -> str:
    lowered = text.lower()
    for category, keywords in _CATEGORY_KEYWORDS:
        if any(kw in lowered for kw in keywords):
            return category
    return "blind_spot"


def _normalize_severity(raw: Any) -> str:
    sev = str(raw or "P1").strip().upper()
    return sev if sev in _VALID_SEVERITIES else "P1"


def _normalize_category(raw: Any, fallback_text: str = "") -> str:
    cat = str(raw or "").strip().lower()
    if cat in FRAMING_FINDING_CATEGORIES:
        return cat
    return _infer_category(fallback_text or cat)


def build_framing_challenge_prompt(
    *,
    target_kind: str,
    target_ref: str,
    context_text: str,
    files: Sequence[str] = (),
) -> str:
    """Build a focused cross-family framing-challenge audit prompt."""
    file_list = "\n".join(f"- {f}" for f in files) if files else "- (unspecified)"
    prompt = (
        f"You are running a strictly 1-pass cross-family framing-challenge audit.\n"
        f"Target kind: {target_kind}\n"
        f"Target ref: {target_ref}\n"
        f"Files in scope:\n{file_list}\n\n"
        "Your mission is NOT style nitpicking. Challenge the framing itself:\n"
        "1. Hidden assumptions: unstated premises that could invalidate the plan or PR.\n"
        "2. Proxy substitutions: cheap proxies/regex/mocks substituted for real behavioral outcomes.\n"
        "3. Architectural blind spots: missing failure modes, coupling, boundary leaks, or edge cases.\n\n"
        "Respond with:\n"
        "- First line: `Verdict: PASS` (no blocking framing flaws) or `Verdict: CHALLENGE`.\n"
        "- Optional fenced JSON block with schema:\n"
        '  {"verdict": "PASS|CHALLENGE", "findings": [{"category": "hidden_assumption|proxy_substitution|blind_spot|architectural_framing|scope_drift|unverified_claim", "severity": "P0|P1|P2", "title": "...", "evidence": "...", "reframe": "..."}]}\n'
        "- Or numbered `[P0]/[P1]/[P2]` markdown items.\n\n"
        "--- CONTEXT START ---\n"
        f"{context_text}\n"
        "--- CONTEXT END ---\n"
    )
    return _redact_prompt(prompt)


def parse_framing_audit_report(report_text: str) -> tuple[str, list[FramingAuditFinding]]:
    """Parse structured JSON or markdown framing-challenge findings from Astra output."""
    text = (report_text or "").strip()
    if not text:
        return "CHALLENGE", []

    json_candidates: list[str] = [m.group(1) for m in _JSON_FENCE_RE.finditer(text)]
    if text.startswith("{") and text.endswith("}"):
        json_candidates.insert(0, text)

    for candidate in json_candidates:
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, Mapping):
            continue
        raw_findings = data.get("findings")
        findings: list[FramingAuditFinding] = []
        if isinstance(raw_findings, list):
            for item in raw_findings:
                if not isinstance(item, Mapping):
                    continue
                title = str(item.get("title") or "").strip()
                evidence = str(item.get("evidence") or "").strip()
                reframe = str(item.get("reframe") or "").strip()
                if not title and not evidence:
                    continue
                findings.append(
                    FramingAuditFinding(
                        category=_normalize_category(item.get("category"), f"{title} {evidence}"),
                        severity=_normalize_severity(item.get("severity")),
                        title=title or evidence.splitlines()[0][:120],
                        evidence=evidence or title,
                        reframe=reframe,
                    )
                )
        raw_verdict = str(data.get("verdict") or "").strip().upper()
        if raw_verdict == "FAIL":
            raw_verdict = "CHALLENGE"
        if raw_verdict not in ("PASS", "CHALLENGE"):
            raw_verdict = "CHALLENGE" if findings else "PASS"
        if findings and raw_verdict == "PASS" and any(f.severity in ("P0", "P1") for f in findings):
            raw_verdict = "CHALLENGE"
        return raw_verdict, findings

    findings = []
    for raw_line in text.splitlines():
        match = _SEVERITY_LINE_RE.match(raw_line)
        if not match:
            continue
        severity = _normalize_severity(match.group(1))
        body = match.group(2).strip()
        if re.fullmatch(r"(?:none|no findings|n/a)\.?", body, re.I):
            continue
        findings.append(
            FramingAuditFinding(
                category=_infer_category(body),
                severity=severity,
                title=body[:120],
                evidence=body,
                reframe="",
            )
        )

    verdict_match = _VERDICT_RE.search(text)
    if verdict_match:
        verdict = verdict_match.group(1).upper()
        if verdict == "FAIL":
            verdict = "CHALLENGE"
    else:
        verdict = "CHALLENGE" if findings else "PASS"
    if findings and any(f.severity in ("P0", "P1") for f in findings):
        verdict = "CHALLENGE"
    return verdict, findings


def run_jev_framing_triage(
    *,
    target_kind: str,
    summary_text: str,
    files: Sequence[str] = (),
    cwd: str | Path | None = None,
    live: bool | str = DEFAULT_LIVE_JEV_MODE,
    jev_gates_module: Any = None,
) -> dict[str, Any]:
    """Run proportional Jev triage for a framing-challenge audit.

    Defaults to ``live="auto"`` (never hardcoded ``False``) and falls back
    gracefully offline when ``jev_gates`` or live credentials are unavailable.
    """
    resolved_live: bool | str = DEFAULT_LIVE_JEV_MODE if live is None else live
    gates = jev_gates_module
    if gates is None:
        try:
            gates = load_plugin_script("jev_gates")
        except Exception as exc:
            return {
                "invoked": False,
                "live_mode": resolved_live,
                "effort": DEFAULT_FALLBACK_EFFORT,
                "fallback_used": True,
                "reason": f"jev_gates_unavailable:{exc}",
                "target_kind": target_kind,
            }

    resolver = getattr(gates, "resolve_proportional_sniper_effort", None)
    if not callable(resolver):
        return {
            "invoked": False,
            "live_mode": resolved_live,
            "effort": DEFAULT_FALLBACK_EFFORT,
            "fallback_used": True,
            "reason": "resolve_proportional_sniper_effort_missing",
            "target_kind": target_kind,
        }

    try:
        route = resolver(
            files=list(files),
            diff_text=summary_text,
            issue_contract=f"framing_challenge:{target_kind}",
            cwd=Path(cwd) if cwd is not None else None,
            live=resolved_live,
        )
    except Exception as exc:
        return {
            "invoked": True,
            "live_mode": resolved_live,
            "effort": DEFAULT_FALLBACK_EFFORT,
            "fallback_used": True,
            "reason": f"jev_triage_error:{exc}",
            "target_kind": target_kind,
        }

    if not isinstance(route, Mapping):
        return {
            "invoked": True,
            "live_mode": resolved_live,
            "effort": DEFAULT_FALLBACK_EFFORT,
            "fallback_used": True,
            "reason": "invalid_jev_route_payload",
            "target_kind": target_kind,
        }

    raw_effort = str(route.get("effort") or DEFAULT_FALLBACK_EFFORT).strip().lower()
    effort = DEFAULT_FALLBACK_EFFORT if raw_effort in ("", "skip") else raw_effort
    return {
        "invoked": True,
        "live_mode": resolved_live,
        "effort": effort,
        "fallback_used": bool(route.get("fallback_used", False)),
        "reason": str(route.get("reason") or "ok"),
        "target_kind": target_kind,
        "route": dict(route),
    }


def _persist_receipt(receipt_path: Path, payload: Mapping[str, Any]) -> str:
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=receipt_path.parent,
        prefix=".framing_",
        suffix=".tmp",
        delete=False,
    ) as tmp:
        json.dump(payload, tmp, indent=2, sort_keys=True)
        tmp.write("\n")
        tmp_path = Path(tmp.name)
    tmp_path.replace(receipt_path)
    return str(receipt_path)


def _discover_codex_exe(portable: Any) -> Path | None:
    try:
        exe = portable.discover_codex_exe()
    except (FileNotFoundError, OSError, RuntimeError):
        return None
    return Path(exe).resolve() if exe else None


def _run_codex_cli(
    *,
    portable: Any,
    exe: Path,
    cwd: Path,
    model: str,
    effort: str,
    prompt: str,
    timeout_s: int,
) -> tuple[int, str, str]:
    with tempfile.TemporaryDirectory(prefix="astra_framing_") as staging:
        report_path = Path(staging) / "framing_report.md"
        argv = portable.build_codex_argv(
            codex_exe=exe,
            mode="audit",
            cwd=cwd,
            model=model,
            effort=effort,
            output_path=report_path,
            images=[],
            strict_config=False,
            ephemeral=False,
            skip_git_repo_check=not (cwd / ".git").exists(),
            review_base=None,
            review_commit=None,
            review_uncommitted=False,
            review_title=None,
            has_prompt=True,
        )
        with subprocess.Popen(
            argv,
            cwd=cwd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=os.name != "nt",
            creationflags=(
                subprocess.CREATE_NEW_PROCESS_GROUP | _WIN32_NO_WINDOW
                if os.name == "nt"
                else 0
            ),
        ) as proc:
            try:
                _, stderr_bytes = proc.communicate(prompt.encode("utf-8"), timeout=timeout_s)
                exit_code = int(proc.returncode or 0)
                stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            except subprocess.TimeoutExpired:
                exit_code = 124
                stderr_text = "timeout"
            finally:
                if proc.poll() is None:
                    kill_tree = getattr(portable, "_kill_process_tree", None)
                    if callable(kill_tree):
                        kill_tree(proc)
                    if proc.poll() is None:
                        proc.kill()
        report_text = report_path.read_text(encoding="utf-8-sig", errors="replace") if report_path.is_file() else ""
        return exit_code, report_text, stderr_text


def run_astra_framing_audit(
    *,
    target_kind: str,
    target_ref: str,
    context_text: str,
    repo_root: str | Path | None = None,
    files: Sequence[str] = (),
    model: str | None = None,
    effort: str = "auto",
    max_passes: int = MAX_FRAMING_AUDIT_PASSES,
    live_jev: bool | str = DEFAULT_LIVE_JEV_MODE,
    timeout_s: int = DEFAULT_TIMEOUT_S,
    receipt_path: str | Path | None = None,
    codex_runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    jev_gates_module: Any = None,
    portable_module: Any = None,
) -> FramingAuditResult:
    """Execute a strictly 1-pass cross-family framing-challenge audit."""
    budget = validate_pass_budget(max_passes)
    t0 = time.perf_counter()
    ts = datetime.now(timezone.utc).isoformat()
    root = Path(repo_root or Path.cwd()).resolve()
    resolved_model = model.strip() if isinstance(model, str) and model.strip() else resolve_astra_model_slug(root)

    jev_triage = run_jev_framing_triage(
        target_kind=target_kind,
        summary_text=context_text,
        files=files,
        cwd=root,
        live=live_jev,
        jev_gates_module=jev_gates_module,
    )
    resolved_effort = jev_triage["effort"] if effort == "auto" else effort
    prompt = build_framing_challenge_prompt(
        target_kind=target_kind,
        target_ref=target_ref,
        context_text=context_text,
        files=files,
    )

    def _finalize(
        *,
        ok: bool,
        status: str,
        verdict: str,
        passes_used: int,
        findings: list[FramingAuditFinding],
        codex_available: bool,
        degraded: bool,
        degradation_reason: str | None = None,
        exit_code: int | None = None,
        raw_report: str = "",
    ) -> FramingAuditResult:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        result = FramingAuditResult(
            ok=ok,
            status=status,
            target_kind=target_kind,
            target_ref=target_ref,
            model=resolved_model,
            effort=resolved_effort,
            passes_used=passes_used,
            max_passes=budget,
            verdict=verdict,
            jev_triage=jev_triage,
            findings=findings,
            codex_available=codex_available,
            degraded=degraded,
            degradation_reason=degradation_reason,
            exit_code=exit_code,
            receipt_path=None,
            raw_report=raw_report,
            elapsed_ms=elapsed_ms,
            timestamp_utc=ts,
        )
        if receipt_path is not None:
            saved = _persist_receipt(Path(receipt_path), result.to_dict())
            result = FramingAuditResult(**{**asdict(result), "findings": findings, "receipt_path": saved})
        return result

    if codex_runner is not None:
        raw = codex_runner(
            {
                "target_kind": target_kind,
                "target_ref": target_ref,
                "model": resolved_model,
                "effort": resolved_effort,
                "prompt": prompt,
                "cwd": str(root),
                "max_passes": budget,
            }
        )
        exit_code = int(raw.get("exit_code", 0))
        report_text = str(raw.get("report_text") or "")
        if exit_code != 0 or not report_text.strip():
            return _finalize(
                ok=False,
                status="degraded",
                verdict="DEGRADED",
                passes_used=budget,
                findings=[],
                codex_available=True,
                degraded=True,
                degradation_reason=str(raw.get("error") or f"codex_exit_{exit_code}"),
                exit_code=exit_code,
                raw_report=report_text,
            )
        verdict, findings = parse_framing_audit_report(report_text)
        return _finalize(
            ok=True,
            status="completed",
            verdict=verdict,
            passes_used=budget,
            findings=findings,
            codex_available=True,
            degraded=False,
            exit_code=exit_code,
            raw_report=report_text,
        )

    portable = portable_module
    if portable is None:
        try:
            portable = load_plugin_script("invoke_astra_portable")
        except Exception as exc:
            return _finalize(
                ok=False,
                status="degraded",
                verdict="DEGRADED",
                passes_used=0,
                findings=[],
                codex_available=False,
                degraded=True,
                degradation_reason=f"invoke_astra_portable_unavailable:{exc}",
            )

    exe = _discover_codex_exe(portable)
    if exe is None:
        return _finalize(
            ok=False,
            status="degraded",
            verdict="DEGRADED",
            passes_used=0,
            findings=[],
            codex_available=False,
            degraded=True,
            degradation_reason="codex_cli_unavailable",
        )

    try:
        exit_code, report_text, stderr_text = _run_codex_cli(
            portable=portable,
            exe=exe,
            cwd=root,
            model=resolved_model,
            effort=resolved_effort,
            prompt=prompt,
            timeout_s=timeout_s,
        )
    except OSError as exc:
        return _finalize(
            ok=False,
            status="degraded",
            verdict="DEGRADED",
            passes_used=0,
            findings=[],
            codex_available=False,
            degraded=True,
            degradation_reason=f"codex_exec_error:{exc}",
        )

    if exit_code != 0 or not report_text.strip():
        reason = "codex_timeout" if exit_code == 124 else (stderr_text.strip()[:240] or f"codex_exit_{exit_code}")
        return _finalize(
            ok=False,
            status="degraded",
            verdict="DEGRADED",
            passes_used=budget,
            findings=[],
            codex_available=True,
            degraded=True,
            degradation_reason=reason,
            exit_code=exit_code,
            raw_report=report_text,
        )

    verdict, findings = parse_framing_audit_report(report_text)
    return _finalize(
        ok=True,
        status="completed",
        verdict=verdict,
        passes_used=budget,
        findings=findings,
        codex_available=True,
        degraded=False,
        exit_code=exit_code,
        raw_report=report_text,
    )


def audit_wave_plan(
    *,
    wave_id: str,
    plan_text: str,
    repo_root: str | Path | None = None,
    files: Sequence[str] = (),
    live_jev: bool | str = DEFAULT_LIVE_JEV_MODE,
    max_passes: int = MAX_FRAMING_AUDIT_PASSES,
    receipt_path: str | Path | None = None,
    codex_runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    jev_gates_module: Any = None,
    portable_module: Any = None,
) -> FramingAuditResult:
    """Run a bounded 1-pass framing-challenge audit on a wave plan."""
    return run_astra_framing_audit(
        target_kind="wave_plan",
        target_ref=wave_id,
        context_text=plan_text,
        repo_root=repo_root,
        files=files,
        live_jev=live_jev,
        max_passes=max_passes,
        receipt_path=receipt_path,
        codex_runner=codex_runner,
        jev_gates_module=jev_gates_module,
        portable_module=portable_module,
    )


def audit_major_pr_framing(
    *,
    pr_ref: str,
    diff_summary: str,
    repo_root: str | Path | None = None,
    files: Sequence[str] = (),
    live_jev: bool | str = DEFAULT_LIVE_JEV_MODE,
    max_passes: int = MAX_FRAMING_AUDIT_PASSES,
    receipt_path: str | Path | None = None,
    codex_runner: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    jev_gates_module: Any = None,
    portable_module: Any = None,
) -> FramingAuditResult:
    """Run a bounded 1-pass framing-challenge audit on a major PR."""
    return run_astra_framing_audit(
        target_kind="major_pr",
        target_ref=pr_ref,
        context_text=diff_summary,
        repo_root=repo_root,
        files=files,
        live_jev=live_jev,
        max_passes=max_passes,
        receipt_path=receipt_path,
        codex_runner=codex_runner,
        jev_gates_module=jev_gates_module,
        portable_module=portable_module,
    )
