"""Structured ingestor normalizing cross-harness peer-review / Astra findings into scars.

Normalizes raw findings into durable deduplicated ``ScarRecord`` objects with
mandatory ``reason``, ``expiry``, and AST-checkable invariant rules. Compiles
and executes deterministic regression witness checks (pytest / AST / regex) to
record honest verification receipts, never marking prose-only findings as
verified. Rejects scars missing ``reason`` or ``expiry`` fail-closed when
``strict=True``.
"""

from __future__ import annotations

import ast
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_PROSE_ONLY_REASON = "prose-only finding: no executable witness evidence"
_MAX_TARGET_FILES = 20
_MAX_FILE_BYTES = 256 * 1024
_PYTEST_TIMEOUT_SECONDS = 30
_WHITESPACE_RE = re.compile(r"\s+")
_SEVERITY_RE = re.compile(r"\b(P[0-2])\b", re.IGNORECASE)
_MD_FINDING_LINE_RE = re.compile(
    r"^(?:[-*+]|\d+\.|#{1,6})\s*(?:\*\*?)?\[(P[0-2])\](?:\*\*?)?\s*(.+)$",
    re.IGNORECASE,
)
_BACKTICK_FILE_RE = re.compile(r"`([A-Za-z0-9_./\\-]+\.[A-Za-z0-9_]+)(?::\d+(?:-\d+)?)?`")
_FENCED_CODE_RE = re.compile(r"```(?:[A-Za-z0-9_+-]+)?\s*\n(.*?)```", re.DOTALL)


class ScarValidationError(ValueError):
    """Raised fail-closed when a scar finding is missing required fields."""


@dataclass(frozen=True)
class AstInvariantRule:
    """AST-checkable invariant rule attached to a normalized scar record."""

    kind: str  # forbid_node | forbid_call | require_guard | pattern_check
    target_pattern: str
    forbidden_nodes: tuple[str, ...] = field(default_factory=tuple)
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "target_pattern": self.target_pattern,
            "forbidden_nodes": list(self.forbidden_nodes),
            "description": self.description,
        }


@dataclass(frozen=True)
class ScarRecord:
    """Durable, deduplicated scar record with mandatory reason and expiry."""

    scar_id: str
    fingerprint: str
    title: str
    category: str
    reason: str
    expiry: str
    invariant_rule: AstInvariantRule
    sources: tuple[str, ...] = field(default_factory=tuple)
    occurrences: int = 1
    severity: str = "P1"
    receipt_verified: bool = False
    trust_tier: str = "unverified"
    witness_kind: str = ""
    witness_command: str = ""
    witness_receipt_hash: str = ""
    witness_reason: str = ""
    evidence_files: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "fingerprint": self.fingerprint,
            "title": self.title,
            "category": self.category,
            "reason": self.reason,
            "expiry": self.expiry,
            "invariant_rule": self.invariant_rule.to_dict(),
            "sources": list(self.sources),
            "occurrences": self.occurrences,
            "severity": self.severity,
            "receipt_verified": self.receipt_verified,
            "trust_tier": self.trust_tier,
            "witness_kind": self.witness_kind,
            "witness_command": self.witness_command,
            "witness_receipt_hash": self.witness_receipt_hash,
            "witness_reason": self.witness_reason,
            "evidence_files": list(self.evidence_files),
        }


@dataclass
class ScarIngestionReport:
    """Result of ingesting a batch of raw findings."""

    accepted: list[ScarRecord] = field(default_factory=list)
    deduplicated_count: int = 0
    rejected: list[dict[str, str]] = field(default_factory=list)
    verified_count: int = 0
    unverified_count: int = 0
    sources_scanned: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": [r.to_dict() for r in self.accepted],
            "deduplicated_count": self.deduplicated_count,
            "rejected": list(self.rejected),
            "verified_count": self.verified_count,
            "unverified_count": self.unverified_count,
            "sources_scanned": list(self.sources_scanned),
        }


