"""Semantic diff-risk classifier for Cross-Harness Astra Peer Sniper Pool v2.

Classifies PR/git diffs by real semantic risk (security/auth, upgrade/release,
bus/orchestration, native/Blood, hooks, control-plane/policy mutations vs
trivial doc-only/comment-only/markdown-only skips).

Design invariants:
- ZERO arbitrary file-count caps (never uses ``len(files) > N`` or ``MAX_FILES``).
- Supports hosted Jev System-1 (``jev-1.16.0``) scoring when configured/available,
  with a deterministic AST + semantic path/symbol fallback when offline.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus._paths import load_plugin_script
from fractalpus.infra.subprocess_util import (
    headless_subprocess_kwargs as windows_silent_subprocess_kwargs,
)

RISK_BANDS: tuple[str, ...] = ("skip", "low", "medium", "high", "critical")

_DOC_EXTENSIONS: frozenset[str] = frozenset(
    {".md", ".mdx", ".rst", ".txt", ".adoc", ".svg", ".png", ".jpg", ".jpeg", ".gif"}
)
_DOC_BASENAMES: frozenset[str] = frozenset(
    {"readme", "changelog", "license", "notice", "authors", "contributing"}
)

# Semantic path signals: (weight, category, regex)
_SEMANTIC_PATH_SIGNALS: tuple[tuple[float, str, re.Pattern[str]], ...] = (
    (
        0.55,
        "security_auth",
        re.compile(
            r"(?:^|/)(?:auth|security|secret|token|oauth|jwt|crypto|cred|permission|rbac|acl|shield|privacy|sandbox)[^/]*$",
            re.IGNORECASE,
        ),
    ),
    (
        0.50,
        "control_plane_policy",
        re.compile(
            r"(?:^|/)(?:\.github/workflows/|hooks/|pcp/|rules/|AGENTS\.md$|fractalpus\.config\.json$|\.ops/fractalpus\.json$|policy|guard|gate)",
            re.IGNORECASE,
        ),
    ),
    (
        0.48,
        "bus_orchestration",
        re.compile(
            r"(?:^|/)(?:fractalpus/bus/|scripts/org_bus|scripts/merge_train|fractalpus/astra_pool|scripts/invoke_astra_portable|scripts/peer_reviewer|autopilot|heartbeat_supervisor)",
            re.IGNORECASE,
        ),
    ),
    (
        0.45,
        "upgrade_release",
        re.compile(
            r"(?:^|/)(?:upgrade|release|installer|pyproject\.toml$|plugin\.json$|sync_founder|publish)",
            re.IGNORECASE,
        ),
    ),
    (
        0.45,
        "native_blood",
        re.compile(
            r"(?:^|/)(?:fractalpus-native/|compiler/)|\.blood$|\.rs$|\.c$|\.cpp$|\.h$",
            re.IGNORECASE,
        ),
    ),
    (
        0.30,
        "routing_execution",
        re.compile(
            r"(?:^|/)(?:fractalpus/routing/|fractalpus/commands/|fractalpus/smartscripts/|fractalpus/quality/|scripts/config_loader)",
            re.IGNORECASE,
        ),
    ),
)

# Semantic diff-content signals on added/modified lines: (weight, category, regex)
_SEMANTIC_DIFF_SIGNALS: tuple[tuple[float, str, re.Pattern[str]], ...] = (
    (
        0.40,
        "subprocess_or_shell_exec",
        re.compile(r"\b(?:subprocess\.(?:Popen|run|call|check_output)|os\.system|shell\s*=\s*True|eval\(|exec\()"),
    ),
    (
        0.35,
        "auth_or_credential_mutation",
        re.compile(r"\b(?:API_KEY|SECRET|TOKEN|PASSWORD|BEARER|Authorization|chmod|os\.environ)\b"),
    ),
    (
        0.30,
        "destructive_fs_or_git_op",
        re.compile(r"\b(?:shutil\.rmtree|os\.remove|unlink\(|git\s+push\s+--force|git\s+reset\s+--hard|--no-verify)\b"),
    ),
    (
        0.25,
        "concurrency_or_locking",
        re.compile(r"\b(?:ThreadPoolExecutor|ProcessPoolExecutor|threading\.Lock|msvcrt\.locking|fcntl\.flock)\b"),
    ),
)

_AST_RISKY_CALLS: frozenset[str] = frozenset(
    {"eval", "exec", "compile", "__import__", "system", "popen", "Popen", "rmtree"}
)
_AST_RISKY_IMPORTS: frozenset[str] = frozenset(
    {"subprocess", "ctypes", "pickle", "marshal", "ssl", "hmac", "hashlib", "sqlite3"}
)

_GIT_REF_RE = re.compile(r"^[A-Za-z0-9_./~^-]+$")


@dataclass(frozen=True)
class DiffRiskAssessment:
    """Structured semantic risk assessment for a PR or git diff."""

    score: float
    band: str
    should_audit: bool
    reasons: list[str] = field(default_factory=list)
    engine: str = "ast_deterministic"
    high_risk_paths: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": round(float(self.score), 4),
            "band": self.band,
            "should_audit": bool(self.should_audit),
            "reasons": list(self.reasons),
            "engine": self.engine,
            "high_risk_paths": list(self.high_risk_paths),
            "changed_files": list(self.changed_files),
        }


@dataclass(frozen=True)
class RiskTierPolicy:
    """Audit execution policy resolved from a DiffRiskAssessment."""

    tier: str
    should_audit: bool
    max_passes: int
    effort: str
    require_witness_arbitration: bool
    block_on_verified_p0_p1: bool
    risk_band: str = "skip"

    def to_dict(self) -> dict[str, Any]:
        return {
            "tier": self.tier,
            "should_audit": bool(self.should_audit),
            "max_passes": int(self.max_passes),
            "effort": self.effort,
            "require_witness_arbitration": bool(self.require_witness_arbitration),
            "block_on_verified_p0_p1": bool(self.block_on_verified_p0_p1),
            "risk_band": self.risk_band,
        }


def resolve_risk_tier_policy(assessment: DiffRiskAssessment) -> RiskTierPolicy:
    """Resolve the audit policy tier for a given DiffRiskAssessment."""
    band = assessment.band
    if band in ("skip", "low"):
        return RiskTierPolicy(
            tier="skip",
            should_audit=False,
            max_passes=0,
            effort="low",
            require_witness_arbitration=False,
            block_on_verified_p0_p1=False,
            risk_band=band,
        )
    if band == "medium":
        return RiskTierPolicy(
            tier="standard",
            should_audit=True,
            max_passes=1,
            effort="medium",
            require_witness_arbitration=True,
            block_on_verified_p0_p1=True,
            risk_band="medium",
        )
    if band == "high":
        return RiskTierPolicy(
            tier="elevated",
            should_audit=True,
            max_passes=1,
            effort="high",
            require_witness_arbitration=True,
            block_on_verified_p0_p1=True,
            risk_band="high",
        )
    if band == "critical":
        return RiskTierPolicy(
            tier="strict",
            should_audit=True,
            max_passes=1,
            effort="high",
            require_witness_arbitration=True,
            block_on_verified_p0_p1=True,
            risk_band="critical",
        )
    return RiskTierPolicy(
        tier="standard",
        should_audit=bool(assessment.should_audit),
        max_passes=1,
        effort="medium",
        require_witness_arbitration=True,
        block_on_verified_p0_p1=True,
        risk_band=band,
    )


def _normalize_path(raw: str) -> str:
    return str(raw).replace("\\", "/").lstrip("./").strip()


def _is_doc_only_path(path: str) -> bool:
    norm = _normalize_path(path)
    if not norm:
        return True
    p = Path(norm)
    # Control-plane markdown like AGENTS.md is NOT a trivial doc file.
    if p.name.upper() == "AGENTS.MD":
        return False
    if p.suffix.lower() in _DOC_EXTENSIONS:
        return True
    return bool(p.stem.lower() in _DOC_BASENAMES and p.suffix.lower() in ("", ".md", ".txt", ".rst"))


def _extract_added_lines(diff_text: str) -> list[str]:
    added: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---")):
            continue
        if line.startswith("+"):
            added.append(line[1:])
    return added


def _is_comment_or_whitespace_only_diff(diff_text: str) -> bool:
    """Return True if all added/removed diff lines are comments or blank lines."""
    changed_lines: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith(("+++", "---", "@@", "diff --git", "index ", "new file", "deleted file")):
            continue
        if line.startswith(("+", "-")):
            changed_lines.append(line[1:].strip())
    if not changed_lines:
        return True
    for content in changed_lines:
        if not content:
            continue
        if content.startswith(("#", "//", "/*", "*", "*/", "--")):
            continue
        return False
    return True


def _inspect_python_ast_signals(repo_root: Path | None, rel_path: str) -> tuple[float, list[str]]:
    """Inspect a Python file's AST for high-risk constructs."""
    if repo_root is None or not rel_path.endswith(".py"):
        return 0.0, []
    target = (repo_root / rel_path).resolve()
    try:
        target.relative_to(repo_root.resolve())
    except ValueError:
        return 0.0, []
    if not target.is_file():
        return 0.0, []
    try:
        source = target.read_text(encoding="utf-8-sig")
        tree = ast.parse(source, filename=rel_path)
    except (OSError, SyntaxError, ValueError):
        return 0.0, []

    score = 0.0
    reasons: list[str] = []
    seen_imports: set[str] = set()
    seen_calls: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".", 1)[0]
                if root_mod in _AST_RISKY_IMPORTS and root_mod not in seen_imports:
                    seen_imports.add(root_mod)
                    score += 0.12
                    reasons.append(f"ast_import:{root_mod}:{rel_path}")
        elif isinstance(node, ast.ImportFrom) and node.module:
            root_mod = node.module.split(".", 1)[0]
            if root_mod in _AST_RISKY_IMPORTS and root_mod not in seen_imports:
                seen_imports.add(root_mod)
                score += 0.12
                reasons.append(f"ast_import:{root_mod}:{rel_path}")
        elif isinstance(node, ast.Call):
            fn_name = ""
            if isinstance(node.func, ast.Name):
                fn_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                fn_name = node.func.attr
            if fn_name in _AST_RISKY_CALLS and fn_name not in seen_calls:
                seen_calls.add(fn_name)
                score += 0.20
                reasons.append(f"ast_call:{fn_name}:{rel_path}")
    return min(score, 0.45), reasons


