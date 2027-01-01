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

import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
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

CLAUDE_SNIPER_WHAT: str = (
    "Headless `claude -p` cross-family PR reviewer & optional parallel worktree "
    "challenger powered by your local Claude Code CLI."
)
CLAUDE_SNIPER_HOW: str = (
    "Uses your existing local Claude Code login, defaults to fail-closed read-only "
    "mode (`--permission-mode plan --disallowedTools Edit,Write,NotebookEdit "
    "--permission-prompts none`), uses `--no-session-persistence`, 1-pass-per-PR cap, "
    "`banned_models` isolation, and skips gracefully offline (zero API calls when disabled)."
)
CLAUDE_SNIPER_WHY: str = (
    "Independent cross-family second opinion catches single-model blind spots & "
    "`TDD_THEATER`, feeds `[P0]`/`[P1]`/`[P2]` Auto-Scars into repo immunity, and "
    "unlocks optional parallel disjoint worktree builders (`fractalpus claude-pool`)."
)


def format_claude_sniper_what_how_why() -> str:
    """Return the canonical WHAT / HOW / WHY onboarding text for claude -p sniper."""
    return (
        f"WHAT: {CLAUDE_SNIPER_WHAT}\n"
        f"HOW:  {CLAUDE_SNIPER_HOW}\n"
        f"WHY:  {CLAUDE_SNIPER_WHY}"
    )


def discover_local_claude_cli(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: Path | None = None,
) -> str | None:
    """Cross-OS local ``claude`` CLI discovery (zero subprocesses, zero API calls).

    Prefers ``scripts.invoke_claude_portable.discover_claude_cli()`` when available
    and ``env``/``home_dir`` are not overridden; falls back to pure-stdlib path probing.
    """
    if env is None and home_dir is None:
        try:
            from scripts import invoke_claude_portable as _icp  # type: ignore[import-not-found]

            discover_fn = getattr(_icp, "discover_claude_cli", None)
            if callable(discover_fn):
                found = discover_fn()
                if found:
                    return str(found)
        except Exception:  # noqa: BLE001, S110
            pass

    eff_env: Mapping[str, str] = os.environ if env is None else env
    home = home_dir if home_dir is not None else Path.home()

    override = str(eff_env.get("CLAUDE_CLI_PATH", "") or "").strip()
    if override:
        override_path = Path(override).expanduser()
        if override_path.is_file():
            return str(override_path)

    which_hit = shutil.which("claude", path=eff_env.get("PATH"))
    if which_hit:
        return which_hit

    candidates: list[Path] = [
        home / ".local" / "bin" / "claude.exe",
        home / ".local" / "bin" / "claude",
    ]
    appdata = str(eff_env.get("APPDATA", "") or "").strip()
    if appdata:
        candidates.append(Path(appdata) / "npm" / "claude.cmd")
    candidates.extend(
        [
            home / ".claude" / "local" / "claude",
            home / ".claude" / "local" / "claude.exe",
            Path("/opt/homebrew/bin/claude"),
            Path("/usr/local/bin/claude"),
        ]
    )
    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand)
        except OSError:
            continue
    return None


def _is_claude_sniper_enabled(cfg: Mapping[str, Any] | None) -> bool:
    if not isinstance(cfg, Mapping):
        return False
    pr = cfg.get("peer_reviewers")
    if isinstance(pr, Mapping):
        for key in ("claude_code", "claude-code"):
            entry = pr.get(key)
            if isinstance(entry, Mapping) and entry.get("enabled") is True:
                return True
    return False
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
    except Exception:  # noqa: BLE001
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
    with thread_lock, open(lock_path, "a+b") as handle:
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
            organ_id="claude_p_sniper",
            display_name="Claude Code PR Sniper (`claude -p`) (Recommended)",
            benefit=(
                f"WHAT: {CLAUDE_SNIPER_WHAT} "
                f"HOW: {CLAUDE_SNIPER_HOW} "
                f"WHY: {CLAUDE_SNIPER_WHY}"
            ),
            cost_summary="Uses your existing local Claude Code login (zero API calls when disabled)",
            setup_hint="fractalpus peer-review enable claude-code (or fractalpus init --enable-claude-sniper)",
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

    if organ_id == "claude_p_sniper":
        if _is_claude_sniper_enabled(repo_cfg) or _is_claude_sniper_enabled(user_cfg):
            return True, True, "enabled_in_config"
        if discover_local_claude_cli(env=env):
            return False, True, "local_claude_cli_detected"
        return False, False, "claude_cli_not_found"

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
    except Exception:  # noqa: BLE001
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


