"""O(delta) cursor-based trace miner for Fractalpus SmartScripts.

Reads ``cognitive_traces.jsonl`` supporting both schema_version ``"1.0"`` and
``"2.0"``, verifies an atomic ``.miner_cursor.json`` before seeking, groups
events strictly by session/conversation, extracts multi-step motifs (length
2..5), computes behavior freedom ``F``, applies deterministic admission gates,
optionally labels motifs via Jev (strictly fail-closed), persists admitted
motifs to ``<store_dir>/motifs.json``, and compiles admitted motifs into
manifest v2.1 skill packages under ``<store_dir>/<skill_id>/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import datetime, timezone
import importlib.util
import math
from pathlib import Path
import sys
from typing import Any

from fractalpus.smartscripts.compiler import (
    DEFAULT_FRACTALPUS_VERSION_COMPAT as FRACTALPUS_VERSION_COMPAT,
)

try:
    from fractalpus.smartscripts._primitives import compute_behavior_freedom as _ext_compute_behavior_freedom
except Exception:  # pragma: no cover - fallback when _primitives is absent
    _ext_compute_behavior_freedom = None

_jev_ask_pack: Any = None
_jev_import_error: str = ""


def _resolve_jev_ask_pack() -> tuple[Any, str]:
    """Resolve ``jev_adapter.ask_pack`` once at import time (wheel-safe)."""
    last_exc: Exception | None = None
    try:
        from fractalpus._paths import load_plugin_script

        ask_pack_fn = getattr(load_plugin_script("jev_adapter"), "ask_pack", None)
        if callable(ask_pack_fn):
            return ask_pack_fn, ""
        last_exc = AttributeError("ask_pack not callable in plugin script jev_adapter")
    except Exception as exc:
        last_exc = exc

    try:
        from fractalpus._plugin_root.scripts.jev_adapter import ask_pack

        return ask_pack, ""
    except Exception as exc:
        last_exc = exc

    miner_path = Path(__file__).resolve()
    candidate_paths = (
        miner_path.parents[2] / "scripts" / "jev_adapter.py",
        miner_path.parent.parent / "_plugin_root" / "scripts" / "jev_adapter.py",
    )
    for candidate in candidate_paths:
        if not candidate.is_file():
            continue
        mod_name = "_fractalpus_jev_adapter_dynamic"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            ask_pack_fn = getattr(existing, "ask_pack", None)
            if callable(ask_pack_fn):
                return ask_pack_fn, ""
        spec = importlib.util.spec_from_file_location(mod_name, candidate)
        if spec is None or spec.loader is None:
            continue
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        try:
            spec.loader.exec_module(mod)
            ask_pack_fn = getattr(mod, "ask_pack", None)
            if callable(ask_pack_fn):
                return ask_pack_fn, ""
            sys.modules.pop(mod_name, None)
            last_exc = AttributeError(f"ask_pack not callable in {candidate}")
        except Exception as exc:
            sys.modules.pop(mod_name, None)
            last_exc = exc

    if last_exc is not None:
        return None, f"{type(last_exc).__name__}: {last_exc}"
    return None, "ModuleNotFoundError: jev_adapter.py not found"


_jev_ask_pack, _jev_import_error = _resolve_jev_ask_pack()

CURSOR_FILENAME = ".miner_cursor.json"
MOTIFS_FILENAME = "motifs.json"
MANIFEST_FILENAME = "manifest.json"
COMPILER_ABI = "smartscripts.v2"
MANIFEST_VERSION = "2.1"
HEAD_HASH_BYTES = 4096
DEFAULT_WINDOW_MIN = 2
DEFAULT_WINDOW_MAX = 5
UNGROUPED_SESSION = "__ungrouped__"

ALLOWED_SIDE_EFFECT_CLASSES = frozenset({"read_only", "local_ops", "git_branch"})

_FORBIDDEN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("unbounded_delete", re.compile(r"\brm\s+-rf\s+[/~]|\bremove-item\b.*-recurse.*-force|\bdel\s+/[sq]", re.I)),
    ("force_push", re.compile(r"\bgit\s+push\b.*(?:--force-with-lease|--force|\s-f\b)", re.I)),
    ("secret_access", re.compile(r"(?:\.env\b|id_rsa|aws_secret|api[_-]?key|token|credentials\.json|secrets/)", re.I)),
    ("billable_cloud", re.compile(r"\b(?:aws|gcloud|az)\s+(?:ec2|s3|rds|compute|billing|run|deploy|vm)\b", re.I)),
)

# Canon Law 1: reject hollowing shortcuts so only genuine OS hardware-write motifs crystallize.
_CANON_LAW_1_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender_background", re.compile(r"\bblender(?:\.exe)?\b[^\n]*(?:--background|\s-b\b)", re.IGNORECASE)),
    ("bpy_bypass", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth(?:\.exe)?\b", re.IGNORECASE)),
    ("reaper_renderproject", re.compile(r"\breaper(?:\.exe)?\b[^\n]*-renderproject\b", re.IGNORECASE)),
    ("cdp_runtime_evaluate", re.compile(r"\bruntime\.evaluate\b", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("private_osc_rpc_bypass", re.compile(r"\b(?:osc_send|send_osc|osc_bypass|reaper_osc|rpc_bypass|jsonrpc_bypass|private_osc|private_rpc)\b", re.IGNORECASE)),
)

_READ_ONLY_TOOLS = frozenset({
    "read_file", "view_file", "view_file_outline", "list_dir", "grep_search",
    "find_by_name", "search", "inspect", "cat", "stat", "git_status", "git_diff",
    "git_log", "read", "list",
})

_GIT_BRANCH_PATTERNS = re.compile(
    r"\bgit\s+(?:checkout|switch|branch|merge|rebase|commit|cherry-pick|stash|worktree|push\s+(?!.*(?:--force|-f\b)))\b",
    re.I,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8", errors="replace"))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON via temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _read_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _compute_head_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return _sha256_bytes(fh.read(HEAD_HASH_BYTES))


_WIN_DRIVE_RE = re.compile(r"[A-Za-z]:[\\/]+(?:[^\s\"'`\\/:]+[\\/])*")
_POSIX_HOME_RE = re.compile(r"(?<![A-Za-z0-9_])(?:/(?:home|Users)/[^/\s\"'`]+|~)(?:/[^\s\"'`/]+)*/?")
_SHELL_BOILERPLATE_RE = re.compile(
    r"\b(?:powershell(?:\.exe)?|pwsh(?:\.exe)?)\s+(?:-(?:noprofile|noninteractive|executionpolicy\s+\S+|command|c)\s+)*"
    r"|\bcmd(?:\.exe)?\s+/c\s+"
    r"|\b(?:bash|sh|zsh)\s+-c\s+"
    r"|\b(?:set-location|cd|pushd|popd)\s+[^\s;&|]+\s*(?:;|&&)?\s*",
    re.IGNORECASE,
)


def _strip_paths_and_boilerplate(text: str) -> str:
    """Strip machine-local paths and shell boilerplate before slug crystallization."""
    cleaned = str(text or "")
    cleaned = _SHELL_BOILERPLATE_RE.sub(" ", cleaned)
    cleaned = _POSIX_HOME_RE.sub(" ", cleaned)
    cleaned = _WIN_DRIVE_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def _slugify(text: str, *, max_len: int = 48) -> str:
    cleaned = _strip_paths_and_boilerplate(text)
    slug = re.sub(r"[^a-z0-9]+", "-", cleaned.lower()).strip("-")
    if not slug:
        slug = "motif"
    return slug[:max_len].strip("-") or "motif"


def _compute_behavior_freedom(events_or_variants: Any) -> float:
    """Compute behavior freedom F using _primitives when available, else local fallback."""
    if _ext_compute_behavior_freedom is not None:
        try:
            val = _ext_compute_behavior_freedom(events_or_variants)
            if isinstance(val, bool) or not isinstance(val, (int, float)):
                raise ValueError(f"behavior freedom must be finite, got {val!r}")
            fval = float(val)
            if not math.isfinite(fval):
                raise ValueError(f"behavior freedom must be finite, got {val!r}")
            return float(max(0.0, min(1.0, fval)))
        except TypeError:
            pass

    if isinstance(events_or_variants, (int, float)) and not isinstance(events_or_variants, bool):
        fval = float(events_or_variants)
        if not math.isfinite(fval):
            raise ValueError(f"behavior freedom must be finite, got {events_or_variants!r}")
        return float(max(0.0, min(1.0, fval)))

    items = list(events_or_variants) if events_or_variants else []
    if len(items) <= 1:
        return 0.0

    # Measure normalized dispersion of step variants/arguments/outcomes across occurrences.
    counts = Counter(str(item) for item in items)
    unique = len(counts)
    if unique <= 1:
        return 0.0
    total = float(len(items))
    # Shannon entropy normalized by log(len(items)) so identical sequences => 0.0,
    # all-distinct sequences => 1.0.
    entropy = -sum((c / total) * math.log(c / total) for c in counts.values())
    max_entropy = math.log(total)
    return round(min(1.0, max(0.0, entropy / max_entropy)) if max_entropy > 0 else 0.0, 6)


def _normalize_event(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize schema_version 1.0 and 2.0 trace events into a uniform dict."""
    schema_version = str(raw.get("schema_version") or ("2.0" if "event_type" in raw or "command_skeleton" in raw else "1.0"))
    session_id = raw.get("session_id") or raw.get("conversation_id") or UNGROUPED_SESSION
    tool_name = str(raw.get("tool_name") or raw.get("event_type") or "unknown").strip() or "unknown"
    signature = str(raw.get("signature") or raw.get("command_skeleton") or tool_name).strip()
    exit_code = raw.get("exit_code")
    status = str(raw.get("status") or "").strip().lower()
    if exit_code is not None:
        try:
            exit_code_int: int | None = int(exit_code)
            is_ok = exit_code_int == 0
        except (TypeError, ValueError):
            exit_code_int = None
            is_ok = status == "ok"
    else:
        exit_code_int = None
        is_ok = status == "ok"

    argv_template = raw.get("argv_template")
    if isinstance(argv_template, list):
        argv_str = " ".join(str(a) for a in argv_template)
    elif isinstance(argv_template, str):
        argv_str = argv_template
    else:
        argv_str = ""

    metadata = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
    return {
        "schema_version": schema_version,
        "ts_utc": str(raw.get("ts_utc") or ""),
        "event_type": str(raw.get("event_type") or ""),
        "conversation_id": str(raw.get("conversation_id") or ""),
        "session_id": str(session_id),
        "tool_name": tool_name,
        "signature": signature,
        "cwd_rel": str(raw.get("cwd_rel") or ""),
        "target_path_rel": str(raw.get("target_path_rel") or ""),
        "argv_template": argv_template if isinstance(argv_template, list) else ([argv_str] if argv_str else []),
        "command_skeleton": str(raw.get("command_skeleton") or signature),
        "exit_code": exit_code_int,
        "duration_ms": raw.get("duration_ms"),
        "status": status or ("ok" if is_ok else "error"),
        "is_ok": is_ok,
        "fingerprint": str(raw.get("fingerprint") or ""),
        "metadata": metadata,
    }


