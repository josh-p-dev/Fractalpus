"""Doctrine Gate: 4-System ARMOR-preserving doctrine enforcement engine.

Delegates path safety to ``fractalpus.smartscripts.agentic.safety``, 5-state
verdicts to ``fractalpus.smartscripts.base.ALIGNMENT_VERDICTS``, and S2
curiosity exploration to ``SmartScriptAgenticEngine.run()``.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intent_archaeology.airgap import verify_public_plan_airgap
from fractalpus.smartscripts.agentic.safety import is_forbidden_path, resolve_safe_path
from fractalpus.smartscripts.base import ALIGNMENT_VERDICTS
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus import config_loader as _config_loader
except ImportError:  # pragma: no cover
    _config_loader = None  # type: ignore[assignment]

MODEL_SLUG_JEV_1_16_0: str = getattr(_config_loader, "MODEL_SLUG_JEV_1_16_0", HOSTED_JEV_MODEL_ID)
S2_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

_DEFAULT_DOCTRINE_RELPATH = Path("docs") / "DOCTRINE.json"
_MAX_READ_FILE_BYTES = 262_144
_MAX_SEARCH_MATCHES = 100
_MAX_LIST_FILES = 250
_MAX_LAYOUT_ENTRIES = 60
_MENTIONED_PATH_RE = re.compile(r"(?<![A-Za-z0-9_./\\-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+)")
_IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import|import\s+([A-Za-z0-9_.]+))", re.MULTILINE)
_ESCALATION_VERDICTS: frozenset[str] = frozenset({"ESCALATE_TO_CURIOUS_S2", "ESCALATE_TO_S2B"})
_VERDICT_CRITERIA: dict[str, str] = {
    "ALIGNED": "Evidence clearly satisfies the doctrine principle.",
    "VIOLATION": "Evidence clearly violates or undermines the doctrine principle.",
    "ESCALATE_TO_CURIOUS_S2": "Evidence is ambiguous or warrants System-2A exploration.",
    "ESCALATE_TO_S2B": "Systemic cross-subsystem gap requiring swarm escalation.",
    "INTELLIGENCE_UNAVAILABLE": "Calibrated intelligence is unavailable.",
}


def _iter_safe_repo_files(root: Path, base: Path, *, max_depth: int | None = None, pattern: str = "*") -> Iterator[tuple[Path, str]]:
    """Yield ``(abs_path, rel_posix)`` inside *root*, skipping ``.git`` and forbidden paths."""
    for cur_root, dir_names, file_names in os.walk(base):
        cur = Path(cur_root)
        rel_dir = cur.relative_to(root)
        if max_depth is not None and len(rel_dir.parts) > max_depth:
            dir_names[:] = []
            continue
        dir_names[:] = [
            d for d in sorted(dir_names)
            if d.lower() != ".git" and d != "__pycache__" and not is_forbidden_path((rel_dir / d).as_posix())
        ]
        for fname in sorted(file_names):
            rel_posix = (rel_dir / fname).as_posix()
            if is_forbidden_path(rel_posix) or "/.git/" in f"/{rel_posix}/":
                continue
            if pattern != "*" and not (fnmatch.fnmatch(fname, pattern) or fnmatch.fnmatch(rel_posix, pattern)):
                continue
            yield cur / fname, rel_posix


def _parse_expiry_epoch_s(raw: Mapping[str, Any]) -> tuple[int, bool]:
    """Extract ``(expires_epoch_s, has_expiry)`` from ISO-8601 or integer fields."""
    raw_epoch = raw.get("expires_epoch_s")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        if raw.get("has_expiry") is False:
            return 0, False
        if int(raw_epoch) > 0 or raw.get("has_expiry") is True:
            return int(raw_epoch), True
    for key in ("expires_utc", "expires_at"):
        val = raw.get(key)
        if val is None:
            continue
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            return int(val), True
        if isinstance(val, str):
            text = val.strip()
            if not text:
                continue
            try:
                return int(text), True
            except ValueError:
                pass
            try:
                iso = text[:-1] + "+00:00" if text.endswith("Z") else text
                dt = datetime.fromisoformat(iso)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.astimezone(timezone.utc).timestamp()), True
            except ValueError:
                continue
    return 0, False


def _normalize_rule_input(raw: Mapping[str, Any], index: int = 0) -> dict[str, Any]:
    """Normalize a doctrine principle mapping into the Blood S0 ``RuleInput`` schema."""
    did = str(raw.get("doctrine_id") or raw.get("id") or f"doctrine-{index + 1}").strip()
    expires_epoch_s, has_expiry = _parse_expiry_epoch_s(raw)
    return {
        "doctrine_id": did,
        "slug": str(raw.get("slug") or "").strip(),
        "title": str(raw.get("title") or did).strip(),
        "status": str(raw.get("status") or "active").strip().lower(),
        "severity": str(raw.get("severity") or "medium").strip(),
        "reason": str(raw.get("reason") or raw.get("generator_reasoning") or "").strip(),
        "expires_epoch_s": expires_epoch_s,
        "has_expiry": has_expiry,
        "constituent_channel": str(raw.get("constituent_channel") or "").strip(),
        "polarity": str(raw.get("polarity") or "").strip().lower(),
        "scope_key": str(raw.get("scope_key") or "").strip(),
    }


def resolve_doctrine_gate_s0_binary(repo_root: Path | str = ".") -> Path | None:
    """Locate the compiled Pure-Blood S0 ``doctrine_gate_s0`` binary if present."""
    env_override = os.environ.get("FRACTALPUS_DOCTRINE_GATE_S0_BIN", "").strip()
    if env_override:
        env_path = Path(env_override)
        if env_path.is_file():
            return env_path

    exe_names = ("doctrine_gate_s0.exe", "doctrine_gate_s0") if sys.platform == "win32" else ("doctrine_gate_s0",)
    roots: list[Path] = []
    for candidate_root in (Path(repo_root).resolve(), Path(__file__).resolve().parents[2]):
        if candidate_root not in roots:
            roots.append(candidate_root)

    rel_dirs = (
        Path("fractalpus-native") / "doctrine_gate_s0",
        Path("fractalpus-native") / "doctrine_gate_s0" / "target",
        Path("fractalpus-native") / "doctrine_gate_s0" / "target" / "release",
        Path("fractalpus-native") / "doctrine_gate_s0" / "target" / "debug",
        Path("fractalpus-native") / "target" / "release",
        Path("fractalpus-native") / "target" / "debug",
    )
    for root in roots:
        for rel_dir in rel_dirs:
            for name in exe_names:
                candidate = root / rel_dir / name
                if candidate.is_file():
                    return candidate

    which_bin = shutil.which("doctrine_gate_s0")
    return Path(which_bin) if which_bin else None


def _evaluate_doctrine_rules_python(rules: Sequence[Mapping[str, Any]], now_epoch_s: int) -> dict[str, Any]:
    """100%-parity pure-Python fallback for ``doctrine_gate_s0 evaluate``."""
    active_rules: list[Mapping[str, Any]] = []
    active_ids: list[str] = []
    expired_ids: list[str] = []
    missing_reason_expiry_ids: list[str] = []
    inactive_ids: list[str] = []
    pruned_rules: list[dict[str, Any]] = []
    contradictions: list[dict[str, Any]] = []

    for rule in rules:
        did = str(rule.get("doctrine_id") or "")
        status = str(rule.get("status") or "").strip().lower()
        if status not in ("active", "candidate"):
            inactive_ids.append(did)
            continue
        has_expiry = bool(rule.get("has_expiry", False))
        expires_epoch_s = int(rule.get("expires_epoch_s", 0))
        if has_expiry and expires_epoch_s <= now_epoch_s:
            expired_ids.append(did)
            pruned_rules.append({"doctrine_id": did, "reason": "expired", "expires_epoch_s": expires_epoch_s})
            continue
        reason = str(rule.get("reason") or "").strip()
        if not reason and not has_expiry:
            missing_reason_expiry_ids.append(did)
            pruned_rules.append({"doctrine_id": did, "reason": "missing_reason_and_expiry", "expires_epoch_s": 0})
            continue
        active_rules.append(rule)
        active_ids.append(did)

    n = len(active_rules)
    for i in range(n):
        a = active_rules[i]
        a_id = str(a.get("doctrine_id") or "")
        a_scope = str(a.get("scope_key") or "")
        a_pol = str(a.get("polarity") or "")
        for j in range(i + 1, n):
            b = active_rules[j]
            b_id = str(b.get("doctrine_id") or "")
            b_scope = str(b.get("scope_key") or "")
            b_pol = str(b.get("polarity") or "")
            if a_id and a_id == b_id:
                contradictions.append({
                    "rule_a": a_id,
                    "rule_b": b_id,
                    "scope_key": a_scope,
                    "reason": "duplicate_doctrine_id",
                })
            elif a_scope.strip() and a_scope == b_scope and (
                (a_pol == "require" and b_pol == "forbid")
                or (a_pol == "forbid" and b_pol == "require")
            ):
                contradictions.append({
                    "rule_a": a_id,
                    "rule_b": b_id,
                    "scope_key": a_scope,
                    "reason": "conflicting_polarity",
                })

    return {
        "ok": True,
        "engine": "python_fallback",
        "total_rules": len(rules),
        "active_count": len(active_ids),
        "expired_count": len(expired_ids),
        "missing_reason_expiry_count": len(missing_reason_expiry_ids),
        "contradiction_count": len(contradictions),
        "active_ids": active_ids,
        "expired_ids": expired_ids,
        "missing_reason_expiry_ids": missing_reason_expiry_ids,
        "inactive_ids": inactive_ids,
        "pruned_rules": pruned_rules,
        "contradictions": contradictions,
    }


def evaluate_doctrine_rules_s0(
    principles: Sequence[Mapping[str, Any]],
    *,
    now_epoch_s: int | None = None,
    repo_root: Path | str = ".",
    force_python_fallback: bool = False,
) -> dict[str, Any]:
    """Evaluate doctrine rules via Pure-Blood S0 ``doctrine_gate_s0`` with 100%-parity Python fallback."""
    now_s = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    normalized = [_normalize_rule_input(p, idx) for idx, p in enumerate(principles)]
    if not force_python_fallback:
        binary = resolve_doctrine_gate_s0_binary(repo_root)
        if binary is not None:
            payload = json.dumps({"now_epoch_s": now_s, "rules": normalized}, ensure_ascii=False)
            try:
                proc = subprocess.run(
                    [str(binary), "evaluate"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=5,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and data.get("ok") is True:
                        return data
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass
    return _evaluate_doctrine_rules_python(normalized, now_s)


def _normalize_principle(raw: Mapping[str, Any], fallback_id: str) -> dict[str, Any]:
    did = str(raw.get("doctrine_id") or raw.get("id") or fallback_id).strip()
    flat = raw.get("known_flattening_modes")
    modes = [flat] if isinstance(flat, str) and flat.strip() else (
        [str(x) for x in flat if str(x).strip()] if isinstance(flat, Sequence) and not isinstance(flat, str) else []
    )
    out: dict[str, Any] = {
        "doctrine_id": did,
        "title": str(raw.get("title") or did).strip(),
        "summary": str(raw.get("summary") or raw.get("statement") or "").strip(),
        "audit_question": str(raw.get("audit_question") or raw.get("question") or raw.get("summary") or raw.get("title") or did).strip(),
        "rubric": raw.get("rubric") if raw.get("rubric") is not None else "",
        "severity": str(raw.get("severity") or "medium").strip(),
        "status": str(raw.get("status") or "").strip().lower(),
        "generator_reasoning": str(raw.get("generator_reasoning") or "").strip(),
        "known_flattening_modes": modes,
        "constituent_channel": str(raw.get("constituent_channel") or "").strip(),
    }
    for opt_key in ("slug", "reason", "expires_utc", "expires_at", "expires_epoch_s", "has_expiry", "polarity", "scope_key"):
        if opt_key in raw and raw[opt_key] is not None:
            out[opt_key] = raw[opt_key]
    return out


def _extract_raw_doctrine_items(data: Any) -> list[tuple[str, Mapping[str, Any]]]:
    if isinstance(data, list):
        return [(f"doctrine-{i + 1}", item) for i, item in enumerate(data) if isinstance(item, Mapping)]
    if isinstance(data, Mapping):
        for key in ("principles", "doctrines", "items"):
            c = data.get(key)
            if isinstance(c, list):
                return [(f"doctrine-{i + 1}", item) for i, item in enumerate(c) if isinstance(item, Mapping)]
            if isinstance(c, Mapping):
                return [(str(k), v) for k, v in c.items() if isinstance(v, Mapping)]
    return []


def load_active_doctrine(repo_root: Path | str = ".", doctrine_path: Path | str | None = None) -> dict[str, Any]:
    """Load active doctrine principles dynamically from ``docs/DOCTRINE.json``."""
    root = Path(repo_root).resolve()
    target = Path(doctrine_path) if doctrine_path is not None else (root / _DEFAULT_DOCTRINE_RELPATH)
    target = target if target.is_absolute() else (root / target)
    missing = lambda msg: {"status": "doctrine_missing", "path": target.as_posix(), "principles": [], "total_count": 0, "active_count": 0, "error": msg}
    raw_data: Any = None
    try:
        from fractalpus.doctrine.loader import load_doctrine as _ext_loader  # type: ignore[import-not-found]
    except ImportError:
        _ext_loader = None
    if _ext_loader is not None:
        try:
            raw_data = _ext_loader(root, target)
        except TypeError:
            try:
                raw_data = _ext_loader(target)
            except FileNotFoundError:
                return missing(f"Doctrine registry not found: {target.as_posix()}")
        except FileNotFoundError:
            return missing(f"Doctrine registry not found: {target.as_posix()}")
    if raw_data is None:
        if not target.is_file():
            return missing(f"Doctrine registry not found: {target.as_posix()}")
        try:
            raw_data = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return missing(f"Failed to read doctrine registry: {exc}")
    raw_items = _extract_raw_doctrine_items(raw_data)
    active = [p for fid, item in raw_items if (p := _normalize_principle(item, fid))["status"] == "active"]
    s0_receipt = evaluate_doctrine_rules_s0(active, repo_root=root)
    expired_set = set(s0_receipt.get("expired_ids") or ())
    kept = [p for p in active if p["doctrine_id"] not in expired_set]
    return {
        "status": "ok",
        "path": target.as_posix(),
        "principles": kept,
        "total_count": len(raw_items),
        "active_count": len(kept),
        "error": None,
        "s0_gate_receipt": s0_receipt,
    }


def _normalize_verdict(raw_verdict: Any) -> str:
    """Normalize a raw verdict string onto canonical ``ALIGNMENT_VERDICTS``."""
    text = str(raw_verdict or "").strip().upper()
    if text in ALIGNMENT_VERDICTS:
        return text
    if text == "ESCALATE":
        return "ESCALATE_TO_CURIOUS_S2"
    if text in {"PASS", "OK", "YES", "TRUE", "COMPLIANT"}:
        return "ALIGNED"
    if text in {"FAIL", "NO", "FALSE", "NON_COMPLIANT", "VIOLATED"}:
        return "VIOLATION"
    return "ESCALATE_TO_CURIOUS_S2"


def _has_live_jev_credentials() -> bool:
    return any(os.environ.get(k, "").strip() for k in ("TYPESAFE_API_KEY", "JEV_API_KEY", "SYSTEMONE_API_KEY"))


def _try_import_ask_s1_pack() -> Callable[..., Any] | None:
    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack  # type: ignore[attr-defined]
        return ask_s1_pack
    except (ImportError, AttributeError):
        return None


def _try_import_agentic_engine() -> Any:
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine  # type: ignore[import-not-found]
        return SmartScriptAgenticEngine
    except ImportError:
        return None


def _extract_s1_choice(raw_answer: Any, question_id: str = "doctrine_verdict") -> tuple[str, float, str]:
    node: Any = raw_answer
    if isinstance(raw_answer, Mapping):
        c = raw_answer["answers"] if question_id not in raw_answer and isinstance(raw_answer.get("answers"), Mapping) else raw_answer
        node = c.get(question_id, c)
    if not isinstance(node, Mapping):
        return _normalize_verdict(node), 0.5, ""
    raw_v = next((node[k] for k in ("choice", "answer", "verdict", "label", "decision") if node.get(k) is not None and str(node.get(k)).strip()), None)
    probs = node.get("probabilities")
    numeric = [(str(k), float(v)) for k, v in probs.items() if isinstance(v, (int, float)) and not isinstance(v, bool)] if isinstance(probs, Mapping) else []
    best_k, max_p = max(numeric, key=lambda it: it[1]) if numeric else (None, None)
    conf = next((float(node[k]) for k in ("confidence", "probability", "p") if isinstance(node.get(k), (int, float)) and not isinstance(node.get(k), bool)), max_p if max_p is not None else 0.5)
    return _normalize_verdict(raw_v if raw_v is not None else best_k), max(0.0, min(1.0, conf)), str(node.get("rationale") or node.get("reason") or "").strip()


def _extract_real_call_id(raw: Any) -> str:
    if isinstance(raw, Mapping):
        return next((str(raw[k]).strip() for k in ("jev_call_id", "call_id", "id") if raw.get(k) and str(raw[k]).strip()), "")
    if raw is None:
        return ""
    found = next((str(getattr(raw, a)).strip() for a in ("call_id", "jev_call_id") if getattr(raw, a, None) and str(getattr(raw, a)).strip()), "")
    nested = getattr(raw, "raw_decision", None)
    return found or (_extract_real_call_id(nested) if nested is not None and nested is not raw else "")


def _invoke_jev_s1(*, jev_client: Any, audit_question: str, evidence_summary: str, principle: Mapping[str, Any] | None = None, live: bool = True) -> dict[str, Any] | None:
    p_dict = dict(principle or {})
    payload = {"audit_question": audit_question, "evidence_summary": evidence_summary, "question": audit_question, "evidence": evidence_summary, "principle": p_dict, "model": MODEL_SLUG_JEV_1_16_0}
    raw: Any = None
    if jev_client is not None:
        if callable(jev_client):
            try:
                raw = jev_client(audit_question=audit_question, evidence_summary=evidence_summary, principle=p_dict)
            except TypeError:
                try:
                    raw = jev_client(payload)
                except TypeError:
                    raw = jev_client(audit_question, evidence_summary)
        else:
            m = next((getattr(jev_client, n) for n in ("judge", "ask_s1_pack", "evaluate") if hasattr(jev_client, n)), None)
            raw = m(payload) if m is not None else None
    elif live and _has_live_jev_credentials():
        ask_s1_pack = _try_import_ask_s1_pack()
        if ask_s1_pack is None:
            return None
        s1_q = [{"id": "doctrine_verdict", "type": "choice", "instructions": audit_question, "criteria": {v: _VERDICT_CRITERIA[v] for v in ALIGNMENT_VERDICTS}}]
        raw = ask_s1_pack(state={"audit_question": audit_question, "evidence_summary": evidence_summary, "principle": p_dict}, questions=s1_q, model=MODEL_SLUG_JEV_1_16_0, caller_scope="fractalpus.doctrine.gate")
    if raw is None:
        return None
    if not isinstance(raw, Mapping) and hasattr(raw, "answer") and hasattr(raw, "status"):
        answer = getattr(raw, "answer", None)
        if str(getattr(raw, "status", "") or "").strip().lower() != "ok" and answer is None:
            return None
        verdict, conf, rationale = _extract_s1_choice(answer)
        return {"verdict": verdict, "confidence": conf, "jev_call_id": _extract_real_call_id(raw) or f"jev-{uuid.uuid4().hex[:12]}", "rationale": rationale}
    call_id = _extract_real_call_id(raw) or f"jev-{uuid.uuid4().hex[:12]}"
    if not isinstance(raw, Mapping):
        return {"verdict": _normalize_verdict(raw), "confidence": 0.5, "jev_call_id": call_id}
    try:
        conf = float(raw.get("confidence", 0.5))
    except (TypeError, ValueError):
        conf = 0.5
    return {"verdict": _normalize_verdict(raw.get("verdict") or raw.get("choice") or raw.get("label") or raw.get("decision")), "confidence": max(0.0, min(1.0, conf)), "jev_call_id": call_id, "rationale": str(raw.get("rationale") or raw.get("reason") or "").strip()}


class DoctrineExplorationTools:
    """Repo-jailed System-0 tools reusing ``smartscripts.agentic.safety``."""

    def __init__(self, repo_root: Path | str, *, jev_client: Any = None, jev_call_ids: list[str] | None = None, live: bool = True) -> None:
        self.repo_root: Path = Path(repo_root).resolve()
        self.jev_client, self.live = jev_client, live
        self.tool_calls_count = 0
        self.files_inspected: list[str] = []
        self.call_log: list[dict[str, Any]] = []
        self.jev_call_ids: list[str] = list(jev_call_ids) if jev_call_ids is not None else []

    def _record(self, tool: str, args: Mapping[str, Any], res: dict[str, Any]) -> dict[str, Any]:
        self.tool_calls_count += 1
        self.call_log.append({"tool": tool, "args": dict(args), "ok": bool(res.get("ok", True)), "blocked": bool(res.get("blocked", False))})
        return res

    def _record_file_inspected(self, rel_posix: str) -> None:
        if rel_posix not in self.files_inspected:
            self.files_inspected.append(rel_posix)

    def read_file(self, path: str, start_line: int = 1, end_line: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"path": path, "start_line": start_line, "end_line": end_line}
        try:
            resolved, rel_posix = resolve_safe_path(self.repo_root, str(path or "."))
        except (ValueError, PermissionError) as exc:
            return self._record("read_file", args, {"ok": False, "blocked": True, "path": path, "error": str(exc)})
        if not resolved.is_file():
            return self._record("read_file", args, {"ok": False, "blocked": False, "path": rel_posix, "error": "File not found"})
        try:
            raw_bytes = resolved.read_bytes()
        except OSError as exc:
            return self._record("read_file", args, {"ok": False, "blocked": False, "path": rel_posix, "error": str(exc)})
        lines = raw_bytes[:_MAX_READ_FILE_BYTES].decode("utf-8", errors="replace").splitlines()
        s_idx = max(0, int(start_line) - 1)
        e_idx = len(lines) if end_line is None else min(len(lines), max(s_idx, int(end_line)))
        self._record_file_inspected(rel_posix)
        return self._record("read_file", args, {"ok": True, "blocked": False, "path": rel_posix, "start_line": s_idx + 1, "end_line": e_idx, "total_lines": len(lines), "truncated": len(raw_bytes) > _MAX_READ_FILE_BYTES, "content": "\n".join(lines[s_idx:e_idx])})

    def search_code(self, query: str, glob: str = "*") -> dict[str, Any]:
        args: dict[str, Any] = {"query": query, "glob": glob}
        needle, pattern = str(query or ""), str(glob or "*")
        if not needle:
            return self._record("search_code", args, {"ok": False, "blocked": False, "matches": [], "error": "Empty search query"})
        if ".." in pattern.replace("\\", "/").split("/") or Path(pattern).is_absolute():
            return self._record("search_code", args, {"ok": False, "blocked": True, "matches": [], "error": f"Blocked glob: {pattern}"})
        nl, matches, truncated = needle.lower(), [], False
        for abs_p, rel_posix in _iter_safe_repo_files(self.repo_root, self.repo_root, pattern=pattern):
            try:
                resolved = abs_p.resolve()
                if is_forbidden_path(resolved.relative_to(self.repo_root).as_posix()) or resolved.stat().st_size > _MAX_READ_FILE_BYTES:
                    continue
                text = resolved.read_text(encoding="utf-8", errors="ignore")
            except (OSError, ValueError):
                continue
            for ln, line in enumerate(text.splitlines(), start=1):
                if nl in line.lower():
                    matches.append({"path": rel_posix, "line": ln, "snippet": line[:240]})
                    if len(matches) >= _MAX_SEARCH_MATCHES:
                        truncated = True
                        break
            if truncated:
                break
        return self._record("search_code", args, {"ok": True, "blocked": False, "query": query, "glob": pattern, "matches": matches, "truncated": truncated})

    def list_files(self, path: str = ".", pattern: str = "*") -> dict[str, Any]:
        args: dict[str, Any] = {"path": path, "pattern": pattern}
        try:
            resolved_dir, rel_base = resolve_safe_path(self.repo_root, str(path or "."))
        except (ValueError, PermissionError) as exc:
            return self._record("list_files", args, {"ok": False, "blocked": True, "path": path, "files": [], "error": str(exc)})
        if not resolved_dir.is_dir():
            return self._record("list_files", args, {"ok": False, "blocked": False, "path": rel_base, "files": [], "error": "Directory not found"})
        files = [rel for _, rel in _iter_safe_repo_files(self.repo_root, resolved_dir, pattern=str(pattern or "*"))]
        return self._record("list_files", args, {"ok": True, "blocked": False, "path": rel_base, "pattern": str(pattern or "*"), "files": files[:_MAX_LIST_FILES], "truncated": len(files) > _MAX_LIST_FILES})

    def git_log(self, path: str = ".", limit: int = 10) -> dict[str, Any]:
        args: dict[str, Any] = {"path": path, "limit": limit}
        try:
            _, rel_posix = resolve_safe_path(self.repo_root, str(path or "."))
        except (ValueError, PermissionError) as exc:
            return self._record("git_log", args, {"ok": False, "blocked": True, "path": path, "entries": [], "error": str(exc)})
        rel_arg = rel_posix or "."
        try:
            proc = subprocess.run(["git", "log", f"-n{max(1, min(100, int(limit)))}", "--oneline", "--", rel_arg], cwd=str(self.repo_root), capture_output=True, text=True, timeout=10, check=False, **windows_silent_subprocess_kwargs())
            res = {"ok": proc.returncode == 0, "blocked": False, "path": rel_arg, "entries": [ln for ln in proc.stdout.splitlines() if ln.strip()], "error": proc.stderr.strip() if proc.returncode != 0 else None}
        except (OSError, subprocess.SubprocessError) as exc:
            res = {"ok": False, "blocked": False, "path": rel_arg, "entries": [], "error": str(exc)}
        return self._record("git_log", args, res)

    def query_jev_s1(self, audit_question: str, evidence_summary: str) -> dict[str, Any]:
        args = {"audit_question": audit_question, "evidence_summary": evidence_summary}
        out = _invoke_jev_s1(jev_client=self.jev_client, audit_question=audit_question, evidence_summary=evidence_summary, live=self.live)
        if out is None:
            return self._record("query_jev_s1", args, {"ok": False, "blocked": False, "verdict": "INTELLIGENCE_UNAVAILABLE", "confidence": 0.0, "jev_call_id": None, "error": "intelligence_unavailable"})
        if out["jev_call_id"] and out["jev_call_id"] not in self.jev_call_ids:
            self.jev_call_ids.append(out["jev_call_id"])
        return self._record("query_jev_s1", args, {"ok": True, "blocked": False, "verdict": out["verdict"], "confidence": out["confidence"], "jev_call_id": out["jev_call_id"], "rationale": out.get("rationale", "")})

    def execute_tool(self, name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        p, t = dict(args or {}), str(name or "").strip()
        if t == "read_file":
            return self.read_file(str(p.get("path", ".")), int(p.get("start_line", 1)), int(p["end_line"]) if p.get("end_line") is not None else None)
        if t == "search_code":
            return self.search_code(str(p.get("query", "")), str(p.get("glob", "*")))
        if t == "list_files":
            return self.list_files(str(p.get("path", ".")), str(p.get("pattern", "*")))
        if t == "git_log":
            return self.git_log(str(p.get("path", ".")), int(p.get("limit", 10)))
        if t == "query_jev_s1":
            return self.query_jev_s1(str(p.get("audit_question", "")), str(p.get("evidence_summary", "")))
        return self._record(t or "unknown", p, {"ok": False, "blocked": True, "error": f"Unknown tool: {t}"})

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        return [
            {"name": "read_file", "args": {"path": "str", "start_line": "int=1", "end_line": "int|None"}},
            {"name": "search_code", "args": {"query": "str", "glob": "str='*'"}},
            {"name": "list_files", "args": {"path": "str='.'", "pattern": "str='*'"}},
            {"name": "git_log", "args": {"path": "str='.'", "limit": "int=10"}},
            {"name": "query_jev_s1", "args": {"audit_question": "str", "evidence_summary": "str"}},
        ]


def _recent_git_log(root: Path, limit: int = 10) -> list[str]:
    try:
        proc = subprocess.run(["git", "log", f"-n{limit}", "--oneline"], cwd=str(root), capture_output=True, text=True, timeout=10, check=False, **windows_silent_subprocess_kwargs())
        return [ln for ln in proc.stdout.splitlines() if ln.strip()] if proc.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        return []


def assemble_architectural_context(repo_root: Path | str, subject_text: str, subject_kind: str, active_principles: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Assemble exact System-0 architectural context for S1/S2 evaluation."""
    root = Path(repo_root).resolve()
    mentioned = list(dict.fromkeys(m.group(1).replace("\\", "/") for m in _MENTIONED_PATH_RE.finditer(subject_text or "")))[:20]
    siblings: dict[str, list[str]] = {}
    imports: dict[str, list[str]] = {}
    for rel in mentioned:
        try:
            resolved, rel_posix = resolve_safe_path(root, rel)
        except (ValueError, PermissionError):
            continue
        if resolved.parent.is_dir():
            sibs = [p.name for p in sorted(resolved.parent.iterdir()) if p.is_file() and p.name != resolved.name and not is_forbidden_path((Path(rel_posix).parent / p.name).as_posix())][:15]
            if sibs:
                siblings[rel_posix] = sibs
        if resolved.is_file():
            try:
                text = resolved.read_text(encoding="utf-8", errors="ignore")[:65_536]
                imps = sorted({(m.group(1) or m.group(2)).strip() for m in _IMPORT_RE.finditer(text) if (m.group(1) or m.group(2))})[:20]
                if imps:
                    imports[rel_posix] = imps
            except OSError:
                pass
    layout = [rel for _, rel in _iter_safe_repo_files(root, root, max_depth=2)][:_MAX_LAYOUT_ENTRIES] if root.is_dir() else []
    keys = ("doctrine_id", "title", "summary", "audit_question", "severity", "generator_reasoning", "known_flattening_modes", "constituent_channel")
    return {
        "repo_root": root.name, "subject_kind": subject_kind, "mentioned_paths": mentioned, "repo_layout_sample": layout,
        "sibling_modules": siblings, "callee_import_clues": imports, "recent_git_log": _recent_git_log(root),
        "active_doctrine_summaries": [{k: (list(p.get(k) or []) if k == "known_flattening_modes" else p.get(k, "medium" if k == "severity" else "")) for k in keys} for p in active_principles],
    }