# ---------------------------------------------------------------------------
# P53-2: Multi-Stack Repository Discovery & Explicit Autonomy Consent
# ---------------------------------------------------------------------------

AUTONOMY_PROFILES: tuple[str, ...] = ("careful", "balanced", "high", "ultra-aggro")

_IGNORED_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ops",
        ".venv",
        "venv",
        "__pycache__",
        "node_modules",
        "target",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
    }
)

_STALE_CRUFT_MARKERS: tuple[str, ...] = (
    "error: no test specified",
    "todo",
    "placeholder",
    "<your-command>",
    "<command>",
    "exit 1",
)

_CARGO_WORKSPACE_RE = re.compile(
    r"\[workspace\](.*?)(?:\n\[|\Z)",
    re.DOTALL,
)
_MEMBERS_ARRAY_RE = re.compile(
    r"\bmembers\s*=\s*\[(.*?)\]",
    re.DOTALL,
)
_QUOTED_STR_RE = re.compile(r'["\']([^"\']+)["\']')


def _dedupe_str(items: Sequence[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return tuple(out)


def _is_stale_cruft_command(cmd: str) -> bool:
    lowered = cmd.strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in _STALE_CRUFT_MARKERS)


def _parse_toml_workspace_members(text: str) -> list[str]:
    match = _CARGO_WORKSPACE_RE.search(text)
    if not match:
        return []
    members_match = _MEMBERS_ARRAY_RE.search(match.group(1))
    if not members_match:
        return []
    return [m.strip() for m in _QUOTED_STR_RE.findall(members_match.group(1)) if m.strip()]


@dataclass(frozen=True)
class StackSignal:
    """Discovered stack metadata and inferred build/test commands for one stack."""

    stack: str
    workspace_roots: tuple[str, ...]
    manifests: tuple[str, ...]
    build_commands: tuple[str, ...]
    test_commands: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "stack": self.stack,
            "workspace_roots": list(self.workspace_roots),
            "manifests": list(self.manifests),
            "build_commands": list(self.build_commands),
            "test_commands": list(self.test_commands),
        }


@dataclass(frozen=True)
class MultiStackDiscoveryResult:
    """Aggregate multi-stack repository discovery result (zero writes, zero subprocesses)."""

    repo_root: str
    stacks: tuple[str, ...]
    signals: tuple[StackSignal, ...]
    build_commands: tuple[str, ...]
    test_commands: tuple[str, ...]
    stale_cruft_filtered: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "stacks": list(self.stacks),
            "signals": [s.to_dict() for s in self.signals],
            "build_commands": list(self.build_commands),
            "test_commands": list(self.test_commands),
            "stale_cruft_filtered": list(self.stale_cruft_filtered),
        }


def _scan_repo_files(root: Path, *, max_depth: int = 4) -> list[Path]:
    """Walk *root* up to *max_depth* skipping ignored directories (no symlinks)."""
    found: list[Path] = []
    if not root.is_dir():
        return found
    base_parts = len(root.parts)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        current = Path(dirpath)
        depth = len(current.parts) - base_parts
        dirnames[:] = sorted(
            d for d in dirnames if d not in _IGNORED_WALK_DIRS and not d.startswith(".git")
        )
        if depth >= max_depth:
            dirnames[:] = []
        for fname in sorted(filenames):
            found.append(current / fname)
    return found


def _rel_posix(path: Path, root: Path) -> str:
    try:
        rel = path.relative_to(root).as_posix()
        return rel if rel else "."
    except ValueError:
        return path.as_posix()


