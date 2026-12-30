"""Universal autonomic consent-first disabled-organ discovery engine.

Discovers high-value unconfigured or disabled Fractalpus organs in any
downstream repository and emits a single crisp plain-language benefit + cost
summary prompt (``ConsentPromptPayloadV1``) for ``SessionStart`` injection on
Antigravity, Codex, and Claude Code.

Invariants:
- Pure Python 3.10+ stdlib on the hot path; zero network calls; zero subprocesses.
- Designed to complete ``evaluate_session_start_consent`` in <5ms (single snapshot read).
- Zero writes inside ``repo_root`` (never dirties ``git status``; explicit writer guard).
- Per-capability ``unasked | granted | declined | deferred`` state is persisted atomically
  under a cross-process lock in ``~/.fractalpus/config.json`` (or
  ``$FRACTALPUS_USER_CONFIG`` / explicit ``user_config_path``) so already-answered
  organs stay 100% silent on Session 2+.
- Fail-closed on corrupt JSON, malformed nested consent blocks, and corrupt repo
  config (preserving airgap suppression).
- Never leaks or prints secret key contents; only checks presence/non-emptiness.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from typing import Any, Literal

from fractalpus.federation_consent.consent_store import (
    DEFAULT_STANDING_CONSENT_REL,
    check_standing_consent,
    ensure_consent_git_exclude,
    standing_consent_status,
)

SCHEMA_VERSION: str = "1.0"
USER_CONFIG_SECTION: str = "consent_onboarding"
CONSENT_STATES: frozenset[str] = frozenset({"unasked", "granted", "declined", "deferred"})
SUPPORTED_HARNESSES: frozenset[str] = frozenset({"antigravity", "codex", "claude_code"})
ConsentState = Literal["unasked", "granted", "declined", "deferred"]

_CHAT_LOG_REL_DIRS: tuple[tuple[str, ...], ...] = (
    (".ops", "chat_logs"),
    (".ops", "transcripts"),
    (".ops", "history"),
    (".codex", "sessions"),
    (".claude", "chats"),
    (".claude", "sessions"),
    (".antigravity", "logs"),
)

_OPENROUTER_KEYFILES: tuple[str, ...] = (".openrouter.key", "openrouter.key")
_JEV_KEYFILES: tuple[str, ...] = (".jev.key", "jev.key")
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _resolve_model_and_pricing() -> tuple[str, float, str, float]:
    """Load canonical model IDs and rates from budget ledger with safe fallback."""
    try:
        from fractalpus.budget.ledger import (
            HOSTED_JEV_MODEL_ID,
            OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
            OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        )

        return (
            OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
            HOSTED_JEV_MODEL_ID,
            TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        )
    except Exception:
        return (
            "deepseek/deepseek-v4.1-flash-1214",
            0.02,
            "jev-1.16.0",
            0.042,
        )


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_harness(harness: str | None) -> str:
    raw = str(harness or "antigravity").strip().lower().replace("-", "_")
    if raw in SUPPORTED_HARNESSES:
        return raw
    return "antigravity"


def default_user_config_path() -> Path:
    """Return the user-level Fractalpus config path (never inside target repo)."""
    override = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".fractalpus" / "config.json"


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, str]:
    """Read a JSON object without raising.

    Returns ``(data, status)`` where *status* is ``"ok"``, ``"missing"``, or ``"corrupt"``.
    """
    if not path.is_file():
        return None, "missing"
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, "corrupt"
    if not isinstance(parsed, dict):
        return None, "corrupt"
    return parsed, "ok"


def _get_thread_lock(lock_key: str) -> threading.Lock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(lock_key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[lock_key] = lock
        return lock


@contextmanager
def _config_file_lock(cfg_path: Path) -> Iterator[None]:
    """Serialize read-modify-replace transactions across threads and processes."""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cfg_path.parent / f".{cfg_path.name}.lock"
    lock_key = os.path.normcase(str(lock_path.resolve()))
    thread_lock = _get_thread_lock(lock_key)
    with thread_lock:
        handle = open(lock_path, "a+b")
        try:
            handle.seek(0)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                deadline = time.monotonic() + 5.0
                while True:
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock {lock_path}") from None
                        time.sleep(0.005)
                try:
                    yield
                finally:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    try:
                        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            handle.close()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write *payload* as UTF-8 JSON with fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _assert_not_inside_repo(cfg_path: Path, repo_root: str | Path | None) -> None:
    """Refuse to write consent state inside the target repository."""
    if repo_root is None:
        return
    resolved_cfg = cfg_path.expanduser().resolve()
    resolved_repo = Path(repo_root).expanduser().resolve()
    try:
        resolved_cfg.relative_to(resolved_repo)
    except ValueError:
        return
    raise ValueError(
        f"Refusing to persist user consent state inside repo_root ({resolved_cfg} is under {resolved_repo})"
    )


def _has_nonempty_str(mapping: Mapping[str, Any] | None, key: str) -> bool:
    if not isinstance(mapping, Mapping):
        return False
    val = mapping.get(key)
    return isinstance(val, str) and bool(val.strip())


def _has_nonempty_keyfile_ref(mapping: Mapping[str, Any] | None, key: str) -> bool:
    """Return True only when *mapping[key]* points to an existing non-empty file."""
    if not isinstance(mapping, Mapping):
        return False
    raw = mapping.get(key)
    if not isinstance(raw, str) or not raw.strip():
        return False
    try:
        candidate = Path(raw.strip()).expanduser()
        return candidate.is_file() and candidate.stat().st_size > 0
    except OSError:
        return False


def _has_repo_keyfile(repo_root: Path, filenames: tuple[str, ...], *, ops_exists: bool = True) -> bool:
    if not ops_exists:
        return False
    ops_dir = repo_root / ".ops"
    for name in filenames:
        candidate = ops_dir / name
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _has_local_chat_logs(repo_root: Path, *, ops_exists: bool = True) -> bool:
    """Return True if any known local repo chat-log directory contains entries."""
    for parts in _CHAT_LOG_REL_DIRS:
        if not ops_exists and parts[0] == ".ops":
            continue
        candidate = repo_root.joinpath(*parts)
        try:
            if candidate.is_dir():
                with os.scandir(candidate) as it:
                    if next(it, None) is not None:
                        return True
        except OSError:
            continue
    return False


def _is_airgap_enabled(repo_cfg: Mapping[str, Any] | None) -> bool:
    if not isinstance(repo_cfg, Mapping):
        return False
    if repo_cfg.get("airgap_mode") is True:
        return True
    privacy = repo_cfg.get("privacy")
    return isinstance(privacy, Mapping) and privacy.get("airgap_mode") is True


def _load_secrets_dict(user_cfg_path: Path) -> dict[str, Any] | None:
    secrets_path = user_cfg_path.parent / "secrets.json"
    data, status = _read_json_dict(secrets_path)
    return data if status == "ok" else None


def _is_decided_federation_state(value: Any) -> bool:
    return isinstance(value, str) and value in {"granted", "declined"}


@dataclass(frozen=True)
class OrganDescriptor:
    """Static metadata describing a discoverable optional Fractalpus organ."""

    organ_id: str
    display_name: str
    benefit: str
    cost_summary: str
    setup_hint: str


@dataclass(frozen=True)
class ConsentDecision:
    """Persisted per-organ consent decision stored in user config."""

    organ_id: str
    state: ConsentState
    decided_utc: str | None = None
    actor: str = "default"
    harness: str = "antigravity"

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "decided_utc": self.decided_utc,
            "actor": self.actor,
            "harness": self.harness,
        }


@dataclass(frozen=True)
class OrganDiscoveryStatus:
    """Live discovery & consent status for one organ in a repository."""

    organ_id: str
    display_name: str
    configured: bool
    consent_state: ConsentState
    eligible: bool
    reason: str
    benefit: str
    cost_summary: str
    setup_hint: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "organ_id": self.organ_id,
            "display_name": self.display_name,
            "configured": self.configured,
            "consent_state": self.consent_state,
            "eligible": self.eligible,
            "reason": self.reason,
            "benefit": self.benefit,
            "cost_summary": self.cost_summary,
            "setup_hint": self.setup_hint,
        }


@dataclass(frozen=True)
class ConsentPromptPayloadV1:
    """SessionStart-ready consent discovery payload (Antigravity, Codex, Claude Code)."""

    schema_version: str
    harness: str
    should_prompt: bool
    pending_organs: tuple[OrganDiscoveryStatus, ...]
    already_decided_organs: tuple[str, ...]
    prompt_text: str
    user_config_path: str
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "harness": self.harness,
            "should_prompt": self.should_prompt,
            "pending_organs": [organ.to_dict() for organ in self.pending_organs],
            "already_decided_organs": list(self.already_decided_organs),
            "prompt_text": self.prompt_text,
            "user_config_path": self.user_config_path,
            "elapsed_ms": self.elapsed_ms,
        }


def _build_organ_catalog() -> tuple[OrganDescriptor, ...]:
    or_model, or_rate, jev_model, jev_rate = _resolve_model_and_pricing()
    return (
        OrganDescriptor(
            organ_id="openrouter_s2_floor",
            display_name=f"OpenRouter :floor S2 ({or_model}:floor)",
            benefit="Ultra-cheap System-2 planning, triage, and SmartScript reasoning with price-floor routing and zero artificial caps.",
            cost_summary=f"~${or_rate:.2f}/1M input tokens (OpenRouter pay-as-you-go, zero caps)",
            setup_hint="fractalpus keys set --openrouter (or set OPENROUTER_API_KEY)",
        ),
        OrganDescriptor(
            organ_id="hosted_jev_s1",
            display_name=f"Hosted Jev 1.16 S1 ({jev_model})",
            benefit="Calibrated System-1 yes/no gates, classification, scoring, and multimodal triage.",
            cost_summary=f"~${jev_rate:.3f}/1M input tokens ($0 output; hosted TypeSafe API)",
            setup_hint="fractalpus keys set --jev (or set JEV_API_KEY)",
        ),
        OrganDescriptor(
            organ_id="peer_reviewer_codex",
            display_name="Peer Reviewer (codex / gpt-6.3-astra)",
            benefit="Independent cross-harness PR red-teaming, security/concurrency verification, and root-cause forensics.",
            cost_summary="Uses your existing Codex CLI / API quota",
            setup_hint="Set models.peer_sniper_enabled=true in ~/.fractalpus/config.json",
        ),
        OrganDescriptor(
            organ_id="native_blood_hooks",
            display_name="Native Blood Hooks",
            benefit="Sub-millisecond native safety guards, PR-head verification, and low-overhead hook execution.",
            cost_summary="$0 local execution",
            setup_hint="Enable hooks.native_blood=true in ~/.fractalpus/config.json",
        ),
        OrganDescriptor(
            organ_id="brownfield_intent_recovery",
            display_name="Brownfield Intent Recovery",
            benefit="Recovers original architecture intent and invariants from existing local repo chat transcripts.",
            cost_summary="$0 local extraction (optional summary uses configured S2 model)",
            setup_hint="Run fractalpus exorcise on this repo after granting consent",
        ),
        OrganDescriptor(
            organ_id="cross_project_federation",
            display_name="Cross-Project Federation",
            benefit="Shares Merkle/SHA-256-verified capsules, $0 SmartScripts, and engineering scars across local repos with fail-closed secret blocking.",
            cost_summary="$0 local-only exchange (zero cloud uploads)",
            setup_hint="python -m fractalpus.federation_consent --grant-all",
        ),
        OrganDescriptor(
            organ_id="autopilot",
            display_name="Background Autopilot",
            benefit="Autonomous background watchdog, merge-train, and crash-rescue daemon for hands-free repo operations.",
            cost_summary="$0 local background daemon",
            setup_hint="fractalpus autopilot start --background (or set autopilot.enabled=true in .ops/fractalpus.json)",
        ),
        OrganDescriptor(
            organ_id="ghost_hands",
            display_name="Ghost Hands",
            benefit="Autonomous parallel browser & desktop automation with fail-closed Tier B confirmation pauses.",
            cost_summary="$0 local automation",
            setup_hint="fractalpus init --ghost-hands (or set ghost_hands.enabled=true in .ops/fractalpus.json)",
        ),
        OrganDescriptor(
            organ_id="smartscripts",
            display_name="SmartScripts",
            benefit="Reusable $0 deterministic + System-1 workflow scripts shared across worktrees.",
            cost_summary="$0 local execution",
            setup_hint="Set smartscripts.worktree_sharing.enabled=true in .ops/fractalpus.json",
        ),
        OrganDescriptor(
            organ_id="release_train",
            display_name="Release Train",
            benefit="Automated green-PR stream-merging and continuous micro-release pipeline.",
            cost_summary="$0 local/CI automation",
            setup_hint="Set release_train.enabled=true in .ops/fractalpus.json",
        ),
    )


_ORGAN_CATALOG: tuple[OrganDescriptor, ...] = _build_organ_catalog()
ORGAN_IDS: tuple[str, ...] = tuple(desc.organ_id for desc in _ORGAN_CATALOG)
_ORGAN_BY_ID: dict[str, OrganDescriptor] = {desc.organ_id: desc for desc in _ORGAN_CATALOG}


def _parse_decisions_from_config(
    user_cfg: Mapping[str, Any] | None,
) -> tuple[dict[str, ConsentDecision], bool]:
    """Parse nested consent decisions.

    Returns ``(decisions, is_valid)``. When ``consent_onboarding`` or its
    ``decisions`` field is present with a non-mapping type, ``is_valid`` is
    ``False`` so callers fail closed instead of re-prompting or clobbering.
    """
    if not isinstance(user_cfg, Mapping):
        return {}, True
    if USER_CONFIG_SECTION not in user_cfg:
        return {}, True
    section = user_cfg.get(USER_CONFIG_SECTION)
    if not isinstance(section, Mapping):
        return {}, False
    if "decisions" not in section:
        return {}, True
    raw_decisions = section.get("decisions")
    if not isinstance(raw_decisions, Mapping):
        return {}, False

    decisions: dict[str, ConsentDecision] = {}
    for organ_id, raw in raw_decisions.items():
        if not isinstance(organ_id, str) or organ_id not in _ORGAN_BY_ID:
            continue
        if not isinstance(raw, Mapping):
            return {}, False
        state = raw.get("state")
        if not isinstance(state, str) or state not in CONSENT_STATES:
            return {}, False
        decided_utc = raw.get("decided_utc")
        actor = raw.get("actor")
        harness = raw.get("harness")
        decisions[organ_id] = ConsentDecision(
            organ_id=organ_id,
            state=state,  # type: ignore[arg-type]
            decided_utc=decided_utc if isinstance(decided_utc, str) and decided_utc.strip() else None,
            actor=actor.strip() if isinstance(actor, str) and actor.strip() else "default",
            harness=_normalize_harness(harness if isinstance(harness, str) else "antigravity"),
        )
    return decisions, True


def load_consent_decisions(
    user_config_path: str | Path | None = None,
) -> dict[str, ConsentDecision]:
    """Load persisted per-organ consent decisions from user config."""
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    data, status = _read_json_dict(cfg_path)
    if status != "ok":
        return {}
    decisions, is_valid = _parse_decisions_from_config(data)
    return decisions if is_valid else {}


def _check_organ_configured(
    organ_id: str,
    *,
    repo_root: Path,
    ops_exists: bool,
    repo_cfg: Mapping[str, Any] | None,
    repo_cfg_corrupt: bool,
    user_cfg: Mapping[str, Any] | None,
    user_cfg_path: Path,
    secrets_cfg: Mapping[str, Any] | None,
    env: Mapping[str, str],
) -> tuple[bool, bool, str]:
    """Return ``(configured, eligible, reason)`` for one organ (zero network/subprocess)."""
    if organ_id == "openrouter_s2_floor":
        if (
            _has_nonempty_str(env, "OPENROUTER_API_KEY")
            or _has_nonempty_keyfile_ref(env, "OPENROUTER_API_KEY_FILE")
            or _has_nonempty_str(secrets_cfg, "openrouter_api_key")
            or _has_nonempty_keyfile_ref(secrets_cfg, "openrouter_key_file")
            or _has_repo_keyfile(repo_root, _OPENROUTER_KEYFILES, ops_exists=ops_exists)
        ):
            return True, True, "api_key_detected"
        intel = user_cfg.get("intel") if isinstance(user_cfg, Mapping) else None
        if isinstance(intel, Mapping) and intel.get("openrouter_enabled") is True:
            return True, True, "enabled_in_user_config"
        return False, True, "not_configured"

    if organ_id == "hosted_jev_s1":
        if (
            _has_nonempty_str(env, "JEV_API_KEY")
            or _has_nonempty_keyfile_ref(env, "JEV_API_KEY_FILE")
            or _has_nonempty_str(secrets_cfg, "jev_api_key")
            or _has_nonempty_keyfile_ref(secrets_cfg, "jev_key_file")
            or _has_repo_keyfile(repo_root, _JEV_KEYFILES, ops_exists=ops_exists)
        ):
            return True, True, "api_key_detected"
        jev_cfg = user_cfg.get("jev") if isinstance(user_cfg, Mapping) else None
        if isinstance(jev_cfg, Mapping) and jev_cfg.get("enabled") is True:
            return True, True, "enabled_in_user_config"
        return False, True, "not_configured"

    if organ_id == "peer_reviewer_codex":
        for cfg in (user_cfg, repo_cfg):
            if not isinstance(cfg, Mapping):
                continue
            models = cfg.get("models")
            if isinstance(models, Mapping) and models.get("peer_sniper_enabled") is True:
                return True, True, "peer_sniper_enabled"
            peer_rev = cfg.get("peer_review")
            if isinstance(peer_rev, Mapping) and peer_rev.get("enabled") is True:
                return True, True, "peer_review_enabled"
        return False, True, "disabled_or_unconfigured"

    if organ_id == "native_blood_hooks":
        env_flag = str(env.get("FRACTALPUS_NATIVE_BLOOD_HOOKS", "")).strip().lower()
        if env_flag in {"1", "true", "yes", "on"}:
            return True, True, "enabled_in_env"
        for cfg in (user_cfg, repo_cfg):
            if not isinstance(cfg, Mapping):
                continue
            hooks = cfg.get("hooks")
            if isinstance(hooks, Mapping) and hooks.get("native_blood") is True:
                return True, True, "enabled_in_config"
            native = cfg.get("native_blood_hooks")
            if isinstance(native, Mapping) and native.get("enabled") is True:
                return True, True, "enabled_in_config"
        return False, True, "disabled_or_unconfigured"

    if organ_id == "brownfield_intent_recovery":
        if ops_exists and (repo_root / ".ops" / "exorcist_intent.json").is_file():
            return True, True, "intent_already_recovered"
        if isinstance(user_cfg, Mapping):
            bir = user_cfg.get("brownfield_intent_recovery")
            if isinstance(bir, Mapping) and bir.get("enabled") is True:
                return True, True, "enabled_in_user_config"
        if not _has_local_chat_logs(repo_root, ops_exists=ops_exists):
            return False, False, "no_local_chat_logs"
        return False, True, "local_chat_logs_detected"

    if organ_id == "cross_project_federation":
        # Fail closed when repo config is corrupt so airgap_mode cannot be bypassed.
        if repo_cfg_corrupt:
            return False, False, "repo_config_corrupt"
        if _is_airgap_enabled(repo_cfg):
            return False, False, "airgap_mode"
        for cfg in (user_cfg, repo_cfg):
            if not isinstance(cfg, Mapping):
                continue
            fed = cfg.get("federation")
            if isinstance(fed, Mapping) and _is_decided_federation_state(fed.get("consent_state")):
                return True, True, f"federation_{fed['consent_state']}"
        sibling_consent = user_cfg_path.parent / "consent.json"
        fed_data, fed_status = _read_json_dict(sibling_consent)
        if fed_status == "ok" and isinstance(fed_data, Mapping):
            fed_block = fed_data.get("federation") if isinstance(fed_data.get("federation"), Mapping) else fed_data
            if isinstance(fed_block, Mapping) and _is_decided_federation_state(fed_block.get("consent_state")):
                return True, True, f"federation_{fed_block['consent_state']}"
        return False, True, "unconfigured"

    if organ_id == "autopilot":
        if isinstance(repo_cfg, Mapping):
            ap = repo_cfg.get("autopilot")
            if isinstance(ap, Mapping) and ap.get("enabled") is True:
                return True, True, "enabled_in_repo_config"
        return False, True, "disabled_in_repo_config"

    if organ_id == "ghost_hands":
        if isinstance(repo_cfg, Mapping):
            gh = repo_cfg.get("ghost_hands")
            if isinstance(gh, Mapping) and gh.get("enabled") is True:
                return True, True, "enabled_in_repo_config"
        return False, True, "disabled_in_repo_config"

    if organ_id == "smartscripts":
        if isinstance(repo_cfg, Mapping):
            ss = repo_cfg.get("smartscripts")
            if isinstance(ss, Mapping):
                ws = ss.get("worktree_sharing")
                if ss.get("enabled") is True or (isinstance(ws, Mapping) and ws.get("enabled") is True):
                    return True, True, "enabled_in_repo_config"
        return False, True, "disabled_in_repo_config"

    if organ_id == "release_train":
        if isinstance(repo_cfg, Mapping):
            rt = repo_cfg.get("release_train")
            if isinstance(rt, Mapping) and rt.get("enabled") is True:
                return True, True, "enabled_in_repo_config"
        return False, True, "disabled_in_repo_config"

    return False, False, "unknown_organ"


def _discover_from_snapshot(
    root: Path,
    *,
    user_cfg: Mapping[str, Any] | None,
    user_cfg_path: Path,
    repo_cfg: Mapping[str, Any] | None,
    repo_cfg_corrupt: bool,
    decisions: Mapping[str, ConsentDecision],
    env: Mapping[str, str],
    ops_exists: bool | None = None,
    standing_states: Mapping[str, ConsentState] | None = None,
) -> tuple[OrganDiscoveryStatus, ...]:
    eff_ops_exists = (root / ".ops").is_dir() if ops_exists is None else ops_exists
    secrets_cfg = _load_secrets_dict(user_cfg_path)
    statuses: list[OrganDiscoveryStatus] = []
    for desc in _ORGAN_CATALOG:
        configured, eligible, reason = _check_organ_configured(
            desc.organ_id,
            repo_root=root,
            ops_exists=eff_ops_exists,
            repo_cfg=repo_cfg,
            repo_cfg_corrupt=repo_cfg_corrupt,
            user_cfg=user_cfg,
            user_cfg_path=user_cfg_path,
            secrets_cfg=secrets_cfg,
            env=env,
        )
        if standing_states is not None and desc.organ_id in standing_states:
            consent_state: ConsentState = standing_states[desc.organ_id]
        else:
            decision = decisions.get(desc.organ_id)
            consent_state = decision.state if decision is not None else "unasked"
        statuses.append(
            OrganDiscoveryStatus(
                organ_id=desc.organ_id,
                display_name=desc.display_name,
                configured=configured,
                consent_state=consent_state,
                eligible=eligible,
                reason=reason,
                benefit=desc.benefit,
                cost_summary=desc.cost_summary,
                setup_hint=desc.setup_hint,
            )
        )
    return tuple(statuses)


def _read_standing_organ_states(
    root: Path,
    *,
    ops_exists: bool,
    store_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> tuple[dict[str, ConsentState], bool]:
    """Read standing consent states for known organs when a standing store exists.

    Returns ``(organ_states, store_corrupt_or_mismatch)``. Zero-I/O fast path
    when ``.ops/`` does not exist and no explicit ``store_path`` is provided.
    """
    if store_path is None and not ops_exists:
        return {}, False
    target = Path(store_path).expanduser() if store_path is not None else (root / DEFAULT_STANDING_CONSENT_REL)
    if not target.is_file():
        return {}, False
    summary = standing_consent_status(root, store_path=target, now_utc=now_utc)
    if summary.get("corrupt") or summary.get("schema_mismatch"):
        return {}, True
    states: dict[str, ConsentState] = {}
    for cap in summary.get("active_capabilities", ()):
        if cap in _ORGAN_BY_ID:
            states[cap] = "granted"
    for cap in (*summary.get("revoked_capabilities", ()), *summary.get("declined_capabilities", ())):
        if cap in _ORGAN_BY_ID:
            states[cap] = "declined"
    return states, False


def discover_organs(
    repo_root: str | Path,
    *,
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[OrganDiscoveryStatus, ...]:
    """Discover configuration and consent status for every known optional organ."""
    del harness  # reserved for future harness-specific organ filtering
    root = Path(repo_root).expanduser()
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    eff_env: Mapping[str, str] = os.environ if env is None else env

    user_cfg, user_status = _read_json_dict(cfg_path)
    if user_status == "corrupt":
        user_cfg = None
    repo_cfg, repo_status = _read_json_dict(root / ".ops" / "fractalpus.json")
    decisions, decisions_valid = _parse_decisions_from_config(user_cfg)
    if not decisions_valid:
        decisions = {}
    return _discover_from_snapshot(
        root,
        user_cfg=user_cfg,
        user_cfg_path=cfg_path,
        repo_cfg=repo_cfg if repo_status == "ok" else None,
        repo_cfg_corrupt=(repo_status == "corrupt"),
        decisions=decisions,
        env=eff_env,
    )


def record_consent_decisions(
    decisions: Mapping[str, str],
    *,
    user_config_path: str | Path | None = None,
    actor: str = "user",
    harness: str = "antigravity",
    repo_root: str | Path | None = None,
) -> dict[str, ConsentDecision]:
    """Atomically persist one or more per-organ consent decisions to user config.

    Refuses to write inside ``repo_root`` or overwrite corrupt/malformed config.
    Serializes read-merge-replace across threads and processes.
    """
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    _assert_not_inside_repo(cfg_path, repo_root)

    if not decisions:
        return load_consent_decisions(cfg_path)

    for organ_id, state in decisions.items():
        if organ_id not in _ORGAN_BY_ID:
            raise ValueError(f"Unknown organ_id {organ_id!r}; expected one of: {', '.join(ORGAN_IDS)}")
        if state not in CONSENT_STATES:
            raise ValueError(
                f"Invalid consent state {state!r} for {organ_id!r}; expected one of: {', '.join(sorted(CONSENT_STATES))}"
            )

    with _config_file_lock(cfg_path):
        existing, status = _read_json_dict(cfg_path)
        if status == "corrupt":
            raise ValueError(f"Refusing to overwrite corrupt user config at {cfg_path}")

        merged: dict[str, Any] = dict(existing) if existing is not None else {}
        if USER_CONFIG_SECTION in merged and not isinstance(merged[USER_CONFIG_SECTION], dict):
            raise ValueError(
                f"Refusing to overwrite malformed {USER_CONFIG_SECTION!r} section in {cfg_path}"
            )
        section_dict: dict[str, Any] = (
            dict(merged[USER_CONFIG_SECTION]) if USER_CONFIG_SECTION in merged else {}
        )
        if "decisions" in section_dict and not isinstance(section_dict["decisions"], dict):
            raise ValueError(
                f"Refusing to overwrite malformed {USER_CONFIG_SECTION}.decisions in {cfg_path}"
            )
        decisions_dict: dict[str, Any] = (
            dict(section_dict["decisions"]) if "decisions" in section_dict else {}
        )

        now_iso = _utc_now_iso()
        norm_harness = _normalize_harness(harness)
        actor_clean = str(actor or "user").strip() or "user"
        written: dict[str, ConsentDecision] = {}

        for organ_id, state in decisions.items():
            record = ConsentDecision(
                organ_id=organ_id,
                state=state,  # type: ignore[arg-type]
                decided_utc=now_iso,
                actor=actor_clean,
                harness=norm_harness,
            )
            decisions_dict[organ_id] = record.to_dict()
            written[organ_id] = record

        section_dict["schema_version"] = SCHEMA_VERSION
        section_dict["decisions"] = decisions_dict
        merged[USER_CONFIG_SECTION] = section_dict

        _atomic_write_json(cfg_path, merged)
        return written


def record_consent_decision(
    organ_id: str,
    state: str,
    *,
    user_config_path: str | Path | None = None,
    actor: str = "user",
    harness: str = "antigravity",
    repo_root: str | Path | None = None,
) -> ConsentDecision:
    """Atomically persist a single organ consent decision in user config."""
    result = record_consent_decisions(
        {organ_id: state},
        user_config_path=user_config_path,
        actor=actor,
        harness=harness,
        repo_root=repo_root,
    )
    return result[organ_id]


def _format_prompt_text(
    pending: tuple[OrganDiscoveryStatus, ...],
    *,
    harness: str,
) -> str:
    if not pending:
        return ""
    header = (
        f"[FRACTALPUS_CONSENT_DISCOVERY v{SCHEMA_VERSION} harness={harness}] "
        f"{len(pending)} optional capability(ies) are ready to activate (one-time prompt; "
        "answered items are never re-asked):"
    )
    lines = [header]
    for idx, organ in enumerate(pending, start=1):
        lines.append(
            f"  {idx}. {organ.display_name} [{organ.organ_id}]\n"
            f"     Benefit: {organ.benefit}\n"
            f"     Cost:    {organ.cost_summary}\n"
            f"     Setup:   {organ.setup_hint}"
        )
    lines.append(
        "Choices per capability: granted | declined | deferred "
        "(persisted atomically in ~/.fractalpus/config.json; zero changes to this repo)."
    )
    return "\n".join(lines)


def evaluate_session_start_consent(
    repo_root: str | Path,
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> ConsentPromptPayloadV1:
    """Evaluate disabled-organ discovery for a single ``SessionStart`` hook call.

    Zero-write, zero-network, zero-subprocess (<5ms target). Reads each config
    file once per call and fails closed on corrupt/malformed state.
    """
    t0 = time.perf_counter()
    norm_harness = _normalize_harness(harness)
    root = Path(repo_root).expanduser()
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    eff_env: Mapping[str, str] = os.environ if env is None else env

    user_cfg, user_status = _read_json_dict(cfg_path)
    if user_status == "corrupt":
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ConsentPromptPayloadV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            should_prompt=False,
            pending_organs=(),
            already_decided_organs=(),
            prompt_text="",
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    decisions, decisions_valid = _parse_decisions_from_config(user_cfg)
    if not decisions_valid:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ConsentPromptPayloadV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            should_prompt=False,
            pending_organs=(),
            already_decided_organs=(),
            prompt_text="",
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    ops_exists = (root / ".ops").is_dir()
    repo_cfg, repo_status = (
        _read_json_dict(root / ".ops" / "fractalpus.json") if ops_exists else (None, "missing")
    )
    standing_states, standing_corrupt = _read_standing_organ_states(root, ops_exists=ops_exists)
    if standing_corrupt:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return ConsentPromptPayloadV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            should_prompt=False,
            pending_organs=(),
            already_decided_organs=(),
            prompt_text="",
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )
    statuses = _discover_from_snapshot(
        root,
        user_cfg=user_cfg,
        user_cfg_path=cfg_path,
        repo_cfg=repo_cfg if repo_status == "ok" else None,
        repo_cfg_corrupt=(repo_status == "corrupt"),
        decisions=decisions,
        env=eff_env,
        ops_exists=ops_exists,
        standing_states=standing_states,
    )
    pending = tuple(
        s for s in statuses if s.eligible and not s.configured and s.consent_state == "unasked"
    )
    already_decided = tuple(
        s.organ_id for s in statuses if s.consent_state in {"granted", "declined", "deferred"}
    )
    should_prompt = bool(pending)
    prompt_text = _format_prompt_text(pending, harness=norm_harness) if should_prompt else ""
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return ConsentPromptPayloadV1(
        schema_version=SCHEMA_VERSION,
        harness=norm_harness,
        should_prompt=should_prompt,
        pending_organs=pending,
        already_decided_organs=already_decided,
        prompt_text=prompt_text,
        user_config_path=str(cfg_path),
        elapsed_ms=elapsed_ms,
    )


def is_non_interactive_env(env: Mapping[str, str] | None = None) -> bool:
    """Return ``True`` in CI, headless, or non-TTY stdin environments without blocking."""
    eff_env: Mapping[str, str] = os.environ if env is None else env
    for key in ("CI", "GITHUB_ACTIONS", "GITLAB_CI", "BUILDKITE", "JENKINS_URL", "FRACTALPUS_NON_INTERACTIVE"):
        val = str(eff_env.get(key, "")).strip().lower()
        if val in {"1", "true", "yes", "on"}:
            return True
    try:
        return not sys.stdin.isatty()
    except Exception:
        return True


@dataclass(frozen=True)
class Day0ConsentReceiptV1:
    """Structured Day-0 / SessionStart consent discovery & activation receipt."""

    schema_version: str
    harness: str
    repo_root: str
    non_interactive: bool
    should_prompt: bool
    activated_capabilities: tuple[str, ...]
    denied_capabilities: tuple[str, ...]
    pending_capabilities: tuple[str, ...]
    expired_capabilities: tuple[str, ...]
    revoked_capabilities: tuple[str, ...]
    standing_grants: dict[str, dict[str, Any]]
    prompt_text: str
    fail_closed_reason: str | None
    git_exclude_status: dict[str, Any] | None
    user_config_path: str
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "harness": self.harness,
            "repo_root": self.repo_root,
            "non_interactive": self.non_interactive,
            "should_prompt": self.should_prompt,
            "activated_capabilities": list(self.activated_capabilities),
            "denied_capabilities": list(self.denied_capabilities),
            "pending_capabilities": list(self.pending_capabilities),
            "expired_capabilities": list(self.expired_capabilities),
            "revoked_capabilities": list(self.revoked_capabilities),
            "standing_grants": dict(self.standing_grants),
            "prompt_text": self.prompt_text,
            "fail_closed_reason": self.fail_closed_reason,
            "git_exclude_status": dict(self.git_exclude_status) if self.git_exclude_status is not None else None,
            "user_config_path": self.user_config_path,
            "elapsed_ms": self.elapsed_ms,
        }


def run_day0_consent_discovery(
    repo_root: str | Path,
    *,
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
    store_path: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    capabilities: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    non_interactive: bool | None = None,
    ensure_git_exclude: bool = False,
    now_utc: datetime | None = None,
) -> Day0ConsentReceiptV1:
    """Unified consent-first Day-0 organ discovery & activation gate.

    Backed directly by ``fractalpus.federation_consent.consent_store``.
    Enforces strict fail-closed semantics: no capability activates without an
    explicit non-expired standing consent grant or user-level consent decision.
    Never blocks on stdin in non-interactive / CI / headless environments.
    """
    t0 = time.perf_counter()
    norm_harness = _normalize_harness(harness)
    root = Path(repo_root).expanduser()
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    eff_env: Mapping[str, str] = os.environ if env is None else env
    is_non_interactive = is_non_interactive_env(eff_env) if non_interactive is None else bool(non_interactive)

    git_exclude_res: dict[str, Any] | None = None
    if ensure_git_exclude:
        git_exclude_res = ensure_consent_git_exclude(root)

    target_caps: tuple[str, ...] = (
        tuple(str(c).strip() for c in capabilities if str(c).strip())
        if capabilities is not None
        else ORGAN_IDS
    )

    user_cfg, user_status = _read_json_dict(cfg_path)
    if user_status == "corrupt":
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return Day0ConsentReceiptV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            repo_root=str(root),
            non_interactive=is_non_interactive,
            should_prompt=False,
            activated_capabilities=(),
            denied_capabilities=target_caps,
            pending_capabilities=(),
            expired_capabilities=(),
            revoked_capabilities=(),
            standing_grants={},
            prompt_text="",
            fail_closed_reason="corrupt_user_config",
            git_exclude_status=git_exclude_res,
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    user_decisions, decisions_valid = _parse_decisions_from_config(user_cfg)
    if not decisions_valid:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return Day0ConsentReceiptV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            repo_root=str(root),
            non_interactive=is_non_interactive,
            should_prompt=False,
            activated_capabilities=(),
            denied_capabilities=target_caps,
            pending_capabilities=(),
            expired_capabilities=(),
            revoked_capabilities=(),
            standing_grants={},
            prompt_text="",
            fail_closed_reason="malformed_user_consent_section",
            git_exclude_status=git_exclude_res,
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    store_summary = standing_consent_status(root, store_path=store_path, now_utc=now_utc)
    if store_summary["corrupt"]:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return Day0ConsentReceiptV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            repo_root=str(root),
            non_interactive=is_non_interactive,
            should_prompt=False,
            activated_capabilities=(),
            denied_capabilities=target_caps,
            pending_capabilities=(),
            expired_capabilities=(),
            revoked_capabilities=(),
            standing_grants={},
            prompt_text="",
            fail_closed_reason="corrupt_consent_store",
            git_exclude_status=git_exclude_res,
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    if store_summary["schema_mismatch"]:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return Day0ConsentReceiptV1(
            schema_version=SCHEMA_VERSION,
            harness=norm_harness,
            repo_root=str(root),
            non_interactive=is_non_interactive,
            should_prompt=False,
            activated_capabilities=(),
            denied_capabilities=target_caps,
            pending_capabilities=target_caps,
            expired_capabilities=(),
            revoked_capabilities=(),
            standing_grants={},
            prompt_text="",
            fail_closed_reason="schema_version_mismatch",
            git_exclude_status=git_exclude_res,
            user_config_path=str(cfg_path),
            elapsed_ms=elapsed_ms,
        )

    ops_exists = (root / ".ops").is_dir()
    repo_cfg, repo_status = (
        _read_json_dict(root / ".ops" / "fractalpus.json") if ops_exists else (None, "missing")
    )
    repo_cfg_corrupt = repo_status == "corrupt"
    standing_organ_states, _ = _read_standing_organ_states(
        root,
        ops_exists=ops_exists,
        store_path=store_path,
        now_utc=now_utc,
    )
    statuses = _discover_from_snapshot(
        root,
        user_cfg=user_cfg,
        user_cfg_path=cfg_path,
        repo_cfg=repo_cfg if repo_status == "ok" else None,
        repo_cfg_corrupt=repo_cfg_corrupt,
        decisions=user_decisions,
        env=eff_env,
        ops_exists=ops_exists,
        standing_states=standing_organ_states,
    )
    status_by_id = {s.organ_id: s for s in statuses}

    activated: list[str] = []
    denied: list[str] = []
    pending: list[str] = []
    expired: list[str] = []
    revoked: list[str] = []
    standing_grants: dict[str, dict[str, Any]] = {}
    pending_organ_objs: list[OrganDiscoveryStatus] = []

    for cap in target_caps:
        check = check_standing_consent(
            root,
            cap,
            store_path=store_path,
            global_store_path=global_consent_path,
            now_utc=now_utc,
        )
        if check.allowed and check.grant is not None:
            activated.append(cap)
            standing_grants[cap] = check.grant.to_dict()
            continue

        if check.expired:
            expired.append(cap)
            denied.append(cap)
            pending.append(cap)
            if cap in status_by_id:
                pending_organ_objs.append(status_by_id[cap])
            continue

        if check.state in {"revoked", "declined"} or check.reason in {"airgap_blocked", "repo_config_corrupt"}:
            if check.state == "revoked":
                revoked.append(cap)
            denied.append(cap)
            continue

        # No repo standing grant/revocation: fall back to explicit user-level consent decision.
        user_dec = user_decisions.get(cap)
        if user_dec is not None and user_dec.state == "granted":
            activated.append(cap)
            continue
        if user_dec is not None and user_dec.state == "declined":
            denied.append(cap)
            continue
        if user_dec is not None and user_dec.state == "deferred":
            denied.append(cap)
            continue

        # Strictly unconsented -> fail closed!
        denied.append(cap)
        organ_status = status_by_id.get(cap)
        if organ_status is None or organ_status.eligible:
            pending.append(cap)
            if organ_status is not None:
                pending_organ_objs.append(organ_status)

    if pending_organ_objs:
        prompt_text = _format_prompt_text(tuple(pending_organ_objs), harness=norm_harness)
    elif pending:
        prompt_text = (
            f"[FRACTALPUS_CONSENT_DISCOVERY v{SCHEMA_VERSION} harness={norm_harness}] "
            f"{len(pending)} capability(ies) require explicit consent: {', '.join(pending)}. "
            "Grant via: python -m fractalpus.federation_consent --grant-capability <capability>"
        )
    else:
        prompt_text = ""

    should_prompt = bool(pending) and not is_non_interactive
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return Day0ConsentReceiptV1(
        schema_version=SCHEMA_VERSION,
        harness=norm_harness,
        repo_root=str(root),
        non_interactive=is_non_interactive,
        should_prompt=should_prompt,
        activated_capabilities=tuple(activated),
        denied_capabilities=tuple(denied),
        pending_capabilities=tuple(pending),
        expired_capabilities=tuple(expired),
        revoked_capabilities=tuple(revoked),
        standing_grants=standing_grants,
        prompt_text=prompt_text,
        fail_closed_reason=None,
        git_exclude_status=git_exclude_res,
        user_config_path=str(cfg_path),
        elapsed_ms=elapsed_ms,
    )