def _run_injected_s2_loop(*, s2_client: Any, principle: Mapping[str, Any], subject_text: str, subject_kind: str, context: Mapping[str, Any], tools: DoctrineExplorationTools, max_exploration_turns: int) -> dict[str, Any]:
    """Minimal multi-turn tool loop for an explicitly injected ``s2_client``."""
    schemas = tools.tool_schemas()
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "System-2A Doctrine Explorer. Return tool_calls JSON or final critique JSON."},
        {"role": "user", "content": json.dumps({"subject_kind": subject_kind, "subject_text": subject_text, "principle": dict(principle), "architectural_context": dict(context), "available_tools": schemas})},
    ]
    turns, critique, escalate, used_model = 0, "", False, None
    for _ in range(max(1, int(max_exploration_turns))):
        m = next((getattr(s2_client, n) for n in ("explore", "complete", "chat") if hasattr(s2_client, n)), None)
        if m is not None:
            raw = m(messages=messages, tools=schemas, context=dict(context), principle=dict(principle))
        elif callable(s2_client):
            try:
                raw = s2_client(messages=messages, tools=schemas, context=dict(context), principle=dict(principle))
            except TypeError:
                raw = s2_client(messages)
        else:
            break
        if raw is None:
            break
        resp = dict(raw) if isinstance(raw, Mapping) else {"critique": str(raw), "final": True}
        turns += 1
        used_model = str(resp.get("model") or S2_MODEL)
        tcs = resp.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            messages.append({"role": "assistant", "content": json.dumps(resp)})
            results = [{"tool": str(tc.get("name") or tc.get("tool") or ""), "result": tools.execute_tool(str(tc.get("name") or tc.get("tool") or ""), tc.get("args") or tc.get("arguments") or {})} for tc in tcs if isinstance(tc, Mapping)]
            messages.append({"role": "tool", "content": json.dumps(results)})
            if not resp.get("final"):
                continue
        critique = str(resp.get("critique") or resp.get("summary") or resp.get("message") or "").strip()
        escalate = bool(resp.get("escalate_to_swarm", False))
        break
    return {"critique": critique, "escalate_to_swarm": escalate, "turns": turns, "openrouter_model": used_model}