def _classify_side_effect(steps: list[dict[str, Any]]) -> tuple[str, list[str]]:
    """Classify a motif's side-effect class and return any rejection reasons."""
    reasons: list[str] = []
    combined_parts: list[str] = []
    saw_git_branch = False
    saw_local_ops = False

    for step in steps:
        tool = str(step.get("tool_name") or "").lower()
        sig = str(step.get("signature") or "")
        skel = str(step.get("command_skeleton") or "")
        argv = " ".join(str(x) for x in step.get("argv_template") or [])
        target = str(step.get("target_path_rel") or "")
        blob = " ".join(p for p in (tool, sig, skel, argv, target) if p)
        combined_parts.append(blob)

        if _GIT_BRANCH_PATTERNS.search(blob):
            saw_git_branch = True
        elif tool not in _READ_ONLY_TOOLS:
            saw_local_ops = True

    combined = "\n".join(combined_parts)
    for label, pattern in _FORBIDDEN_PATTERNS:
        if pattern.search(combined):
            reasons.append(f"forbidden_side_effect:{label}")
    for label, pattern in _CANON_LAW_1_HOLLOWING_PATTERNS:
        if pattern.search(combined):
            reasons.append(f"canon_law_1_hollowing:{label}")

    if reasons:
        return "unbounded", reasons
    if saw_git_branch:
        return "git_branch", []
    if saw_local_ops:
        return "local_ops", []
    return "read_only", []