def discover_repo_stacks(repo_root: str | Path) -> MultiStackDiscoveryResult:
    """Discover Python, Rust, TypeScript/Node, and Blood stacks in *repo_root*.

    Pure Python 3.10+ stdlib, zero subprocesses, zero network calls, zero writes.
    """
    root = Path(repo_root).expanduser()
    files = _scan_repo_files(root)

    py_manifests: list[str] = []
    py_roots: list[str] = []
    has_py_files = False
    has_pytest_signal = False
    has_py_build_system = False

    rust_manifests: list[str] = []
    rust_roots: list[str] = []
    has_rs_files = False

    ts_manifests: list[str] = []
    ts_roots: list[str] = []
    has_ts_files = False
    has_js_files = False
    has_tsconfig = False
    ts_build_cmds: list[str] = []
    ts_test_cmds: list[str] = []
    stale_cruft: list[str] = []

    blood_manifests: list[str] = []
    blood_roots: list[str] = []
    has_blood_files = False

    if (root / "tests").is_dir() or (root / "test").is_dir():
        has_pytest_signal = True

    for fpath in files:
        name = fpath.name
        rel = _rel_posix(fpath, root)
        parent_rel = _rel_posix(fpath.parent, root)

        # Python detection (individual checks to avoid literal manifest-tuple duplication)
        if name == "pyproject.toml":
            py_manifests.append(rel)
            py_roots.append(parent_rel)
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            if "[build-system]" in text:
                has_py_build_system = True
            if "[tool.pytest" in text or "pytest" in text:
                has_pytest_signal = True
        elif name in {"requirements.txt", "setup.py"}:
            py_manifests.append(rel)
            py_roots.append(parent_rel)
        elif name == "setup.cfg":
            py_manifests.append(rel)
            py_roots.append(parent_rel)
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            if "[tool:pytest]" in text:
                has_pytest_signal = True
        elif name in {"pytest.ini", "conftest.py"}:
            has_pytest_signal = True
        elif fpath.suffix == ".py":
            has_py_files = True
            if not py_roots:
                py_roots.append(parent_rel)

        # Rust detection
        if name == "Cargo.toml":
            rust_manifests.append(rel)
            rust_roots.append(parent_rel)
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                text = ""
            for member in _parse_toml_workspace_members(text):
                member_rel = member if parent_rel == "." else f"{parent_rel}/{member}"
                rust_roots.append(member_rel)
        elif fpath.suffix == ".rs":
            has_rs_files = True
            if not rust_roots:
                rust_roots.append(parent_rel)

        # TypeScript / Node detection
        if name == "package.json":
            ts_manifests.append(rel)
            ts_roots.append(parent_rel)
            pkg_data, pkg_status = _read_json_dict(fpath)
            if pkg_status == "ok" and isinstance(pkg_data, Mapping):
                scripts = pkg_data.get("scripts")
                if isinstance(scripts, Mapping):
                    for script_name in ("build", "typecheck", "test", "lint"):
                        raw_cmd = scripts.get(script_name)
                        if not isinstance(raw_cmd, str):
                            continue
                        if _is_stale_cruft_command(raw_cmd):
                            stale_cruft.append(f"{rel}:scripts.{script_name}: {raw_cmd.strip()}")
                            continue
                        if script_name == "test":
                            ts_test_cmds.append("npm test")
                        elif script_name == "lint":
                            ts_test_cmds.append("npm run lint")
                        elif script_name == "build":
                            ts_build_cmds.append("npm run build")
                        elif script_name == "typecheck":
                            ts_build_cmds.append("npm run typecheck")
        elif name == "tsconfig.json":
            ts_manifests.append(rel)
            ts_roots.append(parent_rel)
            has_tsconfig = True
        elif fpath.suffix in {".ts", ".tsx"}:
            has_ts_files = True
            if not ts_roots:
                ts_roots.append(parent_rel)
        elif fpath.suffix == ".js":
            has_js_files = True
            if not ts_roots:
                ts_roots.append(parent_rel)

        # Blood detection
        if name in {"package.blood", "workspace.blood"}:
            blood_manifests.append(rel)
            blood_roots.append(parent_rel)
            if name == "workspace.blood":
                try:
                    text = fpath.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    text = ""
                for member in _parse_toml_workspace_members(text):
                    member_rel = member if parent_rel == "." else f"{parent_rel}/{member}"
                    blood_roots.append(member_rel)
        elif fpath.suffix == ".blood":
            has_blood_files = True
            if not blood_roots:
                blood_roots.append(parent_rel)

    signals: list[StackSignal] = []

    if py_manifests or has_py_files:
        py_build: list[str] = ["python -m build"] if has_py_build_system else []
        py_test: list[str] = ["pytest -q"] if has_pytest_signal else ["python -m unittest discover"]
        signals.append(
            StackSignal(
                stack="python",
                workspace_roots=_dedupe_str(py_roots or ["."]),
                manifests=_dedupe_str(py_manifests),
                build_commands=_dedupe_str(py_build),
                test_commands=_dedupe_str(py_test),
            )
        )

    if rust_manifests or has_rs_files:
        signals.append(
            StackSignal(
                stack="rust",
                workspace_roots=_dedupe_str(rust_roots or ["."]),
                manifests=_dedupe_str(rust_manifests),
                build_commands=("cargo check", "cargo build"),
                test_commands=("cargo test",),
            )
        )

    if ts_manifests or has_ts_files or has_js_files:
        if has_tsconfig:
            ts_build_cmds.append("npx tsc --noEmit")
        stack_name = "typescript" if (has_tsconfig or has_ts_files) else "node"
        signals.append(
            StackSignal(
                stack=stack_name,
                workspace_roots=_dedupe_str(ts_roots or ["."]),
                manifests=_dedupe_str(ts_manifests),
                build_commands=_dedupe_str(ts_build_cmds),
                test_commands=_dedupe_str(ts_test_cmds),
            )
        )

    if blood_manifests or has_blood_files:
        signals.append(
            StackSignal(
                stack="blood",
                workspace_roots=_dedupe_str(blood_roots or ["."]),
                manifests=_dedupe_str(blood_manifests),
                build_commands=("blood check", "blood build"),
                test_commands=("blood test",),
            )
        )

    all_build = _dedupe_str([cmd for sig in signals for cmd in sig.build_commands])
    all_test = _dedupe_str([cmd for sig in signals for cmd in sig.test_commands])
    return MultiStackDiscoveryResult(
        repo_root=str(root),
        stacks=tuple(sig.stack for sig in signals),
        signals=tuple(signals),
        build_commands=all_build,
        test_commands=all_test,
        stale_cruft_filtered=_dedupe_str(stale_cruft),
    )