def _run_explorer(*, explorer: Any, s2_client: Any, repo_root: Path, principle: Mapping[str, Any], subject_text: str, subject_kind: str, context: Mapping[str, Any], tools: DoctrineExplorationTools, max_exploration_turns: int) -> dict[str, Any]:
    """Dispatch exploration to injected *explorer*, *s2_client*, or ``SmartScriptAgenticEngine``."""
    if explorer is not None:
        fn = explorer.explore if hasattr(explorer, "explore") else (explorer if callable(explorer) else None)
        if fn is None:
            return {"critique": "", "escalate_to_swarm": False, "turns": 0, "openrouter_model": None}
        out = fn(principle=dict(principle), subject_text=subject_text, subject_kind=subject_kind, context=dict(context), tools=tools, max_exploration_turns=max_exploration_turns)
        return dict(out) if isinstance(out, Mapping) else {"critique": str(out), "turns": 1}
    if s2_client is not None:
        return _run_injected_s2_loop(s2_client=s2_client, principle=principle, subject_text=subject_text, subject_kind=subject_kind, context=context, tools=tools, max_exploration_turns=max_exploration_turns)
    engine_cls = _try_import_agentic_engine()
    if engine_cls is None:
        return {"critique": "", "escalate_to_swarm": False, "turns": 0, "openrouter_model": None}
    engine = engine_cls(repo_root=repo_root, model=S2_MODEL, max_turns=max(1, int(max_exploration_turns)))
    goal = (
        f"Evaluate doctrine '{principle.get('doctrine_id', '')}' ({principle.get('title', '')}) against the {subject_kind}.\n"
        f"Audit question: {principle.get('audit_question', '')}\nGenerator reasoning: {principle.get('generator_reasoning', '')}\n"
        f"Known flattening modes: {principle.get('known_flattening_modes', [])}\nSubject:\n{subject_text}"
    )
    rec = engine.run(goal=goal, context=dict(context))
    st = str(getattr(rec, "status", "") or "").strip().lower()
    if st not in {"ok", "escalated"}:
        return {"critique": "", "escalate_to_swarm": False, "turns": int(getattr(rec, "turns", 0) or 0), "openrouter_model": None}
    for t_name in list(getattr(rec, "tools_invoked", None) or []):
        tools._record(str(t_name), {}, {"ok": True, "blocked": False})
    for f_path in list(getattr(rec, "files_explored", None) or []):
        tools._record_file_inspected(str(f_path).replace("\\", "/"))
    for cid in list(getattr(rec, "jev_call_ids", None) or []):
        if cid and cid not in tools.jev_call_ids:
            tools.jev_call_ids.append(str(cid))
    return {"critique": str(getattr(rec, "answer", "") or "").strip(), "escalate_to_swarm": st == "escalated", "turns": int(getattr(rec, "turns", 0) or 0), "openrouter_model": str(getattr(rec, "served_model", "") or S2_MODEL)}