def _score_to_band(score: float) -> str:
    if score < 0.15:
        return "skip"
    if score < 0.35:
        return "low"
    if score < 0.60:
        return "medium"
    if score < 0.85:
        return "high"
    return "critical"


def _try_jev_system1_score(
    files: Sequence[str],
    diff_text: str,
    *,
    repo_root: Path | None,
    use_jev: bool | str,
    jev_scorer: Callable[[Sequence[str], str], Mapping[str, Any] | None] | None,
) -> dict[str, Any] | None:
    """Optionally query hosted Jev System-1 (jev-1.16.0) when configured/available."""
    if jev_scorer is not None:
        raw = jev_scorer(files, diff_text)
        if isinstance(raw, Mapping) and "score" in raw:
            return dict(raw)
        return None
    if use_jev is False:
        return None
    if use_jev == "auto" and not os.environ.get("JEV_API_KEY", "").strip():
        return None
    try:
        jev_gates = load_plugin_script("jev_gates")
    except (OSError, ImportError, AttributeError):
        return None
    resolver = getattr(jev_gates, "resolve_proportional_sniper_effort", None)
    if not callable(resolver):
        return None
    try:
        res = resolver(
            files=list(files),
            diff_text=diff_text,
            cwd=repo_root or Path.cwd(),
            live=True if use_jev is True else "auto",
        )
    except (OSError, ValueError, RuntimeError, TypeError):
        return None
    if not isinstance(res, Mapping):
        return None
    if res.get("source") not in ("jev_live", "jev_s1", "live"):
        return None
    effort = str(res.get("effort") or "").lower()
    effort_map = {"low": 0.25, "medium": 0.55, "high": 0.80, "xhigh": 0.95}
    raw_score = res.get("risk_score", res.get("score"))
    score = float(raw_score) if isinstance(raw_score, (int, float)) else effort_map.get(effort, 0.55)
    return {
        "score": max(0.0, min(1.0, score)),
        "reasons": [f"jev_s1:effort={effort or 'unknown'}"],
    }