def _is_wal_trajectory_row(raw: dict[str, Any]) -> bool:
    """Return True if ``raw`` looks like a ``RecordedTrajectory`` WAL row."""
    return (
        isinstance(raw.get("steps"), list)
        and bool(raw.get("trajectory_id") or raw.get("workflow_name"))
    )


def _normalize_wal_trajectory(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand a ``RecordedTrajectory`` WAL row into normalized step events."""
    session_id = str(raw.get("trajectory_id") or UNGROUPED_SESSION)
    workflow_name = str(raw.get("workflow_name") or "")
    provenance = str(raw.get("provenance") or "")
    traj_ts = str(raw.get("started_at_utc") or raw.get("timestamp_utc") or "")
    events: list[dict[str, Any]] = []

    for step in raw.get("steps") or []:
        if not isinstance(step, dict):
            continue
        step_kind = str(step.get("step_kind") or "shell").strip() or "shell"
        if step_kind == "assertion":
            continue
        params = step.get("params") if isinstance(step.get("params"), dict) else {}
        raw_argv = params.get("argv")
        argv_template = [str(a) for a in raw_argv] if isinstance(raw_argv, list) else []
        action = str(step.get("action") or step_kind).strip() or step_kind
        if step_kind == "shell" and argv_template:
            command_skeleton = " ".join(argv_template)
            signature = command_skeleton
        else:
            command_skeleton = " ".join(argv_template) if argv_template else action
            signature = action

        exit_code_raw = step.get("exit_code")
        exit_code_int: int | None
        try:
            exit_code_int = int(exit_code_raw) if exit_code_raw is not None else None
        except (TypeError, ValueError):
            exit_code_int = None

        succeeded_raw = step.get("succeeded")
        if succeeded_raw is not None:
            is_ok = bool(succeeded_raw)
        elif exit_code_int is not None:
            is_ok = exit_code_int == 0
        else:
            is_ok = False

        latency_ms = step.get("latency_ms")
        cwd_rel = str(params.get("cwd") or "")
        events.append(
            {
                "schema_version": "wal.1.0",
                "ts_utc": str(step.get("started_at_utc") or traj_ts),
                "event_type": step_kind,
                "conversation_id": "",
                "session_id": session_id,
                "tool_name": step_kind,
                "signature": signature,
                "cwd_rel": cwd_rel,
                "target_path_rel": "",
                "argv_template": argv_template,
                "command_skeleton": command_skeleton,
                "exit_code": exit_code_int,
                "duration_ms": latency_ms,
                "latency_ms": latency_ms,
                "status": "ok" if is_ok else "error",
                "is_ok": is_ok,
                "fingerprint": str(step.get("stdout_sha256") or ""),
                "provenance": provenance,
                "metadata": {
                    "provenance": provenance,
                    "workflow_name": workflow_name,
                    "step_index": step.get("step_index"),
                    "step_kind": step_kind,
                },
            }
        )
    return events


_VALID_SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")

_DOMAIN_CANDIDATE_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(r"\bgit[\s_]+(?:status|diff|log|show)\b"),
        "git-workspace-inspect",
        "Inspect git repository status, diffs, or commit history.",
    ),
    (
        re.compile(r"\bgit[\s_]+(?:checkout|switch|branch|pull|push|merge|rebase|commit|fetch)\b"),
        "git-branch-sync",
        "Synchronize or update git branches and commits.",
    ),
    (
        re.compile(r"\b(?:pytest|unittest|test|jest|vitest)\b"),
        "run-test-suite",
        "Execute automated tests and verify results.",
    ),
    (
        re.compile(r"\b(?:ruff|flake8|mypy|eslint|lint|format|black)\b"),
        "code-quality-check",
        "Run linting, formatting, or static analysis checks.",
    ),
    (
        re.compile(r"\b(?:build|compile|make|cargo|npm|pip|wheel)\b"),
        "build-and-verify",
        "Build artifacts and verify compilation or packaging.",
    ),
    (
        re.compile(r"\b(?:read_file|grep|find|list|cat|ls|inspect|search)\b"),
        "codebase-inspect",
        "Read, search, and inspect source files or directories.",
    ),
    (
        re.compile(r"\b(?:python\d*|py)\b"),
        "python-script-workflow",
        "Run a recurring sequence of Python commands or scripts.",
    ),
)

_FALLBACK_CANDIDATES: tuple[tuple[str, str], ...] = (
    ("shell-ops-workflow", "Execute a recurring sequence of shell operations."),
    ("multi-step-dev-workflow", "Perform a multi-step software development workflow."),
    ("automated-cli-routine", "Run an automated command-line routine."),
)


def _build_motif_label_candidates(step_signatures: list[str], det_label: str) -> dict[str, str]:
    """Build 3..5 deterministic kebab-case label candidates for Jev choice selection."""
    candidates: dict[str, str] = {}
    if det_label and det_label != "motif" and _VALID_SLUG_RE.fullmatch(det_label):
        candidates[det_label] = "Literal command-sequence slug derived directly from the tool steps."

    joined = " ".join(str(sig) for sig in step_signatures).lower()
    for pattern, slug, description in _DOMAIN_CANDIDATE_RULES:
        if len(candidates) >= 5:
            break
        if pattern.search(joined) and slug not in candidates and _VALID_SLUG_RE.fullmatch(slug):
            candidates[slug] = description

    for slug, description in _FALLBACK_CANDIDATES:
        if len(candidates) >= 3:
            break
        if slug not in candidates and _VALID_SLUG_RE.fullmatch(slug):
            candidates[slug] = description

    return candidates


def _extract_label_from_answers(answers_node: Any) -> str:
    """Extract a candidate label string from a Jev ``answers`` payload."""
    entry: Any = None
    if isinstance(answers_node, Mapping):
        if "motif_label" in answers_node:
            entry = answers_node.get("motif_label")
        elif any(k in answers_node for k in ("choice", "answer", "label", "text", "probabilities")):
            entry = answers_node
        else:
            entry = next(iter(answers_node.values()), None)
    elif isinstance(answers_node, list):
        for item in answers_node:
            if isinstance(item, Mapping) and item.get("id") == "motif_label":
                entry = item
                break
        if entry is None:
            for item in answers_node:
                if isinstance(item, Mapping):
                    entry = item
                    break

    if isinstance(entry, str):
        return entry
    if not isinstance(entry, Mapping):
        return ""

    for key in ("choice", "answer", "label", "text"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    probs = entry.get("probabilities")
    if isinstance(probs, Mapping) and probs:
        best_key = ""
        best_val: float | None = None
        for k, v in probs.items():
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                continue
            fv = float(v)
            if not math.isfinite(fv):
                continue
            if best_val is None or fv > best_val:
                best_val = fv
                best_key = str(k)
        if best_key:
            return best_key
    return ""


def _label_motif_detailed(
    motif_id: str,
    step_signatures: list[str],
    *,
    use_jev: bool = False,
    no_jev: bool = True,
) -> tuple[str, str, str, dict[str, Any]]:
    """Return ``(label, label_source, jev_fallback_reason, jev_meta)``."""
    det_label = _slugify("-".join(sig.split(":")[0] for sig in step_signatures[:4]))
    if no_jev or not use_jev:
        return det_label, "deterministic", "", {}
    if _jev_ask_pack is None:
        reason = f"jev_adapter_unavailable: {_jev_import_error or 'ask_pack is None'}"
        return det_label, "deterministic_fallback", reason, {}

    try:
        candidates = _build_motif_label_candidates(step_signatures, det_label)
        state = {
            "motif_id": motif_id,
            "step_count": len(step_signatures),
            "step_signatures": list(step_signatures[:8]),
            "deterministic_label": det_label,
        }
        questions = [
            {
                "id": "motif_label",
                "type": "choice",
                "instructions": "Select the best concise kebab-case semantic label for this recurring tool motif.",
                "criteria": candidates,
            }
        ]
        resp = _jev_ask_pack(
            state,
            questions,
            caller_scope="smartscripts.motif_label",
            timeout_s=10.0,
        )

        # Duck-type JevDecision responses without importing jev_adapter at runtime.
        if hasattr(resp, "status") and hasattr(resp, "answer") and not isinstance(resp, (dict, str)):
            meta: dict[str, Any] = {}
            for key in ("answered_model", "requested_model", "call_id", "latency_ms", "status"):
                val = getattr(resp, key, None)
                if val is not None:
                    meta[key] = val
            if hasattr(resp, "receipt_emitted"):
                meta["receipt_emitted"] = bool(getattr(resp, "receipt_emitted"))

            status = getattr(resp, "status", None)
            answer = getattr(resp, "answer", None)
            if status != "ok" or answer is None:
                detail = getattr(resp, "fallback_reason", None) or getattr(resp, "error_code", None) or "no_answer"
                return det_label, "deterministic_fallback", f"jev_{status}: {detail}", meta

            answer_node = answer.get("answers", answer) if isinstance(answer, Mapping) else answer
            candidate = answer_node if isinstance(answer_node, str) else _extract_label_from_answers(answer_node)
            slug = _slugify(candidate) if candidate.strip() else ""
            if slug and (slug != "motif" or "motif" in candidates):
                return slug, "jev", "", meta
            return det_label, "deterministic_fallback", f"jev_invalid_label: {candidate!r}", meta

        candidate = ""
        if isinstance(resp, dict):
            if "answers" in resp:
                candidate = _extract_label_from_answers(resp["answers"])
            else:
                candidate = str(resp.get("label") or resp.get("text") or resp.get("answer") or "")
            slug = _slugify(candidate) if candidate.strip() else ""
            if slug and slug != "motif":
                return slug, "jev", "", {}
            if resp.get("error"):
                return det_label, "deterministic_fallback", f"jev_error_response: {resp.get('error')}", {}
            return det_label, "deterministic_fallback", f"jev_invalid_label: {candidate!r}", {}
        if isinstance(resp, str):
            candidate = resp
        slug = _slugify(candidate) if candidate.strip() else ""
        if slug and slug != "motif":
            return slug, "jev", "", {}
        return det_label, "deterministic_fallback", f"jev_invalid_label: {candidate!r}", {}
    except Exception as exc:
        return det_label, "deterministic_fallback", f"{type(exc).__name__}: {exc}", {}


def _label_motif_with_reason(
    motif_id: str,
    step_signatures: list[str],
    *,
    use_jev: bool = False,
    no_jev: bool = True,
) -> tuple[str, str, str]:
    """Return ``(label, label_source, jev_fallback_reason)``."""
    label, label_source, jev_fallback_reason, _meta = _label_motif_detailed(
        motif_id,
        step_signatures,
        use_jev=use_jev,
        no_jev=no_jev,
    )
    return label, label_source, jev_fallback_reason


def _label_motif(
    motif_id: str,
    step_signatures: list[str],
    *,
    use_jev: bool = False,
    no_jev: bool = True,
) -> tuple[str, str]:
    """Return ``(label, label_source)`` using Jev if enabled, else deterministic slug."""
    label, label_source, _reason = _label_motif_with_reason(
        motif_id,
        step_signatures,
        use_jev=use_jev,
        no_jev=no_jev,
    )
    return label, label_source


def _load_motifs_store(store_dir: Path) -> dict[str, Any]:
    path = store_dir / MOTIFS_FILENAME
    data = _read_json_file(path)
    if data and isinstance(data.get("motifs"), dict):
        return data
    return {"schema_version": "1.0", "updated_utc": _utc_now(), "motifs": {}}


def _save_motifs_store(store_dir: Path, store_data: dict[str, Any]) -> Path:
    store_data["updated_utc"] = _utc_now()
    path = store_dir / MOTIFS_FILENAME
    _atomic_write_json(path, store_data)
    return path


def _scrub_local_paths(text: str) -> str:
    """Replace machine-local home/drive prefixes with portable placeholders (Bucket-A hygiene)."""
    cleaned = str(text or "")
    cleaned = _POSIX_HOME_RE.sub("<HOME>", cleaned)
    cleaned = _WIN_DRIVE_RE.sub("<LOCAL_PATH>/", cleaned)
    return cleaned


def _build_motif_steps(representative: list[dict[str, Any]]) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    for idx, ev in enumerate(representative):
        raw_argv = ev.get("argv_template", [])
        argv_template = [_scrub_local_paths(str(a)) for a in raw_argv] if isinstance(raw_argv, list) else []
        steps.append(
            {
                "index": idx,
                "tool_name": ev["tool_name"],
                "signature": _scrub_local_paths(ev["signature"]),
                "command_skeleton": _scrub_local_paths(ev["command_skeleton"]),
                "argv_template": argv_template,
                "cwd_rel": _scrub_local_paths(ev.get("cwd_rel", "")),
                "target_path_rel": _scrub_local_paths(ev.get("target_path_rel", "")),
            }
        )
    return steps


def mine_traces(
    traces_path: str | Path,
    *,
    cursor_path: str | Path | None = None,
    store_dir: str | Path | None = None,
    min_support: int = 3,
    min_success: float = 0.85,
    max_freedom: float = 0.35,
    no_jev: bool = True,
    use_jev: bool = False,
) -> dict[str, Any]:
    """Incrementally mine ``cognitive_traces.jsonl`` using an atomic cursor."""
    if isinstance(min_support, bool) or type(min_support) is not int or min_support < 1:
        raise ValueError(f"min_support must be an exact int >= 1, got {min_support!r}")
    if (
        isinstance(min_success, bool)
        or not isinstance(min_success, (int, float))
        or not math.isfinite(float(min_success))
        or not (0.0 <= float(min_success) <= 1.0)
    ):
        raise ValueError(f"min_success must be a finite number in [0.0, 1.0], got {min_success!r}")
    if (
        isinstance(max_freedom, bool)
        or not isinstance(max_freedom, (int, float))
        or not math.isfinite(float(max_freedom))
        or not (0.0 <= float(max_freedom) <= 1.0)
    ):
        raise ValueError(f"max_freedom must be a finite number in [0.0, 1.0], got {max_freedom!r}")

    traces_p = Path(traces_path)
    store_p = Path(store_dir) if store_dir is not None else None
    if cursor_path is not None:
        cursor_p = Path(cursor_path)
    elif store_p is not None:
        cursor_p = store_p / CURSOR_FILENAME
    else:
        cursor_p = traces_p.parent / CURSOR_FILENAME

    if not traces_p.is_file():
        raise FileNotFoundError(f"Traces file not found: {traces_p}")

    stat = traces_p.stat()
    inode = int(getattr(stat, "st_ino", 0))
    file_size = int(stat.st_size)
    head_sha256 = _compute_head_sha256(traces_p)

    prev_cursor = _read_json_file(cursor_p)
    byte_offset = 0
    cursor_reset = False
    tail_line_sha256 = prev_cursor.get("tail_line_sha256", "") if prev_cursor else ""

    if prev_cursor is not None:
        raw_offset = prev_cursor.get("byte_offset", 0)
        raw_inode = prev_cursor.get("inode", -1)
        if (
            type(raw_offset) is int
            and raw_offset >= 0
            and type(raw_inode) is int
        ):
            prev_offset = raw_offset
            prev_inode = raw_inode
            prev_head = str(prev_cursor.get("head_sha256", ""))
            if (file_size >= prev_offset) and (inode == prev_inode or head_sha256 == prev_head):
                byte_offset = prev_offset
            else:
                byte_offset = 0
                tail_line_sha256 = ""
                cursor_reset = True
        else:
            byte_offset = 0
            tail_line_sha256 = ""
            cursor_reset = True

    events: list[dict[str, Any]] = []
    skipped_lines = 0
    new_offset = byte_offset

    with traces_p.open("rb") as fh:
        fh.seek(byte_offset)
        while True:
            line_start = fh.tell()
            raw_line = fh.readline()
            if not raw_line:
                break
            if not raw_line.endswith(b"\n"):
                # Incomplete trailing line: do not advance cursor past it.
                new_offset = line_start
                break
            line_text = raw_line.decode("utf-8", errors="replace").strip()
            if not line_text:
                new_offset = fh.tell()
                continue
            try:
                parsed = json.loads(line_text)
            except json.JSONDecodeError:
                skipped_lines += 1
                new_offset = fh.tell()
                continue
            if not isinstance(parsed, dict):
                skipped_lines += 1
                new_offset = fh.tell()
                continue
            if _is_wal_trajectory_row(parsed):
                events.extend(_normalize_wal_trajectory(parsed))
            else:
                events.append(_normalize_event(parsed))
            tail_line_sha256 = _sha256_bytes(raw_line.rstrip(b"\r\n"))
            new_offset = fh.tell()

    # Persist updated cursor atomically.
    cursor_payload = {
        "inode": inode,
        "byte_offset": new_offset,
        "file_size": file_size,
        "head_sha256": head_sha256,
        "tail_line_sha256": tail_line_sha256,
        "updated_utc": _utc_now(),
    }
    _atomic_write_json(cursor_p, cursor_payload)

    # Group events strictly by session_id / conversation_id.
    sessions: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in events:
        sessions[ev["session_id"]].append(ev)

    # Extract candidate multi-step motifs (length 2..5).
    candidates: dict[tuple[str, ...], list[list[dict[str, Any]]]] = defaultdict(list)
    for sess_id in sorted(sessions.keys()):
        sess_events = sessions[sess_id]
        n = len(sess_events)
        if n < DEFAULT_WINDOW_MIN:
            continue
        for window in range(DEFAULT_WINDOW_MIN, min(DEFAULT_WINDOW_MAX, n) + 1):
            for i in range(0, n - window + 1):
                chunk = sess_events[i : i + window]
                key = tuple(ev["signature"] for ev in chunk)
                candidates[key].append(chunk)

    admitted_motifs: list[dict[str, Any]] = []
    rejected_motifs: list[dict[str, Any]] = []

    for sig_tuple, occurrences in sorted(candidates.items(), key=lambda kv: (-len(kv[1]), -len(kv[0]), kv[0])):
        support = len(occurrences)
        success_count = sum(1 for occ in occurrences if all(ev["is_ok"] for ev in occ))
        success_rate = round(success_count / support, 6) if support else 0.0

        # Build variant fingerprint strings for behavior freedom calculation.
        variants = [
            "|".join(
                f"{ev['tool_name']}:{ev['command_skeleton']}:{ev.get('target_path_rel','')}"
                for ev in occ
            )
            for occ in occurrences
        ]
        behavior_freedom = _compute_behavior_freedom(sorted(variants))

        representative = occurrences[0]
        steps = _build_motif_steps(representative)
        side_effect_class, side_effect_reasons = _classify_side_effect(representative)

        rejection_reasons: list[str] = list(side_effect_reasons)
        if support < min_support:
            rejection_reasons.append(f"support:{support}<{min_support}")
        if success_rate < min_success:
            rejection_reasons.append(f"success_rate:{success_rate}<{min_success}")
        if behavior_freedom > max_freedom:
            rejection_reasons.append(f"behavior_freedom:{behavior_freedom}>{max_freedom}")
        if side_effect_class not in ALLOWED_SIDE_EFFECT_CLASSES:
            if not side_effect_reasons:
                rejection_reasons.append(f"side_effect_class:{side_effect_class}")

        motif_id = "motif-" + _sha256_text("||".join(sig_tuple))[:12]

        if rejection_reasons:
            rejected_motifs.append(
                {
                    "motif_id": motif_id,
                    "signatures": list(sig_tuple),
                    "support": support,
                    "success_rate": success_rate,
                    "behavior_freedom": behavior_freedom,
                    "side_effect_class": side_effect_class,
                    "reasons": rejection_reasons,
                }
            )
            continue

        label, label_source, jev_fallback_reason, jev_meta = _label_motif_detailed(
            motif_id,
            list(sig_tuple),
            use_jev=use_jev,
            no_jev=no_jev,
        )
        exec_provenances = sorted(
            {
                str(ev.get("provenance") or "")
                for occ in occurrences
                for ev in occ
                if ev.get("provenance")
            }
        )
        motif_provenance: dict[str, Any] = {
            "source_traces": traces_p.name,
            "mined_utc": _utc_now(),
            "cursor_byte_offset": new_offset,
            "schema_versions": sorted({ev["schema_version"] for occ in occurrences for ev in occ}),
        }
        if exec_provenances:
            motif_provenance["execution_provenances"] = exec_provenances
        motif_record: dict[str, Any] = {
            "motif_id": motif_id,
            "label": label,
            "label_source": label_source,
            "signatures": list(sig_tuple),
            "steps": steps,
            "support": support,
            "success_count": success_count,
            "success_rate": success_rate,
            "behavior_freedom": behavior_freedom,
            "side_effect_class": side_effect_class,
            "session_ids": sorted({occ[0]["session_id"] for occ in occurrences}),
            "provenance": motif_provenance,
        }
        if use_jev and not no_jev:
            motif_record["jev_fallback_reason"] = jev_fallback_reason
        elif jev_fallback_reason:
            motif_record["jev_fallback_reason"] = jev_fallback_reason
        if jev_meta:
            if jev_meta.get("answered_model"):
                motif_record["jev_model"] = jev_meta["answered_model"]
            if jev_meta.get("call_id"):
                motif_record["jev_call_id"] = jev_meta["call_id"]
            if "receipt_emitted" in jev_meta:
                motif_record["jev_receipt_emitted"] = bool(jev_meta["receipt_emitted"])
            if jev_meta.get("latency_ms") is not None:
                raw_lat = jev_meta["latency_ms"]
                if (
                    isinstance(raw_lat, (int, float))
                    and not isinstance(raw_lat, bool)
                    and math.isfinite(float(raw_lat))
                    and float(raw_lat) >= 0.0
                ):
                    motif_record["jev_latency_ms"] = float(raw_lat)
        admitted_motifs.append(motif_record)

    motifs_store_path: str | None = None
    if store_p is not None:
        store_data = _load_motifs_store(store_p)
        for m in admitted_motifs:
            store_data["motifs"][m["motif_id"]] = m
        saved_path = _save_motifs_store(store_p, store_data)
        motifs_store_path = str(saved_path)

    return {
        "traces_path": str(traces_p),
        "cursor_path": str(cursor_p),
        "cursor_reset": cursor_reset,
        "byte_offset_start": byte_offset,
        "byte_offset_end": new_offset,
        "bytes_read": max(0, new_offset - byte_offset),
        "events_read": len(events),
        "skipped_lines": skipped_lines,
        "sessions_seen": len(sessions),
        "candidates_total": len(candidates),
        "admitted_count": len(admitted_motifs),
        "rejected_count": len(rejected_motifs),
        "admitted": admitted_motifs,
        "rejected": rejected_motifs,
        "motifs_store_path": motifs_store_path,
    }


def load_motif(motif_id: str, *, store_dir: str | Path) -> dict[str, Any]:
    """Load an admitted motif record by ID from ``<store_dir>/motifs.json``."""
    store_p = Path(store_dir)
    store_data = _load_motifs_store(store_p)
    motifs = store_data.get("motifs", {})
    if motif_id not in motifs:
        raise KeyError(f"Motif not found in {store_p / MOTIFS_FILENAME}: {motif_id}")
    return dict(motifs[motif_id])


def compile_motif_to_store(
    motif_id: str,
    *,
    store_dir: str | Path,
    out_dir: str | Path | None = None,
    allow_synthetic: bool = False,
) -> dict[str, Any]:
    """Compile an admitted motif into a manifest v2.1 skill package."""
    store_p = Path(store_dir)
    motif = load_motif(motif_id, store_dir=store_p)

    steps = motif.get("steps")
    if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
        raise ValueError(f"Motif {motif_id} has malformed steps; expected list of dicts.")
    if len(steps) < 2 and not allow_synthetic:
        raise ValueError(f"Motif {motif_id} has fewer than 2 steps; refusing to compile.")
    for metric_name in ("behavior_freedom", "support", "success_rate"):
        if metric_name in motif:
            mval = motif[metric_name]
            if isinstance(mval, bool) or not isinstance(mval, (int, float)) or not math.isfinite(float(mval)):
                raise ValueError(f"Motif {motif_id} has non-finite {metric_name}: {mval!r}")

    label = _slugify(str(motif.get("label") or motif_id))
    skill_id = f"{label}-{motif_id.removeprefix('motif-')[:8]}"
    try:
        from fractalpus.smartscripts.store_gc import is_noise_skill_id

        is_noise, noise_reason = is_noise_skill_id(
            skill_id,
            manifest_data={"steps": list(steps)},
        )
        if is_noise:
            raise ValueError(
                f"JIT noise filter rejected {skill_id!r} ({noise_reason})"
            )
    except ImportError:
        pass
    target_dir = Path(out_dir) if out_dir is not None else store_p / skill_id
    target_dir.mkdir(parents=True, exist_ok=True)

    typed_inputs: list[dict[str, Any]] = []
    if any(s.get("target_path_rel") for s in steps):
        typed_inputs.append({"name": "target_path", "type": "path", "required": True})
    if any(s.get("cwd_rel") for s in steps):
        typed_inputs.append({"name": "cwd", "type": "path", "required": False})

    preconditions = [
        {"kind": "side_effect_bounded", "allowed": sorted(ALLOWED_SIDE_EFFECT_CLASSES)},
        {"kind": "steps_present", "min_steps": 2},
    ]
    postconditions = [
        {"kind": "all_steps_exit_zero"},
        {"kind": "behavior_freedom_within", "max_freedom": motif.get("behavior_freedom", 0.35)},
    ]

    # Commit point is the first mutating step, or last step for read-only motifs.
    commit_point_index = len(steps) - 1
    for idx, s in enumerate(steps):
        if str(s.get("tool_name", "")).lower() not in _READ_ONLY_TOOLS:
            commit_point_index = idx
            break

    manifest: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "compiler_abi": COMPILER_ABI,
        "fractalpus_version_compat": FRACTALPUS_VERSION_COMPAT,
        "auto_reverify_on_upgrade": True,
        "skill_id": skill_id,
        "motif_id": motif_id,
        "label": motif.get("label", label),
        "label_source": motif.get("label_source", "deterministic"),
        "side_effect_class": motif.get("side_effect_class", "local_ops"),
        "typed_inputs": typed_inputs,
        "preconditions": preconditions,
        "postconditions": postconditions,
        "steps": steps,
        "commit_point_index": commit_point_index,
        "deopt_policy": {
            "on_precondition_fail": "fallback_to_agent",
            "on_step_error": "abort_and_report",
            "on_postcondition_fail": "quarantine_skill",
        },
        "metrics": {
            "support": motif.get("support", 0),
            "success_rate": motif.get("success_rate", 0.0),
            "behavior_freedom": motif.get("behavior_freedom", 0.0),
        },
        "provenance": {
            **(motif.get("provenance") if isinstance(motif.get("provenance"), dict) else {}),
            "compiled_utc": _utc_now(),
            "synthetic": bool(allow_synthetic),
        },
    }

    manifest_path = target_dir / MANIFEST_FILENAME
    _atomic_write_json(manifest_path, manifest)

    return {
        "skill_id": skill_id,
        "motif_id": motif_id,
        "skill_dir": str(target_dir),
        "manifest_path": str(manifest_path),
        "manifest": manifest,
    }


__all__ = [
    "COMPILER_ABI",
    "CURSOR_FILENAME",
    "MANIFEST_VERSION",
    "MOTIFS_FILENAME",
    "compile_motif_to_store",
    "load_motif",
    "mine_traces",
]