def _build_receipt(*, status: str, doctrine_count: int, jev_call_ids: list[str], openrouter_model: str | None, verdicts: list[dict[str, Any]], tools: DoctrineExplorationTools, turns: int, escalate_to_swarm: bool) -> dict[str, Any]:
    airgap_ok = bool(verify_public_plan_airgap({"critiques": [v.get("critique", "") for v in verdicts if v.get("critique")]}).ok)
    if not airgap_ok:
        for v in verdicts:
            if v.get("critique"):
                v["critique"] = "[REDACTED_BY_AIRGAP_GATE]"
    return {
        "status": status, "doctrine_count": doctrine_count, "s1_model": MODEL_SLUG_JEV_1_16_0, "s2_model": S2_MODEL,
        "jev_call_ids": list(jev_call_ids), "openrouter_model": openrouter_model, "airgap_ok": airgap_ok, "escalate_to_swarm": bool(escalate_to_swarm),
        "exploration_trace": {"tool_calls_count": tools.tool_calls_count, "files_inspected": list(tools.files_inspected), "turns": turns},
        "tool_calls_count": tools.tool_calls_count, "files_inspected": list(tools.files_inspected),
        "verdicts": verdicts, "violations": [v for v in verdicts if v["verdict"] == "VIOLATION"],
        "escalations": [v for v in verdicts if v["verdict"] in _ESCALATION_VERDICTS],
    }