@dataclass(frozen=True)
class _WitnessResult:
    receipt_verified: bool
    trust_tier: str
    witness_kind: str
    witness_command: str
    witness_receipt_hash: str
    witness_reason: str
    evidence_files: tuple[str, ...] = field(default_factory=tuple)


def _norm_text(value: Any) -> str:
    if value is None:
        return ""
    return _WHITESPACE_RE.sub(" ", str(value).strip())


def _default_expiry_iso(days: int = 90) -> str:
    return (dt.datetime.now(dt.timezone.utc).date() + dt.timedelta(days=days)).isoformat()


def _sha256_hex(*parts: str) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(part.encode("utf-8", errors="replace"))
        h.update(b"\0")
    return h.hexdigest()


def _normalize_severity(raw: Mapping[str, Any], title: str) -> str:
    explicit = _norm_text(raw.get("severity") or raw.get("priority")).upper()
    if explicit in ("P0", "P1", "P2"):
        return explicit
    match = _SEVERITY_RE.search(title)
    if match:
        return match.group(1).upper()
    return "P1"


def _build_invariant_rule(raw: Mapping[str, Any], category: str, title: str) -> AstInvariantRule:
    raw_rule = raw.get("invariant_rule")
    if isinstance(raw_rule, Mapping):
        kind = _norm_text(raw_rule.get("kind")) or "forbid_call"
        target_pattern = _norm_text(raw_rule.get("target_pattern")) or "*.py"
        raw_nodes = raw_rule.get("forbidden_nodes") or ()
        nodes = tuple(str(n).strip() for n in raw_nodes if str(n).strip())
        desc = _norm_text(raw_rule.get("description")) or title
        return AstInvariantRule(
            kind=kind,
            target_pattern=target_pattern,
            forbidden_nodes=nodes,
            description=desc,
        )

    target_pattern = _norm_text(raw.get("target_pattern") or raw.get("file_path")) or "*.py"
    if "stub" in category.lower() or "hollow" in title.lower():
        return AstInvariantRule(
            kind="forbid_node",
            target_pattern=target_pattern,
            forbidden_nodes=("Pass", "Raise:NotImplementedError"),
            description=title,
        )
    return AstInvariantRule(
        kind="pattern_check",
        target_pattern=target_pattern,
        forbidden_nodes=(),
        description=title,
    )


def _compute_fingerprint(category: str, title: str, target_pattern: str) -> str:
    canonical = f"{category.lower()}|{title.lower()}|{target_pattern.lower()}"
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _resolve_within_repo(repo_root: Path, candidate: str) -> Path | None:
    """Resolve a relative or absolute path strictly inside ``repo_root``."""
    cleaned = candidate.strip().replace("\\", "/")
    if not cleaned:
        return None
    base_part = cleaned.split("::", 1)[0]
    try:
        root_resolved = repo_root.resolve()
        path = Path(base_part)
        resolved = (path if path.is_absolute() else (root_resolved / path)).resolve()
        resolved.relative_to(root_resolved)
    except (OSError, ValueError):
        return None
    return resolved


def _extract_safe_pytest_target(
    raw: Mapping[str, Any],
    repo_root: Path | None,
) -> tuple[str | None, str]:
    """Return ``(pytest_node_arg, error_reason)`` for strictly safe pytest targets."""
    if repo_root is None:
        return None, "repo_root not provided for pytest witness"

    candidate = ""
    for key in ("witness_pytest", "pytest_node", "test_path"):
        val = _norm_text(raw.get(key))
        if val:
            candidate = val
            break

    if not candidate:
        raw_cmd = _norm_text(raw.get("witness_command"))
        if not raw_cmd:
            return None, ""
        try:
            tokens = shlex.split(raw_cmd, posix=(os.name != "nt"))
        except ValueError:
            return None, "refused unparseable witness_command"
        if not tokens:
            return None, ""
        # Reject shell metacharacters outright
        if any(ch in raw_cmd for ch in (";", "&&", "||", "|", "`", "$(", "\n", "\r")):
            return None, "refused unsafe shell metacharacters in witness_command"
        # Accept only `pytest ... <target>` or `python -m pytest ... <target>`
        idx = 0
        if tokens[0].lower() in ("pytest", "pytest.exe"):
            idx = 1
        elif (
            len(tokens) >= 3
            and Path(tokens[0]).name.lower().startswith("python")
            and tokens[1] == "-m"
            and tokens[2] == "pytest"
        ):
            idx = 3
        else:
            return None, "refused non-pytest witness_command"
        # Take first non-flag token as target
        for tok in tokens[idx:]:
            if not tok.startswith("-"):
                candidate = tok
                break
        if not candidate:
            return None, "refused pytest witness_command without target file"

    node_parts = candidate.split("::")
    file_part = node_parts[0]
    if not file_part.endswith(".py"):
        return None, f"refused non-python pytest target: {file_part}"

    resolved = _resolve_within_repo(repo_root, file_part)
    if resolved is None or not resolved.is_file():
        return None, f"pytest target not found inside repo_root: {file_part}"

    rel = resolved.resolve().relative_to(repo_root.resolve()).as_posix()
    node_arg = "::".join([rel, *node_parts[1:]]) if len(node_parts) > 1 else rel
    return node_arg, ""