def classify_diff_risk(
    files: Sequence[str],
    diff_text: str = "",
    *,
    repo_root: str | Path | None = None,
    use_jev: bool | str = "auto",
    jev_scorer: Callable[[Sequence[str], str], Mapping[str, Any] | None] | None = None,
    audit_threshold: float = 0.35,
) -> DiffRiskAssessment:
    """Classify a PR/git diff by real semantic risk without arbitrary file-count caps.

    Args:
        files: Changed repository-relative file paths.
        diff_text: Unified diff text (optional; improves comment/content analysis).
        repo_root: Optional repo root for AST inspection of changed Python files.
        use_jev: ``"auto"`` (use Jev S1 if ``JEV_API_KEY`` is set), ``True``, or ``False``.
        jev_scorer: Optional injected System-1 scorer for deterministic testing.
        audit_threshold: Minimum risk score (default 0.35, i.e. ``medium``+) to trigger Astra.
    """
    norm_files = [p for p in (_normalize_path(f) for f in files) if p]
    root = Path(repo_root).resolve() if repo_root is not None else None

    if not norm_files:
        return DiffRiskAssessment(
            score=0.0,
            band="skip",
            should_audit=False,
            reasons=["empty_diff"],
            engine="ast_deterministic",
            high_risk_paths=[],
            changed_files=[],
        )

    if all(_is_doc_only_path(p) for p in norm_files):
        return DiffRiskAssessment(
            score=0.05,
            band="skip",
            should_audit=False,
            reasons=["doc_or_asset_only_diff"],
            engine="ast_deterministic",
            high_risk_paths=[],
            changed_files=norm_files,
        )

    if diff_text and _is_comment_or_whitespace_only_diff(diff_text):
        return DiffRiskAssessment(
            score=0.05,
            band="skip",
            should_audit=False,
            reasons=["comment_or_whitespace_only_diff"],
            engine="ast_deterministic",
            high_risk_paths=[],
            changed_files=norm_files,
        )

    score = 0.15  # Baseline for non-trivial code change
    reasons: list[str] = []
    high_risk_paths: list[str] = []
    seen_categories: set[str] = set()

    for rel_path in norm_files:
        path_high_risk = False
        for weight, category, pattern in _SEMANTIC_PATH_SIGNALS:
            if pattern.search(rel_path):
                path_high_risk = True
                if category not in seen_categories:
                    seen_categories.add(category)
                    score += weight
                    reasons.append(f"path:{category}:{rel_path}")
        ast_delta, ast_reasons = _inspect_python_ast_signals(root, rel_path)
        if ast_delta > 0:
            score += ast_delta
            reasons.extend(ast_reasons[:3])
            if ast_delta >= 0.20:
                path_high_risk = True
        if path_high_risk and rel_path not in high_risk_paths:
            high_risk_paths.append(rel_path)

    added_text = "\n".join(_extract_added_lines(diff_text)) if diff_text else ""
    if added_text:
        for weight, category, pattern in _SEMANTIC_DIFF_SIGNALS:
            if pattern.search(added_text) and category not in seen_categories:
                seen_categories.add(category)
                score += weight
                reasons.append(f"diff:{category}")

    if not reasons:
        reasons.append("standard_code_change")

    deterministic_score = max(0.0, min(1.0, score))
    engine = "ast_deterministic"
    final_score = deterministic_score

    jev_result = _try_jev_system1_score(
        norm_files,
        diff_text,
        repo_root=root,
        use_jev=use_jev,
        jev_scorer=jev_scorer,
    )
    if jev_result is not None:
        engine = "jev_s1"
        jev_score = max(0.0, min(1.0, float(jev_result["score"])))
        # Combine Jev S1 with deterministic floor so hard security/control-plane
        # signals are never downgraded below deterministic risk.
        final_score = max(deterministic_score, jev_score)
        for r in jev_result.get("reasons") or ():
            if str(r) not in reasons:
                reasons.append(str(r))

    band = _score_to_band(final_score)
    should_audit = final_score >= float(audit_threshold)
    return DiffRiskAssessment(
        score=final_score,
        band=band,
        should_audit=should_audit,
        reasons=reasons,
        engine=engine,
        high_risk_paths=high_risk_paths,
        changed_files=norm_files,
    )