def evaluate_plan_or_diff_against_doctrine(subject_text: str, *, repo_root: Path | str = ".", doctrine_path: Path | str | None = None, live: bool = True, subject_kind: str = "plan", jev_client: Any = None, s2_client: Any = None, explorer: Any = None, max_exploration_turns: int = 8) -> dict[str, Any]:
    """Evaluate a plan or diff against active doctrine principles."""
    root = Path(repo_root).resolve()
    tools = DoctrineExplorationTools(root, jev_client=jev_client, live=live)
    info = load_active_doctrine(root, doctrine_path=doctrine_path)
    if info["status"] != "ok":
        return _build_receipt(status="doctrine_missing", doctrine_count=0, jev_call_ids=tools.jev_call_ids, openrouter_model=None, verdicts=[], tools=tools, turns=0, escalate_to_swarm=False)
    principles: list[dict[str, Any]] = info["principles"]
    if jev_client is None and (not live or not _has_live_jev_credentials()):
        return _build_receipt(status="intelligence_unavailable", doctrine_count=len(principles), jev_call_ids=tools.jev_call_ids, openrouter_model=None, verdicts=[], tools=tools, turns=0, escalate_to_swarm=False)
    ctx = assemble_architectural_context(root, subject_text, subject_kind, principles)
    verdicts: list[dict[str, Any]] = []
    total_turns, openrouter_model, any_escalate = 0, None, False
    for p in principles:
        ev = json.dumps({"subject_kind": subject_kind, "subject_text": subject_text, "doctrine_id": p["doctrine_id"], "constituent_channel": p.get("constituent_channel", ""), "generator_reasoning": p.get("generator_reasoning", ""), "known_flattening_modes": p.get("known_flattening_modes", []), "mentioned_paths": ctx.get("mentioned_paths", [])})
        s1 = _invoke_jev_s1(jev_client=jev_client, audit_question=p["audit_question"], evidence_summary=ev, principle=p, live=live)
        if s1 is None or s1["verdict"] == "INTELLIGENCE_UNAVAILABLE":
            return _build_receipt(status="intelligence_unavailable", doctrine_count=len(principles), jev_call_ids=tools.jev_call_ids, openrouter_model=None, verdicts=verdicts, tools=tools, turns=total_turns, escalate_to_swarm=False)
        if s1["jev_call_id"] and s1["jev_call_id"] not in tools.jev_call_ids:
            tools.jev_call_ids.append(s1["jev_call_id"])
        vl, critique, p_esc = s1["verdict"], str(s1.get("rationale") or ""), s1["verdict"] == "ESCALATE_TO_S2B"
        if vl == "VIOLATION" or vl in _ESCALATION_VERDICTS:
            s2 = _run_explorer(explorer=explorer, s2_client=s2_client, repo_root=root, principle=p, subject_text=subject_text, subject_kind=subject_kind, context=ctx, tools=tools, max_exploration_turns=max_exploration_turns)
            t = int(s2.get("turns", 0))
            total_turns += t
            openrouter_model = str(s2["openrouter_model"]) if s2.get("openrouter_model") else (S2_MODEL if t > 0 and openrouter_model is None else openrouter_model)
            critique = str(s2["critique"]) if s2.get("critique") else critique
            p_esc = p_esc or bool(s2.get("escalate_to_swarm", False))
        any_escalate = any_escalate or p_esc
        verdicts.append({"doctrine_id": p["doctrine_id"], "verdict": vl, "confidence": s1["confidence"], "jev_call_id": s1["jev_call_id"], "critique": critique, "escalate_to_swarm": p_esc, "constituent_channel": p.get("constituent_channel", "")})
    return _build_receipt(status="violations_found" if any(v["verdict"] == "VIOLATION" for v in verdicts) else "ok", doctrine_count=len(principles), jev_call_ids=tools.jev_call_ids, openrouter_model=openrouter_model, verdicts=verdicts, tools=tools, turns=total_turns, escalate_to_swarm=any_escalate)


