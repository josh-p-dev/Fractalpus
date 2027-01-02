"""Cross-family adversarial arena engine (BH-4A).

Fans out identical adversarial review prompts in parallel to ``claude -p``
(``claude-pool``) and ``codex exec -`` (``astra-pool``) using Windows-safe
stdin transport, collects real command receipts, optionally requests Jev S1
scoring (fail-open / honest unavailable status), extracts consensus
``[P0]``/``[P1]`` findings, and optionally compiles them into scar guards via
``fractalpus.rsi.scar_compiler``.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi.scar_compiler import (
    COMPILED_GUARDS_RELPATH,
    compile_arena_consensus_guards,
    parse_astra_findings,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
DEFAULT_TIMEOUT_SECONDS = 120.0
PREVIEW_CHARS = 400
_SEVERE_LEVELS: frozenset[str] = frozenset({"P0", "P1"})
_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "when",
        "into",
        "over",
        "under",
        "are",
        "was",
        "were",
        "not",
        "but",
        "use",
        "using",
        "missing",
        "should",
        "could",
        "would",
        "can",
        "may",
        "has",
        "have",
        "had",
        "file",
        "code",
        "line",
        "lines",
        "path",
        "in",
        "on",
        "of",
        "to",
        "at",
        "by",
        "is",
        "be",
        "an",
        "as",
        "or",
        "if",
    }
)
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_SEVERITY_RANK = {"P0": 0, "P1": 1}


@dataclass(frozen=True)
class ProviderSpec:
    """CLI definition for a cross-family arena challenger provider."""

    name: str
    pool: str
    executable: str
    args: tuple[str, ...]


DEFAULT_PROVIDER_SPECS: dict[str, ProviderSpec] = {
    "claude": ProviderSpec(
        name="claude",
        pool="claude-pool",
        executable="claude",
        args=("-p",),
    ),
    "codex": ProviderSpec(
        name="codex",
        pool="astra-pool",
        executable="codex",
        args=("exec", "-"),
    ),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _preview_text(value: str, limit: int = PREVIEW_CHARS) -> str:
    clean = value.strip()
    if len(clean) <= limit:
        return clean
    return clean[:limit] + "..."


def _normalize_severity(raw: Any) -> str:
    val = str(raw or "").strip().upper().strip("[]")
    if val in _SEVERE_LEVELS:
        return val
    if val.startswith("P") and len(val) >= 2 and val[1].isdigit():
        return val[:2]
    return val


def _tokenize_title(title: str) -> set[str]:
    return {
        tok
        for tok in _TOKEN_RE.findall(title.lower())
        if len(tok) >= 2 and tok not in _STOPWORDS
    }


def _normalized_title_key(title: str) -> str:
    tokens = sorted(_tokenize_title(title))
    if tokens:
        return " ".join(tokens)
    return re.sub(r"\s+", " ", title.strip().lower())


def _normalize_paths(raw_paths: Any) -> list[str]:
    if not isinstance(raw_paths, (list, tuple, set)):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for entry in raw_paths:
        norm = str(entry or "").strip().replace("\\", "/")
        norm = norm.removeprefix("./")
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return sorted(out)


def _extract_provider_findings(
    stdout_text: str,
    *,
    provider: str,
    source_pr: str,
) -> list[dict[str, Any]]:
    """Extract severe ``[P0]``/``[P1]`` findings from JSON or Markdown output."""
    text = (stdout_text or "").strip()
    if not text:
        return []

    raw_items: list[dict[str, Any]] = []
    parsed_json: Any = None
    if text.startswith(("{", "[")):
        try:
            parsed_json = json.loads(text)
        except ValueError:
            parsed_json = None

    if isinstance(parsed_json, dict) and isinstance(parsed_json.get("findings"), list):
        for entry in parsed_json["findings"]:
            if isinstance(entry, Mapping):
                raw_items.append(dict(entry))
    elif isinstance(parsed_json, list):
        for entry in parsed_json:
            if isinstance(entry, Mapping):
                raw_items.append(dict(entry))
    else:
        raw_items = parse_astra_findings(text, source_pr=source_pr)

    filtered: list[dict[str, Any]] = []
    for item in raw_items:
        severity = _normalize_severity(item.get("severity"))
        if severity not in _SEVERE_LEVELS:
            continue
        title = str(item.get("title") or item.get("summary") or "").strip()
        if not title:
            continue
        paths = _normalize_paths(
            item.get("affected_paths") or item.get("paths") or item.get("files") or []
        )
        normalized: dict[str, Any] = {
            "provider": provider,
            "source_pr": str(item.get("source_pr") or source_pr),
            "verdict": str(item.get("verdict") or "FAIL").upper(),
            "severity": severity,
            "title": title,
            "reason": str(item.get("reason") or item.get("description") or title).strip(),
            "counterexample": str(
                item.get("counterexample") or item.get("snippet") or ""
            ).strip(),
            "affected_paths": paths,
        }
        for opt_key in ("language", "kind", "pattern_or_ast_predicate", "ast_predicate", "regex"):
            if item.get(opt_key):
                normalized[opt_key] = item[opt_key]
        filtered.append(normalized)
    return filtered


def _fingerprint_finding(finding: Mapping[str, Any]) -> str:
    title_key = _normalized_title_key(str(finding.get("title") or ""))
    paths = _normalize_paths(finding.get("affected_paths"))
    payload = json.dumps({"title": title_key, "paths": paths}, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _findings_match(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    title_a = str(a.get("title") or "")
    title_b = str(b.get("title") or "")
    key_a = _normalized_title_key(title_a)
    key_b = _normalized_title_key(title_b)
    paths_a = set(_normalize_paths(a.get("affected_paths")))
    paths_b = set(_normalize_paths(b.get("affected_paths")))

    if key_a and key_a == key_b and (not paths_a or not paths_b or bool(paths_a & paths_b)):
        return True

    toks_a = _tokenize_title(title_a)
    toks_b = _tokenize_title(title_b)
    if not toks_a or not toks_b:
        return False
    overlap = len(toks_a & toks_b)
    union = len(toks_a | toks_b)
    jaccard = overlap / union if union else 0.0
    if paths_a and paths_b and (paths_a & paths_b):
        return jaccard >= 0.5
    return jaccard >= 0.65


def build_consensus_findings(
    provider_results: Sequence[Mapping[str, Any]],
    *,
    degraded: bool,
    providers_succeeded: Sequence[str],
) -> tuple[list[dict[str, Any]], str]:
    """Deduplicate and extract consensus ``[P0]``/``[P1]`` findings across providers."""
    clusters: list[dict[str, Any]] = []

    for result in provider_results:
        provider_name = str(result.get("provider") or "unknown")
        for finding in result.get("findings") or []:
            if not isinstance(finding, Mapping):
                continue
            severity = _normalize_severity(finding.get("severity"))
            if severity not in _SEVERE_LEVELS:
                continue
            matched: dict[str, Any] | None = None
            for cluster in clusters:
                if _findings_match(cluster["representative"], finding):
                    matched = cluster
                    break
            if matched is None:
                clusters.append(
                    {
                        "representative": dict(finding),
                        "providers": {provider_name},
                        "items": [dict(finding)],
                    }
                )
            else:
                matched["providers"].add(provider_name)
                matched["items"].append(dict(finding))
                rep_sev = _SEVERITY_RANK.get(
                    _normalize_severity(matched["representative"].get("severity")), 9
                )
                cur_sev = _SEVERITY_RANK.get(severity, 9)
                if cur_sev < rep_sev:
                    matched["representative"]["severity"] = severity
                merged_paths = _normalize_paths(
                    [
                        *matched["representative"].get("affected_paths", []),
                        *(finding.get("affected_paths") or []),
                    ]
                )
                matched["representative"]["affected_paths"] = merged_paths
                if not matched["representative"].get("counterexample") and finding.get(
                    "counterexample"
                ):
                    matched["representative"]["counterexample"] = str(
                        finding.get("counterexample") or ""
                    )

    succeeded_count = len(list(providers_succeeded))
    if succeeded_count == 0:
        return [], "no_providers_succeeded"

    consensus_items: list[dict[str, Any]] = []
    any_multi = False
    any_degraded_single = False

    for cluster in clusters:
        rep = dict(cluster["representative"])
        corroborating = sorted(cluster["providers"])
        severity = _normalize_severity(rep.get("severity"))
        if severity not in _SEVERE_LEVELS:
            continue

        if len(corroborating) >= 2:
            is_consensus = True
            mode = "multi_provider_corroborated"
            any_multi = True
        elif degraded or succeeded_count == 1:
            is_consensus = True
            mode = "degraded_single_provider"
            any_degraded_single = True
        else:
            is_consensus = False
            mode = "single_provider_uncorroborated"

        rep["severity"] = severity
        rep["fingerprint"] = _fingerprint_finding(rep)
        rep["providers"] = corroborating
        rep["provider_count"] = len(corroborating)
        rep["consensus"] = is_consensus
        rep["consensus_mode"] = mode
        consensus_items.append(rep)

    consensus_items.sort(
        key=lambda item: (
            0 if item.get("consensus") else 1,
            _SEVERITY_RANK.get(str(item.get("severity")), 9),
            str(item.get("fingerprint") or ""),
        )
    )

    if not consensus_items:
        return [], "no_findings"
    if any_multi:
        overall_mode = "multi_provider"
    elif any_degraded_single:
        overall_mode = "degraded_single_provider"
    else:
        overall_mode = "single_provider_uncorroborated"
    return consensus_items, overall_mode


def score_findings_with_jev(
    findings: Sequence[Mapping[str, Any]],
    *,
    offline: bool = False,
    jev_scorer: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Optionally score findings with Jev S1; fail open with honest unavailable status."""
    if offline:
        return {
            "status": "skipped",
            "reason": "offline_mode",
            "scored_count": 0,
            "scores": [],
        }
    if not findings:
        return {
            "status": "skipped",
            "reason": "no_findings",
            "scored_count": 0,
            "scores": [],
        }
    if jev_scorer is not None:
        try:
            raw = jev_scorer(findings)
            if isinstance(raw, Mapping):
                status = str(raw.get("status") or "scored")
                return {
                    "status": status,
                    "reason": str(raw.get("reason") or ""),
                    "scored_count": int(raw.get("scored_count", len(raw.get("scores") or []))),
                    "scores": list(raw.get("scores") or []),
                }
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "unavailable",
                "reason": f"jev_scorer_error:{type(exc).__name__}: {exc}",
                "scored_count": 0,
                "scores": [],
            }

    api_key = (
        os.environ.get("JEV_API_KEY", "").strip()
        or os.environ.get("TYPESCRIPT_JEV_API_KEY", "").strip()
    )
    endpoint = os.environ.get("JEV_API_URL", "").strip()
    if not api_key and not endpoint:
        return {
            "status": "unavailable",
            "reason": "jev_api_key_or_endpoint_not_configured",
            "scored_count": 0,
            "scores": [],
        }
    return {
        "status": "unavailable",
        "reason": "jev_s1_live_adapter_not_bound",
        "scored_count": 0,
        "scores": [],
    }