def _run_pytest_witness(
    node_arg: str,
    repo_root: Path,
    evidence_files: tuple[str, ...],
) -> _WitnessResult:
    cmd = [sys.executable, "-m", "pytest", "-q", node_arg]
    cmd_str = f"pytest -q {node_arg}"
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "capture_output": True,
        "text": True,
        "timeout": _PYTEST_TIMEOUT_SECONDS,
    }
    try:
        proc = subprocess.run(
            cmd,
            check=False,
            **windows_silent_subprocess_kwargs(),
            **kwargs,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _WitnessResult(
            receipt_verified=False,
            trust_tier="unverified",
            witness_kind="pytest",
            witness_command=cmd_str,
            witness_receipt_hash="",
            witness_reason=f"pytest witness failed to execute: {exc}",
            evidence_files=evidence_files,
        )

    output = (proc.stdout or "") + (proc.stderr or "")
    receipt_hash = _sha256_hex("pytest", cmd_str, str(proc.returncode), output[-4000:])
    if proc.returncode == 0:
        return _WitnessResult(
            receipt_verified=True,
            trust_tier="verified",
            witness_kind="pytest",
            witness_command=cmd_str,
            witness_receipt_hash=receipt_hash,
            witness_reason=f"pytest passed (exit=0): {node_arg}",
            evidence_files=evidence_files,
        )
    return _WitnessResult(
        receipt_verified=False,
        trust_tier="unverified",
        witness_kind="pytest",
        witness_command=cmd_str,
        witness_receipt_hash=receipt_hash,
        witness_reason=f"pytest failed (exit={proc.returncode}): {node_arg}",
        evidence_files=evidence_files,
    )


def _find_target_files(
    target_pattern: str,
    repo_root: Path | None,
    evidence_files: tuple[str, ...],
) -> list[Path]:
    if repo_root is None:
        return []
    root_resolved = repo_root.resolve()
    found: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path) -> None:
        try:
            rp = p.resolve()
            rp.relative_to(root_resolved)
        except (OSError, ValueError):
            return
        if rp.is_file() and rp not in seen and len(found) < _MAX_TARGET_FILES:
            try:
                if rp.stat().st_size <= _MAX_FILE_BYTES:
                    seen.add(rp)
                    found.append(rp)
            except OSError:
                pass

    for ef in evidence_files:
        resolved = _resolve_within_repo(repo_root, ef)
        if resolved is not None:
            _add(resolved)

    if target_pattern and target_pattern not in ("*.py", "**"):
        direct = _resolve_within_repo(repo_root, target_pattern)
        if direct is not None and direct.is_file():
            _add(direct)
        elif any(ch in target_pattern for ch in ("*", "?", "[")):
            try:
                for p in sorted(root_resolved.glob(target_pattern)):
                    _add(p)
                    if len(found) >= _MAX_TARGET_FILES:
                        break
            except (OSError, ValueError):
                pass
    return found


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = [func.attr]
        cur = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
        return ".".join(reversed(parts))
    return ""