def audit_repo_against_doctrine(repo_root: Path | str = ".", *, doctrine_path: Path | str | None = None, live: bool = True, jev_client: Any = None, s2_client: Any = None, explorer: Any = None, max_exploration_turns: int = 8) -> dict[str, Any]:
    """Audit the repository as a whole against active doctrine principles."""
    root = Path(repo_root).resolve()
    layout = [rel for _, rel in _iter_safe_repo_files(root, root, max_depth=2)][:_MAX_LAYOUT_ENTRIES] if root.is_dir() else []
    subject = json.dumps({"audit_scope": "full_repo", "repo_name": root.name, "layout_sample": layout, "recent_git_log": _recent_git_log(root)})
    receipt = evaluate_plan_or_diff_against_doctrine(subject, repo_root=root, doctrine_path=doctrine_path, live=live, subject_kind="repo_audit", jev_client=jev_client, s2_client=s2_client, explorer=explorer, max_exploration_turns=max_exploration_turns)
    if receipt["status"] == "ok" and receipt["openrouter_model"] is None and (s2_client is not None or explorer is not None):
        principles: list[dict[str, Any]] = load_active_doctrine(root, doctrine_path=doctrine_path).get("principles", [])
        if principles:
            tools = DoctrineExplorationTools(root, jev_client=jev_client, jev_call_ids=receipt["jev_call_ids"], live=live)
            s2 = _run_explorer(explorer=explorer, s2_client=s2_client, repo_root=root, principle=principles[0], subject_text=subject, subject_kind="repo_audit", context=assemble_architectural_context(root, subject, "repo_audit", principles), tools=tools, max_exploration_turns=max_exploration_turns)
            turns = int(s2.get("turns", 0))
            if turns > 0:
                esc, crit = bool(s2.get("escalate_to_swarm", False)), str(s2.get("critique") or "").strip()
                if crit and receipt["verdicts"]:
                    receipt["verdicts"][0].update({"critique": crit, "escalate_to_swarm": esc})
                return _build_receipt(status=receipt["status"], doctrine_count=receipt["doctrine_count"], jev_call_ids=tools.jev_call_ids, openrouter_model=str(s2.get("openrouter_model") or S2_MODEL), verdicts=receipt["verdicts"], tools=tools, turns=turns, escalate_to_swarm=esc or receipt["escalate_to_swarm"])
    return receipt


__all__ = [
    "ALIGNMENT_VERDICTS",
    "MODEL_SLUG_JEV_1_16_0",
    "S2_MODEL",
    "DoctrineExplorationTools",
    "assemble_architectural_context",
    "audit_repo_against_doctrine",
    "evaluate_doctrine_rules_s0",
    "evaluate_plan_or_diff_against_doctrine",
    "load_active_doctrine",
    "resolve_doctrine_gate_s0_binary",
]