def _validate_git_ref(ref: str) -> str:
    cleaned = ref.strip()
    if not cleaned or not _GIT_REF_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid git ref: {ref!r}")
    return cleaned


def collect_git_diff(
    repo_root: str | Path,
    *,
    base: str = "origin/main",
    diff_ref: str | None = None,
) -> tuple[list[str], str, str]:
    """Collect changed files, unified diff text, and HEAD SHA from a git repo.

    Returns ``(changed_files, diff_text, head_sha)``.
    """
    root = Path(repo_root).resolve()
    head_proc = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=15,
        **windows_silent_subprocess_kwargs(),
    )
    head_sha = head_proc.stdout.strip().lower() if head_proc.returncode == 0 else ""

    if diff_ref:
        spec = diff_ref.strip()
        if "..." in spec:
            left, right = spec.split("...", 1)
            diff_args = [f"{_validate_git_ref(left)}...{_validate_git_ref(right)}"]
        elif ".." in spec:
            left, right = spec.split("..", 1)
            diff_args = [f"{_validate_git_ref(left)}..{_validate_git_ref(right)}"]
        else:
            diff_args = [_validate_git_ref(spec)]
    else:
        valid_base = _validate_git_ref(base)
        # Verify base exists; fall back to HEAD~1 or staged/working tree if needed.
        verify = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{valid_base}^{{commit}}"],
            check=False,
            cwd=root,
            capture_output=True,
            text=True,
            timeout=15,
            **windows_silent_subprocess_kwargs(),
        )
        if verify.returncode == 0:
            diff_args = [f"{valid_base}...HEAD"]
        else:
            diff_args = ["HEAD"]

    names_proc = subprocess.run(
        ["git", "diff", "--name-only", *diff_args],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    files = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]

    diff_proc = subprocess.run(
        ["git", "diff", "--unified=3", *diff_args],
        check=False,
        cwd=root,
        capture_output=True,
        text=True,
        timeout=30,
        **windows_silent_subprocess_kwargs(),
    )
    return files, diff_proc.stdout, head_sha