def resolve_provider_specs(
    providers: Sequence[str | ProviderSpec] | None = None,
) -> list[ProviderSpec]:
    """Resolve requested provider names or specs into concrete ``ProviderSpec`` items."""
    if providers is None:
        return [DEFAULT_PROVIDER_SPECS["claude"], DEFAULT_PROVIDER_SPECS["codex"]]
    resolved: list[ProviderSpec] = []
    seen: set[str] = set()
    for item in providers:
        if isinstance(item, ProviderSpec):
            if item.name not in seen:
                seen.add(item.name)
                resolved.append(item)
            continue
        key = str(item or "").strip().lower()
        if not key or key in seen:
            continue
        if key not in DEFAULT_PROVIDER_SPECS:
            raise ValueError(
                f"Unknown arena provider {item!r}. Expected one of: "
                f"{', '.join(sorted(DEFAULT_PROVIDER_SPECS))}"
            )
        seen.add(key)
        resolved.append(DEFAULT_PROVIDER_SPECS[key])
    return resolved


def _run_single_provider(
    spec: ProviderSpec,
    *,
    prompt: str,
    cwd: Path,
    timeout_seconds: float,
    source_pr: str,
) -> dict[str, Any]:
    """Invoke one challenger CLI using Windows-safe stdin transport and return a receipt."""
    t0 = time.perf_counter()
    resolved_exe = shutil.which(spec.executable)
    command = [resolved_exe or spec.executable, *spec.args]

    if not resolved_exe:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "provider": spec.name,
            "pool": spec.pool,
            "command": command,
            "available": False,
            "exit_code": None,
            "duration_ms": elapsed_ms,
            "stdout_sha256": _sha256_text(""),
            "stderr_sha256": _sha256_text(""),
            "stdout_preview": "",
            "stderr_preview": "",
            "error": f"cli_not_found:{spec.executable}",
            "timed_out": False,
            "findings": [],
        }

    run_kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "shell": False,
        "timeout": float(timeout_seconds),
        **windows_silent_subprocess_kwargs(),
    }
    if prompt:
        run_kwargs["input"] = prompt
    else:
        run_kwargs["stdin"] = subprocess.DEVNULL

    try:
        proc = subprocess.run(command, check=False, **run_kwargs)
        stdout_text = proc.stdout or ""
        stderr_text = proc.stderr or ""
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        exit_code = int(proc.returncode)
        error = None if exit_code == 0 else f"exit_code:{exit_code}"
        findings = (
            _extract_provider_findings(
                stdout_text,
                provider=spec.name,
                source_pr=source_pr,
            )
            if exit_code == 0
            else []
        )
        return {
            "provider": spec.name,
            "pool": spec.pool,
            "command": command,
            "available": True,
            "exit_code": exit_code,
            "duration_ms": elapsed_ms,
            "stdout_sha256": _sha256_text(stdout_text),
            "stderr_sha256": _sha256_text(stderr_text),
            "stdout_preview": _preview_text(stdout_text),
            "stderr_preview": _preview_text(stderr_text),
            "error": error,
            "timed_out": False,
            "findings": findings,
        }
    except subprocess.TimeoutExpired as exc:
        stdout_raw = exc.stdout if isinstance(exc.stdout, str) else ""
        stderr_raw = exc.stderr if isinstance(exc.stderr, str) else ""
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "provider": spec.name,
            "pool": spec.pool,
            "command": command,
            "available": True,
            "exit_code": None,
            "duration_ms": elapsed_ms,
            "stdout_sha256": _sha256_text(stdout_raw),
            "stderr_sha256": _sha256_text(stderr_raw),
            "stdout_preview": _preview_text(stdout_raw),
            "stderr_preview": _preview_text(stderr_raw),
            "error": f"timeout_after_{timeout_seconds}s",
            "timed_out": True,
            "findings": [],
        }
    except OSError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "provider": spec.name,
            "pool": spec.pool,
            "command": command,
            "available": True,
            "exit_code": None,
            "duration_ms": elapsed_ms,
            "stdout_sha256": _sha256_text(""),
            "stderr_sha256": _sha256_text(""),
            "stdout_preview": "",
            "stderr_preview": "",
            "error": f"os_error:{type(exc).__name__}: {exc}",
            "timed_out": False,
            "findings": [],
        }


