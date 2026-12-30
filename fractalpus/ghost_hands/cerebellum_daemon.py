"""Live Procedural Cerebellum Trajectory Recorder & <50ms Self-Healing SmartScript Distiller.

Composes:
- ``fractalpus.smartscripts.trajectory_cerebellum`` (schema, Tier-B gate, clustering,
  SHA-256-sealed compilation, drift detection, replay engine)
- ``fractalpus.ghost_hands.tier_policy`` (fail-closed Tier A / Tier B enforcement)
- ``fractalpus.ghost_hands.grounding_cascade`` (local AXTree / visual grounding + hosted Jev escalation)
- ``fractalpus.jev_adapter`` (hosted ``jev-1.16.0`` Vision adapter)
- ``fractalpus.budget.ledger`` (SSOT model ID and cost estimation)

Hard Privacy Rail:
- All logs, daemon state, and compiled playbooks live under ``.ops/cerebellum/``
  (or caller-supplied private temp directory).
- Raw screenshot bytes, ``data:image/`` URIs, ``*.ghost-hands-capture.*`` paths, host user
  paths, and secrets (passwords/API keys/tokens) are redacted BEFORE persistence.
"""

from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.ghost_hands.grounding_cascade import (
    EXECUTION_KIND_LOCAL,
    GroundingReceipt,
    GroundingTarget,
    TIER_0_AXTREE,
    TIER_1_VISUAL_LOCAL,
    TIER_2_HOSTED_JEV,
    TieredGroundingCascade,
)
from fractalpus.ghost_hands.tier_policy import ActionTier, PolicyDecision, TierPolicy
from fractalpus.smartscripts.cerebellum_compiler import (
    ActionSpaceDemotionCompiler,
    DemotionEquivalenceVerifier,
    DemotionReport,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    ActionTrajectory,
    BrowserAnchor,
    CerebellumError,
    CliAnchor,
    CompiledPlaybook,
    DEFAULT_LOCAL_REPLAY_SLA_MS,
    DEFAULT_SLA_MS,
    DesktopAnchor,
    DriftResolution,
    DriftResolver,
    DriftSignal,
    HOSTED_JEV_VISION_EXECUTION_KIND,
    HealProvenanceReceipt,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    PlaybookIntegrityError,
    PlaybookVerificationReceipt,
    ProceduralCerebellumCompiler,
    ProceduralCerebellumEngine,
    StepExecutor,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    cluster_trajectories,
    is_tier_b_blocked_step,
    normalize_trajectory,
)

__all__ = [
    "GHOST_HANDS_OUTCOMES_FILENAME",
    "DEFAULT_CEREBELLUM_DIR",
    "DEFAULT_LOCAL_REPLAY_SLA_MS",
    "EXECUTION_KIND_LOCAL",
    "HOSTED_JEV_VISION_EXECUTION_KIND",
    "TRAJECTORIES_FILENAME",
    "DAEMON_STATE_FILENAME",
    "PLAYBOOKS_DIRNAME",
    "ReplayReceipt",
    "DistillationCycleReport",
    "PlaybookStore",
    "LiveTrajectoryRecorder",
    "HostedJevDriftResolverAdapter",
    "CerebellumDistillerDaemon",
    "SelfHealingReplayRunner",
    "append_ghost_hands_outcome_record",
    "build_ghost_hands_trajectory_record",
    "outcome_record_to_trajectory",
    "redact_sensitive_payload",
    "resolve_outcomes_log_path",
]

GHOST_HANDS_OUTCOMES_FILENAME = "ghost_hands_outcomes.jsonl"
DEFAULT_CEREBELLUM_DIR = Path(".ops") / "cerebellum"
TRAJECTORIES_FILENAME = "trajectories.jsonl"
DAEMON_STATE_FILENAME = "daemon_state.json"
PLAYBOOKS_DIRNAME = "playbooks"

_RAW_IMAGE_KEYS: frozenset[str] = frozenset(
    {
        "image",
        "image_bytes",
        "screenshot",
        "screenshot_bytes",
        "frame_bytes",
        "raw_bytes",
        "data_uri",
        "capture_bytes",
        "video_bytes",
    }
)

_SENSITIVE_FIELD_KEYS: frozenset[str] = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "secret",
        "token",
        "api_key",
        "apikey",
        "access_token",
        "refresh_token",
        "auth_token",
        "authorization",
        "client_secret",
        "private_key",
        "bearer",
        "cookie",
        "set_cookie",
        "session_token",
        "cvv",
        "cvc",
        "card_number",
        "pin",
        "ssn",
        "otp",
        "totp",
        "passcode",
        "verification_code",
    }
)

_SENSITIVE_URL_PARAM_KEYS: frozenset[str] = _SENSITIVE_FIELD_KEYS | frozenset(
    {
        "code",
        "token",
        "access_token",
        "id_token",
        "refresh_token",
        "auth",
        "key",
        "api_key",
        "apikey",
        "secret",
        "password",
        "passwd",
        "pwd",
        "session",
        "session_id",
        "sid",
        "sig",
        "signature",
        "credential",
        "jwt",
        "otp",
        "totp",
        "passcode",
        "verification_code",
    }
)

_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)

_SECRET_TEXT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bghp_[A-Za-z0-9]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{6,}\b"), "<REDACTED>"),
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{6,}\b"), "<REDACTED>"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{4,}"), r"\1<REDACTED>"),
    (re.compile(r"(?i)((?:password|passwd|api_key|apikey|secret|token|pin|otp|cvv|cvc|ssn)\s*[:=]\s*)['\"]?[^\s'\",;&}]+['\"]?"), r"\1<REDACTED>"),
)

_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+")
_MAC_USER_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/Users/[^/\s'\"]+")
_LINUX_HOME_PATH_RE = re.compile(r"(?<![A-Za-z0-9_.-])/home/[^/\s'\"]+")
_DATA_IMAGE_RE = re.compile(r"data\s*:\s*image/", re.IGNORECASE)
_GHOST_HANDS_CAPTURE_RE = re.compile(r"\.ghost-hands-capture\.(?:png|jpe?g|webp|mp4|bmp)", re.IGNORECASE)

_JEV_KEY_ENV_VARS: tuple[str, ...] = (
    "TYPESAFE_API_KEY",
    "JEV_API_KEY",
    "FRACTALPUS_JEV_API_KEY",
)


def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _redact_query_string(query: str) -> str:
    if not query or "=" not in query:
        return query
    from urllib.parse import parse_qsl, urlencode

    pairs = parse_qsl(query, keep_blank_values=True)
    changed = False
    out_pairs: list[tuple[str, str]] = []
    for k, v in pairs:
        norm_k = k.strip().lower().replace("-", "_")
        if norm_k in _SENSITIVE_URL_PARAM_KEYS and v and v != "<REDACTED>":
            out_pairs.append((k, "<REDACTED>"))
            changed = True
        else:
            out_pairs.append((k, v))
    if not changed:
        return query
    return urlencode(out_pairs, safe="<>")


def _redact_single_url(url_text: str) -> str:
    from urllib.parse import urlsplit, urlunsplit

    try:
        parts = urlsplit(url_text)
    except Exception:
        return url_text
    new_query = _redact_query_string(parts.query)
    new_fragment = parts.fragment
    if new_fragment and "=" in new_fragment:
        if "?" in new_fragment:
            frag_prefix, frag_query = new_fragment.split("?", 1)
            new_fragment = f"{frag_prefix}?{_redact_query_string(frag_query)}"
        else:
            new_fragment = _redact_query_string(new_fragment)
    if new_query == parts.query and new_fragment == parts.fragment:
        return url_text
    return urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, new_fragment))


def _redact_url_params_in_text(text: str) -> str:
    if "?" not in text and "#" not in text:
        return text
    if "://" in text:
        return _URL_IN_TEXT_RE.sub(lambda m: _redact_single_url(m.group(0)), text)
    if "=" in text and (text.startswith("/") or text.startswith("?") or text.startswith("#")):
        return _redact_single_url(text)
    return text


def _redact_string(text: str) -> str:
    if _DATA_IMAGE_RE.search(text):
        return "<REDACTED_IMAGE_DATA_URI>"
    out = _WIN_USER_PATH_RE.sub("<USER_HOME>", text)
    out = _MAC_USER_PATH_RE.sub("<USER_HOME>", out)
    out = _LINUX_HOME_PATH_RE.sub("<USER_HOME>", out)
    if _GHOST_HANDS_CAPTURE_RE.search(out):
        out = "<REDACTED_PRIVATE_CAPTURE>"
    out = _redact_url_params_in_text(out)
    for pattern, repl in _SECRET_TEXT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _is_sensitive_field(key: str) -> bool:
    norm = key.strip().lower().replace("-", "_")
    return norm in _SENSITIVE_FIELD_KEYS


def redact_sensitive_payload(value: Any, *, redact_all_strings: bool = False) -> Any:
    """Recursively scrub raw captures, host user paths, and credentials before disk writes."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return "<REDACTED_BYTES>"
    if isinstance(value, str):
        if redact_all_strings and value:
            return "<REDACTED>"
        return _redact_string(value)
    if redact_all_strings and isinstance(value, (bool, int, float)):
        return "<REDACTED>"
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for raw_k, raw_v in value.items():
            key = str(raw_k)
            key_lower = key.strip().lower().replace("-", "_")
            if key_lower in _RAW_IMAGE_KEYS:
                continue
            if _is_sensitive_field(key_lower):
                if raw_v is None:
                    cleaned[key] = None
                elif isinstance(raw_v, str):
                    cleaned[key] = "<REDACTED>" if raw_v else ""
                elif isinstance(raw_v, (Mapping, list, tuple)):
                    cleaned[key] = redact_sensitive_payload(raw_v, redact_all_strings=True)
                else:
                    cleaned[key] = "<REDACTED>"
            else:
                cleaned[key] = redact_sensitive_payload(raw_v, redact_all_strings=redact_all_strings)
        return cleaned
    if isinstance(value, list):
        return [redact_sensitive_payload(item, redact_all_strings=redact_all_strings) for item in value]
    if isinstance(value, tuple):
        return [redact_sensitive_payload(item, redact_all_strings=redact_all_strings) for item in value]
    return copy.deepcopy(value)


def _has_configured_jev_key() -> bool:
    return any(bool(os.environ.get(name, "").strip()) for name in _JEV_KEY_ENV_VARS)


def _resolve_state_dir(state_dir: Path | str | None, repo_root: Path | str | None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return root / DEFAULT_CEREBELLUM_DIR


_VALID_GHOST_HANDS_SURFACES: frozenset[str] = frozenset({"browser", "desktop", "cli"})
_TIER_B_QUARANTINE_VALUES: frozenset[str] = frozenset(
    {"TIER_B_HUMAN_CONFIRM", "TIER_B", "TIER_B_QUARANTINED", "BLOCKED"}
)


def _has_quarantine_marker(value: Any) -> bool:
    """Recursively inspect mappings/lists/tuples for Tier-B or Bucket-A markers."""
    if isinstance(value, Mapping):
        for raw_k, raw_v in value.items():
            key = str(raw_k).strip().lower()
            if key == "tier" and isinstance(raw_v, str) and raw_v.strip().upper() in _TIER_B_QUARANTINE_VALUES:
                return True
            if key == "bucket" and isinstance(raw_v, str) and raw_v.strip().upper() == "A":
                return True
            if key in {"tier_b_quarantined", "requires_human_handoff"} and raw_v is True:
                return True
            if _has_quarantine_marker(raw_v):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_has_quarantine_marker(item) for item in value)
    return False


def _first_line_sha256(path: Path) -> str:
    with open(path, "rb") as handle:
        first_line = handle.readline(65536)
    return hashlib.sha256(first_line).hexdigest() if first_line else ""

_VALID_ACTION_VERBS: dict[str, frozenset[str]] = {
    "browser": frozenset({"navigate", "click", "type", "press", "scroll", "select", "assert_dom", "wait_selector"}),
    "desktop": frozenset({"click", "double_click", "right_click", "type", "hotkey", "drag", "scroll", "invoke", "focus_window", "assert"}),
    "cli": frozenset({"exec", "assert_exit", "assert_stdout"}),
}

_ACTION_ALIASES: dict[str, dict[str, str]] = {
    "browser": {
        "goto": "navigate",
        "open": "navigate",
        "visit": "navigate",
        "browse": "navigate",
        "extract": "navigate",
        "fetch": "navigate",
        "read": "navigate",
        "get": "navigate",
        "search": "navigate",
        "fill": "type",
        "input": "type",
        "enter_text": "type",
        "keypress": "press",
        "key": "press",
        "hotkey": "press",
        "click_text": "click",
        "click_selector": "click",
        "tap": "click",
        "wait": "wait_selector",
        "wait_for": "wait_selector",
        "assert": "assert_dom",
        "verify": "assert_dom",
    },
    "desktop": {
        "fill": "type",
        "input": "type",
        "press": "hotkey",
        "key": "hotkey",
        "focus": "focus_window",
        "activate": "focus_window",
        "verify": "assert",
    },
    "cli": {
        "run": "exec",
        "execute": "exec",
        "command": "exec",
        "shell": "exec",
        "invoke": "exec",
        "assert": "assert_stdout",
    },
}


def resolve_outcomes_log_path(
    *,
    outcomes_log_path: Path | str | None = None,
    ops_dir: Path | str | None = None,
    state_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Resolve the canonical ``ghost_hands_outcomes.jsonl`` path."""
    if outcomes_log_path is not None:
        return Path(outcomes_log_path)
    if ops_dir is not None:
        return Path(ops_dir) / GHOST_HANDS_OUTCOMES_FILENAME
    env_ops = os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
    if env_ops:
        return Path(env_ops) / GHOST_HANDS_OUTCOMES_FILENAME
    if state_dir is not None:
        s = Path(state_dir)
        if s.name == "cerebellum":
            return s.parent / GHOST_HANDS_OUTCOMES_FILENAME
        return s / GHOST_HANDS_OUTCOMES_FILENAME
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return root / ".ops" / GHOST_HANDS_OUTCOMES_FILENAME