def _evaluate_ast_rule(tree: ast.AST, rule: AstInvariantRule) -> tuple[bool, str]:
    """Evaluate ``rule`` against an AST tree.

    Returns ``(matched, detail)`` where ``matched`` means the rule produced a
    concrete deterministic evaluation result (violation found or guard check
    executed).
    """
    tokens = rule.forbidden_nodes or ()
    if rule.kind == "forbid_node":
        hits: list[str] = []
        for node in ast.walk(tree):
            node_name = type(node).__name__
            for tok in tokens:
                if ":" in tok:
                    expected_type, expected_exc = tok.split(":", 1)
                    if node_name == expected_type and isinstance(node, ast.Raise):
                        exc = node.exc
                        exc_name = ""
                        if isinstance(exc, ast.Name):
                            exc_name = exc.id
                        elif isinstance(exc, ast.Call):
                            exc_name = _call_name(exc)
                        if exc_name == expected_exc:
                            hits.append(f"{tok}@L{getattr(node, 'lineno', 0)}")
                elif node_name == tok:
                    hits.append(f"{tok}@L{getattr(node, 'lineno', 0)}")
        return (True, f"matched={len(hits)}" + (f" ({','.join(hits[:5])})" if hits else ""))

    if rule.kind == "forbid_call":
        hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _call_name(node)
                for tok in tokens:
                    if name == tok or name.endswith(f".{tok}"):
                        hits.append(f"{name}@L{getattr(node, 'lineno', 0)}")
        return (True, f"matched={len(hits)}" + (f" ({','.join(hits[:5])})" if hits else ""))

    if rule.kind == "require_guard":
        guard_tokens = [t.lower() for t in tokens if t] or [
            w.lower() for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", rule.description)
        ]
        found_guards = 0
        for node in ast.walk(tree):
            if isinstance(node, (ast.If, ast.Assert)):
                segment = ast.unparse(node) if hasattr(ast, "unparse") else ""
                if not guard_tokens or any(tok in segment.lower() for tok in guard_tokens):
                    found_guards += 1
            elif isinstance(node, ast.Call):
                cname = _call_name(node).lower()
                if guard_tokens and any(tok in cname for tok in guard_tokens):
                    found_guards += 1
        return (True, f"guards_found={found_guards}")

    return (False, "")


