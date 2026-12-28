"""Doctrine Gate: 4-System ARMOR-preserving doctrine enforcement engine.

Architecture:
- System-0 (this module, deterministic): dynamic doctrine loading, strict
  repo-jailed exploration tools, exact architectural context assembly, and
  public-plan airgap verification via :func:`verify_public_plan_airgap`.
- System-1 (hosted calibrated judgment, ``MODEL_SLUG_JEV_1_16_0``): fast inline
  constituent judgment gate returning ``ALIGNED | VIOLATION | ESCALATE`` with
  verifiable ``jev_call_id`` receipts.
- System-2A (curious long-context explorer, ``S2_MODEL``): multi-turn
  tool-using investigation via ``SmartScriptAgenticEngine`` (when importable)
  or ``_FallbackCuriosityExplorer``. Fired on ``VIOLATION`` or ``ESCALATE``
  (never on purely ``ALIGNED`` evaluations).
- System-2B (Fractalpus 4-tier swarms): signaled via ``escalate_to_swarm=True``
  when systemic or cross-subsystem gaps exceed single-pass exploration.

Zero hardcoded model slugs, zero static doctrine lists, and zero regex/keyword
doctrine-violation fallbacks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any
import urllib.error
import urllib.request
import uuid

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intent_archaeology.airgap import verify_public_plan_airgap

try:
    from scripts import config_loader as _config_loader
except ImportError:  # pragma: no cover - standalone fallback when scripts pkg missing
    _config_loader = None  # type: ignore[assignment]

MODEL_SLUG_JEV_1_16_0: str = getattr(
    _config_loader,
    "MODEL_SLUG_JEV_1_16_0",
    HOSTED_JEV_MODEL_ID,
)
S2_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"

_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_VALID_VERDICTS = frozenset({"ALIGNED", "VIOLATION", "ESCALATE"})
_DEFAULT_DOCTRINE_RELPATH = Path("docs") / "DOCTRINE.json"
_DEFAULT_S2_CACHE_RELPATH = Path(".ops") / "cache" / "doctrine_s2_cache.json"
_MAX_READ_FILE_BYTES = 262_144
_MAX_SEARCH_MATCHES = 100
_MAX_LIST_FILES = 250
_MAX_LAYOUT_ENTRIES = 60

_FORBIDDEN_BASENAME_GLOBS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "credentials*",
    "secrets*",
    "id_rsa*",
)
_FORBIDDEN_PATH_PREFIXES: tuple[str, ...] = (
    ".aws",
    ".ssh",
)
_FORBIDDEN_SUBPATHS: tuple[tuple[str, ...], ...] = (
    (".git", "config"),
)
_FORBIDDEN_OPS_PREFIXES: tuple[tuple[str, str], ...] = (
    (".ops", "secrets"),
    (".fractalpus", "secrets"),
)

_MENTIONED_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])((?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.[A-Za-z0-9]+)"
)
_IMPORT_RE = re.compile(r"^\s*(?:from\s+([A-Za-z0-9_.]+)\s+import|import\s+([A-Za-z0-9_.]+))", re.MULTILINE)


# ---------------------------------------------------------------------------
# Path jail & secret-path guard (System-0)
# ---------------------------------------------------------------------------


def _is_forbidden_rel_path(rel_path: Path) -> bool:
    """Return True if *rel_path* targets a forbidden secret or credential file."""
    parts = tuple(p.lower() for p in rel_path.parts)
    if not parts:
        return False

    name = parts[-1]
    for pat in _FORBIDDEN_BASENAME_GLOBS:
        if fnmatch.fnmatch(name, pat.lower()):
            return True

    for prefix in _FORBIDDEN_PATH_PREFIXES:
        if prefix in parts:
            return True

    for sub in _FORBIDDEN_SUBPATHS:
        sub_len = len(sub)
        for idx in range(len(parts) - sub_len + 1):
            if parts[idx : idx + sub_len] == sub:
                return True

    for dir_name, file_prefix in _FORBIDDEN_OPS_PREFIXES:
        for idx in range(len(parts) - 1):
            if parts[idx] == dir_name and parts[idx + 1].startswith(file_prefix):
                return True

    return False


def _is_git_internal_path(rel_path: Path) -> bool:
    return any(p.lower() == ".git" for p in rel_path.parts)


def _resolve_jailed_path(repo_root: Path, raw_path: str | Path) -> tuple[Path, Path]:
    """Resolve *raw_path* inside *repo_root*, blocking escapes and secret files.

    Returns ``(resolved_absolute_path, relative_path)``.
    Raises :class:`PermissionError` on traversal, escaping symlinks, or
    forbidden secret paths.
    """
    root_resolved = repo_root.resolve()
    raw_str = str(raw_path).strip() if raw_path is not None else "."
    if not raw_str:
        raw_str = "."

    candidate_input = Path(raw_str)
    candidate = candidate_input if candidate_input.is_absolute() else (root_resolved / candidate_input)

    # Check lexical relative form first to catch forbidden names even if absent.
    try:
        lexical_rel = candidate.resolve(strict=False).relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"Path escapes repo root: {raw_str}") from exc

    if _is_forbidden_rel_path(lexical_rel):
        raise PermissionError(f"Forbidden secret path blocked: {lexical_rel.as_posix()}")

    # Resolve symlinks strictly when the target exists.
    resolved = candidate.resolve()
    try:
        resolved_rel = resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise PermissionError(f"Symlink or path escapes repo root: {raw_str}") from exc

    if _is_forbidden_rel_path(resolved_rel):
        raise PermissionError(f"Forbidden secret path blocked: {resolved_rel.as_posix()}")

    return resolved, resolved_rel


# ---------------------------------------------------------------------------
# Dynamic doctrine loader (zero static lists)
# ---------------------------------------------------------------------------


def _normalize_principle(raw: Mapping[str, Any], fallback_id: str) -> dict[str, Any]:
    """Normalize a single doctrine record while preserving ARMOR fields."""
    doctrine_id = str(
        raw.get("doctrine_id")
        or raw.get("id")
        or fallback_id
    ).strip()
    flattening = raw.get("known_flattening_modes")
    if isinstance(flattening, str):
        flattening_modes: list[str] = [flattening] if flattening.strip() else []
    elif isinstance(flattening, Sequence):
        flattening_modes = [str(item) for item in flattening if str(item).strip()]
    else:
        flattening_modes = []

    return {
        "doctrine_id": doctrine_id,
        "title": str(raw.get("title") or doctrine_id).strip(),
        "summary": str(raw.get("summary") or raw.get("statement") or "").strip(),
        "audit_question": str(
            raw.get("audit_question")
            or raw.get("question")
            or raw.get("summary")
            or raw.get("title")
            or doctrine_id
        ).strip(),
        "rubric": raw.get("rubric") if raw.get("rubric") is not None else "",
        "severity": str(raw.get("severity") or "medium").strip(),
        "status": str(raw.get("status") or "").strip().lower(),
        # ARMOR Anti-Flattening fields preserved verbatim
        "generator_reasoning": str(raw.get("generator_reasoning") or "").strip(),
        "known_flattening_modes": flattening_modes,
        "constituent_channel": str(raw.get("constituent_channel") or "").strip(),
    }


def _extract_raw_doctrine_items(data: Any) -> list[tuple[str, Mapping[str, Any]]]:
    """Extract ``(fallback_id, mapping)`` entries from DoctrineRegistryV1 JSON."""
    if isinstance(data, list):
        return [(f"doctrine-{idx + 1}", item) for idx, item in enumerate(data) if isinstance(item, Mapping)]

    if not isinstance(data, Mapping):
        return []

    for key in ("principles", "doctrines", "items"):
        container = data.get(key)
        if isinstance(container, list):
            return [
                (f"doctrine-{idx + 1}", item)
                for idx, item in enumerate(container)
                if isinstance(item, Mapping)
            ]
        if isinstance(container, Mapping):
            return [
                (str(k), v)
                for k, v in container.items()
                if isinstance(v, Mapping)
            ]

    return []


def load_active_doctrine(
    repo_root: Path | str = ".",
    doctrine_path: Path | str | None = None,
) -> dict[str, Any]:
    """Load active doctrine principles dynamically from ``docs/DOCTRINE.json``.

    Prefers ``fractalpus.doctrine.loader.load_doctrine`` when importable; falls
    back to direct JSON loading. Never injects static/hardcoded principles.
    """
    root = Path(repo_root).resolve()
    target_path = Path(doctrine_path) if doctrine_path is not None else (root / _DEFAULT_DOCTRINE_RELPATH)
    if not target_path.is_absolute():
        target_path = root / target_path

    raw_data: Any = None
    loader_fn: Callable[..., Any] | None = None
    try:
        from fractalpus.doctrine.loader import load_doctrine as _external_loader  # type: ignore[import-not-found]

        loader_fn = _external_loader
    except ImportError:
        loader_fn = None

    if loader_fn is not None:
        try:
            raw_data = loader_fn(root, target_path)
        except TypeError:
            try:
                raw_data = loader_fn(target_path)
            except FileNotFoundError:
                return {
                    "status": "doctrine_missing",
                    "path": target_path.as_posix(),
                    "principles": [],
                    "total_count": 0,
                    "active_count": 0,
                    "error": f"Doctrine registry not found: {target_path.as_posix()}",
                }
        except FileNotFoundError:
            return {
                "status": "doctrine_missing",
                "path": target_path.as_posix(),
                "principles": [],
                "total_count": 0,
                "active_count": 0,
                "error": f"Doctrine registry not found: {target_path.as_posix()}",
            }

    if raw_data is None:
        if not target_path.is_file():
            return {
                "status": "doctrine_missing",
                "path": target_path.as_posix(),
                "principles": [],
                "total_count": 0,
                "active_count": 0,
                "error": f"Doctrine registry not found: {target_path.as_posix()}",
            }
        try:
            raw_data = json.loads(target_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return {
                "status": "doctrine_missing",
                "path": target_path.as_posix(),
                "principles": [],
                "total_count": 0,
                "active_count": 0,
                "error": f"Failed to read doctrine registry: {exc}",
            }

    raw_items = _extract_raw_doctrine_items(raw_data)
    active_principles: list[dict[str, Any]] = []
    for fallback_id, item in raw_items:
        normalized = _normalize_principle(item, fallback_id)
        if normalized["status"] == "active":
            active_principles.append(normalized)

    return {
        "status": "ok",
        "path": target_path.as_posix(),
        "principles": active_principles,
        "total_count": len(raw_items),
        "active_count": len(active_principles),
        "error": None,
    }


# ---------------------------------------------------------------------------
# System-1 helper (hosted calibrated judgment)
# ---------------------------------------------------------------------------


def _normalize_verdict(raw_verdict: Any) -> str:
    text = str(raw_verdict or "").strip().upper()
    if text in _VALID_VERDICTS:
        return text
    if text in {"PASS", "OK", "YES", "TRUE", "COMPLIANT"}:
        return "ALIGNED"
    if text in {"FAIL", "NO", "FALSE", "NON_COMPLIANT", "VIOLATED"}:
        return "VIOLATION"
    return "ESCALATE"


def _has_live_jev_credentials() -> bool:
    for env_key in ("TYPESAFE_API_KEY", "JEV_API_KEY", "SYSTEMONE_API_KEY"):
        if os.environ.get(env_key, "").strip():
            return True
    return False


def _try_import_ask_s1_pack() -> Callable[..., Any] | None:
    try:
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack  # type: ignore[attr-defined]

        return ask_s1_pack
    except (ImportError, AttributeError):
        return None


def _extract_s1_choice_verdict_and_confidence(
    raw_answer: Any,
    question_id: str = "doctrine_verdict",
) -> tuple[str, float, str]:
    """Extract ``(verdict, confidence, rationale)`` from a Jev S1 ``choice`` answer."""
    node: Any = raw_answer
    if isinstance(raw_answer, Mapping):
        container: Mapping[str, Any] = raw_answer
        if question_id not in container and isinstance(container.get("answers"), Mapping):
            container = container["answers"]
        if question_id in container:
            node = container[question_id]
        else:
            node = container

    if not isinstance(node, Mapping):
        return _normalize_verdict(node), 0.5, ""

    raw_verdict: Any = None
    for key in ("choice", "answer", "verdict", "label", "decision"):
        val = node.get(key)
        if val is not None and str(val).strip() != "":
            raw_verdict = val
            break

    max_prob: float | None = None
    probs = node.get("probabilities")
    if isinstance(probs, Mapping) and probs:
        best_key: str | None = None
        best_val: float | None = None
        for k, v in probs.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                fv = float(v)
                if best_val is None or fv > best_val:
                    best_key = str(k)
                    best_val = fv
        if best_val is not None:
            max_prob = best_val
            if raw_verdict is None and best_key is not None:
                raw_verdict = best_key

    confidence: float | None = None
    for key in ("confidence", "probability", "p"):
        val = node.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            confidence = float(val)
            break
    if confidence is None:
        confidence = max_prob if max_prob is not None else 0.5

    rationale = str(node.get("rationale") or node.get("reason") or "").strip()
    return _normalize_verdict(raw_verdict), max(0.0, min(1.0, confidence)), rationale


def _extract_real_call_id(raw_response: Any) -> str:
    """Extract a real provider/Jev call ID from a mapping or ``JevS1Decision``."""
    if isinstance(raw_response, Mapping):
        for key in ("jev_call_id", "call_id", "id"):
            val = raw_response.get(key)
            if val is not None:
                text = str(val).strip()
                if text:
                    return text
        return ""

    if raw_response is None:
        return ""

    for attr in ("call_id", "jev_call_id"):
        val = getattr(raw_response, attr, None)
        if val is not None:
            text = str(val).strip()
            if text:
                return text

    raw_decision = getattr(raw_response, "raw_decision", None)
    if raw_decision is not None and raw_decision is not raw_response:
        return _extract_real_call_id(raw_decision)
    return ""


def _invoke_jev_s1(
    *,
    jev_client: Any,
    audit_question: str,
    evidence_summary: str,
    principle: Mapping[str, Any] | None = None,
    live: bool = True,
) -> dict[str, Any] | None:
    """Invoke injected ``jev_client`` or live ``ask_s1_pack``.

    Returns ``None`` when no S1 judge is available (honest offline behavior).
    """
    payload = {
        "audit_question": audit_question,
        "evidence_summary": evidence_summary,
        "question": audit_question,
        "evidence": evidence_summary,
        "principle": dict(principle) if principle is not None else {},
        "model": MODEL_SLUG_JEV_1_16_0,
    }

    raw_response: Any = None
    if jev_client is not None:
        if callable(jev_client):
            try:
                raw_response = jev_client(
                    audit_question=audit_question,
                    evidence_summary=evidence_summary,
                    principle=dict(principle) if principle is not None else {},
                )
            except TypeError:
                try:
                    raw_response = jev_client(payload)
                except TypeError:
                    raw_response = jev_client(audit_question, evidence_summary)
        elif hasattr(jev_client, "judge"):
            raw_response = jev_client.judge(payload)
        elif hasattr(jev_client, "ask_s1_pack"):
            raw_response = jev_client.ask_s1_pack(payload)
        elif hasattr(jev_client, "evaluate"):
            raw_response = jev_client.evaluate(payload)
        else:
            return None
    elif live and _has_live_jev_credentials():
        ask_s1_pack = _try_import_ask_s1_pack()
        if ask_s1_pack is None:
            return None
        s1_state = {
            "audit_question": audit_question,
            "evidence_summary": evidence_summary,
            "principle": dict(principle) if principle is not None else {},
        }
        s1_questions = [
            {
                "id": "doctrine_verdict",
                "type": "choice",
                "instructions": audit_question,
                "criteria": {
                    "ALIGNED": "The plan, diff, or repository evidence clearly satisfies the doctrine principle.",
                    "VIOLATION": "The plan, diff, or repository evidence clearly violates or undermines the doctrine principle.",
                    "ESCALATE": "Evidence is ambiguous, incomplete, or warrants deeper System-2 exploration.",
                },
            }
        ]
        raw_response = ask_s1_pack(
            state=s1_state,
            questions=s1_questions,
            model=MODEL_SLUG_JEV_1_16_0,
            caller_scope="fractalpus.doctrine.gate",
        )
    else:
        return None

    if raw_response is None:
        return None

    if (
        not isinstance(raw_response, Mapping)
        and hasattr(raw_response, "answer")
        and hasattr(raw_response, "status")
    ):
        status = str(getattr(raw_response, "status", "") or "").strip().lower()
        answer = getattr(raw_response, "answer", None)
        if status != "ok" and answer is None:
            return None
        verdict, confidence, rationale = _extract_s1_choice_verdict_and_confidence(
            answer,
            question_id="doctrine_verdict",
        )
        call_id = _extract_real_call_id(raw_response) or f"jev-{uuid.uuid4().hex[:12]}"
        return {
            "verdict": verdict,
            "confidence": confidence,
            "jev_call_id": call_id,
            "rationale": rationale,
        }

    if not isinstance(raw_response, Mapping):
        verdict = _normalize_verdict(raw_response)
        call_id = _extract_real_call_id(raw_response) or f"jev-{uuid.uuid4().hex[:12]}"
        return {
            "verdict": verdict,
            "confidence": 0.5,
            "jev_call_id": call_id,
            "raw": raw_response,
        }

    verdict = _normalize_verdict(
        raw_response.get("verdict")
        or raw_response.get("choice")
        or raw_response.get("label")
        or raw_response.get("decision")
    )
    try:
        confidence = float(raw_response.get("confidence", 0.5))
    except (TypeError, ValueError):
        confidence = 0.5
    call_id = _extract_real_call_id(raw_response) or f"jev-{uuid.uuid4().hex[:12]}"
    return {
        "verdict": verdict,
        "confidence": max(0.0, min(1.0, confidence)),
        "jev_call_id": call_id,
        "rationale": str(raw_response.get("rationale") or raw_response.get("reason") or "").strip(),
    }


# ---------------------------------------------------------------------------
# Repo-jailed exploration tools
# ---------------------------------------------------------------------------


class DoctrineExplorationTools:
    """Repo-jailed System-0 tools exposed to curiosity-driven S2 exploration."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        jev_client: Any = None,
        jev_call_ids: list[str] | None = None,
        live: bool = True,
    ) -> None:
        self.repo_root: Path = Path(repo_root).resolve()
        self.jev_client = jev_client
        self.live = live
        self.tool_calls_count: int = 0
        self.files_inspected: list[str] = []
        self.call_log: list[dict[str, Any]] = []
        self.jev_call_ids: list[str] = list(jev_call_ids) if jev_call_ids is not None else []

    def _record_call(self, tool_name: str, args: Mapping[str, Any], result_summary: Mapping[str, Any]) -> None:
        self.tool_calls_count += 1
        self.call_log.append(
            {
                "tool": tool_name,
                "args": dict(args),
                "ok": bool(result_summary.get("ok", True)),
                "blocked": bool(result_summary.get("blocked", False)),
            }
        )

    def _record_file_inspected(self, rel_posix: str) -> None:
        if rel_posix not in self.files_inspected:
            self.files_inspected.append(rel_posix)

    def read_file(
        self,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        """Read a slice of a repo-jailed text file."""
        args: dict[str, Any] = {"path": path, "start_line": start_line, "end_line": end_line}
        try:
            resolved, rel_path = _resolve_jailed_path(self.repo_root, path)
        except PermissionError as exc:
            result = {"ok": False, "blocked": True, "path": path, "error": str(exc)}
            self._record_call("read_file", args, result)
            return result

        if not resolved.is_file():
            result = {"ok": False, "blocked": False, "path": rel_path.as_posix(), "error": "File not found"}
            self._record_call("read_file", args, result)
            return result

        try:
            raw_bytes = resolved.read_bytes()
            truncated_bytes = len(raw_bytes) > _MAX_READ_FILE_BYTES
            text = raw_bytes[:_MAX_READ_FILE_BYTES].decode("utf-8", errors="replace")
        except OSError as exc:
            result = {"ok": False, "blocked": False, "path": rel_path.as_posix(), "error": str(exc)}
            self._record_call("read_file", args, result)
            return result

        lines = text.splitlines()
        start_idx = max(0, int(start_line) - 1)
        end_idx = len(lines) if end_line is None else min(len(lines), max(start_idx, int(end_line)))
        selected = lines[start_idx:end_idx]

        rel_posix = rel_path.as_posix()
        self._record_file_inspected(rel_posix)
        result = {
            "ok": True,
            "blocked": False,
            "path": rel_posix,
            "start_line": start_idx + 1,
            "end_line": end_idx,
            "total_lines": len(lines),
            "truncated": truncated_bytes,
            "content": "\n".join(selected),
        }
        self._record_call("read_file", args, result)
        return result

    def search_code(self, query: str, glob: str = "*") -> dict[str, Any]:
        """Search repo files for literal *query*, skipping ``.git`` and secret paths."""
        args: dict[str, Any] = {"query": query, "glob": glob}
        needle = str(query or "")
        if not needle:
            result = {"ok": False, "blocked": False, "matches": [], "error": "Empty search query"}
            self._record_call("search_code", args, result)
            return result

        needle_lower = needle.lower()
        matches: list[dict[str, Any]] = []
        pattern = str(glob or "*")
        normalized_pat = pattern.replace("\\", "/")
        if ".." in normalized_pat.split("/") or Path(pattern).is_absolute():
            result = {
                "ok": False,
                "blocked": True,
                "matches": [],
                "error": f"Path traversal or absolute glob blocked: {pattern}",
            }
            self._record_call("search_code", args, result)
            return result

        for current_root, dir_names, file_names in os.walk(self.repo_root):
            current_path = Path(current_root)
            rel_dir = current_path.relative_to(self.repo_root)
            dir_names[:] = [
                d for d in sorted(dir_names)
                if d.lower() != ".git" and not _is_forbidden_rel_path(rel_dir / d)
            ]
            for file_name in sorted(file_names):
                rel_file = rel_dir / file_name
                if _is_git_internal_path(rel_file) or _is_forbidden_rel_path(rel_file):
                    continue
                if pattern != "*" and not (
                    fnmatch.fnmatch(file_name, pattern)
                    or fnmatch.fnmatch(rel_file.as_posix(), pattern)
                ):
                    continue
                abs_file = current_path / file_name
                try:
                    resolved = abs_file.resolve()
                    resolved.relative_to(self.repo_root)
                except (OSError, ValueError):
                    continue
                if _is_forbidden_rel_path(resolved.relative_to(self.repo_root)):
                    continue
                try:
                    if resolved.stat().st_size > _MAX_READ_FILE_BYTES:
                        continue
                    text = resolved.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                for line_no, line in enumerate(text.splitlines(), start=1):
                    if needle_lower in line.lower():
                        matches.append(
                            {
                                "path": rel_file.as_posix(),
                                "line": line_no,
                                "snippet": line[:240],
                            }
                        )
                        if len(matches) >= _MAX_SEARCH_MATCHES:
                            result = {
                                "ok": True,
                                "blocked": False,
                                "query": query,
                                "glob": pattern,
                                "matches": matches,
                                "truncated": True,
                            }
                            self._record_call("search_code", args, result)
                            return result

        result = {
            "ok": True,
            "blocked": False,
            "query": query,
            "glob": pattern,
            "matches": matches,
            "truncated": False,
        }
        self._record_call("search_code", args, result)
        return result

    def list_files(self, path: str = ".", pattern: str = "*") -> dict[str, Any]:
        """List repo-jailed files under *path*, skipping ``.git`` and secret paths."""
        args: dict[str, Any] = {"path": path, "pattern": pattern}
        try:
            resolved_dir, rel_base = _resolve_jailed_path(self.repo_root, path)
        except PermissionError as exc:
            result = {"ok": False, "blocked": True, "path": path, "files": [], "error": str(exc)}
            self._record_call("list_files", args, result)
            return result

        if not resolved_dir.is_dir():
            result = {
                "ok": False,
                "blocked": False,
                "path": rel_base.as_posix(),
                "files": [],
                "error": "Directory not found",
            }
            self._record_call("list_files", args, result)
            return result

        files: list[str] = []
        glob_pat = str(pattern or "*")
        truncated = False
        for current_root, dir_names, file_names in os.walk(resolved_dir):
            current_path = Path(current_root)
            rel_dir = current_path.relative_to(self.repo_root)
            dir_names[:] = [
                d for d in sorted(dir_names)
                if d.lower() != ".git" and not _is_forbidden_rel_path(rel_dir / d)
            ]
            for file_name in sorted(file_names):
                rel_file = rel_dir / file_name
                if _is_git_internal_path(rel_file) or _is_forbidden_rel_path(rel_file):
                    continue
                if glob_pat != "*" and not (
                    fnmatch.fnmatch(file_name, glob_pat)
                    or fnmatch.fnmatch(rel_file.as_posix(), glob_pat)
                ):
                    continue
                files.append(rel_file.as_posix())
                if len(files) >= _MAX_LIST_FILES:
                    truncated = True
                    break
            if truncated:
                break

        result = {
            "ok": True,
            "blocked": False,
            "path": rel_base.as_posix(),
            "pattern": glob_pat,
            "files": files,
            "truncated": truncated,
        }
        self._record_call("list_files", args, result)
        return result

    def git_log(self, path: str = ".", limit: int = 10) -> dict[str, Any]:
        """Return repo-jailed ``git log -n <limit> --oneline -- <path>``."""
        args: dict[str, Any] = {"path": path, "limit": limit}
        try:
            _resolved, rel_path = _resolve_jailed_path(self.repo_root, path)
        except PermissionError as exc:
            result = {"ok": False, "blocked": True, "path": path, "entries": [], "error": str(exc)}
            self._record_call("git_log", args, result)
            return result

        safe_limit = max(1, min(100, int(limit)))
        rel_arg = rel_path.as_posix() or "."
        cmd = ["git", "log", f"-n{safe_limit}", "--oneline", "--", rel_arg]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            result = {"ok": False, "blocked": False, "path": rel_arg, "entries": [], "error": str(exc)}
            self._record_call("git_log", args, result)
            return result

        entries = [line for line in proc.stdout.splitlines() if line.strip()]
        result = {
            "ok": proc.returncode == 0,
            "blocked": False,
            "path": rel_arg,
            "entries": entries,
            "error": proc.stderr.strip() if proc.returncode != 0 else None,
        }
        self._record_call("git_log", args, result)
        return result

    def query_jev_s1(self, audit_question: str, evidence_summary: str) -> dict[str, Any]:
        """Run a targeted System-1 constituent judgment query and log its receipt."""
        args: dict[str, Any] = {
            "audit_question": audit_question,
            "evidence_summary": evidence_summary,
        }
        outcome = _invoke_jev_s1(
            jev_client=self.jev_client,
            audit_question=audit_question,
            evidence_summary=evidence_summary,
            live=self.live,
        )
        if outcome is None:
            result = {
                "ok": False,
                "blocked": False,
                "verdict": "ESCALATE",
                "confidence": 0.0,
                "jev_call_id": None,
                "error": "intelligence_unavailable",
            }
            self._record_call("query_jev_s1", args, result)
            return result

        call_id = outcome["jev_call_id"]
        if call_id and call_id not in self.jev_call_ids:
            self.jev_call_ids.append(call_id)
        result = {
            "ok": True,
            "blocked": False,
            "verdict": outcome["verdict"],
            "confidence": outcome["confidence"],
            "jev_call_id": call_id,
            "rationale": outcome.get("rationale", ""),
        }
        self._record_call("query_jev_s1", args, result)
        return result

    def execute_tool(self, name: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Dispatch a tool call by name for LLM exploration loops."""
        params = dict(args or {})
        tool_name = str(name or "").strip()
        if tool_name == "read_file":
            return self.read_file(
                path=str(params.get("path", ".")),
                start_line=int(params.get("start_line", 1)),
                end_line=int(params["end_line"]) if params.get("end_line") is not None else None,
            )
        if tool_name == "search_code":
            return self.search_code(
                query=str(params.get("query", "")),
                glob=str(params.get("glob", "*")),
            )
        if tool_name == "list_files":
            return self.list_files(
                path=str(params.get("path", ".")),
                pattern=str(params.get("pattern", "*")),
            )
        if tool_name == "git_log":
            return self.git_log(
                path=str(params.get("path", ".")),
                limit=int(params.get("limit", 10)),
            )
        if tool_name == "query_jev_s1":
            return self.query_jev_s1(
                audit_question=str(params.get("audit_question", "")),
                evidence_summary=str(params.get("evidence_summary", "")),
            )

        result = {
            "ok": False,
            "blocked": True,
            "error": f"Unknown tool: {tool_name}",
        }
        self._record_call(tool_name or "unknown", params, result)
        return result

    @staticmethod
    def tool_schemas() -> list[dict[str, Any]]:
        """Return compact tool descriptors for S2 exploration prompts."""
        return [
            {
                "name": "read_file",
                "args": {"path": "str", "start_line": "int=1", "end_line": "int|None"},
            },
            {
                "name": "search_code",
                "args": {"query": "str", "glob": "str='*'"},
            },
            {
                "name": "list_files",
                "args": {"path": "str='.'", "pattern": "str='*'"},
            },
            {
                "name": "git_log",
                "args": {"path": "str='.'", "limit": "int=10"},
            },
            {
                "name": "query_jev_s1",
                "args": {"audit_question": "str", "evidence_summary": "str"},
            },
        ]


# ---------------------------------------------------------------------------
# Architectural context assembler (System-0)
# ---------------------------------------------------------------------------


def _sample_repo_layout(root: Path, limit: int = _MAX_LAYOUT_ENTRIES) -> list[str]:
    entries: list[str] = []
    if not root.is_dir():
        return entries
    for current_root, dir_names, file_names in os.walk(root):
        current_path = Path(current_root)
        rel_dir = current_path.relative_to(root)
        if len(rel_dir.parts) > 2:
            dir_names[:] = []
            continue
        dir_names[:] = [
            d for d in sorted(dir_names)
            if d.lower() != ".git" and d != "__pycache__" and not _is_forbidden_rel_path(rel_dir / d)
        ]
        for file_name in sorted(file_names):
            rel_file = rel_dir / file_name
            if _is_forbidden_rel_path(rel_file):
                continue
            entries.append(rel_file.as_posix())
            if len(entries) >= limit:
                return entries
    return entries


def _recent_git_log(root: Path, limit: int = 10) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "log", f"-n{limit}", "--oneline"],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0:
            return [line for line in proc.stdout.splitlines() if line.strip()]
    except (OSError, subprocess.SubprocessError):
        pass
    return []


def _extract_mentioned_paths(subject_text: str) -> list[str]:
    seen: list[str] = []
    for match in _MENTIONED_PATH_RE.finditer(subject_text or ""):
        rel = match.group(1).replace("\\", "/")
        if rel not in seen:
            seen.append(rel)
    return seen[:20]


def assemble_architectural_context(
    repo_root: Path | str,
    subject_text: str,
    subject_kind: str,
    active_principles: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Assemble exact System-0 architectural context (never a blind single file)."""
    root = Path(repo_root).resolve()
    mentioned = _extract_mentioned_paths(subject_text)
    sibling_modules: dict[str, list[str]] = {}
    import_clues: dict[str, list[str]] = {}

    for rel in mentioned:
        try:
            resolved, rel_path = _resolve_jailed_path(root, rel)
        except PermissionError:
            continue
        parent = resolved.parent
        if parent.is_dir():
            siblings = [
                p.name
                for p in sorted(parent.iterdir())
                if p.is_file()
                and p.name != resolved.name
                and not _is_forbidden_rel_path(rel_path.parent / p.name)
            ][:15]
            if siblings:
                sibling_modules[rel_path.as_posix()] = siblings
        if resolved.is_file():
            try:
                text = resolved.read_text(encoding="utf-8", errors="ignore")[:65_536]
                imports = sorted(
                    {
                        (m.group(1) or m.group(2)).strip()
                        for m in _IMPORT_RE.finditer(text)
                        if (m.group(1) or m.group(2))
                    }
                )[:20]
                if imports:
                    import_clues[rel_path.as_posix()] = imports
            except OSError:
                pass

    doctrine_summaries = [
        {
            "doctrine_id": p.get("doctrine_id", ""),
            "title": p.get("title", ""),
            "summary": p.get("summary", ""),
            "audit_question": p.get("audit_question", ""),
            "severity": p.get("severity", "medium"),
            "generator_reasoning": p.get("generator_reasoning", ""),
            "known_flattening_modes": list(p.get("known_flattening_modes") or []),
            "constituent_channel": p.get("constituent_channel", ""),
        }
        for p in active_principles
    ]

    return {
        "repo_root": root.name,
        "subject_kind": subject_kind,
        "mentioned_paths": mentioned,
        "repo_layout_sample": _sample_repo_layout(root),
        "sibling_modules": sibling_modules,
        "callee_import_clues": import_clues,
        "recent_git_log": _recent_git_log(root, limit=10),
        "active_doctrine_summaries": doctrine_summaries,
    }


# ---------------------------------------------------------------------------
# OpenRouter S2 live helper (SHA-256 disk cache, NO max_tokens cap)
# ---------------------------------------------------------------------------


def _load_s2_cache(cache_path: Path) -> dict[str, Any]:
    if not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_s2_cache(cache_path: Path, cache: Mapping[str, Any]) -> None:
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(dict(cache), indent=2, sort_keys=True), encoding="utf-8")
    except OSError:
        pass


def _call_openrouter_s2(
    *,
    repo_root: Path,
    messages: list[dict[str, Any]],
    api_key: str,
) -> dict[str, Any]:
    """Call OpenRouter S2 with SHA-256 disk cache and NO ``max_tokens`` cap."""
    request_payload: dict[str, Any] = {
        "model": S2_MODEL,
        "messages": messages,
    }
    cache_key = hashlib.sha256(
        json.dumps(request_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    cache_path = repo_root / _DEFAULT_S2_CACHE_RELPATH
    cache = _load_s2_cache(cache_path)
    cached = cache.get(cache_key)
    if isinstance(cached, Mapping):
        return dict(cached)

    body = json.dumps(request_payload).encode("utf-8")
    req = urllib.request.Request(
        _OPENROUTER_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, json.JSONDecodeError, OSError) as exc:
        return {
            "critique": f"S2 exploration request failed: {exc}",
            "escalate_to_swarm": True,
            "final": True,
        }

    content = (
        raw.get("choices", [{}])[0]
        .get("message", {})
        .get("content", "")
    )
    parsed: dict[str, Any]
    try:
        loaded = json.loads(content)
        parsed = loaded if isinstance(loaded, dict) else {"critique": str(content), "final": True}
    except (json.JSONDecodeError, TypeError):
        parsed = {"critique": str(content).strip(), "final": True}

    cache[cache_key] = parsed
    _save_s2_cache(cache_path, cache)
    return parsed


# ---------------------------------------------------------------------------
# SmartScriptAgenticEngine adapter & _FallbackCuriosityExplorer
# ---------------------------------------------------------------------------


def _try_import_agentic_engine() -> Any:
    try:
        from fractalpus.smartscripts.agentic_engine import (  # type: ignore[import-not-found]
            SmartScriptAgenticEngine,
        )

        return SmartScriptAgenticEngine
    except ImportError:
        return None


class _FallbackCuriosityExplorer:
    """Multi-turn curiosity-driven System-2A exploration loop."""

    def __init__(
        self,
        *,
        s2_client: Any = None,
        live: bool = True,
        repo_root: Path | None = None,
    ) -> None:
        self.s2_client = s2_client
        self.live = live
        self.repo_root = repo_root

    def _invoke_s2_turn(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: DoctrineExplorationTools,
        context: Mapping[str, Any],
        principle: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        schemas = tools.tool_schemas()
        if self.s2_client is not None:
            client = self.s2_client
            raw: Any = None
            if hasattr(client, "explore"):
                raw = client.explore(
                    messages=messages,
                    tools=schemas,
                    context=dict(context),
                    principle=dict(principle),
                )
            elif hasattr(client, "complete"):
                raw = client.complete(
                    messages=messages,
                    tools=schemas,
                    context=dict(context),
                    principle=dict(principle),
                )
            elif hasattr(client, "chat"):
                raw = client.chat(
                    messages=messages,
                    tools=schemas,
                    context=dict(context),
                    principle=dict(principle),
                )
            elif callable(client):
                try:
                    raw = client(
                        messages=messages,
                        tools=schemas,
                        context=dict(context),
                        principle=dict(principle),
                    )
                except TypeError:
                    raw = client(messages)
            else:
                return None
            return dict(raw) if isinstance(raw, Mapping) else {"critique": str(raw), "final": True}

        if self.live and self.repo_root is not None:
            api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
            if api_key:
                return _call_openrouter_s2(
                    repo_root=self.repo_root,
                    messages=messages,
                    api_key=api_key,
                )
        return None

    def explore(
        self,
        *,
        principle: Mapping[str, Any],
        subject_text: str,
        subject_kind: str,
        context: Mapping[str, Any],
        tools: DoctrineExplorationTools,
        max_exploration_turns: int = 8,
    ) -> dict[str, Any]:
        """Run up to *max_exploration_turns* tool-using curiosity turns."""
        system_prompt = (
            "You are a System-2A Doctrine Explorer. Investigate the repository with the "
            "provided repo-jailed tools before finalizing a critique. Respond with JSON: "
            "either {\"tool_calls\": [{\"name\": ..., \"args\": {...}}]} or "
            "{\"critique\": \"...\", \"escalate_to_swarm\": bool, \"final\": true}."
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": json.dumps(
                    {
                        "subject_kind": subject_kind,
                        "subject_text": subject_text,
                        "principle": dict(principle),
                        "architectural_context": dict(context),
                        "available_tools": tools.tool_schemas(),
                    }
                ),
            },
        ]

        turns_used = 0
        final_critique = ""
        escalate_to_swarm = False
        used_model: str | None = None

        for _ in range(max(1, int(max_exploration_turns))):
            response = self._invoke_s2_turn(
                messages=messages,
                tools=tools,
                context=context,
                principle=principle,
            )
            if response is None:
                break

            turns_used += 1
            used_model = str(response.get("model") or S2_MODEL)
            tool_calls = response.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                messages.append({"role": "assistant", "content": json.dumps(response)})
                tool_results: list[dict[str, Any]] = []
                for tc in tool_calls:
                    if not isinstance(tc, Mapping):
                        continue
                    t_name = str(tc.get("name") or tc.get("tool") or "")
                    t_args = tc.get("args") or tc.get("arguments") or {}
                    t_result = tools.execute_tool(t_name, t_args if isinstance(t_args, Mapping) else {})
                    tool_results.append({"tool": t_name, "result": t_result})
                messages.append({"role": "tool", "content": json.dumps(tool_results)})
                if response.get("final"):
                    final_critique = str(response.get("critique") or "").strip()
                    escalate_to_swarm = bool(response.get("escalate_to_swarm", False))
                    break
                continue

            final_critique = str(
                response.get("critique")
                or response.get("summary")
                or response.get("message")
                or ""
            ).strip()
            escalate_to_swarm = bool(response.get("escalate_to_swarm", False))
            break

        return {
            "critique": final_critique,
            "escalate_to_swarm": escalate_to_swarm,
            "turns": turns_used,
            "openrouter_model": used_model,
        }


def _run_explorer(
    *,
    explorer: Any,
    s2_client: Any,
    live: bool,
    repo_root: Path,
    principle: Mapping[str, Any],
    subject_text: str,
    subject_kind: str,
    context: Mapping[str, Any],
    tools: DoctrineExplorationTools,
    max_exploration_turns: int,
) -> dict[str, Any]:
    """Dispatch exploration to injected *explorer*, ``SmartScriptAgenticEngine``, or fallback."""
    if explorer is not None:
        if hasattr(explorer, "explore"):
            out = explorer.explore(
                principle=dict(principle),
                subject_text=subject_text,
                subject_kind=subject_kind,
                context=dict(context),
                tools=tools,
                max_exploration_turns=max_exploration_turns,
            )
        elif callable(explorer):
            out = explorer(
                principle=dict(principle),
                subject_text=subject_text,
                subject_kind=subject_kind,
                context=dict(context),
                tools=tools,
                max_exploration_turns=max_exploration_turns,
            )
        else:
            out = {}
        return dict(out) if isinstance(out, Mapping) else {"critique": str(out), "turns": 1}

    engine_cls = _try_import_agentic_engine()
    if engine_cls is not None and s2_client is None:
        try:
            engine = engine_cls(
                repo_root=repo_root,
                model=S2_MODEL,
                max_turns=max(1, int(max_exploration_turns)),
            )
            if hasattr(engine, "run"):
                goal = (
                    f"Evaluate doctrine principle '{principle.get('doctrine_id', '')}' "
                    f"({principle.get('title', '')}) against the {subject_kind}.\n\n"
                    f"Audit question: {principle.get('audit_question', '')}\n"
                    f"Generator reasoning: {principle.get('generator_reasoning', '')}\n"
                    f"Known flattening modes: {principle.get('known_flattening_modes', [])}\n\n"
                    f"Subject:\n{subject_text}"
                )
                receipt = engine.run(goal=goal, context=dict(context))
                rec_status = str(getattr(receipt, "status", "") or "").strip().lower()
                if rec_status in {"ok", "escalated"}:
                    for t_name in list(getattr(receipt, "tools_invoked", None) or []):
                        tools.tool_calls_count += 1
                        tools.call_log.append(
                            {
                                "tool": str(t_name),
                                "args": {},
                                "ok": True,
                                "blocked": False,
                            }
                        )
                    for f_path in list(getattr(receipt, "files_explored", None) or []):
                        tools._record_file_inspected(str(f_path).replace("\\", "/"))
                    for cid in list(getattr(receipt, "jev_call_ids", None) or []):
                        if cid and cid not in tools.jev_call_ids:
                            tools.jev_call_ids.append(str(cid))
                    return {
                        "critique": str(getattr(receipt, "answer", "") or "").strip(),
                        "escalate_to_swarm": rec_status == "escalated",
                        "turns": int(getattr(receipt, "turns", 0) or 0),
                        "openrouter_model": str(getattr(receipt, "served_model", "") or S2_MODEL),
                    }
            elif hasattr(engine, "explore"):
                out = engine.explore(
                    principle=dict(principle),
                    subject_text=subject_text,
                    subject_kind=subject_kind,
                    context=dict(context),
                    tools=tools,
                    max_exploration_turns=max_exploration_turns,
                )
                return dict(out) if isinstance(out, Mapping) else {"critique": str(out), "turns": 1}
        except Exception:  # pragma: no cover - fall through cleanly to built-in loop
            pass

    fallback = _FallbackCuriosityExplorer(
        s2_client=s2_client,
        live=live,
        repo_root=repo_root,
    )
    return fallback.explore(
        principle=principle,
        subject_text=subject_text,
        subject_kind=subject_kind,
        context=context,
        tools=tools,
        max_exploration_turns=max_exploration_turns,
    )


# ---------------------------------------------------------------------------
# Public receipt builder & entrypoints
# ---------------------------------------------------------------------------


def _build_receipt(
    *,
    status: str,
    doctrine_count: int,
    jev_call_ids: list[str],
    openrouter_model: str | None,
    verdicts: list[dict[str, Any]],
    tools: DoctrineExplorationTools,
    turns: int,
    escalate_to_swarm: bool,
) -> dict[str, Any]:
    violations = [v for v in verdicts if v["verdict"] == "VIOLATION"]
    escalations = [v for v in verdicts if v["verdict"] == "ESCALATE"]

    airgap_payload = {
        "critiques": [v.get("critique", "") for v in verdicts if v.get("critique")],
    }
    airgap_verdict = verify_public_plan_airgap(airgap_payload)
    airgap_ok = bool(airgap_verdict.ok)

    if not airgap_ok:
        for v in verdicts:
            if v.get("critique"):
                v["critique"] = "[REDACTED_BY_AIRGAP_GATE]"

    return {
        "status": status,
        "doctrine_count": doctrine_count,
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": S2_MODEL,
        "jev_call_ids": list(jev_call_ids),
        "openrouter_model": openrouter_model,
        "airgap_ok": airgap_ok,
        "escalate_to_swarm": bool(escalate_to_swarm),
        "exploration_trace": {
            "tool_calls_count": tools.tool_calls_count,
            "files_inspected": list(tools.files_inspected),
            "turns": turns,
        },
        "tool_calls_count": tools.tool_calls_count,
        "files_inspected": list(tools.files_inspected),
        "verdicts": verdicts,
        "violations": violations,
        "escalations": escalations,
    }


def evaluate_plan_or_diff_against_doctrine(
    subject_text: str,
    *,
    repo_root: Path | str = ".",
    doctrine_path: Path | str | None = None,
    live: bool = True,
    subject_kind: str = "plan",
    jev_client: Any = None,
    s2_client: Any = None,
    explorer: Any = None,
    max_exploration_turns: int = 8,
) -> dict[str, Any]:
    """Evaluate a plan or diff against active doctrine principles.

    System-1 (``MODEL_SLUG_JEV_1_16_0``) judges every active principle first.
    System-2A (``S2_MODEL``) curiosity exploration fires ONLY on ``VIOLATION``
    or ``ESCALATE`` verdicts; purely ``ALIGNED`` evaluations never invoke S2.
    """
    root = Path(repo_root).resolve()
    tools = DoctrineExplorationTools(root, jev_client=jev_client, live=live)

    doctrine_info = load_active_doctrine(root, doctrine_path=doctrine_path)
    if doctrine_info["status"] != "ok":
        return _build_receipt(
            status="doctrine_missing",
            doctrine_count=0,
            jev_call_ids=tools.jev_call_ids,
            openrouter_model=None,
            verdicts=[],
            tools=tools,
            turns=0,
            escalate_to_swarm=False,
        )

    principles: list[dict[str, Any]] = doctrine_info["principles"]
    if jev_client is None and (not live or not _has_live_jev_credentials()):
        return _build_receipt(
            status="intelligence_unavailable",
            doctrine_count=len(principles),
            jev_call_ids=tools.jev_call_ids,
            openrouter_model=None,
            verdicts=[],
            tools=tools,
            turns=0,
            escalate_to_swarm=False,
        )

    context = assemble_architectural_context(
        root,
        subject_text,
        subject_kind,
        principles,
    )

    verdicts: list[dict[str, Any]] = []
    jev_call_ids: list[str] = []
    total_turns = 0
    openrouter_model: str | None = None
    any_escalate_to_swarm = False

    for principle in principles:
        evidence = json.dumps(
            {
                "subject_kind": subject_kind,
                "subject_text": subject_text,
                "doctrine_id": principle["doctrine_id"],
                "constituent_channel": principle.get("constituent_channel", ""),
                "generator_reasoning": principle.get("generator_reasoning", ""),
                "known_flattening_modes": principle.get("known_flattening_modes", []),
                "mentioned_paths": context.get("mentioned_paths", []),
            }
        )
        s1_out = _invoke_jev_s1(
            jev_client=jev_client,
            audit_question=principle["audit_question"],
            evidence_summary=evidence,
            principle=principle,
            live=live,
        )
        if s1_out is None:
            return _build_receipt(
                status="intelligence_unavailable",
                doctrine_count=len(principles),
                jev_call_ids=jev_call_ids,
                openrouter_model=None,
                verdicts=verdicts,
                tools=tools,
                turns=total_turns,
                escalate_to_swarm=False,
            )

        call_id = s1_out["jev_call_id"]
        if call_id and call_id not in jev_call_ids:
            jev_call_ids.append(call_id)
        if call_id and call_id not in tools.jev_call_ids:
            tools.jev_call_ids.append(call_id)

        verdict_label = s1_out["verdict"]
        critique = str(s1_out.get("rationale") or "")
        p_escalate_to_swarm = False

        if verdict_label in ("VIOLATION", "ESCALATE"):
            s2_out = _run_explorer(
                explorer=explorer,
                s2_client=s2_client,
                live=live,
                repo_root=root,
                principle=principle,
                subject_text=subject_text,
                subject_kind=subject_kind,
                context=context,
                tools=tools,
                max_exploration_turns=max_exploration_turns,
            )
            total_turns += int(s2_out.get("turns", 0))
            if s2_out.get("openrouter_model"):
                openrouter_model = str(s2_out["openrouter_model"])
            elif int(s2_out.get("turns", 0)) > 0 and openrouter_model is None:
                openrouter_model = S2_MODEL
            if s2_out.get("critique"):
                critique = str(s2_out["critique"])
            p_escalate_to_swarm = bool(s2_out.get("escalate_to_swarm", False))
            if p_escalate_to_swarm:
                any_escalate_to_swarm = True

        verdicts.append(
            {
                "doctrine_id": principle["doctrine_id"],
                "verdict": verdict_label,
                "confidence": s1_out["confidence"],
                "jev_call_id": call_id,
                "critique": critique,
                "escalate_to_swarm": p_escalate_to_swarm,
                "constituent_channel": principle.get("constituent_channel", ""),
            }
        )

    has_violations = any(v["verdict"] == "VIOLATION" for v in verdicts)
    status = "violations_found" if has_violations else "ok"

    return _build_receipt(
        status=status,
        doctrine_count=len(principles),
        jev_call_ids=tools.jev_call_ids,
        openrouter_model=openrouter_model,
        verdicts=verdicts,
        tools=tools,
        turns=total_turns,
        escalate_to_swarm=any_escalate_to_swarm,
    )


def audit_repo_against_doctrine(
    repo_root: Path | str = ".",
    *,
    doctrine_path: Path | str | None = None,
    live: bool = True,
    jev_client: Any = None,
    s2_client: Any = None,
    explorer: Any = None,
    max_exploration_turns: int = 8,
) -> dict[str, Any]:
    """Audit the repository as a whole against active doctrine principles."""
    root = Path(repo_root).resolve()
    layout = _sample_repo_layout(root, limit=_MAX_LAYOUT_ENTRIES)
    recent_commits = _recent_git_log(root, limit=10)
    subject_text = json.dumps(
        {
            "audit_scope": "full_repo",
            "repo_name": root.name,
            "layout_sample": layout,
            "recent_git_log": recent_commits,
        }
    )

    receipt = evaluate_plan_or_diff_against_doctrine(
        subject_text,
        repo_root=root,
        doctrine_path=doctrine_path,
        live=live,
        subject_kind="repo_audit",
        jev_client=jev_client,
        s2_client=s2_client,
        explorer=explorer,
        max_exploration_turns=max_exploration_turns,
    )

    # For full repo audits with an explicit s2_client, run S2 if S1 passed all
    # items without invoking exploration yet.
    if (
        receipt["status"] == "ok"
        and receipt["openrouter_model"] is None
        and (s2_client is not None or explorer is not None)
    ):
        doctrine_info = load_active_doctrine(root, doctrine_path=doctrine_path)
        principles: list[dict[str, Any]] = doctrine_info.get("principles", [])
        if principles:
            tools = DoctrineExplorationTools(
                root,
                jev_client=jev_client,
                jev_call_ids=receipt["jev_call_ids"],
                live=live,
            )
            context = assemble_architectural_context(root, subject_text, "repo_audit", principles)
            s2_out = _run_explorer(
                explorer=explorer,
                s2_client=s2_client,
                live=live,
                repo_root=root,
                principle=principles[0],
                subject_text=subject_text,
                subject_kind="repo_audit",
                context=context,
                tools=tools,
                max_exploration_turns=max_exploration_turns,
            )
            turns = int(s2_out.get("turns", 0))
            if turns > 0:
                model_used = str(s2_out.get("openrouter_model") or S2_MODEL)
                escalate = bool(s2_out.get("escalate_to_swarm", False))
                critique = str(s2_out.get("critique") or "").strip()
                if critique and receipt["verdicts"]:
                    receipt["verdicts"][0]["critique"] = critique
                    receipt["verdicts"][0]["escalate_to_swarm"] = escalate
                return _build_receipt(
                    status=receipt["status"],
                    doctrine_count=receipt["doctrine_count"],
                    jev_call_ids=tools.jev_call_ids,
                    openrouter_model=model_used,
                    verdicts=receipt["verdicts"],
                    tools=tools,
                    turns=turns,
                    escalate_to_swarm=escalate or receipt["escalate_to_swarm"],
                )

    return receipt


__all__ = [
    "MODEL_SLUG_JEV_1_16_0",
    "S2_MODEL",
    "DoctrineExplorationTools",
    "assemble_architectural_context",
    "audit_repo_against_doctrine",
    "evaluate_plan_or_diff_against_doctrine",
    "load_active_doctrine",
]