def _derive_ghost_hands_record_id(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"ghost_hands-{digest}"


_INGEST_PATH_LOCKS_GUARD = threading.Lock()
_INGEST_PATH_LOCKS: dict[str, threading.RLock] = {}


def _get_ingest_path_lock(path: Path) -> threading.RLock:
    key = str(path.resolve())
    with _INGEST_PATH_LOCKS_GUARD:
        lock = _INGEST_PATH_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _INGEST_PATH_LOCKS[key] = lock
        return lock


@contextmanager
def _file_lock(lock_path: Path, timeout_sec: float = 30.0, stale_sec: float = 30.0) -> Iterator[None]:
    """Cross-process exclusive file lock using atomic O_CREAT|O_EXCL with stale reclamation."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.1, float(timeout_sec))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        if os.name == "nt":
            import msvcrt

            try:
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"0")
            except OSError:
                pass
            while not locked:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring file lock: {lock_path}")
                    time.sleep(0.01)
        else:
            import fcntl

            while not locked:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"Timed out acquiring file lock: {lock_path}")
                    time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass


def build_ghost_hands_trajectory_record(
    *,
    surface: str,
    action_sequence: Sequence[Mapping[str, Any]],
    dom_or_ax_anchors: Any = None,
    outcome_verified: bool = False,
    trajectory_id: str | None = None,
    workflow_name: str | None = None,
    tier: str = "TIER_A_AUTONOMOUS",
    provenance: str = "live_execution",
    source_tier: str = "ghost_hands",
    inputs: Mapping[str, Any] | None = None,
    outputs: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
    latency_ms: float = 0.0,
    timestamp_utc: str | None = None,
) -> dict[str, Any]:
    """Build a redacted ``ghost_hands_trajectory.v1`` record for ``ghost_hands_outcomes.jsonl``."""
    if type(outcome_verified) is not bool:
        raise ValueError(
            f"outcome_verified must be a bool, got {outcome_verified!r} ({type(outcome_verified).__name__})"
        )

    surface_norm = str(surface or "").strip().lower()
    ts = str(timestamp_utc or _utc_now_iso())
    wf_name = str(workflow_name or f"{source_tier}.{surface_norm}")

    raw_seq_list = list(action_sequence or [])
    safe_raw_seq = redact_sensitive_payload(raw_seq_list)
    norm_steps: list[dict[str, Any]] = []
    any_step_quarantined = False
    for idx, raw_step in enumerate(safe_raw_seq):
        if not isinstance(raw_step, Mapping):
            continue
        orig_step = raw_seq_list[idx] if idx < len(raw_seq_list) and isinstance(raw_seq_list[idx], Mapping) else raw_step
        if "succeeded" in orig_step and type(orig_step["succeeded"]) is not bool:
            raise ValueError(
                f"step[{idx}].succeeded must be a bool, got {orig_step['succeeded']!r} ({type(orig_step['succeeded']).__name__})"
            )
        if "succeeded" in raw_step and type(raw_step["succeeded"]) is not bool:
            raise ValueError(
                f"step[{idx}].succeeded must be a bool, got {raw_step['succeeded']!r} ({type(raw_step['succeeded']).__name__})"
            )
        step_modality = str(raw_step.get("modality") or surface_norm).strip().lower()
        step_meta: dict[str, Any] = (
            redact_sensitive_payload(dict(raw_step.get("metadata") or {}))
            if isinstance(raw_step.get("metadata"), Mapping)
            else {}
        )
        for qkey in ("bucket", "tier_b_quarantined", "requires_human_handoff", "tier"):
            if qkey in orig_step and qkey not in step_meta:
                step_meta[qkey] = redact_sensitive_payload(orig_step[qkey])
            elif qkey in raw_step and qkey not in step_meta:
                step_meta[qkey] = redact_sensitive_payload(raw_step[qkey])
        step_tier_val = str(raw_step.get("tier") or orig_step.get("tier") or tier).strip()
        step_quarantined = (
            step_tier_val.upper() in _TIER_B_QUARANTINE_VALUES
            or str(step_meta.get("bucket") or "").strip().upper() == "A"
            or step_meta.get("tier_b_quarantined") is True
            or step_meta.get("requires_human_handoff") is True
            or _has_quarantine_marker(orig_step)
            or _has_quarantine_marker(raw_step)
        )
        if step_quarantined:
            any_step_quarantined = True
            step_meta["tier_b_quarantined"] = True
            step_meta.setdefault("tier_b_reason", "tier_b_or_bucket_a_excluded")
        step_sensitive = (
            orig_step.get("sensitive_redacted") is True
            or raw_step.get("sensitive_redacted") is True
            or step_meta.get("sensitive_redacted") is True
        )
        if step_sensitive:
            step_meta["sensitive_redacted"] = True
        step_params: dict[str, Any] = {}
        if not step_sensitive and isinstance(raw_step.get("params"), Mapping):
            step_params = redact_sensitive_payload(dict(raw_step.get("params") or {}))
        step_dict: dict[str, Any] = {
            "step_index": int(raw_step.get("step_index", idx)),
            "modality": step_modality,
            "action": str(raw_step.get("action") or "").strip(),
            "params": step_params,
            "outputs": redact_sensitive_payload(dict(raw_step.get("outputs") or {}))
            if (not step_sensitive and isinstance(raw_step.get("outputs"), Mapping))
            else {},
            "succeeded": orig_step["succeeded"] if "succeeded" in orig_step else (raw_step["succeeded"] if "succeeded" in raw_step else True),
            "tier": step_tier_val,
            "sensitive_redacted": step_sensitive,
            "metadata": step_meta,
        }
        raw_step_anchor = orig_step.get("anchor") if isinstance(orig_step.get("anchor"), Mapping) else raw_step.get("anchor")
        if not step_sensitive and isinstance(raw_step_anchor, Mapping):
            step_dict["anchor"] = redact_sensitive_payload(dict(raw_step_anchor))
        norm_steps.append(step_dict)

    safe_anchors = redact_sensitive_payload(dom_or_ax_anchors if dom_or_ax_anchors is not None else {})
    sensitive_step_indices = {i for i, st in enumerate(norm_steps) if st.get("sensitive_redacted") is True}
    if sensitive_step_indices:
        if isinstance(safe_anchors, list):
            safe_anchors = [
                redact_sensitive_payload(item, redact_all_strings=True)
                if (idx in sensitive_step_indices or len(norm_steps) == 1)
                else item
                for idx, item in enumerate(safe_anchors)
            ]
        elif isinstance(safe_anchors, Mapping):
            safe_anchors = redact_sensitive_payload(safe_anchors, redact_all_strings=True)
    safe_inputs = redact_sensitive_payload(dict(inputs or {}))
    safe_outputs = redact_sensitive_payload(dict(outputs or {}))
    safe_meta = redact_sensitive_payload(dict(metadata or {}))
    record_tier = str(tier)
    if any_step_quarantined:
        safe_meta["tier_b_quarantined"] = True
        safe_meta.setdefault("tier_b_reason", "tier_b_or_bucket_a_excluded")
        if record_tier.strip().upper() not in _TIER_B_QUARANTINE_VALUES:
            record_tier = "TIER_B_QUARANTINED"

    supplied_id = str(trajectory_id or "").strip()
    if supplied_id:
        tid = supplied_id
    else:
        tid = f"ghost_hands-{uuid.uuid4().hex[:16]}"

    record: dict[str, Any] = {
        "schema_version": "ghost_hands_trajectory.v1",
        "trajectory_id": tid,
        "record_id": tid,
        "surface": surface_norm,
        "workflow_name": wf_name,
        "action_sequence": norm_steps,
        "dom_or_ax_anchors": safe_anchors,
        "outcome_verified": outcome_verified,
        "tier": record_tier,
        "provenance": str(provenance),
        "source_tier": str(source_tier),
        "inputs": safe_inputs,
        "outputs": safe_outputs,
        "metadata": safe_meta,
        "latency_ms": float(latency_ms),
        "timestamp_utc": ts,
    }
    return redact_sensitive_payload(record)


def append_ghost_hands_outcome_record(path: Path | str, record: Mapping[str, Any]) -> dict[str, Any]:
    """Redact, ensure deterministic ID, and durably append one JSONL record."""
    target = Path(path)
    redacted = redact_sensitive_payload(dict(record))
    if not isinstance(redacted, dict):
        redacted = {}
    rid = str(redacted.get("trajectory_id") or redacted.get("record_id") or "").strip()
    if not rid:
        rid = f"ghost_hands-{uuid.uuid4().hex[:16]}"
    redacted["trajectory_id"] = rid
    redacted["record_id"] = rid
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(redacted, sort_keys=True, default=str) + "\n"
    with open(target, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    return redacted


def _has_url_hint(record: Mapping[str, Any]) -> bool:
    anchors = record.get("dom_or_ax_anchors")
    if isinstance(anchors, Mapping) and (anchors.get("url") or anchors.get("url_pattern")):
        return True
    if isinstance(anchors, list):
        for item in anchors:
            if isinstance(item, Mapping) and (item.get("url") or item.get("url_pattern")):
                return True
    inputs = record.get("inputs")
    if isinstance(inputs, Mapping) and inputs.get("url"):
        return True
    seq = record.get("action_sequence")
    if isinstance(seq, list):
        for item in seq:
            if isinstance(item, Mapping):
                params = item.get("params")
                if isinstance(params, Mapping) and params.get("url"):
                    return True
    return False


def _normalize_step_action(modality: str, raw_action: str) -> str:
    verb = str(raw_action or "").strip().lower()
    valid = _VALID_ACTION_VERBS.get(modality, frozenset())
    if verb in valid:
        return verb
    aliased = _ACTION_ALIASES.get(modality, {}).get(verb)
    if aliased:
        return aliased
    raise ValueError(f"Unsupported {modality} action: {raw_action!r}")


def _build_anchor_for_step(
    modality: str,
    anchor_data: Mapping[str, Any],
    params: Mapping[str, Any],
) -> tuple[BrowserAnchor | None, DesktopAnchor | None, CliAnchor | None]:
    if modality == "browser":
        url = str(anchor_data.get("url_pattern") or anchor_data.get("url") or params.get("url") or "")
        css = str(anchor_data.get("css_selector") or anchor_data.get("selector") or params.get("selector") or "")
        ax_role = str(anchor_data.get("ax_role") or anchor_data.get("role") or "")
        ax_name = str(anchor_data.get("ax_name") or anchor_data.get("name") or "")
        data_testid = str(anchor_data.get("data_testid") or anchor_data.get("testid") or "")
        dom_assert = anchor_data.get("dom_assertion")
        if not isinstance(dom_assert, Mapping):
            dom_assert = {}
        pixel_hash = str(anchor_data.get("pixel_hash_anchor") or anchor_data.get("pixel_hash") or "")
        return (
            BrowserAnchor(
                url_pattern=_redact_string(url),
                css_selector=css,
                ax_role=ax_role,
                ax_name=ax_name,
                data_testid=data_testid,
                dom_assertion=redact_sensitive_payload(dict(dom_assert)),
                pixel_hash_anchor=pixel_hash,
            ),
            None,
            None,
        )
    if modality == "desktop":
        win_title = str(anchor_data.get("window_title_pattern") or anchor_data.get("window_title") or params.get("window") or "")
        proc_name = str(anchor_data.get("process_name") or "")
        app_id = str(anchor_data.get("app_id") or "")
        uia_auto_id = str(
            anchor_data.get("uia_automation_id")
            or anchor_data.get("automation_id")
            or params.get("uia_automation_id")
            or params.get("automation_id")
            or ""
        )
        uia_name = str(
            anchor_data.get("uia_name")
            or anchor_data.get("name")
            or params.get("uia_name")
            or params.get("name")
            or params.get("target")
            or ""
        )
        uia_ctype = str(
            anchor_data.get("uia_control_type")
            or anchor_data.get("control_type")
            or params.get("uia_control_type")
            or params.get("control_type")
            or ""
        )
        raw_path = anchor_data.get("uia_path")
        uia_path = [str(p) for p in raw_path] if isinstance(raw_path, list) else []
        pixel_hash = str(anchor_data.get("pixel_hash_anchor") or anchor_data.get("pixel_hash") or "")
        return (
            None,
            DesktopAnchor(
                window_title_pattern=_redact_string(win_title),
                process_name=proc_name,
                app_id=app_id,
                uia_automation_id=uia_auto_id,
                uia_name=uia_name,
                uia_control_type=uia_ctype,
                uia_path=uia_path,
                pixel_hash_anchor=pixel_hash,
            ),
            None,
        )
    raw_argv = anchor_data.get("argv")
    if isinstance(raw_argv, list):
        argv = [_redact_string(str(a)) for a in raw_argv]
    else:
        cmd = str(anchor_data.get("command") or params.get("command") or "")
        argv = [_redact_string(cmd)] if cmd else []
    cwd = _redact_string(str(anchor_data.get("cwd_pattern") or anchor_data.get("cwd") or params.get("cwd") or ""))
    raw_exit = anchor_data.get("expected_exit_code", 0)
    expected_exit = raw_exit if (isinstance(raw_exit, int) and not isinstance(raw_exit, bool)) else 0
    stdout_contains = _redact_string(str(anchor_data.get("stdout_contains") or ""))
    stdout_regex = str(anchor_data.get("stdout_regex") or "")
    return (
        None,
        None,
        CliAnchor(
            argv=argv,
            cwd_pattern=cwd,
            expected_exit_code=expected_exit,
            stdout_contains=stdout_contains,
            stdout_regex=stdout_regex,
        ),
    )


def outcome_record_to_trajectory(record: Mapping[str, Any]) -> ActionTrajectory | None:
    """Convert a ``ghost_hands_outcomes.jsonl`` record into a normalized ``ActionTrajectory``."""
    if not isinstance(record, Mapping):
        return None

    raw_steps = record.get("steps")
    if isinstance(raw_steps, list) and raw_steps and record.get("trajectory_id"):
        raw_verified = record.get("verified", False)
        if type(raw_verified) is not bool:
            return None
        if "outcome_verified" in record:
            if type(record.get("outcome_verified")) is not bool:
                return None
            if record["outcome_verified"] is not raw_verified:
                return None
        for s in raw_steps:
            if isinstance(s, Mapping) and "succeeded" in s and type(s.get("succeeded")) is not bool:
                return None
        try:
            redacted = redact_sensitive_payload(dict(record))
            raw_meta = redacted.get("metadata")
            meta: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
            tier_str = str(redacted.get("tier") or meta.get("tier") or "").strip().upper()
            bucket_str = str(meta.get("bucket") or redacted.get("bucket") or "").strip().upper()
            if (
                tier_str in _TIER_B_QUARANTINE_VALUES
                or bucket_str == "A"
                or meta.get("tier_b_quarantined") is True
                or _has_quarantine_marker(record)
                or _has_quarantine_marker(raw_steps)
            ):
                meta["tier_b_quarantined"] = True
                meta.setdefault("tier_b_reason", "tier_b_or_bucket_a_excluded")
            if tier_str:
                meta.setdefault("tier", tier_str)
            if bucket_str:
                meta.setdefault("bucket", bucket_str)
            redacted["metadata"] = meta
            is_dry_run = (
                redacted.get("dry_run") is True
                or meta.get("dry_run") is True
                or str(redacted.get("provenance") or "").strip().lower() == "dry_run"
            )
            has_failed_step = any(
                isinstance(s, Mapping)
                and (
                    s.get("succeeded") is False
                    or (
                        isinstance(s.get("outputs"), Mapping)
                        and (s["outputs"].get("ok") is False or s["outputs"].get("succeeded") is False)
                    )
                )
                for s in raw_steps
            )
            raw_outputs = redacted.get("outputs")
            has_failed_output = isinstance(raw_outputs, Mapping) and (
                raw_outputs.get("ok") is False or raw_outputs.get("succeeded") is False
            )
            if is_dry_run or has_failed_step or has_failed_output:
                redacted["verified"] = False
            else:
                redacted["verified"] = raw_verified
            return normalize_trajectory(ActionTrajectory.from_dict(redacted))
        except Exception:
            return None

    action_seq = record.get("action_sequence")
    if not (isinstance(action_seq, list) and action_seq and record.get("surface")):
        return None

    raw_outcome_verified = record.get("outcome_verified")
    if type(raw_outcome_verified) is not bool:
        return None
    if "verified" in record:
        if type(record.get("verified")) is not bool:
            return None
        if record["verified"] is not raw_outcome_verified:
            return None

    from fractalpus.ghost_hands.trace_validator import validate_ghost_hands_trajectory_record

    validation = validate_ghost_hands_trajectory_record(record)
    if not validation.get("valid"):
        return None

    raw_surface = str(record.get("surface") or "").strip().lower()
    if raw_surface in _VALID_GHOST_HANDS_SURFACES:
        surface = raw_surface
    elif _has_url_hint(record):
        surface = "browser"
    else:
        return None

    raw_meta = record.get("metadata")
    meta: dict[str, Any] = redact_sensitive_payload(dict(raw_meta)) if isinstance(raw_meta, Mapping) else {}
    tier_str = str(record.get("tier") or "").strip().upper()
    bucket_str = str(meta.get("bucket") or record.get("bucket") or "").strip().upper()
    is_quarantined = (
        tier_str in _TIER_B_QUARANTINE_VALUES
        or bucket_str == "A"
        or meta.get("tier_b_quarantined") is True
        or _has_quarantine_marker(record)
        or _has_quarantine_marker(action_seq)
    )
    if is_quarantined:
        meta["tier_b_quarantined"] = True
        meta.setdefault("tier_b_reason", "tier_b_or_bucket_a_excluded")
    if tier_str:
        meta.setdefault("tier", tier_str)
    if bucket_str:
        meta.setdefault("bucket", bucket_str)

    safe_anchors = redact_sensitive_payload(record.get("dom_or_ax_anchors"))
    steps: list[TrajectoryStep] = []
    for idx, raw_step in enumerate(action_seq):
        if not isinstance(raw_step, Mapping):
            continue
        if "succeeded" in raw_step and type(raw_step.get("succeeded")) is not bool:
            return None
        step_succeeded = raw_step["succeeded"] if "succeeded" in raw_step else True
        raw_mod = str(raw_step.get("modality") or surface).strip().lower()
        modality = raw_mod if raw_mod in _VALID_GHOST_HANDS_SURFACES else surface
        raw_action = str(raw_step.get("action") or "").strip()
        try:
            action = _normalize_step_action(modality, raw_action)
        except ValueError:
            return None
        step_meta = redact_sensitive_payload(dict(raw_step.get("metadata") or {})) if isinstance(raw_step.get("metadata"), Mapping) else {}
        step_sensitive = (
            raw_step.get("sensitive_redacted") is True
            or step_meta.get("sensitive_redacted") is True
        )
        if step_sensitive:
            step_meta["sensitive_redacted"] = True
            params: dict[str, Any] = {}
            outputs: dict[str, Any] = {}
        else:
            params = redact_sensitive_payload(dict(raw_step.get("params") or {})) if isinstance(raw_step.get("params"), Mapping) else {}
            outputs = redact_sensitive_payload(dict(raw_step.get("outputs") or {})) if isinstance(raw_step.get("outputs"), Mapping) else {}
        if raw_action and raw_action.lower() != action:
            step_meta["raw_action"] = raw_action
        step_tier = str(raw_step.get("tier") or tier_str).strip().upper()
        if step_tier:
            step_meta.setdefault("tier", step_tier)
        if step_tier in _TIER_B_QUARANTINE_VALUES or is_quarantined or _has_quarantine_marker(raw_step) or _has_quarantine_marker(step_meta):
            step_meta["tier_b_quarantined"] = True
            step_meta.setdefault("tier_b_reason", "tier_b_or_bucket_a_excluded")
        elif meta.get("is_local_or_staging") is True and tier_str == "TIER_A_AUTONOMOUS":
            step_meta.setdefault("is_local_or_staging", True)

        anchor_data: Mapping[str, Any] = {}
        if not step_sensitive:
            if isinstance(raw_step.get("anchor"), Mapping):
                anchor_data = redact_sensitive_payload(dict(raw_step["anchor"]))
            elif isinstance(safe_anchors, list):
                if idx < len(safe_anchors) and isinstance(safe_anchors[idx], Mapping):
                    anchor_data = safe_anchors[idx]
            elif isinstance(safe_anchors, Mapping):
                anchor_data = safe_anchors

        try:
            browser_anchor, desktop_anchor, cli_anchor = _build_anchor_for_step(modality, anchor_data, params)
            step = TrajectoryStep(
                step_index=len(steps),
                modality=modality,
                action=action,
                params=params,
                browser_anchor=browser_anchor,
                desktop_anchor=desktop_anchor,
                cli_anchor=cli_anchor,
                outputs=outputs,
                succeeded=step_succeeded,
                sensitive_redacted=bool(step_sensitive),
                metadata=step_meta,
            )
            steps.append(step)
        except Exception:
            continue

    if not steps:
        return None

    tid = str(record.get("trajectory_id") or record.get("record_id") or "").strip()
    if not tid:
        tid = _derive_ghost_hands_record_id(dict(record))
    source_tier = str(record.get("source_tier") or "ghost_hands")
    workflow_name = str(record.get("workflow_name") or f"{source_tier}.{surface}")
    provenance = str(record.get("provenance") or "live_execution")
    inputs = redact_sensitive_payload(dict(record.get("inputs") or {})) if isinstance(record.get("inputs"), Mapping) else {}
    outputs = redact_sensitive_payload(dict(record.get("outputs") or {})) if isinstance(record.get("outputs"), Mapping) else {}
    try:
        latency_ms = float(record.get("latency_ms") or 0.0)
    except (TypeError, ValueError):
        return None
    ts = str(record.get("timestamp_utc") or _utc_now_iso())

    is_dry_run = (
        bool(record.get("dry_run"))
        or bool(meta.get("dry_run"))
        or str(provenance).strip().lower() == "dry_run"
        or (isinstance(outputs, Mapping) and bool(outputs.get("dry_run")))
        or any(
            (isinstance(s.outputs, Mapping) and bool(s.outputs.get("dry_run")))
            or (isinstance(s.metadata, Mapping) and bool(s.metadata.get("dry_run")))
            for s in steps
        )
    )
    has_failed_step = any(
        (not s.succeeded)
        or (
            isinstance(s.outputs, Mapping)
            and (
                s.outputs.get("ok") is False
                or s.outputs.get("succeeded") is False
                or s.outputs.get("dispatched") is False
                or s.outputs.get("executed") is False
            )
        )
        or (
            isinstance(s.metadata, Mapping)
            and (
                s.metadata.get("dispatched") is False
                or s.metadata.get("executed") is False
            )
        )
        for s in steps
    )
    has_failed_output = (
        record.get("dispatched") is False
        or meta.get("dispatched") is False
        or record.get("executed") is False
        or meta.get("executed") is False
        or (
            isinstance(outputs, Mapping)
            and (
                outputs.get("ok") is False
                or outputs.get("succeeded") is False
                or outputs.get("dispatched") is False
                or outputs.get("executed") is False
            )
        )
    )
    effective_verified = False if (is_dry_run or has_failed_step or has_failed_output) else raw_outcome_verified

    try:
        traj = ActionTrajectory(
            trajectory_id=tid,
            workflow_name=workflow_name,
            steps=steps,
            inputs=inputs,
            outputs=outputs,
            verified=effective_verified,
            provenance=provenance,
            source_tier=source_tier,
            total_latency_ms=latency_ms,
            timestamp_utc=ts,
            metadata=meta,
        )
        return normalize_trajectory(traj)
    except Exception:
        return None


def _infer_ops_dir(path: Path | None) -> Path | None:
    if path is None:
        return None
    if path.name == PLAYBOOKS_DIRNAME and path.parent.name == "cerebellum":
        return path.parent.parent
    if path.name == "cerebellum":
        return path.parent
    return None


def _emit_cerebellum_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.ghost_hands.cerebellum_daemon"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"ghost_hands:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _extract_step_target(step: TrajectoryStep) -> str:
    if step.browser_anchor is not None and step.browser_anchor.url_pattern:
        return step.browser_anchor.url_pattern
    if step.cli_anchor is not None and step.cli_anchor.argv:
        return " ".join(step.cli_anchor.argv)
    if step.desktop_anchor is not None:
        return (
            step.desktop_anchor.window_title_pattern
            or step.desktop_anchor.uia_name
            or step.desktop_anchor.uia_automation_id
            or step.desktop_anchor.process_name
        )
    for key in ("url", "target", "command", "selector", "window"):
        val = step.params.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _evaluate_step_tier_b(
    step: TrajectoryStep,
    tier_policy: TierPolicy,
) -> tuple[bool, str]:
    """Fail-closed Tier-B evaluation combining ``is_tier_b_blocked_step`` and ``TierPolicy``."""
    blocked, reason = is_tier_b_blocked_step(step)
    if blocked:
        return True, reason

    surface = "browser" if step.modality == "browser" else "desktop"
    target = _extract_step_target(step)
    if step.modality == "cli":
        cli_text = " ".join(step.cli_anchor.argv) if step.cli_anchor is not None else str(step.params.get("command", ""))
        decision: PolicyDecision = tier_policy.evaluate(
            "invoke",
            cli_text,
            surface="desktop",
            context={"modality": "cli", "command": cli_text, "desktop_tier": "isolated_hdesk"},
        )
    else:
        ctx = dict(step.metadata) if isinstance(step.metadata, Mapping) else {}
        ctx.setdefault("modality", step.modality)
        if step.modality == "desktop":
            ctx.setdefault("desktop_tier", "isolated_hdesk")
        decision = tier_policy.evaluate(
            step.action,
            target,
            surface=surface,
            context=ctx,
        )

    if decision.kill_switch_engaged or decision.tier == ActionTier.BLOCKED.value:
        return True, f"policy_blocked:{decision.rule_id}"
    if decision.tier == ActionTier.TIER_B_HUMAN_CONFIRM.value:
        return True, f"tier_b_policy:{decision.rule_id}"
    return False, ""


@dataclass(frozen=True)
class ReplayReceipt:
    """Structured receipt emitted by :class:`SelfHealingReplayRunner`."""

    playbook_id: str
    version: int
    previous_version: int
    playbook_sha256: str
    verified: bool
    healed: bool
    drift_detected: bool
    drift_kind: str
    elapsed_ms: float
    under_50ms_sla: bool
    tokens_used: int
    estimated_cost_usd: float
    execution_tier: str
    resolver_kind: str
    model_id: str
    jev_call_id: str
    fallback_used: bool
    fallback_reason: str
    updated_anchor_hash: str
    steps_executed: int
    outputs: dict[str, Any] = field(default_factory=dict)
    heal_provenance: dict[str, Any] | None = None
    error_message: str = ""
    timestamp_utc: str = ""
    under_40ms_sla: bool = False
    execution_kind: str = EXECUTION_KIND_LOCAL
    demoted_steps_count: int = 0
    demotion_receipt: dict[str, Any] | None = None
    engine_tier: str = ""
    escalation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": self.playbook_id,
            "version": int(self.version),
            "previous_version": int(self.previous_version),
            "playbook_sha256": self.playbook_sha256,
            "verified": bool(self.verified),
            "healed": bool(self.healed),
            "drift_detected": bool(self.drift_detected),
            "drift_kind": self.drift_kind,
            "elapsed_ms": float(self.elapsed_ms),
            "under_50ms_sla": bool(self.under_50ms_sla),
            "under_40ms_sla": bool(self.under_40ms_sla),
            "tokens_used": int(self.tokens_used),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "execution_tier": self.execution_tier,
            "execution_kind": self.execution_kind,
            "resolver_kind": self.resolver_kind,
            "model_id": self.model_id,
            "jev_call_id": self.jev_call_id,
            "fallback_used": bool(self.fallback_used),
            "fallback_reason": self.fallback_reason,
            "updated_anchor_hash": self.updated_anchor_hash,
            "steps_executed": int(self.steps_executed),
            "demoted_steps_count": int(self.demoted_steps_count),
            "demotion_receipt": copy.deepcopy(self.demotion_receipt) if self.demotion_receipt is not None else None,
            "engine_tier": self.engine_tier,
            "escalation_reason": self.escalation_reason,
            "outputs": copy.deepcopy(self.outputs),
            "heal_provenance": copy.deepcopy(self.heal_provenance) if self.heal_provenance is not None else None,
            "error_message": self.error_message,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class DistillationCycleReport:
    """Summary returned by :meth:`CerebellumDistillerDaemon.run_distillation_cycle`."""

    cycle_index: int
    trajectories_loaded: int
    trajectories_quarantined: int
    clusters_found: int
    playbooks_compiled: list[str]
    playbooks_skipped: list[str]
    compile_errors: list[dict[str, str]]
    elapsed_ms: float
    timestamp_utc: str
    demoted_playbooks: list[str] = field(default_factory=list)
    demotion_reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    equivalence_verified_count: int = 0
    ingested_trajectories: int = 0
    new_outcomes_ingested: int = 0
    outcomes_duplicates_skipped: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "cycle_index": int(self.cycle_index),
            "trajectories_loaded": int(self.trajectories_loaded),
            "trajectories_quarantined": int(self.trajectories_quarantined),
            "clusters_found": int(self.clusters_found),
            "playbooks_compiled": list(self.playbooks_compiled),
            "playbooks_skipped": list(self.playbooks_skipped),
            "compile_errors": copy.deepcopy(self.compile_errors),
            "elapsed_ms": float(self.elapsed_ms),
            "timestamp_utc": self.timestamp_utc,
            "demoted_playbooks": list(self.demoted_playbooks),
            "demotion_reports": copy.deepcopy(self.demotion_reports),
            "equivalence_verified_count": int(self.equivalence_verified_count),
            "ingested_trajectories": int(self.ingested_trajectories),
            "new_outcomes_ingested": int(self.new_outcomes_ingested),
            "outcomes_duplicates_skipped": int(self.outcomes_duplicates_skipped),
        }


class PlaybookStore:
    """Thread-safe disk-backed registry for SHA-256-sealed ``CompiledPlaybook`` artifacts."""

    ENGINE_TIERS_FILENAME = "_engine_tiers.json"

    def __init__(self, playbooks_dir: Path | str) -> None:
        self.playbooks_dir = Path(playbooks_dir)
        self._lock = threading.Lock()
        self._playbooks: dict[str, CompiledPlaybook] = {}
        self._engine_tiers: dict[str, tuple[str, str]] = {}
        self._load_existing()
        self._load_engine_tiers()

    def _playbook_path(self, playbook_id: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", playbook_id)
        return self.playbooks_dir / f"{safe}.json"

    def _engine_tiers_path(self) -> Path:
        return self.playbooks_dir / self.ENGINE_TIERS_FILENAME

    def _load_existing(self) -> None:
        if not self.playbooks_dir.is_dir():
            return
        for path in sorted(self.playbooks_dir.glob("*.json")):
            if path.name == self.ENGINE_TIERS_FILENAME:
                continue
            try:
                pb = CompiledPlaybook.load(path)
                ok, _ = pb.verify_seal()
                if ok:
                    self._playbooks[pb.playbook_id] = pb
            except Exception:
                continue

    def _load_engine_tiers(self) -> None:
        sidecar = self._engine_tiers_path()
        if not sidecar.is_file():
            return
        try:
            raw = json.loads(sidecar.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, Mapping):
            return
        for pid, entry in raw.items():
            if isinstance(entry, Mapping):
                tier = str(entry.get("engine_tier") or "")
                reason = str(entry.get("escalation_reason") or "")
                self._engine_tiers[str(pid)] = (tier, reason)

    def _persist_engine_tiers(self) -> None:
        payload = {
            pid: {"engine_tier": tier, "escalation_reason": reason}
            for pid, (tier, reason) in sorted(self._engine_tiers.items())
        }
        _atomic_write_json(self._engine_tiers_path(), payload)

    def record_engine_tier(
        self,
        playbook_id: str,
        engine_tier: str,
        escalation_reason: str = "",
    ) -> None:
        """Persist per-playbook engine tier metadata without altering playbook SHA-256 seals."""
        with self._lock:
            self._engine_tiers[str(playbook_id)] = (str(engine_tier), str(escalation_reason))
            self._persist_engine_tiers()

    def get_engine_tier(self, playbook_id: str) -> tuple[str, str]:
        """Return ``(engine_tier, escalation_reason)`` for a playbook, or ``("", "")``."""
        with self._lock:
            pid = str(playbook_id)
            if pid in self._engine_tiers:
                return self._engine_tiers[pid]
            pb = self._playbooks.get(pid)
            if pb is not None and isinstance(getattr(pb, "metadata", None), Mapping):
                meta = pb.metadata
                tier = str(meta.get("engine_tier") or "")
                reason = str(meta.get("escalation_reason") or "")
                if tier or reason:
                    return (tier, reason)
            return ("", "")

    def register(self, playbook: CompiledPlaybook) -> Path:
        """Verify seal integrity, store in memory, and atomically persist to disk."""
        ok, reason = playbook.verify_seal()
        if not ok:
            raise PlaybookIntegrityError(
                f"Cannot register unsealed/corrupted playbook {playbook.playbook_id!r}: {reason}"
            )
        with self._lock:
            prev = self._playbooks.get(playbook.playbook_id)
            prev_version = prev.version if prev is not None else 0
            target = self._playbook_path(playbook.playbook_id)
            playbook.save(target)
            self._playbooks[playbook.playbook_id] = copy.deepcopy(playbook)
        _emit_cerebellum_decision_effect(
            action="playbook_register",
            consumer_id="ghost_hands.cerebellum.playbook_store_consumer",
            activation_mechanism="fractalpus/ghost_hands/cerebellum_daemon.py:PlaybookStore.register",
            before=f"v{prev_version}" if prev_version else "absent",
            after=f"v{playbook.version}:{str(playbook.playbook_sha256)[:12]}",
            receipt_id=f"{playbook.playbook_id}:v{playbook.version}",
            effective=True,
            ops_dir=_infer_ops_dir(self.playbooks_dir),
            detail={
                "playbook_id": str(playbook.playbook_id),
                "version": int(playbook.version),
            },
        )
        return target

    def get(self, playbook_id: str, version: int | None = None) -> CompiledPlaybook | None:
        with self._lock:
            pb = self._playbooks.get(playbook_id)
            if pb is None:
                return None
            if version is not None and pb.version != version:
                return None
            return copy.deepcopy(pb)

    def __call__(self, playbook_id: str, version: int | None = None) -> CompiledPlaybook | None:
        return self.get(playbook_id, version=version)

    def list_playbooks(self) -> list[CompiledPlaybook]:
        with self._lock:
            return [copy.deepcopy(self._playbooks[k]) for k in sorted(self._playbooks.keys())]

    def count(self) -> int:
        with self._lock:
            return len(self._playbooks)


class LiveTrajectoryRecorder:
    """Append-only private JSONL trajectory recorder with secret redaction & Tier-B quarantine."""

    def __init__(
        self,
        *,
        state_dir: Path | str | None = None,
        repo_root: Path | str | None = None,
        tier_policy: TierPolicy | None = None,
    ) -> None:
        self.state_dir = _resolve_state_dir(state_dir, repo_root)
        self.log_path = self.state_dir / TRAJECTORIES_FILENAME
        self.tier_policy = tier_policy if tier_policy is not None else TierPolicy(
            repo_root=Path(repo_root) if repo_root is not None else Path.cwd()
        )
        self._lock = threading.Lock()
        self._active_sessions: dict[str, dict[str, Any]] = {}
        self.quarantined_count = 0
        self.malformed_lines_skipped = 0

    def start_trajectory(
        self,
        workflow_name: str,
        *,
        inputs: Mapping[str, Any] | None = None,
        trajectory_id: str | None = None,
        session_id: str = "",
        provenance: str = "live_execution",
        source_tier: str = "system2_llm",
        metadata: Mapping[str, Any] | None = None,
    ) -> str:
        """Start buffering a live multi-step trajectory and return its ``trajectory_id``."""
        tid = trajectory_id or f"traj-{uuid.uuid4().hex[:12]}"
        with self._lock:
            self._active_sessions[tid] = {
                "trajectory_id": tid,
                "workflow_name": str(workflow_name),
                "inputs": redact_sensitive_payload(dict(inputs or {})),
                "steps": [],
                "session_id": str(session_id),
                "provenance": str(provenance),
                "source_tier": str(source_tier),
                "metadata": redact_sensitive_payload(dict(metadata or {})),
                "started_at": time.perf_counter(),
            }
        return tid

    def record_step(
        self,
        trajectory_id: str,
        *,
        modality: str,
        action: str,
        params: Mapping[str, Any] | None = None,
        desktop_anchor: DesktopAnchor | None = None,
        browser_anchor: BrowserAnchor | None = None,
        cli_anchor: CliAnchor | None = None,
        expected_outputs: Mapping[str, Any] | None = None,
        outputs: Mapping[str, Any] | None = None,
        latency_ms: float = 0.0,
        tokens_used: int = 0,
        succeeded: bool = True,
        sensitive_redacted: bool = False,
        metadata: Mapping[str, Any] | None = None,
    ) -> TrajectoryStep:
        """Append a redacted, Tier-B-inspected action event to an active trajectory."""
        with self._lock:
            if trajectory_id not in self._active_sessions:
                raise CerebellumError(f"Unknown active trajectory_id: {trajectory_id!r}")
            buf = self._active_sessions[trajectory_id]
            step_idx = len(buf["steps"])
            safe_params = redact_sensitive_payload(dict(params or {}))
            safe_expected = redact_sensitive_payload(dict(expected_outputs or {}))
            safe_outputs = redact_sensitive_payload(dict(outputs or {}))
            safe_meta = redact_sensitive_payload(dict(metadata or {}))

            step = TrajectoryStep(
                step_index=step_idx,
                modality=str(modality),
                action=str(action),
                params=safe_params,
                desktop_anchor=copy.deepcopy(desktop_anchor),
                browser_anchor=copy.deepcopy(browser_anchor),
                cli_anchor=copy.deepcopy(cli_anchor),
                expected_outputs=safe_expected,
                outputs=safe_outputs,
                latency_ms=float(latency_ms),
                tokens_used=int(tokens_used),
                succeeded=bool(succeeded),
                sensitive_redacted=bool(sensitive_redacted),
                metadata=safe_meta,
            )
            blocked, reason = _evaluate_step_tier_b(step, self.tier_policy)
            if blocked:
                step.metadata["tier_b_quarantined"] = True
                step.metadata["tier_b_reason"] = reason
            buf["steps"].append(step)
            return step

    def finish_trajectory(
        self,
        trajectory_id: str,
        *,
        outputs: Mapping[str, Any] | None = None,
        verified: bool = True,
    ) -> ActionTrajectory:
        """Finalize a buffered trajectory and append it to ``trajectories.jsonl``."""
        with self._lock:
            buf = self._active_sessions.pop(trajectory_id, None)
        if buf is None:
            raise CerebellumError(f"Unknown active trajectory_id: {trajectory_id!r}")
        elapsed_ms = (time.perf_counter() - float(buf["started_at"])) * 1000.0
        steps: list[TrajectoryStep] = buf["steps"]
        total_tokens = sum(int(s.tokens_used) for s in steps)
        traj = ActionTrajectory(
            trajectory_id=buf["trajectory_id"],
            workflow_name=buf["workflow_name"],
            steps=steps,
            inputs=buf["inputs"],
            outputs=redact_sensitive_payload(dict(outputs or {})),
            verified=bool(verified),
            provenance=buf["provenance"],
            source_tier=buf["source_tier"],
            session_id=buf["session_id"],
            total_latency_ms=elapsed_ms,
            total_tokens=total_tokens,
            timestamp_utc=_utc_now_iso(),
            metadata=buf["metadata"],
        )
        return self.record_trajectory(traj)

    def record_trajectory(self, trajectory: ActionTrajectory) -> ActionTrajectory:
        """Redact, Tier-B-tag, normalize, and append a complete trajectory to JSONL."""
        sanitized = copy.deepcopy(trajectory)
        sanitized.inputs = redact_sensitive_payload(sanitized.inputs)
        sanitized.outputs = redact_sensitive_payload(sanitized.outputs)
        sanitized.metadata = redact_sensitive_payload(sanitized.metadata)

        quarantined_reasons: list[str] = []
        for idx, step in enumerate(sanitized.steps):
            step.step_index = idx
            step.params = redact_sensitive_payload(step.params, redact_all_strings=bool(step.sensitive_redacted))
            step.expected_outputs = redact_sensitive_payload(step.expected_outputs)
            step.outputs = redact_sensitive_payload(step.outputs)
            step.metadata = redact_sensitive_payload(step.metadata)
            if step.desktop_anchor is not None:
                step.desktop_anchor.window_title_pattern = _redact_string(step.desktop_anchor.window_title_pattern)
                if step.sensitive_redacted:
                    step.desktop_anchor.pixel_hash_anchor = ""
            if step.browser_anchor is not None:
                step.browser_anchor.url_pattern = _redact_string(step.browser_anchor.url_pattern)
                step.browser_anchor.dom_assertion = redact_sensitive_payload(step.browser_anchor.dom_assertion)
                if step.sensitive_redacted:
                    step.browser_anchor.pixel_hash_anchor = ""
            if step.cli_anchor is not None:
                step.cli_anchor.argv = [_redact_string(str(a)) for a in step.cli_anchor.argv]
                step.cli_anchor.cwd_pattern = _redact_string(step.cli_anchor.cwd_pattern)
                step.cli_anchor.stdout_contains = _redact_string(step.cli_anchor.stdout_contains)

            blocked, reason = _evaluate_step_tier_b(step, self.tier_policy)
            if blocked:
                step.metadata["tier_b_quarantined"] = True
                step.metadata["tier_b_reason"] = reason
                quarantined_reasons.append(f"step[{idx}]:{reason}")

        if quarantined_reasons:
            sanitized.metadata["tier_b_quarantined"] = True
            sanitized.metadata["tier_b_reasons"] = quarantined_reasons

        norm = normalize_trajectory(sanitized)
        record = norm.to_dict()
        # Final belt-and-suspenders privacy scrub before writing JSONL
        record = redact_sensitive_payload(record)

        with self._lock:
            if quarantined_reasons:
                self.quarantined_count += 1
            self.state_dir.mkdir(parents=True, exist_ok=True)
            line = json.dumps(record, sort_keys=True) + "\n"
            with open(self.log_path, "a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
                os.fsync(handle.fileno())
        _emit_cerebellum_decision_effect(
            action="record_trajectory",
            consumer_id="ghost_hands.cerebellum.trajectory_log_consumer",
            activation_mechanism="fractalpus/ghost_hands/cerebellum_daemon.py:LiveTrajectoryRecorder.record_trajectory",
            before="unrecorded",
            after="quarantined" if quarantined_reasons else "recorded",
            receipt_id=str(norm.trajectory_id),
            effective=True,
            ops_dir=_infer_ops_dir(self.state_dir),
            detail={
                "trajectory_id": str(norm.trajectory_id),
                "steps_count": len(norm.steps),
                "quarantined": bool(quarantined_reasons),
            },
        )
        return norm

    def load_trajectories(self, *, raise_on_error: bool = False) -> list[ActionTrajectory]:
        """Load all recorded trajectories from the private JSONL log."""
        if not self.log_path.is_file():
            return []
        loaded: list[ActionTrajectory] = []
        skipped = 0
        with self._lock:
            try:
                raw_lines = self.log_path.read_text(encoding="utf-8").splitlines()
            except OSError:
                if raise_on_error:
                    raise
                return []
        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                payload = json.loads(stripped)
                if isinstance(payload, Mapping):
                    loaded.append(ActionTrajectory.from_dict(payload))
                else:
                    skipped += 1
            except Exception:
                skipped += 1
        with self._lock:
            self.malformed_lines_skipped = skipped
        return loaded


def _parse_noul_verdict(raw_val: Any) -> bool | None:
    """Interpret a calibrated ``noul`` answer into True (affirm), False (reject), or None."""
    if isinstance(raw_val, bool):
        return raw_val
    if isinstance(raw_val, (int, float)):
        return float(raw_val) >= 0.5
    if isinstance(raw_val, str):
        cleaned = raw_val.strip().lower()
        if cleaned in {"yes", "true", "ok", "approve", "approved", "match", "1"}:
            return True
        if cleaned in {"no", "false", "reject", "rejected", "mismatch", "0"}:
            return False
        return None
    if isinstance(raw_val, Mapping):
        for key in ("noul", "yes_prob", "probability", "yes", "answer", "value", "verdict", "ok"):
            if key in raw_val:
                parsed = _parse_noul_verdict(raw_val[key])
                if parsed is not None:
                    return parsed
    return None


def _build_observed_anchor_patch(step: Any, observed: Mapping[str, Any]) -> dict[str, Any]:
    """Derive a validated anchor patch from ``signal.observed_state`` for changed fields only."""
    if not isinstance(observed, Mapping):
        return {}
    patch: dict[str, Any] = {}

    if step.modality == "browser" and step.browser_anchor is not None:
        anchor = step.browser_anchor
        field_sources: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("pixel_hash_anchor", ("observed_pixel_hash", "pixel_hash")),
            ("url_pattern", ("observed_url", "url")),
            ("css_selector", ("observed_css_selector", "css_selector")),
            ("ax_role", ("observed_ax_role", "ax_role")),
            ("ax_name", ("observed_ax_name", "ax_name")),
        )
        for anchor_field, obs_keys in field_sources:
            if not hasattr(anchor, anchor_field):
                continue
            for key in obs_keys:
                val = observed.get(key)
                if isinstance(val, str) and val.strip() and val != getattr(anchor, anchor_field):
                    patch[anchor_field] = val
                    break
    elif step.modality == "desktop" and step.desktop_anchor is not None:
        anchor = step.desktop_anchor
        desktop_sources: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("pixel_hash_anchor", ("observed_pixel_hash", "pixel_hash")),
            ("window_title_pattern", ("observed_window_title", "window_title")),
            ("uia_automation_id", ("observed_uia_automation_id", "uia_automation_id")),
            ("uia_name", ("observed_uia_name", "uia_name")),
            ("bbox_px", ("observed_bbox_px", "bbox_px")),
        )
        for anchor_field, obs_keys in desktop_sources:
            if not hasattr(anchor, anchor_field):
                continue
            for key in obs_keys:
                val = observed.get(key)
                if val is not None and val != "" and val != getattr(anchor, anchor_field):
                    patch[anchor_field] = copy.deepcopy(val)
                    break
    elif step.modality == "cli" and step.cli_anchor is not None:
        anchor = step.cli_anchor
        for key in ("observed_stdout_contains", "stdout_contains"):
            val = observed.get(key)
            if isinstance(val, str) and val.strip() and val != getattr(anchor, "stdout_contains", None):
                patch["stdout_contains"] = val
                break
        for key in ("observed_exit_code", "exit_code"):
            val = observed.get(key)
            if (
                isinstance(val, int)
                and not isinstance(val, bool)
                and val != getattr(anchor, "expected_exit_code", None)
            ):
                patch["expected_exit_code"] = val
                break
    return patch


def _extract_anchor_patch_from_jev_decision(
    decision: Any,
    *,
    step: Any,
    signal: Any,
) -> tuple[dict[str, Any] | None, str]:
    """Extract or synthesize a validated anchor patch from a hosted Jev decision."""
    answer = getattr(decision, "answer", None)
    if not isinstance(answer, Mapping):
        return None, "hosted_jev_response_without_anchor_patch"

    # 1. Explicit anchor_patch / patch at top-level or nested under question ID.
    for container in (answer, answer.get("drift_anchor_ok")):
        if isinstance(container, Mapping):
            explicit = container.get("anchor_patch")
            if explicit is None:
                explicit = container.get("patch")
            if isinstance(explicit, Mapping) and explicit:
                return dict(explicit), "hosted_jev_explicit_anchor_patch"

    # 2. Calibrated noul verdict for "drift_anchor_ok".
    verdict = _parse_noul_verdict(answer.get("drift_anchor_ok"))
    if verdict is False:
        return None, "hosted_jev_rejected_drift_match"
    if verdict is True:
        patch = _build_observed_anchor_patch(step, getattr(signal, "observed_state", {}) or {})
        if patch:
            return patch, "hosted_jev_noul_affirmed_anchor_patch"
        return None, "hosted_jev_response_without_anchor_patch"

    return None, "hosted_jev_response_without_anchor_patch"


class HostedJevDriftResolverAdapter:
    """Drift resolver backed by hosted ``jev-1.16.0`` Vision via ``fractalpus.jev_adapter``.

    Honesty Contract:
    - Never fabricates hosted API calls or zero-cost Jev claims.
    - Computes cost strictly via ``fractalpus.budget.ledger.estimate_hosted_jev_cost_usd``.
    - If unkeyed and no custom ``vision_client`` is supplied, returns a clean
      deterministic fallback resolution (``fallback_used=True`` in ``ReplayReceipt``).
    """

    def __init__(
        self,
        *,
        vision_client: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        grounding_cascade: TieredGroundingCascade | None = None,
        model_id: str = HOSTED_JEV_MODEL_ID,
        resolver_name: str = "cerebellum_daemon_hosted_jev_resolver",
    ) -> None:
        self._vision_client = vision_client
        self._grounding_cascade = grounding_cascade
        self.model_id = str(model_id)
        self.resolver_name = str(resolver_name)
        self.call_count = 0
        self.last_fallback_used = False
        self.last_fallback_reason = ""

    def reset_call_state(self) -> None:
        self.last_fallback_used = False
        self.last_fallback_reason = ""

    def __call__(
        self,
        signal: DriftSignal,
        step: TrajectoryStep,
        playbook: CompiledPlaybook,
    ) -> DriftResolution:
        self.call_count += 1
        self.last_fallback_used = False
        self.last_fallback_reason = ""

        if step.sensitive_redacted:
            self.last_fallback_used = True
            self.last_fallback_reason = "blocked_sensitive_redacted"
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                reason="blocked_sensitive_redacted",
            )

        observed = signal.observed_state if isinstance(signal.observed_state, Mapping) else {}

        # Optional local Tier-0/Tier-1 grounding cascade check before paid hosted escalation.
        if self._grounding_cascade is not None:
            ax_nodes = observed.get("ax_nodes")
            image_bytes = observed.get("image_bytes")
            expected = signal.expected_anchor if isinstance(signal.expected_anchor, Mapping) else {}
            target = GroundingTarget(
                target_id=f"{playbook.playbook_id}:s{step.step_index}",
                role=str(expected.get("ax_role") or expected.get("uia_control_type") or ""),
                name=str(expected.get("ax_name") or expected.get("uia_name") or ""),
                structural_path=str(expected.get("css_selector") or ""),
            )
            g_receipt: GroundingReceipt = self._grounding_cascade.ground(
                target,
                ax_nodes=ax_nodes,
                image_bytes=image_bytes,
                visual_drift_detected=signal.drift_kind == "pixel_hash_delta",
            )
            if g_receipt.hit and g_receipt.tier_used in (TIER_0_AXTREE, TIER_1_VISUAL_LOCAL):
                new_hash = str(observed.get("observed_pixel_hash") or observed.get("pixel_hash") or "")
                patched_step = copy.deepcopy(step)
                patch_diff: dict[str, Any] = {}
                if new_hash:
                    if step.modality == "browser" and patched_step.browser_anchor is not None:
                        old_h = patched_step.browser_anchor.pixel_hash_anchor
                        patched_step.browser_anchor.pixel_hash_anchor = new_hash
                        patch_diff["pixel_hash_anchor"] = {"old": old_h, "new": new_hash}
                    elif step.modality == "desktop" and patched_step.desktop_anchor is not None:
                        old_h = patched_step.desktop_anchor.pixel_hash_anchor
                        patched_step.desktop_anchor.pixel_hash_anchor = new_hash
                        patch_diff["pixel_hash_anchor"] = {"old": old_h, "new": new_hash}
                return DriftResolution(
                    resolved=True,
                    patched_step=patched_step,
                    patch_diff=patch_diff,
                    resolver_name=self.resolver_name,
                    resolver_kind=EXECUTION_KIND_LOCAL,
                    model_id="",
                    latency_ms=float(g_receipt.latency_ms),
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    reason=f"resolved_locally_via_{g_receipt.tier_used}",
                    tier_used=g_receipt.tier_used,
                    grounding_receipt=g_receipt.to_dict(),
                )

        payload: dict[str, Any] = {
            "model_id": self.model_id,
            "resolver_kind": HOSTED_JEV_VISION_EXECUTION_KIND,
            "playbook_id": playbook.playbook_id,
            "playbook_version": playbook.version,
            "step_index": step.step_index,
            "modality": step.modality,
            "action": step.action,
            "drift_kind": signal.drift_kind,
            "drift_reason": signal.reason,
            "expected_anchor": redact_sensitive_payload(signal.expected_anchor),
            "observed_state": redact_sensitive_payload(signal.observed_state),
            "pixel_hamming_distance": signal.pixel_hamming_distance,
            "postcondition_violations": list(signal.postcondition_violations),
        }

        t0 = time.perf_counter()
        raw_resp: Mapping[str, Any] | None = None

        if self._vision_client is not None:
            raw_resp = self._vision_client(payload)
        else:
            if not _has_configured_jev_key():
                self.last_fallback_used = True
                self.last_fallback_reason = "jev_api_key_missing"
                return DriftResolution(
                    resolved=False,
                    resolver_name=self.resolver_name,
                    resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                    model_id=self.model_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    reason="jev_api_key_missing",
                )
            try:
                from fractalpus import jev_adapter

                decision = jev_adapter.ask_pack(
                    payload,
                    [
                        {
                            "id": "drift_anchor_ok",
                            "type": "noul",
                            "instructions": (
                                f"Evaluate whether observed_state represents the same intended UI target/step "
                                f"after UI drift ({signal.drift_kind}) for step {step.step_index} "
                                f"({step.modality}:{step.action}), and whether safely updating the drifted "
                                f"anchor fields to match observed_state is valid."
                            ),
                        }
                    ],
                    model=self.model_id,
                    caller_scope="fractalpus.ghost_hands.cerebellum_daemon.drift_heal",
                    emit_receipt=True,
                )
                in_tok = int(getattr(decision, "input_tokens", 0) or 0)
                out_tok = int(getattr(decision, "output_tokens", 0) or 0)
                status = str(getattr(decision, "status", "unavailable"))
                if status != "ok":
                    self.last_fallback_used = True
                    self.last_fallback_reason = f"jev_status_{status}"
                    return DriftResolution(
                        resolved=False,
                        resolver_name=self.resolver_name,
                        resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                        model_id=str(getattr(decision, "answered_model", None) or self.model_id),
                        latency_ms=float(getattr(decision, "latency_ms", 0.0) or (time.perf_counter() - t0) * 1000.0),
                        tokens_used=in_tok + out_tok,
                        estimated_cost_usd=float(estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0),
                        jev_call_id=str(getattr(decision, "call_id", "") or ""),
                        reason=self.last_fallback_reason,
                    )
                extracted_patch, patch_reason = _extract_anchor_patch_from_jev_decision(
                    decision,
                    step=step,
                    signal=signal,
                )
                raw_resp = {
                    "resolved": extracted_patch is not None,
                    "anchor_patch": extracted_patch,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "call_id": str(getattr(decision, "call_id", "") or ""),
                    "model_id": str(getattr(decision, "answered_model", None) or self.model_id),
                    "latency_ms": float(getattr(decision, "latency_ms", 0.0) or 0.0),
                    "reason": patch_reason,
                }
            except Exception as exc:
                self.last_fallback_used = True
                self.last_fallback_reason = f"jev_adapter_unavailable:{type(exc).__name__}"
                return DriftResolution(
                    resolved=False,
                    resolver_name=self.resolver_name,
                    resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                    model_id=self.model_id,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    tokens_used=0,
                    estimated_cost_usd=0.0,
                    reason=self.last_fallback_reason,
                )

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if not isinstance(raw_resp, Mapping):
            self.last_fallback_used = True
            self.last_fallback_reason = "invalid_jev_response"
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=self.model_id,
                latency_ms=elapsed_ms,
                reason="invalid_jev_response",
            )

        in_tokens = int(raw_resp.get("input_tokens") or 0)
        out_tokens = int(raw_resp.get("output_tokens") or 0)
        total_tokens = int(
            raw_resp["tokens_used"]
            if raw_resp.get("tokens_used") is not None
            else (in_tokens + out_tokens)
        )
        if raw_resp.get("estimated_cost_usd") is not None:
            cost_usd = float(raw_resp["estimated_cost_usd"])
        elif in_tokens > 0 or out_tokens > 0:
            cost_usd = float(estimate_hosted_jev_cost_usd(in_tokens, out_tokens) or 0.0)
        else:
            cost_usd = float(estimate_hosted_jev_cost_usd(total_tokens, 0) or 0.0)

        call_id = str(raw_resp.get("call_id") or raw_resp.get("jev_call_id") or f"jev-{uuid.uuid4().hex[:12]}")
        effective_model = str(raw_resp.get("model_id") or self.model_id)
        latency_ms = float(raw_resp.get("latency_ms") if raw_resp.get("latency_ms") is not None else elapsed_ms)

        raw_patch = raw_resp.get("anchor_patch")
        if raw_patch is None:
            raw_patch = raw_resp.get("patch")

        if not isinstance(raw_patch, Mapping) or raw_resp.get("resolved") is False:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                reason=str(raw_resp.get("reason") or "no_anchor_patch_returned"),
            )

        patched_step = copy.deepcopy(step)
        patch_diff: dict[str, Any] = {}
        for field_name, new_val in raw_patch.items():
            if patched_step.modality == "browser" and patched_step.browser_anchor is not None:
                if hasattr(patched_step.browser_anchor, field_name):
                    old_val = getattr(patched_step.browser_anchor, field_name)
                    setattr(patched_step.browser_anchor, field_name, copy.deepcopy(new_val))
                    patch_diff[field_name] = {"old": copy.deepcopy(old_val), "new": copy.deepcopy(new_val)}
            elif patched_step.modality == "desktop" and patched_step.desktop_anchor is not None:
                if hasattr(patched_step.desktop_anchor, field_name):
                    old_val = getattr(patched_step.desktop_anchor, field_name)
                    setattr(patched_step.desktop_anchor, field_name, copy.deepcopy(new_val))
                    patch_diff[field_name] = {"old": copy.deepcopy(old_val), "new": copy.deepcopy(new_val)}
            elif patched_step.modality == "cli" and patched_step.cli_anchor is not None:
                if hasattr(patched_step.cli_anchor, field_name):
                    old_val = getattr(patched_step.cli_anchor, field_name)
                    setattr(patched_step.cli_anchor, field_name, copy.deepcopy(new_val))
                    patch_diff[field_name] = {"old": copy.deepcopy(old_val), "new": copy.deepcopy(new_val)}

        if not patch_diff:
            return DriftResolution(
                resolved=False,
                resolver_name=self.resolver_name,
                resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
                model_id=effective_model,
                latency_ms=latency_ms,
                tokens_used=total_tokens,
                estimated_cost_usd=cost_usd,
                jev_call_id=call_id,
                reason="empty_anchor_patch",
            )

        return DriftResolution(
            resolved=True,
            patched_step=patched_step,
            patch_diff=patch_diff,
            resolver_name=self.resolver_name,
            resolver_kind=HOSTED_JEV_VISION_EXECUTION_KIND,
            model_id=effective_model,
            latency_ms=latency_ms,
            tokens_used=total_tokens,
            estimated_cost_usd=cost_usd,
            jev_call_id=call_id,
            reason=str(raw_resp.get("reason") or "anchor_patched_by_hosted_jev"),
            tier_used=TIER_2_HOSTED_JEV,
        )


class CerebellumDistillerDaemon:
    """Background daemon that clusters recurring trajectories and compiles sealed SmartScripts."""

    def __init__(
        self,
        *,
        recorder: LiveTrajectoryRecorder | None = None,
        store: PlaybookStore | None = None,
        state_dir: Path | str | None = None,
        repo_root: Path | str | None = None,
        outcomes_log_path: Path | str | None = None,
        min_support: int = 2,
        poll_interval_sec: float = 1.0,
        sla_ms: float = DEFAULT_LOCAL_REPLAY_SLA_MS,
        auto_demote_gui: bool = True,
        verify_demotion_equivalence: bool = True,
    ) -> None:
        self.state_dir = _resolve_state_dir(state_dir, repo_root)
        self.state_path = self.state_dir / DAEMON_STATE_FILENAME
        self.outcomes_log_path = resolve_outcomes_log_path(
            outcomes_log_path=outcomes_log_path,
            state_dir=self.state_dir,
            repo_root=repo_root,
        )
        self.recorder = recorder if recorder is not None else LiveTrajectoryRecorder(
            state_dir=self.state_dir,
            repo_root=repo_root,
        )
        self.store = store if store is not None else PlaybookStore(self.state_dir / PLAYBOOKS_DIRNAME)
        self.min_support = int(min_support)
        self.poll_interval_sec = max(0.05, float(poll_interval_sec))
        self.auto_demote_gui = bool(auto_demote_gui)
        self.verify_demotion_equivalence = bool(verify_demotion_equivalence)
        self.demotion_compiler = ActionSpaceDemotionCompiler()
        self.equivalence_verifier = DemotionEquivalenceVerifier()
        self.compiler = ProceduralCerebellumCompiler(
            min_support=self.min_support,
            require_live_provenance=True,
            max_dry_run_ms=float(sla_ms),
            enforce_tier_b_gate=True,
        )
        self._lock = threading.Lock()
        self._ingest_lock = _get_ingest_path_lock(self.state_dir / ".ingest.lock")
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._load_state()

    def _load_state(self) -> dict[str, Any]:
        if self.state_path.is_file():
            try:
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    return raw
            except Exception:
                pass
        return {
            "schema_version": "1.0.0",
            "cycle_count": 0,
            "ingested_trajectories": 0,
            "outcomes_cursor_offset": 0,
            "outcomes_file_inode": 0,
            "outcomes_file_first_line_sha256": "",
            "seen_outcome_record_ids": [],
            "compiled_fingerprints": {},
            "quarantined_trajectory_ids": [],
            "last_cycle": None,
            "updated_at_utc": _utc_now_iso(),
        }

    def _persist_state(self) -> None:
        self._state["updated_at_utc"] = _utc_now_iso()
        _atomic_write_json(self.state_path, self._state)

    def _is_quarantined_trajectory(self, traj: ActionTrajectory) -> bool:
        if (
            traj.metadata.get("tier_b_quarantined") is True
            or str(traj.metadata.get("bucket") or "").strip().upper() == "A"
            or _has_quarantine_marker(traj.metadata)
        ):
            return True
        for step in traj.steps:
            if step.metadata.get("tier_b_quarantined") is True or _has_quarantine_marker(step.metadata):
                return True
            blocked, _ = is_tier_b_blocked_step(step)
            if blocked:
                return True
        return False

    def _ingest_outcomes_log(self) -> tuple[int, int, int]:
        """Incrementally ingest new trajectory records from ``self.outcomes_log_path``."""
        with self._ingest_lock:
            with _file_lock(self.state_dir / ".ingest.lock"):
                with self._lock:
                    if self.state_path.is_file():
                        disk_state = self._load_state()
                        if isinstance(disk_state, dict):
                            self._state = disk_state
                    total_ingested = int(self._state.get("ingested_trajectories", 0) or 0)
                    offset = int(self._state.get("outcomes_cursor_offset", 0) or 0)
                    prev_inode = int(self._state.get("outcomes_file_inode", 0) or 0)
                    prev_first_line_sha256 = str(self._state.get("outcomes_file_first_line_sha256", "") or "")
                    seen_ids: set[str] = set(self._state.get("seen_outcome_record_ids") or [])

                if not self.outcomes_log_path.is_file():
                    return 0, 0, total_ingested

                cursor_reset = False
                try:
                    stat_info = self.outcomes_log_path.stat()
                    file_size = stat_info.st_size
                    cur_inode = int(stat_info.st_ino)
                    cur_first_line_sha256 = _first_line_sha256(self.outcomes_log_path)
                    if (
                        file_size < offset
                        or (prev_inode and cur_inode and cur_inode != prev_inode)
                        or (prev_first_line_sha256 and cur_first_line_sha256 and cur_first_line_sha256 != prev_first_line_sha256)
                    ):
                        offset = 0
                        cursor_reset = True
                    if file_size == offset:
                        if cursor_reset:
                            with self._lock:
                                if self.state_path.is_file():
                                    disk_state = self._load_state()
                                    if isinstance(disk_state, dict):
                                        self._state = disk_state
                                self._state["outcomes_cursor_offset"] = 0
                                self._state["outcomes_file_inode"] = cur_inode
                                self._state["outcomes_file_first_line_sha256"] = cur_first_line_sha256
                                self._persist_state()
                        return 0, 0, total_ingested
                    with open(self.outcomes_log_path, "rb") as handle:
                        handle.seek(offset)
                        chunk = handle.read()
                except OSError:
                    return 0, 0, total_ingested

                last_nl = chunk.rfind(b"\n")
                if last_nl == -1:
                    return 0, 0, total_ingested
                complete_chunk = chunk[: last_nl + 1]
                try:
                    existing_recorder_ids: set[str] = {
                        t.trajectory_id for t in self.recorder.load_trajectories(raise_on_error=True)
                    }
                except OSError:
                    return 0, 0, total_ingested

                new_ingested = 0
                duplicates_skipped = 0
                malformed_skipped = 0
                committed_offset = offset
                cursor = offset
                for raw_line_bytes in complete_chunk.splitlines(keepends=True):
                    line_end = cursor + len(raw_line_bytes)
                    stripped = raw_line_bytes.decode("utf-8", errors="replace").strip()
                    if not stripped:
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    try:
                        payload = json.loads(stripped)
                    except Exception:
                        malformed_skipped += 1
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    if not isinstance(payload, Mapping):
                        malformed_skipped += 1
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    try:
                        traj = outcome_record_to_trajectory(payload)
                    except Exception:
                        malformed_skipped += 1
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    if traj is None:
                        malformed_skipped += 1
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    rec_id = str(payload.get("trajectory_id") or payload.get("record_id") or traj.trajectory_id).strip()
                    if rec_id in seen_ids and traj.trajectory_id in existing_recorder_ids:
                        duplicates_skipped += 1
                        committed_offset = line_end
                        cursor = line_end
                        continue
                    if traj.trajectory_id not in existing_recorder_ids:
                        try:
                            self.recorder.record_trajectory(traj)
                            existing_recorder_ids.add(traj.trajectory_id)
                        except OSError:
                            break
                        except (ValueError, TypeError, CerebellumError):
                            malformed_skipped += 1
                            committed_offset = line_end
                            cursor = line_end
                            continue
                    seen_ids.add(rec_id)
                    new_ingested += 1
                    committed_offset = line_end
                    cursor = line_end

                updated_total = total_ingested + new_ingested
                with self._lock:
                    if self.state_path.is_file():
                        disk_state = self._load_state()
                        if isinstance(disk_state, dict):
                            self._state = disk_state
                    disk_offset = int(self._state.get("outcomes_cursor_offset", 0) or 0)
                    disk_inode = int(self._state.get("outcomes_file_inode", 0) or 0)
                    disk_total = int(self._state.get("ingested_trajectories", 0) or 0)
                    disk_seen: set[str] = set(self._state.get("seen_outcome_record_ids") or [])
                    if cursor_reset or (disk_inode and disk_inode != cur_inode):
                        self._state["outcomes_cursor_offset"] = committed_offset
                    else:
                        self._state["outcomes_cursor_offset"] = max(disk_offset, committed_offset)
                    self._state["outcomes_file_inode"] = cur_inode
                    self._state["outcomes_file_first_line_sha256"] = cur_first_line_sha256
                    self._state["seen_outcome_record_ids"] = sorted(disk_seen | seen_ids)
                    self._state["ingested_trajectories"] = max(disk_total, updated_total)
                    prev_malformed = int(self._state.get("outcomes_malformed_count", 0) or 0)
                    self._state["outcomes_malformed_count"] = prev_malformed + malformed_skipped
                    self._persist_state()
                return new_ingested, duplicates_skipped, updated_total

    def run_distillation_cycle(self) -> DistillationCycleReport:
        """Execute one incremental clustering and SmartScript compilation pass."""
        t0 = time.perf_counter()
        new_outcomes_ingested, outcomes_duplicates_skipped, ingested_total = self._ingest_outcomes_log()
        all_trajectories = self.recorder.load_trajectories()

        eligible: list[ActionTrajectory] = []
        quarantined_ids: list[str] = []
        seen_traj_ids: set[str] = set()
        for traj in all_trajectories:
            if traj.trajectory_id in seen_traj_ids:
                continue
            seen_traj_ids.add(traj.trajectory_id)
            if self._is_quarantined_trajectory(traj):
                quarantined_ids.append(traj.trajectory_id)
                continue
            eligible.append(traj)

        clusters: list[TrajectoryCluster] = cluster_trajectories(
            eligible,
            min_support=self.min_support,
            require_verified=True,
            require_live_provenance=True,
        )

        compiled_ids: list[str] = []
        skipped_ids: list[str] = []
        errors: list[dict[str, str]] = []
        demoted_playbooks: list[str] = []
        demotion_reports: dict[str, dict[str, Any]] = {}
        equivalence_verified_count = 0

        with self._lock:
            compiled_fps: dict[str, str] = dict(self._state.get("compiled_fingerprints") or {})
            base_cycle_index = int(self._state.get("cycle_count", 0))

        for cluster in clusters:
            existing_pb_id = compiled_fps.get(cluster.fingerprint)
            if existing_pb_id and self.store.get(existing_pb_id) is not None:
                skipped_ids.append(existing_pb_id)
                continue
            try:
                target_cluster = cluster
                applied_demotion_report: DemotionReport | None = None
                applied_eq_receipt: dict[str, Any] | None = None
                rejected_demotion_report: dict[str, Any] | None = None
                eq_verified = False

                if self.auto_demote_gui and cluster.trajectories:
                    orig_sample = cluster.trajectories[0]
                    demoted_trajs: list[ActionTrajectory] = []
                    dem_reports: list[DemotionReport] = []
                    for tr in cluster.trajectories:
                        d_tr, d_rep = self.demotion_compiler.demote_trajectory(tr)
                        demoted_trajs.append(d_tr)
                        dem_reports.append(d_rep)
                    sample_rep = dem_reports[0]
                    if sample_rep.demoted_steps_count > 0:
                        can_apply = True
                        if self.verify_demotion_equivalence:
                            eq_rec = self.equivalence_verifier.verify(
                                orig_sample.steps,
                                demoted_trajs[0].steps,
                            )
                            applied_eq_receipt = eq_rec.to_dict()
                            if eq_rec.blocked_reasons or not eq_rec.equivalent:
                                # Keep non-demoted safe GUI playbook when verification blocks/fails.
                                can_apply = False
                                rejected_demotion_report = {
                                    **sample_rep.to_dict(),
                                    "equivalence_verified": False,
                                    "equivalence_receipt": applied_eq_receipt,
                                }
                            else:
                                eq_verified = True
                        if can_apply:
                            target_cluster = TrajectoryCluster(
                                cluster_id=cluster.cluster_id,
                                fingerprint=cluster.fingerprint,
                                workflow_name=cluster.workflow_name,
                                trajectory_ids=list(cluster.trajectory_ids),
                                trajectories=demoted_trajs,
                                support_count=cluster.support_count,
                                verified_count=cluster.verified_count,
                                inferred_params=list(cluster.inferred_params),
                                variable_fields=copy.deepcopy(cluster.variable_fields),
                                invariant_step_count=cluster.invariant_step_count,
                            )
                            applied_demotion_report = sample_rep
                    elif sample_rep.blocked_unsafe_demotions:
                        rejected_demotion_report = {
                            **sample_rep.to_dict(),
                            "equivalence_verified": False,
                        }

                playbook, receipt = self.compiler.compile_cluster(target_cluster)
                if not receipt.verified:
                    errors.append(
                        {
                            "cluster_id": cluster.cluster_id,
                            "error": receipt.error_message or "dry_run_verification_failed",
                        }
                    )
                    continue

                if applied_demotion_report is not None:
                    playbook.metadata["demoted_steps_count"] = int(
                        applied_demotion_report.demoted_steps_count
                    )
                    playbook.metadata["demotion_report"] = applied_demotion_report.to_dict()
                    playbook.metadata["demotion_receipt"] = copy.deepcopy(applied_eq_receipt)
                    playbook.metadata["execution_kind"] = EXECUTION_KIND_LOCAL
                    playbook.seal()
                    demoted_playbooks.append(playbook.playbook_id)
                    demotion_reports[playbook.playbook_id] = {
                        **applied_demotion_report.to_dict(),
                        "equivalence_verified": bool(eq_verified),
                        "equivalence_receipt": copy.deepcopy(applied_eq_receipt),
                    }
                    if eq_verified:
                        equivalence_verified_count += 1
                elif rejected_demotion_report is not None:
                    playbook.metadata["demoted_steps_count"] = 0
                    playbook.metadata["demotion_report"] = copy.deepcopy(rejected_demotion_report)
                    playbook.metadata["execution_kind"] = EXECUTION_KIND_LOCAL
                    playbook.seal()
                    demotion_reports[playbook.playbook_id] = copy.deepcopy(rejected_demotion_report)

                self.store.register(playbook)
                compiled_fps[cluster.fingerprint] = playbook.playbook_id
                compiled_ids.append(playbook.playbook_id)
            except TierBCompilationBlockedError as exc:
                quarantined_ids.extend(cluster.trajectory_ids)
                errors.append({"cluster_id": cluster.cluster_id, "error": str(exc)})
            except Exception as exc:
                errors.append({"cluster_id": cluster.cluster_id, "error": f"{type(exc).__name__}: {exc}"})

        cycle_index = base_cycle_index + 1
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        report = DistillationCycleReport(
            cycle_index=cycle_index,
            trajectories_loaded=len(all_trajectories),
            trajectories_quarantined=len(sorted(set(quarantined_ids))),
            clusters_found=len(clusters),
            playbooks_compiled=compiled_ids,
            playbooks_skipped=skipped_ids,
            compile_errors=errors,
            elapsed_ms=elapsed_ms,
            timestamp_utc=_utc_now_iso(),
            demoted_playbooks=demoted_playbooks,
            demotion_reports=demotion_reports,
            equivalence_verified_count=equivalence_verified_count,
            ingested_trajectories=ingested_total,
            new_outcomes_ingested=new_outcomes_ingested,
            outcomes_duplicates_skipped=outcomes_duplicates_skipped,
        )
        with _file_lock(self.state_dir / ".ingest.lock"):
            with self._lock:
                if self.state_path.is_file():
                    disk_state = self._load_state()
                    if isinstance(disk_state, dict):
                        self._state = disk_state
                self._state["cycle_count"] = max(int(self._state.get("cycle_count", 0) or 0) + 1, cycle_index)
                merged_fps = dict(self._state.get("compiled_fingerprints") or {})
                merged_fps.update(compiled_fps)
                self._state["compiled_fingerprints"] = merged_fps
                self._state["quarantined_trajectory_ids"] = sorted(
                    set(self._state.get("quarantined_trajectory_ids") or []) | set(quarantined_ids)
                )
                self._state["last_cycle"] = report.to_dict()
                self._persist_state()
        _emit_cerebellum_decision_effect(
            action="run_distillation_cycle",
            consumer_id="ghost_hands.cerebellum.distiller_consumer",
            activation_mechanism="fractalpus/ghost_hands/cerebellum_daemon.py:CerebellumDistillerDaemon.run_distillation_cycle",
            before=f"cycle:{cycle_index - 1}:trajs:{len(all_trajectories)}",
            after=f"cycle:{cycle_index}:compiled:{len(compiled_ids)}:skipped:{len(skipped_ids)}",
            receipt_id=f"distill_cycle:{cycle_index}",
            effective=bool(compiled_ids or demoted_playbooks),
            ops_dir=_infer_ops_dir(self.state_dir),
            detail={
                "cycle_index": int(cycle_index),
                "trajectories_loaded": len(all_trajectories),
                "trajectories_quarantined": int(report.trajectories_quarantined),
                "clusters_found": len(clusters),
                "compiled_count": len(compiled_ids),
                "skipped_count": len(skipped_ids),
                "demoted_count": len(demoted_playbooks),
                "equivalence_verified_count": int(equivalence_verified_count),
            },
        )
        return report

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.run_distillation_cycle()
            except Exception:
                pass
            self._stop_event.wait(self.poll_interval_sec)

    def start(self) -> None:
        """Start the background distillation loop."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="cerebellum-distiller-daemon",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal graceful stop and wait for background thread shutdown."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        with self._lock:
            self._thread = None
            self._persist_state()

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def status(self) -> dict[str, Any]:
        """Return current daemon status snapshot."""
        with self._lock:
            playbooks = self.store.list_playbooks()
            return {
                "running": self.is_running,
                "state_dir": str(self.state_dir),
                "trajectories_log": str(self.recorder.log_path),
                "outcomes_log_path": str(self.outcomes_log_path),
                "ingested_trajectories": int(self._state.get("ingested_trajectories", 0) or 0),
                "outcomes_malformed_count": int(self._state.get("outcomes_malformed_count", 0) or 0),
                "daemon_state_path": str(self.state_path),
                "cycle_count": int(self._state.get("cycle_count", 0)),
                "playbooks_count": len(playbooks),
                "playbooks": [
                    {
                        "playbook_id": pb.playbook_id,
                        "workflow_name": pb.workflow_name,
                        "version": pb.version,
                        "playbook_sha256": pb.playbook_sha256,
                        "steps_count": len(pb.steps),
                        "heal_count": len(pb.heal_history),
                    }
                    for pb in playbooks
                ],
                "quarantined_trajectory_count": len(self._state.get("quarantined_trajectory_ids") or []),
                "last_cycle": copy.deepcopy(self._state.get("last_cycle")),
                "updated_at_utc": self._state.get("updated_at_utc"),
            }


def _extract_primary_anchor_hash(playbook: CompiledPlaybook) -> str:
    for step in playbook.steps:
        if step.browser_anchor is not None and step.browser_anchor.pixel_hash_anchor:
            return step.browser_anchor.pixel_hash_anchor
        if step.desktop_anchor is not None and step.desktop_anchor.pixel_hash_anchor:
            return step.desktop_anchor.pixel_hash_anchor
    return ""


class SelfHealingReplayRunner:
    """Executes compiled playbooks at $0 / <50ms with drift-only hosted Jev Vision healing."""

    def __init__(
        self,
        *,
        store: PlaybookStore,
        drift_resolver: DriftResolver | None = None,
        vision_client: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        grounding_cascade: TieredGroundingCascade | None = None,
        sla_ms: float = DEFAULT_SLA_MS,
    ) -> None:
        self.store = store
        self.sla_ms = float(sla_ms)
        self._adapter: HostedJevDriftResolverAdapter | None = None
        if drift_resolver is not None:
            resolved_drift_fn: DriftResolver = drift_resolver
        else:
            self._adapter = HostedJevDriftResolverAdapter(
                vision_client=vision_client,
                grounding_cascade=grounding_cascade,
            )
            resolved_drift_fn = self._adapter
        self.engine = ProceduralCerebellumEngine(
            default_drift_resolver=resolved_drift_fn,
            sla_ms=self.sla_ms,
            playbook_registry=self.store,
        )

    def replay(
        self,
        playbook_id: str,
        inputs: Mapping[str, Any],
        *,
        step_executor: StepExecutor,
        auto_heal: bool = True,
    ) -> ReplayReceipt:
        """Replay a sealed playbook by ID, escalating strictly on detected drift."""
        playbook = self.store.get(playbook_id)
        if playbook is None:
            raise CerebellumError(f"Playbook not found in store: {playbook_id!r}")

        previous_version = playbook.version
        if self._adapter is not None:
            self._adapter.reset_call_state()

        receipt: PlaybookVerificationReceipt
        resulting_playbook: CompiledPlaybook
        heal_prov: HealProvenanceReceipt | None
        receipt, resulting_playbook, heal_prov = self.engine.replay(
            playbook,
            inputs,
            step_executor=step_executor,
            auto_heal=auto_heal,
            playbook_registry=self.store,
        )

        healed = heal_prov is not None and resulting_playbook.version > previous_version
        if healed:
            self.store.register(resulting_playbook)

        drift_detected = len(receipt.drift_signals) > 0
        drift_kind = str(receipt.drift_signals[0].get("drift_kind", "")) if drift_detected else ""
        fallback_used = bool(self._adapter.last_fallback_used) if self._adapter is not None else False
        fallback_reason = str(self._adapter.last_fallback_reason) if self._adapter is not None else ""

        # Hosted-Jev Honesty: report hosted_api ONLY when hosted Jev Vision actually ran.
        if (
            heal_prov is not None
            and heal_prov.resolver_kind == HOSTED_JEV_VISION_EXECUTION_KIND
            and (float(receipt.estimated_cost_usd) > 0.0 or bool(heal_prov.jev_call_id))
        ):
            execution_kind = HOSTED_JEV_VISION_EXECUTION_KIND
            resolved_cost_usd = float(receipt.estimated_cost_usd)
        else:
            execution_kind = EXECUTION_KIND_LOCAL
            resolved_cost_usd = (
                0.0
                if (
                    heal_prov is not None
                    and heal_prov.resolver_kind in {LOCAL_ANCHOR_RING_RESOLVER_KIND, EXECUTION_KIND_LOCAL}
                )
                else float(receipt.estimated_cost_usd)
            )

        raw_pb_meta = getattr(resulting_playbook, "metadata", None)
        pb_meta = raw_pb_meta if isinstance(raw_pb_meta, Mapping) else {}
        demoted_steps_count = int(pb_meta.get("demoted_steps_count", 0) or 0)
        raw_dem_receipt = pb_meta.get("demotion_receipt")
        demotion_receipt = copy.deepcopy(dict(raw_dem_receipt)) if isinstance(raw_dem_receipt, Mapping) else None
        stored_tier, stored_esc_reason = self.store.get_engine_tier(resulting_playbook.playbook_id)
        engine_tier = str(stored_tier or pb_meta.get("engine_tier") or "")
        escalation_reason = str(stored_esc_reason or pb_meta.get("escalation_reason") or "")

        replay_receipt = ReplayReceipt(
            playbook_id=resulting_playbook.playbook_id,
            version=resulting_playbook.version,
            previous_version=previous_version,
            playbook_sha256=resulting_playbook.playbook_sha256,
            verified=receipt.verified,
            healed=healed,
            drift_detected=drift_detected,
            drift_kind=drift_kind,
            elapsed_ms=receipt.elapsed_ms,
            under_50ms_sla=receipt.under_50ms_sla,
            under_40ms_sla=receipt.elapsed_ms < DEFAULT_LOCAL_REPLAY_SLA_MS,
            tokens_used=receipt.tokens_used,
            estimated_cost_usd=resolved_cost_usd,
            execution_tier=receipt.execution_tier,
            execution_kind=execution_kind,
            resolver_kind=heal_prov.resolver_kind if heal_prov is not None else EXECUTION_KIND_LOCAL,
            model_id=heal_prov.model_id if heal_prov is not None else "",
            jev_call_id=heal_prov.jev_call_id if heal_prov is not None else "",
            fallback_used=fallback_used,
            fallback_reason=fallback_reason,
            updated_anchor_hash=_extract_primary_anchor_hash(resulting_playbook),
            steps_executed=receipt.steps_executed,
            demoted_steps_count=demoted_steps_count,
            demotion_receipt=demotion_receipt,
            engine_tier=engine_tier,
            escalation_reason=escalation_reason,
            outputs=copy.deepcopy(receipt.outputs),
            heal_provenance=heal_prov.to_dict() if heal_prov is not None else None,
            error_message=receipt.error_message,
            timestamp_utc=receipt.timestamp_utc or _utc_now_iso(),
        )
        _emit_cerebellum_decision_effect(
            action="replay",
            consumer_id="ghost_hands.cerebellum.replay_consumer",
            activation_mechanism="fractalpus/ghost_hands/cerebellum_daemon.py:SelfHealingReplayRunner.replay",
            before=f"v{previous_version}",
            after=(
                f"v{resulting_playbook.version}:"
                f"{'healed' if healed else ('verified' if receipt.verified else 'unverified')}"
            ),
            receipt_id=f"{resulting_playbook.playbook_id}:v{resulting_playbook.version}:replay",
            effective=bool(receipt.verified),
            ops_dir=_infer_ops_dir(self.store.playbooks_dir),
            detail={
                "playbook_id": str(resulting_playbook.playbook_id),
                "version": int(resulting_playbook.version),
                "verified": bool(receipt.verified),
                "healed": bool(healed),
                "drift_detected": bool(drift_detected),
                "execution_kind": str(execution_kind),
                "steps_executed": int(receipt.steps_executed),
            },
        )
        return replay_receipt