@dataclass(frozen=True)
class AutonomyConsentReceipt:
    """Persisted explicit autonomy consent receipt stored in user config."""

    schema_version: str
    profile: str
    feature_toggles: dict[str, bool]
    explicit_consent: bool
    consented_by: str
    consented_utc: str
    harness: str
    repo_stacks: tuple[str, ...]
    discovered_build_commands: tuple[str, ...]
    discovered_test_commands: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "profile": self.profile,
            "feature_toggles": dict(self.feature_toggles),
            "explicit_consent": self.explicit_consent,
            "consented_by": self.consented_by,
            "consented_utc": self.consented_utc,
            "harness": self.harness,
            "repo_stacks": list(self.repo_stacks),
            "discovered_build_commands": list(self.discovered_build_commands),
            "discovered_test_commands": list(self.discovered_test_commands),
        }


def validate_autonomy_consent(
    receipt: AutonomyConsentReceipt | Mapping[str, Any],
) -> tuple[bool, tuple[str, ...]]:
    """Validate an ``AutonomyConsentReceipt`` or raw mapping (fail-closed)."""
    data: Mapping[str, Any] = receipt.to_dict() if isinstance(receipt, AutonomyConsentReceipt) else receipt
    if not isinstance(data, Mapping):
        return False, ("receipt_must_be_mapping",)

    errors: list[str] = []
    schema_version = data.get("schema_version")
    if not isinstance(schema_version, str) or schema_version != SCHEMA_VERSION:
        errors.append(f"invalid_schema_version:{schema_version!r}")

    profile = data.get("profile")
    if not isinstance(profile, str) or profile not in AUTONOMY_PROFILES:
        errors.append(f"invalid_profile:{profile!r}")

    if data.get("explicit_consent") is not True:
        errors.append("explicit_consent_required")

    consented_by = data.get("consented_by")
    if not isinstance(consented_by, str) or not consented_by.strip():
        errors.append("missing_consented_by")

    consented_utc = data.get("consented_utc")
    if not isinstance(consented_utc, str) or not consented_utc.strip():
        errors.append("missing_consented_utc")

    harness = data.get("harness")
    if not isinstance(harness, str) or harness not in SUPPORTED_HARNESSES:
        errors.append(f"invalid_harness:{harness!r}")

    toggles = data.get("feature_toggles")
    if not isinstance(toggles, Mapping) or any(
        not isinstance(k, str) or not isinstance(v, bool) for k, v in toggles.items()
    ):
        errors.append("invalid_feature_toggles")

    for list_field in ("repo_stacks", "discovered_build_commands", "discovered_test_commands"):
        val = data.get(list_field)
        if isinstance(val, (str, bytes)) or not isinstance(val, Sequence) or any(
            not isinstance(item, str) for item in val
        ):
            errors.append(f"invalid_{list_field}")

    return (len(errors) == 0), tuple(errors)