def _extract_snippet(raw: Mapping[str, Any]) -> str:
    for key in ("counterexample", "snippet", "code"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _extract_regex_pattern(raw: Mapping[str, Any]) -> str:
    for key in ("pattern", "regex", "forbidden_pattern", "evidence_pattern"):
        val = raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _collect_evidence_files(raw: Mapping[str, Any]) -> tuple[str, ...]:
    files: list[str] = []
    raw_ef = raw.get("evidence_files")
    if isinstance(raw_ef, (list, tuple)):
        for item in raw_ef:
            s = _norm_text(item)
            if s:
                files.append(s)
    fp = _norm_text(raw.get("file_path"))
    if fp and fp not in files:
        files.append(fp)
    return tuple(dict.fromkeys(files))


def _compile_and_verify_witness(
    raw: Mapping[str, Any],
    rule: AstInvariantRule,
    *,
    repo_root: Path | None = None,
) -> _WitnessResult:
    """Compile and execute the strongest honest deterministic witness available."""
    evidence_files = _collect_evidence_files(raw)
    snippet = _extract_snippet(raw)

    # 1. Safe pytest witness (highest fidelity)
    pytest_node, pytest_err = _extract_safe_pytest_target(raw, repo_root)
    if pytest_node:
        assert repo_root is not None
        return _run_pytest_witness(pytest_node, repo_root, evidence_files)
    if pytest_err and (
        raw.get("witness_pytest")
        or raw.get("pytest_node")
        or raw.get("test_path")
        or raw.get("witness_command")
    ):
        return _WitnessResult(
            receipt_verified=False,
            trust_tier="unverified",
            witness_kind="pytest",
            witness_command=_norm_text(raw.get("witness_command")),
            witness_receipt_hash="",
            witness_reason=pytest_err,
            evidence_files=evidence_files,
        )

    # 2. AST witness
    if rule.kind in ("forbid_node", "forbid_call", "require_guard"):
        sources_checked: list[str] = []
        details: list[str] = []
        if snippet:
            try:
                tree = ast.parse(snippet)
            except SyntaxError:
                tree = None
            if tree is not None:
                ok, detail = _evaluate_ast_rule(tree, rule)
                if ok:
                    sources_checked.append("<counterexample>")
                    details.append(detail)
        if not sources_checked:
            for target_file in _find_target_files(rule.target_pattern, repo_root, evidence_files):
                if target_file.suffix != ".py":
                    continue
                try:
                    src = target_file.read_text(encoding="utf-8", errors="replace")
                    tree = ast.parse(src, filename=str(target_file))
                except (OSError, SyntaxError):
                    continue
                ok, detail = _evaluate_ast_rule(tree, rule)
                if ok:
                    rel = (
                        target_file.resolve().relative_to(repo_root.resolve()).as_posix()
                        if repo_root is not None
                        else target_file.name
                    )
                    sources_checked.append(rel)
                    details.append(f"{rel}:{detail}")
        if sources_checked:
            cmd_str = f"ast-witness:{rule.kind}:{rule.target_pattern}"
            receipt_hash = _sha256_hex(
                "ast",
                cmd_str,
                "|".join(rule.forbidden_nodes),
                "|".join(details),
            )
            return _WitnessResult(
                receipt_verified=True,
                trust_tier="verified",
                witness_kind="ast",
                witness_command=cmd_str,
                witness_receipt_hash=receipt_hash,
                witness_reason=f"ast witness evaluated {len(sources_checked)} source(s): {'; '.join(details[:3])}",
                evidence_files=evidence_files,
            )

    # 3. Regex witness
    raw_pat = _extract_regex_pattern(raw)
    if raw_pat:
        try:
            compiled = re.compile(raw_pat, re.MULTILINE)
        except re.error as exc:
            return _WitnessResult(
                receipt_verified=False,
                trust_tier="unverified",
                witness_kind="regex",
                witness_command=f"regex-witness:{rule.target_pattern}:{raw_pat[:80]}",
                witness_receipt_hash="",
                witness_reason=f"invalid regex pattern: {exc}",
                evidence_files=evidence_files,
            )
        checked_targets: list[str] = []
        match_count = 0
        if snippet:
            checked_targets.append("<counterexample>")
            match_count += len(compiled.findall(snippet))
        if not checked_targets:
            for target_file in _find_target_files(rule.target_pattern, repo_root, evidence_files):
                try:
                    content = target_file.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                rel = (
                    target_file.resolve().relative_to(repo_root.resolve()).as_posix()
                    if repo_root is not None
                    else target_file.name
                )
                checked_targets.append(rel)
                match_count += len(compiled.findall(content))
        if checked_targets:
            cmd_str = f"regex-witness:{rule.target_pattern}:{raw_pat[:80]}"
            receipt_hash = _sha256_hex(
                "regex",
                cmd_str,
                "|".join(checked_targets),
                str(match_count),
            )
            return _WitnessResult(
                receipt_verified=True,
                trust_tier="verified",
                witness_kind="regex",
                witness_command=cmd_str,
                witness_receipt_hash=receipt_hash,
                witness_reason=f"regex witness scanned {len(checked_targets)} source(s), matches={match_count}",
                evidence_files=evidence_files,
            )

    # 4. Honest prose-only fallback (NEVER stamp verified)
    return _WitnessResult(
        receipt_verified=False,
        trust_tier="unverified",
        witness_kind="",
        witness_command="",
        witness_receipt_hash="",
        witness_reason=_PROSE_ONLY_REASON,
        evidence_files=evidence_files,
    )


def _merge_witness(existing: ScarRecord, candidate: _WitnessResult) -> _WitnessResult:
    """Preserve a verified witness receipt across deduplication."""
    if existing.receipt_verified and not candidate.receipt_verified:
        return _WitnessResult(
            receipt_verified=True,
            trust_tier="verified",
            witness_kind=existing.witness_kind,
            witness_command=existing.witness_command,
            witness_receipt_hash=existing.witness_receipt_hash,
            witness_reason=existing.witness_reason,
            evidence_files=tuple(dict.fromkeys((*existing.evidence_files, *candidate.evidence_files))),
        )
    if candidate.receipt_verified:
        return _WitnessResult(
            receipt_verified=True,
            trust_tier="verified",
            witness_kind=candidate.witness_kind,
            witness_command=candidate.witness_command,
            witness_receipt_hash=candidate.witness_receipt_hash,
            witness_reason=candidate.witness_reason,
            evidence_files=tuple(dict.fromkeys((*existing.evidence_files, *candidate.evidence_files))),
        )
    return _WitnessResult(
        receipt_verified=False,
        trust_tier="unverified",
        witness_kind=existing.witness_kind or candidate.witness_kind,
        witness_command=existing.witness_command or candidate.witness_command,
        witness_receipt_hash=existing.witness_receipt_hash or candidate.witness_receipt_hash,
        witness_reason=existing.witness_reason or candidate.witness_reason,
        evidence_files=tuple(dict.fromkeys((*existing.evidence_files, *candidate.evidence_files))),
    )


class AstraScarIngestor:
    """Normalizes and deduplicates cross-harness peer-review / Astra findings."""

    def ingest(
        self,
        findings: Sequence[Mapping[str, Any]],
        *,
        strict: bool = True,
        repo_root: Path | str | None = None,
    ) -> ScarIngestionReport:
        """Ingest raw findings into deduplicated scars; fail-closed on missing reason/expiry."""
        root_path = Path(repo_root) if repo_root is not None else None
        by_fp: dict[str, ScarRecord] = {}
        dedup_count = 0
        rejected: list[dict[str, str]] = []

        for idx, raw in enumerate(findings):
            if not isinstance(raw, Mapping):
                msg = f"Finding[{idx}] must be a mapping"
                if strict:
                    raise ScarValidationError(msg)
                rejected.append({"index": str(idx), "error": msg})
                continue

            title = _norm_text(raw.get("title") or raw.get("summary") or raw.get("message"))
            category = _norm_text(raw.get("category") or raw.get("kind")) or "general"
            reason = _norm_text(raw.get("reason"))
            expiry = _norm_text(raw.get("expiry"))
            source = _norm_text(raw.get("source") or raw.get("reviewer")) or "astra"

            missing: list[str] = []
            if not title:
                missing.append("title")
            if not reason:
                missing.append("reason")
            if not expiry:
                missing.append("expiry")

            if missing:
                msg = f"Finding[{idx}] missing mandatory field(s): {', '.join(missing)}"
                if strict:
                    raise ScarValidationError(msg)
                rejected.append({"index": str(idx), "error": msg})
                continue

            severity = _normalize_severity(raw, title)
            rule = _build_invariant_rule(raw, category, title)
            witness = _compile_and_verify_witness(raw, rule, repo_root=root_path)
            fp = _compute_fingerprint(category, title, rule.target_pattern)
            if fp in by_fp:
                existing = by_fp[fp]
                merged_sources = tuple(sorted(set(existing.sources) | {source}))
                merged_w = _merge_witness(existing, witness)
                by_fp[fp] = ScarRecord(
                    scar_id=existing.scar_id,
                    fingerprint=existing.fingerprint,
                    title=existing.title,
                    category=existing.category,
                    reason=existing.reason,
                    expiry=existing.expiry,
                    invariant_rule=existing.invariant_rule,
                    sources=merged_sources,
                    occurrences=existing.occurrences + 1,
                    severity=min(severity, existing.severity),
                    receipt_verified=merged_w.receipt_verified,
                    trust_tier=merged_w.trust_tier,
                    witness_kind=merged_w.witness_kind,
                    witness_command=merged_w.witness_command,
                    witness_receipt_hash=merged_w.witness_receipt_hash,
                    witness_reason=merged_w.witness_reason,
                    evidence_files=merged_w.evidence_files,
                )
                dedup_count += 1
            else:
                scar_id = f"scar-astra-{fp[:12]}"
                by_fp[fp] = ScarRecord(
                    scar_id=scar_id,
                    fingerprint=fp,
                    title=title,
                    category=category,
                    reason=reason,
                    expiry=expiry,
                    invariant_rule=rule,
                    sources=(source,),
                    occurrences=1,
                    severity=severity,
                    receipt_verified=witness.receipt_verified,
                    trust_tier=witness.trust_tier,
                    witness_kind=witness.witness_kind,
                    witness_command=witness.witness_command,
                    witness_receipt_hash=witness.witness_receipt_hash,
                    witness_reason=witness.witness_reason,
                    evidence_files=witness.evidence_files,
                )

        accepted = sorted(by_fp.values(), key=lambda r: (-r.occurrences, r.scar_id))
        verified_count = sum(1 for r in accepted if r.receipt_verified)
        unverified_count = len(accepted) - verified_count
        return ScarIngestionReport(
            accepted=accepted,
            deduplicated_count=dedup_count,
            rejected=rejected,
            verified_count=verified_count,
            unverified_count=unverified_count,
        )


def ingest_astra_scars(
    findings: Sequence[Mapping[str, Any]],
    *,
    strict: bool = True,
    repo_root: Path | str | None = None,
) -> ScarIngestionReport:
    """Convenience entrypoint for ingesting and deduplicating Astra findings."""
    return AstraScarIngestor().ingest(findings, strict=strict, repo_root=repo_root)


def extract_astra_findings_from_markdown(
    text: str,
    *,
    source: str = "astra",
    default_expiry: str = "",
) -> list[dict[str, Any]]:
    """Parse ``[P0]``/``[P1]``/``[P2]`` findings from markdown review text."""
    if not text:
        return []
    expiry = _norm_text(default_expiry) or _default_expiry_iso(90)
    lines = text.splitlines()
    findings: list[dict[str, Any]] = []
    current_lines: list[str] = []
    current_sev = ""
    current_title = ""

    def _flush() -> None:
        if not current_title:
            return
        body = "\n".join(current_lines)
        files = list(dict.fromkeys(m.group(1).replace("\\", "/") for m in _BACKTICK_FILE_RE.finditer(body)))
        code_blocks = [m.group(1).strip() for m in _FENCED_CODE_RE.finditer(body) if m.group(1).strip()]
        entry: dict[str, Any] = {
            "title": current_title,
            "severity": current_sev or "P1",
            "category": f"astra-{ (current_sev or 'P1').lower() }",
            "reason": f"Parsed {current_sev or 'P1'} finding from {source}",
            "expiry": expiry,
            "source": source,
        }
        if files:
            entry["file_path"] = files[0]
            entry["evidence_files"] = files
        if code_blocks:
            entry["counterexample"] = code_blocks[0]
        findings.append(entry)

    for line in lines:
        match = _MD_FINDING_LINE_RE.match(line.strip())
        if match:
            _flush()
            current_sev = match.group(1).upper()
            current_title = _norm_text(match.group(2))
            current_lines = [line]
        elif current_title:
            current_lines.append(line)
    _flush()
    return findings


def _load_jsonl_dicts(path: Path) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    try:
        for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                items.append(obj)
    except OSError:
        return []
    return items


def _load_json_findings(path: Path) -> list[dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        if isinstance(data.get("findings"), list):
            return [item for item in data["findings"] if isinstance(item, dict)]
        return [data]
    return []


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def ingest_astra_scars_from_ops(
    repo_root: Path | str,
    *,
    strict: bool = False,
    persist: bool = True,
) -> ScarIngestionReport:
    """Scan ``.ops`` for Astra/codex findings, verify witnesses, and optionally persist."""
    root = Path(repo_root)
    ops_dir = root / ".ops"
    raw_findings: list[dict[str, Any]] = []
    sources_scanned: list[str] = []
    default_exp = _default_expiry_iso(90)

    def _record_source(path: Path) -> str:
        rel = path.relative_to(root).as_posix()
        sources_scanned.append(rel)
        return rel

    # 1. peer_review_ledger.jsonl
    ledger_path = ops_dir / "peer_review_ledger.jsonl"
    if ledger_path.is_file():
        rel = _record_source(ledger_path)
        for entry in _load_jsonl_dicts(ledger_path):
            provider = _norm_text(entry.get("provider")).lower()
            has_content = bool(entry.get("findings") or entry.get("output") or entry.get("summary"))
            if provider not in ("codex", "astra") and not has_content:
                continue
            nested = entry.get("findings")
            if isinstance(nested, list):
                for item in nested:
                    if isinstance(item, dict):
                        copied = dict(item)
                        copied.setdefault("source", provider or rel)
                        copied.setdefault("reason", f"Peer review finding from {rel}")
                        copied.setdefault("expiry", default_exp)
                        raw_findings.append(copied)
            elif isinstance(entry.get("output"), str):
                raw_findings.extend(
                    extract_astra_findings_from_markdown(
                        entry["output"],
                        source=provider or rel,
                        default_expiry=default_exp,
                    )
                )
            elif entry.get("summary") or entry.get("title"):
                copied = dict(entry)
                copied.setdefault("source", provider or rel)
                copied.setdefault("reason", f"Peer review summary from {rel}")
                copied.setdefault("expiry", default_exp)
                raw_findings.append(copied)

    # 2. astra_findings.jsonl / astra_findings.json / rsi/astra_findings.jsonl
    for rel_sub in ("astra_findings.jsonl", "rsi/astra_findings.jsonl"):
        p = ops_dir / rel_sub
        if p.is_file():
            rel = _record_source(p)
            for item in _load_jsonl_dicts(p):
                copied = dict(item)
                copied.setdefault("source", rel)
                copied.setdefault("reason", f"Astra finding from {rel}")
                copied.setdefault("expiry", default_exp)
                raw_findings.append(copied)

    astra_json = ops_dir / "astra_findings.json"
    if astra_json.is_file():
        rel = _record_source(astra_json)
        for item in _load_json_findings(astra_json):
            copied = dict(item)
            copied.setdefault("source", rel)
            copied.setdefault("reason", f"Astra finding from {rel}")
            copied.setdefault("expiry", default_exp)
            raw_findings.append(copied)

    # 3. astra_reviews/*.md and astra_reviews/*.json
    reviews_dir = ops_dir / "astra_reviews"
    if reviews_dir.is_dir():
        for md_path in sorted(reviews_dir.glob("*.md")):
            rel = _record_source(md_path)
            try:
                text = md_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            raw_findings.extend(
                extract_astra_findings_from_markdown(text, source=rel, default_expiry=default_exp)
            )
        for json_path in sorted(reviews_dir.glob("*.json")):
            rel = _record_source(json_path)
            for item in _load_json_findings(json_path):
                copied = dict(item)
                copied.setdefault("source", rel)
                copied.setdefault("reason", f"Astra review finding from {rel}")
                copied.setdefault("expiry", default_exp)
                raw_findings.append(copied)

    # 4. graveyard.jsonl (entries whose source contains "astra")
    graveyard_path = ops_dir / "graveyard.jsonl"
    if graveyard_path.is_file():
        rel = _record_source(graveyard_path)
        for entry in _load_jsonl_dicts(graveyard_path):
            src = _norm_text(entry.get("source")).lower()
            if "astra" not in src:
                continue
            copied = dict(entry)
            copied.setdefault("source", src or rel)
            copied.setdefault("reason", f"Graveyard Astra entry from {rel}")
            copied.setdefault("expiry", default_exp)
            raw_findings.append(copied)

    report = AstraScarIngestor().ingest(raw_findings, strict=strict, repo_root=root)
    report.sources_scanned = sources_scanned

    if persist and report.accepted:
        snapshot_path = ops_dir / "rsi" / "astra_witness_scars.json"
        _atomic_write_json(snapshot_path, report.to_dict())

    return report