def compile_consensus_scars(
    consensus_findings: Sequence[Mapping[str, Any]],
    *,
    repo_root: str | Path,
    source_pr: str = "#arena",
    wave_id: str = "",
    dry_run: bool = False,
    guards_path: Path | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
    offline: bool = True,
) -> dict[str, Any]:
    """Compile consensus ``[P0]``/``[P1]`` arena findings into scar guards."""
    eligible = [
        dict(item)
        for item in consensus_findings
        if isinstance(item, Mapping)
        and item.get("consensus") is True
        and _normalize_severity(item.get("severity")) in _SEVERE_LEVELS
    ]
    return compile_arena_consensus_guards(
        eligible,
        repo_root=repo_root,
        source_pr=source_pr,
        wave_id=wave_id,
        dry_run=dry_run,
        guards_path=guards_path,
        clean_corpus=clean_corpus,
        offline=offline,
        use_3gear=False,
    )


def run_cross_family_arena(
    prompt: str,
    *,
    repo_root: str | Path = ".",
    providers: Sequence[str | ProviderSpec] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    source_pr: str = "#arena",
    wave_id: str = "",
    compile_scars: bool = True,
    dry_run: bool = False,
    offline: bool = False,
    jev_scorer: Callable[[Sequence[Mapping[str, Any]]], Mapping[str, Any]] | None = None,
    guards_path: Path | None = None,
    clean_corpus: Sequence[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Run parallel cross-family adversarial challenges and extract consensus findings."""
    root = Path(repo_root)
    specs = resolve_provider_specs(providers)
    if not specs:
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "created_at_utc": _utc_now_iso(),
            "repo_root": str(root),
            "source_pr": source_pr,
            "degraded": True,
            "degraded_reasons": ["no_providers_configured"],
            "providers_attempted": [],
            "providers_succeeded": [],
            "provider_results": [],
            "consensus_mode": "no_providers_succeeded",
            "findings": [],
            "consensus_findings": [],
            "jev_scoring": score_findings_with_jev([], offline=offline, jev_scorer=jev_scorer),
            "scar_compilation": None,
            "guards_path": str(guards_path or root / COMPILED_GUARDS_RELPATH),
            "dry_run": bool(dry_run),
        }

    # Dynamic pool sizing matched strictly to requested provider count (zero invented caps).
    worker_count = max(1, len(specs))
    ordered_results: dict[str, dict[str, Any]] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=worker_count) as executor:
        future_map = {
            executor.submit(
                _run_single_provider,
                spec,
                prompt=prompt,
                cwd=root,
                timeout_seconds=timeout_seconds,
                source_pr=source_pr,
            ): spec.name
            for spec in specs
        }
        for future in concurrent.futures.as_completed(future_map):
            name = future_map[future]
            ordered_results[name] = future.result()

    provider_results = [ordered_results[spec.name] for spec in specs]
    providers_attempted = [spec.name for spec in specs]
    providers_succeeded = [
        res["provider"]
        for res in provider_results
        if res["available"] and not res["timed_out"] and res["exit_code"] == 0
    ]

    degraded_reasons: list[str] = []
    for res in provider_results:
        if res["error"]:
            degraded_reasons.append(f"{res['provider']}:{res['error']}")

    degraded = len(providers_succeeded) < len(providers_attempted)
    all_findings, consensus_mode = build_consensus_findings(
        provider_results,
        degraded=degraded,
        providers_succeeded=providers_succeeded,
    )
    consensus_only = [f for f in all_findings if f.get("consensus") is True]

    jev_scoring = score_findings_with_jev(
        all_findings,
        offline=offline,
        jev_scorer=jev_scorer,
    )

    scar_compilation: dict[str, Any] | None = None
    if compile_scars and consensus_only and not dry_run:
        scar_compilation = compile_consensus_scars(
            consensus_only,
            repo_root=root,
            source_pr=source_pr,
            wave_id=wave_id,
            dry_run=False,
            guards_path=guards_path,
            clean_corpus=clean_corpus,
            offline=True,
        )
    elif compile_scars and consensus_only and dry_run:
        scar_compilation = compile_consensus_scars(
            consensus_only,
            repo_root=root,
            source_pr=source_pr,
            wave_id=wave_id,
            dry_run=True,
            guards_path=guards_path,
            clean_corpus=clean_corpus,
            offline=True,
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(providers_succeeded) > 0,
        "created_at_utc": _utc_now_iso(),
        "repo_root": str(root),
        "source_pr": source_pr,
        "degraded": degraded,
        "degraded_reasons": degraded_reasons,
        "providers_attempted": providers_attempted,
        "providers_succeeded": providers_succeeded,
        "provider_results": provider_results,
        "consensus_mode": consensus_mode,
        "findings": all_findings,
        "consensus_findings": consensus_only,
        "jev_scoring": jev_scoring,
        "scar_compilation": scar_compilation,
        "guards_path": str(guards_path or root / COMPILED_GUARDS_RELPATH),
        "dry_run": bool(dry_run),
    }


__all__ = [
    "DEFAULT_PROVIDER_SPECS",
    "DEFAULT_TIMEOUT_SECONDS",
    "SCHEMA_VERSION",
    "ProviderSpec",
    "build_consensus_findings",
    "compile_consensus_scars",
    "resolve_provider_specs",
    "run_cross_family_arena",
    "score_findings_with_jev",
]