def capture_autonomy_consent(
    repo_root: str | Path,
    *,
    profile: str = "balanced",
    feature_toggles: Mapping[str, bool] | None = None,
    explicit_consent: bool = False,
    actor: str = "user",
    harness: str = "antigravity",
    user_config_path: str | Path | None = None,
) -> AutonomyConsentReceipt:
    """Capture and atomically persist explicit autonomy consent in user config.

    Fail-closed: raises ``ValueError`` if ``explicit_consent is not True`` or
    ``profile`` is not in ``AUTONOMY_PROFILES``. Refuses to write inside
    ``repo_root``.
    """
    if explicit_consent is not True:
        raise ValueError(
            "Explicit user consent is required (explicit_consent=True); refusing silent autonomy activation."
        )
    if profile not in AUTONOMY_PROFILES:
        raise ValueError(
            f"Invalid autonomy profile {profile!r}; expected one of: {', '.join(AUTONOMY_PROFILES)}"
        )

    normalized_toggles: dict[str, bool] = {}
    if feature_toggles is not None:
        for key, val in feature_toggles.items():
            if not isinstance(key, str) or not isinstance(val, bool):
                raise TypeError(f"Invalid feature toggle ({key!r}: {val!r}); expected str -> bool")
            normalized_toggles[key] = val

    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    _assert_not_inside_repo(cfg_path, repo_root)

    discovery = discover_repo_stacks(repo_root)
    receipt = AutonomyConsentReceipt(
        schema_version=SCHEMA_VERSION,
        profile=profile,
        feature_toggles=normalized_toggles,
        explicit_consent=True,
        consented_by=str(actor or "user").strip() or "user",
        consented_utc=_utc_now_iso(),
        harness=_normalize_harness(harness),
        repo_stacks=discovery.stacks,
        discovered_build_commands=discovery.build_commands,
        discovered_test_commands=discovery.test_commands,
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
        section_dict["schema_version"] = SCHEMA_VERSION
        section_dict["autonomy_consent"] = receipt.to_dict()
        merged[USER_CONFIG_SECTION] = section_dict
        _atomic_write_json(cfg_path, merged)

    return receipt


def load_autonomy_consent(
    user_config_path: str | Path | None = None,
) -> AutonomyConsentReceipt | None:
    """Load and validate persisted autonomy consent from user config (fail-closed)."""
    cfg_path = Path(user_config_path).expanduser() if user_config_path is not None else default_user_config_path()
    data, status = _read_json_dict(cfg_path)
    if status != "ok" or not isinstance(data, Mapping):
        return None
    section = data.get(USER_CONFIG_SECTION)
    if not isinstance(section, Mapping):
        return None
    raw = section.get("autonomy_consent")
    if not isinstance(raw, Mapping):
        return None
    is_valid, _ = validate_autonomy_consent(raw)
    if not is_valid:
        return None
    return AutonomyConsentReceipt(
        schema_version=str(raw["schema_version"]),
        profile=str(raw["profile"]),
        feature_toggles={str(k): bool(v) for k, v in raw["feature_toggles"].items()},
        explicit_consent=True,
        consented_by=str(raw["consented_by"]),
        consented_utc=str(raw["consented_utc"]),
        harness=str(raw["harness"]),
        repo_stacks=tuple(str(s) for s in raw["repo_stacks"]),
        discovered_build_commands=tuple(str(c) for c in raw["discovered_build_commands"]),
        discovered_test_commands=tuple(str(c) for c in raw["discovered_test_commands"]),
    )
