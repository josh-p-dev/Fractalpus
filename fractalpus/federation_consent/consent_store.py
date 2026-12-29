"""Fail-closed consent store for local cross-project Fractalpus federation.

Pure Python 3.10+ stdlib only. Safe under ``python -I``. Zero network calls.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Literal

CONSENT_STATES: frozenset[str] = frozenset({"unasked", "granted", "declined"})
CONSENT_SCOPES: frozenset[str] = frozenset({"none", "all_local_repos", "selected_peer_repos"})
CONSENT_STORE_SCHEMA_VERSION: str = "1.0"
STANDING_CONSENT_STATES: frozenset[str] = frozenset({"granted", "revoked", "declined"})
STANDING_CONSENT_SCOPES: frozenset[str] = frozenset(
    {"repo", "all_local_repos", "selected_peer_repos", "global"}
)
DEFAULT_GLOBAL_CONSENT_REL: Path = Path(".config/fractalpus/consent.json")
DEFAULT_FEDERATION_DIR_REL: Path = Path(".config/fractalpus/federation")
DEFAULT_STANDING_CONSENT_REL: Path = Path(".ops") / "consent_state.json"

ConsentState = Literal["unasked", "granted", "declined"]
ConsentScope = Literal["none", "all_local_repos", "selected_peer_repos"]
StandingConsentState = Literal["granted", "revoked", "declined"]
StandingConsentScope = Literal["repo", "all_local_repos", "selected_peer_repos", "global"]

_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:[/\\]")
_REPO_CONFIG_REL = Path(".ops") / "fractalpus.json"
_ONBOARDING_STATE_REL = Path(".ops") / "federation_onboarding_state.json"
_GIT_EXCLUDE_COMMENT = "# Fractalpus local consent & runtime state (zero-pollution airgap)"
_GIT_EXCLUDE_ENTRY = ".ops/"


@dataclass(frozen=True)
class ConsentRecord:
    """Immutable snapshot of effective federation consent for a repository."""

    consent_state: ConsentState = "unasked"
    enabled: bool = False
    scope: ConsentScope = "none"
    allowed_peer_repos: tuple[str, ...] = ()
    decided_utc: str | None = None
    onboarding_prompted_utc: str | None = None
    prompted_once: bool = False
    actor: str = "default"
    source: str = "default"

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this record."""
        return {
            "consent_state": self.consent_state,
            "enabled": self.enabled,
            "scope": self.scope,
            "allowed_peer_repos": list(self.allowed_peer_repos),
            "decided_utc": self.decided_utc,
            "onboarding_prompted_utc": self.onboarding_prompted_utc,
            "prompted_once": self.prompted_once,
            "actor": self.actor,
            "source": self.source,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_slug(value: str) -> str:
    return value.strip().replace("\\", "/").strip("/")


def _looks_like_path(raw: str) -> bool:
    if _DRIVE_LETTER_RE.match(raw):
        return True
    if raw.startswith(("/", "\\", "~", "./", "../", ".\\", "..\\")):
        return True
    if Path(raw).is_absolute():
        return True
    try:
        return Path(raw).exists()
    except OSError:
        return False


def canonicalize_repo_ref(value: str | Path) -> str:
    """Canonicalize a repository filesystem path or logical slug."""
    if isinstance(value, Path):
        resolved = value.expanduser().resolve()
        return os.path.normcase(str(resolved)).replace("\\", "/")

    raw = str(value).strip()
    if not raw:
        return ""
    if _looks_like_path(raw):
        resolved = Path(raw).expanduser().resolve()
        return os.path.normcase(str(resolved)).replace("\\", "/")
    return _normalize_slug(raw)


def _dedupe_canonical(items: Sequence[str | Path]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        canon = canonicalize_repo_ref(item)
        if not canon or canon in seen:
            continue
        seen.add(canon)
        result.append(canon)
    return tuple(result)


def _fail_closed(
    *,
    prompted_once: bool = False,
    onboarding_prompted_utc: str | None = None,
    decided_utc: str | None = None,
    actor: str = "default",
    source: str = "fail_closed_corrupt",
) -> ConsentRecord:
    return ConsentRecord(
        consent_state="declined",
        enabled=False,
        scope="none",
        allowed_peer_repos=(),
        decided_utc=decided_utc,
        onboarding_prompted_utc=onboarding_prompted_utc,
        prompted_once=prompted_once,
        actor=actor,
        source=source,
    )


def _read_json_dict(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read a JSON object from *path*. Returns ``(dict, True)`` or ``(None, False)``."""
    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, False
    if not isinstance(data, dict):
        return None, False
    return data, True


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


def _read_onboarding_state(repo_root: Path) -> tuple[bool, str | None]:
    state_path = repo_root / _ONBOARDING_STATE_REL
    if not state_path.is_file():
        return False, None
    data, ok = _read_json_dict(state_path)
    if not ok or data is None:
        return False, None
    prompted = data.get("prompted_once") is True
    ts_raw = data.get("onboarding_prompted_utc")
    ts = ts_raw.strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
    return prompted, ts


def _check_airgap(repo_data: dict[str, Any]) -> tuple[bool, bool]:
    """Return ``(is_airgap, is_corrupt)`` for repo config."""
    if "privacy" in repo_data:
        privacy = repo_data["privacy"]
        if not isinstance(privacy, dict):
            return False, True
        if privacy.get("airgap_mode") is True:
            return True, False
    if repo_data.get("airgap_mode") is True:
        return True, False
    return False, False


def _parse_block(
    fed: Any,
    *,
    source_name: str,
    prompted_once: bool,
    onboarding_prompted_utc: str | None,
) -> tuple[ConsentRecord | None, bool, bool, str | None]:
    """Parse a federation consent dict.

    Returns ``(record_or_none, decided, merged_prompted_once, merged_prompted_utc)``.
    When ``decided`` is ``True``, *record_or_none* is the authoritative result
    (including fail-closed corrupt records).
    """
    if not isinstance(fed, dict):
        return (
            _fail_closed(
                prompted_once=prompted_once,
                onboarding_prompted_utc=onboarding_prompted_utc,
            ),
            True,
            prompted_once,
            onboarding_prompted_utc,
        )

    merged_prompted = prompted_once or (fed.get("prompted_once") is True)
    raw_ts = fed.get("onboarding_prompted_utc")
    merged_ts = (
        onboarding_prompted_utc
        if onboarding_prompted_utc is not None
        else (raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None)
    )
    raw_decided = fed.get("decided_utc")
    decided_utc = raw_decided.strip() if isinstance(raw_decided, str) and raw_decided.strip() else None
    raw_actor = fed.get("actor")
    actor = raw_actor.strip() if isinstance(raw_actor, str) and raw_actor.strip() else "default"

    if "enabled" in fed and not isinstance(fed["enabled"], bool):
        return (
            _fail_closed(
                prompted_once=merged_prompted,
                onboarding_prompted_utc=merged_ts,
                decided_utc=decided_utc,
                actor=actor,
            ),
            True,
            merged_prompted,
            merged_ts,
        )

    if "consent_state" not in fed:
        if fed.get("enabled") is True:
            return (
                _fail_closed(
                    prompted_once=merged_prompted,
                    onboarding_prompted_utc=merged_ts,
                    decided_utc=decided_utc,
                    actor=actor,
                ),
                True,
                merged_prompted,
                merged_ts,
            )
        return None, False, merged_prompted, merged_ts

    state = fed["consent_state"]
    if not isinstance(state, str) or state not in CONSENT_STATES:
        return (
            _fail_closed(
                prompted_once=merged_prompted,
                onboarding_prompted_utc=merged_ts,
                decided_utc=decided_utc,
                actor=actor,
            ),
            True,
            merged_prompted,
            merged_ts,
        )

    if state != "granted" and fed.get("enabled") is True:
        return (
            _fail_closed(
                prompted_once=merged_prompted,
                onboarding_prompted_utc=merged_ts,
                decided_utc=decided_utc,
                actor=actor,
            ),
            True,
            merged_prompted,
            merged_ts,
        )

    if state == "declined":
        return (
            ConsentRecord(
                consent_state="declined",
                enabled=False,
                scope="none",
                allowed_peer_repos=(),
                decided_utc=decided_utc,
                onboarding_prompted_utc=merged_ts,
                prompted_once=merged_prompted,
                actor=actor,
                source=source_name,
            ),
            True,
            merged_prompted,
            merged_ts,
        )

    if state == "unasked":
        return None, False, merged_prompted, merged_ts

    # state == "granted"
    scope = fed.get("scope")
    if not isinstance(scope, str) or scope not in {"all_local_repos", "selected_peer_repos"}:
        return (
            _fail_closed(
                prompted_once=merged_prompted,
                onboarding_prompted_utc=merged_ts,
                decided_utc=decided_utc,
                actor=actor,
            ),
            True,
            merged_prompted,
            merged_ts,
        )

    raw_peers = fed.get("allowed_peer_repos", ())
    if scope == "selected_peer_repos":
        if not isinstance(raw_peers, (list, tuple)) or len(raw_peers) == 0:
            return (
                _fail_closed(
                    prompted_once=merged_prompted,
                    onboarding_prompted_utc=merged_ts,
                    decided_utc=decided_utc,
                    actor=actor,
                ),
                True,
                merged_prompted,
                merged_ts,
            )
        if not all(isinstance(p, str) and p.strip() for p in raw_peers):
            return (
                _fail_closed(
                    prompted_once=merged_prompted,
                    onboarding_prompted_utc=merged_ts,
                    decided_utc=decided_utc,
                    actor=actor,
                ),
                True,
                merged_prompted,
                merged_ts,
            )
        peers = _dedupe_canonical(raw_peers)
        if not peers:
            return (
                _fail_closed(
                    prompted_once=merged_prompted,
                    onboarding_prompted_utc=merged_ts,
                    decided_utc=decided_utc,
                    actor=actor,
                ),
                True,
                merged_prompted,
                merged_ts,
            )
    else:
        if not isinstance(raw_peers, (list, tuple)):
            return (
                _fail_closed(
                    prompted_once=merged_prompted,
                    onboarding_prompted_utc=merged_ts,
                    decided_utc=decided_utc,
                    actor=actor,
                ),
                True,
                merged_prompted,
                merged_ts,
            )
        valid_peers = [p for p in raw_peers if isinstance(p, str) and p.strip()]
        peers = _dedupe_canonical(valid_peers)

    enabled = bool(fed.get("enabled", True))
    return (
        ConsentRecord(
            consent_state="granted",
            enabled=enabled,
            scope=scope,  # type: ignore[arg-type]
            allowed_peer_repos=peers,
            decided_utc=decided_utc,
            onboarding_prompted_utc=merged_ts,
            prompted_once=merged_prompted,
            actor=actor,
            source=source_name,
        ),
        True,
        merged_prompted,
        merged_ts,
    )


def _resolve_global_consent_path(global_consent_path: str | Path | None) -> Path:
    if global_consent_path is not None:
        return Path(global_consent_path)
    return Path.home() / DEFAULT_GLOBAL_CONSENT_REL


def load_consent_record(
    repo_root: str | Path,
    *,
    global_consent_path: str | Path | None = None,
) -> ConsentRecord:
    """Load effective federation consent for *repo_root* with fail-closed semantics.

    Never creates directories or writes any files.
    """
    root = Path(repo_root)
    prompted_once, onboarding_ts = _read_onboarding_state(root)

    repo_cfg_path = root / _REPO_CONFIG_REL
    airgap = False
    repo_record: ConsentRecord | None = None

    if repo_cfg_path.is_file():
        repo_data, ok = _read_json_dict(repo_cfg_path)
        if not ok or repo_data is None:
            return _fail_closed(
                prompted_once=prompted_once,
                onboarding_prompted_utc=onboarding_ts,
            )

        airgap, privacy_corrupt = _check_airgap(repo_data)
        if privacy_corrupt:
            return _fail_closed(
                prompted_once=prompted_once,
                onboarding_prompted_utc=onboarding_ts,
            )

        if "federation" in repo_data:
            rec, decided, prompted_once, onboarding_ts = _parse_block(
                repo_data["federation"],
                source_name="repo_config",
                prompted_once=prompted_once,
                onboarding_prompted_utc=onboarding_ts,
            )
            if decided and rec is not None:
                repo_record = rec

    if airgap:
        if repo_record is not None:
            return ConsentRecord(
                consent_state=repo_record.consent_state,
                enabled=False,
                scope=repo_record.scope,
                allowed_peer_repos=repo_record.allowed_peer_repos,
                decided_utc=repo_record.decided_utc,
                onboarding_prompted_utc=onboarding_ts,
                prompted_once=prompted_once,
                actor=repo_record.actor,
                source="airgap_override",
            )
        return ConsentRecord(
            consent_state="unasked",
            enabled=False,
            scope="none",
            allowed_peer_repos=(),
            decided_utc=None,
            onboarding_prompted_utc=onboarding_ts,
            prompted_once=prompted_once,
            actor="default",
            source="airgap_override",
        )

    if repo_record is not None:
        return repo_record

    gpath = _resolve_global_consent_path(global_consent_path)
    if gpath.is_file():
        global_data, ok = _read_json_dict(gpath)
        if not ok or global_data is None:
            return _fail_closed(
                prompted_once=prompted_once,
                onboarding_prompted_utc=onboarding_ts,
            )

        global_block = global_data.get("federation", global_data)
        grec, decided, merged_prompted, merged_ts = _parse_block(
            global_block,
            source_name="global_config",
            prompted_once=prompted_once,
            onboarding_prompted_utc=onboarding_ts,
        )
        if decided and grec is not None:
            if grec.source == "fail_closed_corrupt" or grec.consent_state == "declined":
                return grec
            if grec.consent_state == "granted":
                if grec.scope == "all_local_repos":
                    return grec
                # selected_peer_repos: only grant if this repo matches allowed_peer_repos
                repo_canon = canonicalize_repo_ref(root)
                repo_name = _normalize_slug(root.name)
                if repo_canon in grec.allowed_peer_repos or (repo_name and repo_name in grec.allowed_peer_repos):
                    return grec
                return ConsentRecord(
                    consent_state="unasked",
                    enabled=False,
                    scope="none",
                    allowed_peer_repos=(),
                    decided_utc=None,
                    onboarding_prompted_utc=merged_ts,
                    prompted_once=merged_prompted,
                    actor="default",
                    source="default",
                )
        prompted_once = merged_prompted
        onboarding_ts = merged_ts

    return ConsentRecord(
        consent_state="unasked",
        enabled=False,
        scope="none",
        allowed_peer_repos=(),
        decided_utc=None,
        onboarding_prompted_utc=onboarding_ts,
        prompted_once=prompted_once,
        actor="default",
        source="default",
    )


def record_consent_decision(
    repo_root: str | Path,
    *,
    consent_state: str,
    scope: str = "none",
    allowed_peer_repos: Sequence[str | Path] = (),
    global_consent_path: str | Path | None = None,
    persist_global: bool = True,
    actor: str = "human",
) -> ConsentRecord:
    """Validate and atomically persist an explicit consent decision."""
    if consent_state not in {"granted", "declined"}:
        raise ValueError(f"consent_state must be 'granted' or 'declined', got {consent_state!r}")

    if consent_state == "granted":
        if scope not in {"all_local_repos", "selected_peer_repos"}:
            raise ValueError(
                f"When consent_state='granted', scope must be 'all_local_repos' or "
                f"'selected_peer_repos', got {scope!r}"
            )
        if scope == "selected_peer_repos":
            peers = _dedupe_canonical(allowed_peer_repos)
            if not peers:
                raise ValueError(
                    "When scope='selected_peer_repos', allowed_peer_repos must be non-empty"
                )
        else:
            peers = _dedupe_canonical(allowed_peer_repos)
        enabled = True
        eff_scope = scope
    else:
        enabled = False
        eff_scope = "none"
        peers = ()

    root = Path(repo_root)
    repo_cfg_path = root / _REPO_CONFIG_REL
    existing_cfg: dict[str, Any] = {}
    if repo_cfg_path.is_file():
        loaded, ok = _read_json_dict(repo_cfg_path)
        if not ok or loaded is None:
            raise ValueError(f"Cannot update malformed repo config: {repo_cfg_path}")
        existing_cfg = loaded

    now = _utc_now_iso()
    _, existing_prompted_ts = _read_onboarding_state(root)
    existing_fed = existing_cfg.get("federation") if isinstance(existing_cfg.get("federation"), dict) else {}
    existing_fed_ts = (
        existing_fed.get("onboarding_prompted_utc").strip()
        if isinstance(existing_fed.get("onboarding_prompted_utc"), str)
        and existing_fed.get("onboarding_prompted_utc").strip()
        else None
    )
    prompted_ts = existing_prompted_ts or existing_fed_ts or now

    fed_payload: dict[str, Any] = {
        "consent_state": consent_state,
        "enabled": enabled,
        "scope": eff_scope,
        "allowed_peer_repos": list(peers),
        "decided_utc": now,
        "onboarding_prompted_utc": prompted_ts,
        "prompted_once": True,
        "actor": actor.strip() if isinstance(actor, str) and actor.strip() else "human",
    }

    updated_cfg = dict(existing_cfg)
    updated_cfg["federation"] = fed_payload
    ensure_consent_git_exclude(root)
    _atomic_write_json(repo_cfg_path, updated_cfg)

    if persist_global:
        gpath = _resolve_global_consent_path(global_consent_path)
        _atomic_write_json(gpath, dict(fed_payload))

    return load_consent_record(root, global_consent_path=global_consent_path)


def mark_onboarding_prompted(
    repo_root: str | Path,
    *,
    global_consent_path: str | Path | None = None,
) -> ConsentRecord:
    """Record that onboarding was prompted inside ``<repo_root>/.ops/`` only."""
    root = Path(repo_root)
    state_path = root / _ONBOARDING_STATE_REL
    payload = {
        "prompted_once": True,
        "onboarding_prompted_utc": _utc_now_iso(),
    }
    ensure_consent_git_exclude(root)
    _atomic_write_json(state_path, payload)
    return load_consent_record(root, global_consent_path=global_consent_path)


def should_emit_onboarding_prompt(
    repo_root: str | Path,
    *,
    global_consent_path: str | Path | None = None,
) -> bool:
    """Return ``True`` only when the repo is unasked, not yet prompted, and not blocked."""
    record = load_consent_record(repo_root, global_consent_path=global_consent_path)
    return (
        record.consent_state == "unasked"
        and not record.prompted_once
        and record.source not in {"airgap_override", "fail_closed_corrupt"}
    )


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def resolve_git_common_dir(repo_root: str | Path) -> Path | None:
    """Resolve the git common directory for standard repos and linked worktrees.

    - Standard repo: ``<repo_root>/.git`` is a directory -> returns it.
    - Linked worktree: ``<repo_root>/.git`` is a file containing ``gitdir: <path>``;
      follows ``<gitdir>/commondir`` when present.
    """
    try:
        root = Path(repo_root).expanduser().resolve()
    except OSError:
        return None
    dot_git = root / ".git"
    if dot_git.is_dir():
        return dot_git.resolve()
    if not dot_git.is_file():
        return None

    try:
        raw = dot_git.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return None

    gitdir_str = ""
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("gitdir:"):
            gitdir_str = stripped.split(":", 1)[1].strip()
            break
    if not gitdir_str:
        return None

    gitdir_path = Path(gitdir_str)
    if not gitdir_path.is_absolute():
        gitdir_path = (root / gitdir_path).resolve()
    else:
        gitdir_path = gitdir_path.resolve()
    if not gitdir_path.is_dir():
        return None

    commondir_file = gitdir_path / "commondir"
    if commondir_file.is_file():
        try:
            common_raw = commondir_file.read_text(encoding="utf-8-sig", errors="replace").strip()
        except OSError:
            common_raw = ""
        if common_raw:
            common_path = Path(common_raw)
            if not common_path.is_absolute():
                common_path = (gitdir_path / common_path).resolve()
            else:
                common_path = common_path.resolve()
            if common_path.is_dir():
                return common_path

    return gitdir_path


def ensure_consent_git_exclude(repo_root: str | Path) -> dict[str, Any]:
    """Idempotently add ``.ops/`` to ``<git_common_dir>/info/exclude``.

    Keeps downstream repositories 100% clean (``git status --porcelain`` stays empty)
    across both standard ``.git`` directories and linked worktree ``.git`` files.
    """
    common_dir = resolve_git_common_dir(repo_root)
    if common_dir is None:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": None,
            "reason": "not_a_git_repo",
        }

    exclude_path = common_dir / "info" / "exclude"
    try:
        exclude_path.parent.mkdir(parents=True, exist_ok=True)
        existing_text = (
            exclude_path.read_text(encoding="utf-8-sig", errors="replace")
            if exclude_path.is_file()
            else ""
        )
        for line in existing_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped in (".ops/", ".ops", "/.ops/", "/.ops"):
                return {
                    "ok": True,
                    "excluded": True,
                    "already_present": True,
                    "added": False,
                    "exclude_path": str(exclude_path),
                    "reason": "already_excluded",
                }

        prefix = existing_text
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        addition = f"{_GIT_EXCLUDE_COMMENT}\n{_GIT_EXCLUDE_ENTRY}\n"
        _atomic_write_text(exclude_path, prefix + addition)
        return {
            "ok": True,
            "excluded": True,
            "already_present": False,
            "added": True,
            "exclude_path": str(exclude_path),
            "reason": "added_exclude_entry",
        }
    except OSError as exc:
        return {
            "ok": False,
            "excluded": False,
            "already_present": False,
            "added": False,
            "exclude_path": str(exclude_path),
            "reason": f"os_error:{exc.__class__.__name__}",
        }


def parse_iso_utc(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string; returns ``None`` on invalid input."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class StandingConsentGrant:
    """Persisted per-capability standing consent record with audit and expiry metadata."""

    capability: str
    state: StandingConsentState
    scope: StandingConsentScope = "repo"
    repo_ref: str = ""
    granted_utc: str | None = None
    updated_utc: str | None = None
    revoked_utc: str | None = None
    expires_utc: str | None = None
    actor: str = "human"
    schema_version: str = CONSENT_STORE_SCHEMA_VERSION
    reason: str = ""
    source: str = "repo_store"

    def is_expired(self, *, now_utc: datetime | None = None) -> bool:
        """Return ``True`` when *expires_utc* is set and at/before *now_utc* (or unparseable)."""
        if self.expires_utc is None:
            return False
        exp = parse_iso_utc(self.expires_utc)
        if exp is None:
            return True
        now = (
            now_utc.astimezone(timezone.utc)
            if now_utc is not None
            else datetime.now(timezone.utc)
        )
        return now >= exp

    def to_dict(self) -> dict[str, Any]:
        return {
            "capability": self.capability,
            "state": self.state,
            "scope": self.scope,
            "repo_ref": self.repo_ref,
            "granted_utc": self.granted_utc,
            "updated_utc": self.updated_utc,
            "revoked_utc": self.revoked_utc,
            "expires_utc": self.expires_utc,
            "actor": self.actor,
            "schema_version": self.schema_version,
            "reason": self.reason,
            "source": self.source,
        }


@dataclass(frozen=True)
class StandingConsentCheck:
    """Fail-closed evaluation result for a single capability standing consent check."""

    allowed: bool
    capability: str
    state: str
    reason: str
    scope: str = "none"
    expired: bool = False
    corrupt: bool = False
    grant: StandingConsentGrant | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "capability": self.capability,
            "state": self.state,
            "reason": self.reason,
            "scope": self.scope,
            "expired": self.expired,
            "corrupt": self.corrupt,
            "grant": self.grant.to_dict() if self.grant is not None else None,
        }


def _standing_store_path(repo_root: str | Path, store_path: str | Path | None) -> Path:
    if store_path is not None:
        return Path(store_path).expanduser()
    return Path(repo_root).expanduser() / DEFAULT_STANDING_CONSENT_REL


def _is_path_inside_repo(candidate: Path, repo_root: Path) -> bool:
    try:
        candidate.expanduser().resolve().relative_to(repo_root.expanduser().resolve())
        return True
    except (ValueError, OSError):
        return False


def _parse_standing_store(
    path: Path,
    *,
    source: str,
) -> tuple[dict[str, StandingConsentGrant], str]:
    """Load and validate a standing consent store JSON file.

    Returns ``(grants_by_capability, status)`` where *status* is one of:
    ``"missing"``, ``"ok"``, ``"corrupt"``, ``"schema_mismatch"``.
    """
    if not path.is_file():
        return {}, "missing"
    data, ok = _read_json_dict(path)
    if not ok or data is None:
        return {}, "corrupt"
    schema_ver = data.get("schema_version")
    if not isinstance(schema_ver, str) or not schema_ver.strip():
        return {}, "corrupt"
    if schema_ver != CONSENT_STORE_SCHEMA_VERSION:
        return {}, "schema_mismatch"

    raw_grants = data.get("grants")
    if not isinstance(raw_grants, dict):
        return {}, "corrupt"

    grants: dict[str, StandingConsentGrant] = {}
    for cap_key, raw in raw_grants.items():
        if not isinstance(cap_key, str) or not cap_key.strip() or not isinstance(raw, dict):
            return {}, "corrupt"
        state = raw.get("state")
        if not isinstance(state, str) or state not in STANDING_CONSENT_STATES:
            return {}, "corrupt"
        scope = raw.get("scope", "repo")
        if not isinstance(scope, str) or scope not in STANDING_CONSENT_SCOPES:
            return {}, "corrupt"
        entry_schema = raw.get("schema_version", schema_ver)
        if entry_schema != CONSENT_STORE_SCHEMA_VERSION:
            return {}, "schema_mismatch"

        expires_raw = raw.get("expires_utc")
        if expires_raw is not None:
            if not isinstance(expires_raw, str) or parse_iso_utc(expires_raw) is None:
                return {}, "corrupt"

        granted_utc = raw.get("granted_utc")
        updated_utc = raw.get("updated_utc")
        revoked_utc = raw.get("revoked_utc")
        actor_raw = raw.get("actor")
        reason_raw = raw.get("reason")
        repo_ref_raw = raw.get("repo_ref")
        grants[cap_key] = StandingConsentGrant(
            capability=cap_key,
            state=state,  # type: ignore[arg-type]
            scope=scope,  # type: ignore[arg-type]
            repo_ref=repo_ref_raw if isinstance(repo_ref_raw, str) else "",
            granted_utc=granted_utc if isinstance(granted_utc, str) and granted_utc.strip() else None,
            updated_utc=updated_utc if isinstance(updated_utc, str) and updated_utc.strip() else None,
            revoked_utc=revoked_utc if isinstance(revoked_utc, str) and revoked_utc.strip() else None,
            expires_utc=expires_raw.strip() if isinstance(expires_raw, str) else None,
            actor=actor_raw.strip() if isinstance(actor_raw, str) and actor_raw.strip() else "human",
            schema_version=CONSENT_STORE_SCHEMA_VERSION,
            reason=reason_raw if isinstance(reason_raw, str) else "",
            source=source,
        )
    return grants, "ok"


def _repo_airgap_status(repo_root: Path) -> tuple[bool, bool]:
    """Return ``(airgap_enabled, repo_config_corrupt)`` for *repo_root*."""
    repo_cfg_path = repo_root / _REPO_CONFIG_REL
    if not repo_cfg_path.is_file():
        return False, False
    repo_data, ok = _read_json_dict(repo_cfg_path)
    if not ok or repo_data is None:
        return False, True
    return _check_airgap(repo_data)


def _persist_standing_store(
    repo_root: Path,
    store_file: Path,
    grants: dict[str, StandingConsentGrant],
    *,
    ensure_git_exclude: bool,
) -> None:
    if ensure_git_exclude and _is_path_inside_repo(store_file, repo_root):
        ensure_consent_git_exclude(repo_root)
    payload: dict[str, Any] = {
        "schema_version": CONSENT_STORE_SCHEMA_VERSION,
        "repo_ref": canonicalize_repo_ref(repo_root),
        "updated_utc": _utc_now_iso(),
        "grants": {
            cap: {
                "capability": g.capability,
                "state": g.state,
                "scope": g.scope,
                "repo_ref": g.repo_ref,
                "granted_utc": g.granted_utc,
                "updated_utc": g.updated_utc,
                "revoked_utc": g.revoked_utc,
                "expires_utc": g.expires_utc,
                "actor": g.actor,
                "schema_version": CONSENT_STORE_SCHEMA_VERSION,
                "reason": g.reason,
            }
            for cap, g in sorted(grants.items())
        },
    }
    _atomic_write_json(store_file, payload)


def grant_standing_consent(
    repo_root: str | Path,
    capability: str,
    *,
    scope: str = "repo",
    ttl_seconds: float | None = None,
    expires_utc: str | None = None,
    actor: str = "human",
    reason: str = "",
    store_path: str | Path | None = None,
    ensure_git_exclude: bool = True,
    reset_corrupt: bool = False,
) -> StandingConsentGrant:
    """Atomically grant and persist standing consent for *capability*."""
    cap = str(capability).strip()
    if not cap:
        raise ValueError("capability must be a non-empty string")
    if scope not in STANDING_CONSENT_SCOPES:
        raise ValueError(
            f"Invalid standing consent scope {scope!r}; expected one of {sorted(STANDING_CONSENT_SCOPES)}"
        )

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    eff_expires: str | None = None
    if expires_utc is not None:
        parsed_exp = parse_iso_utc(expires_utc)
        if parsed_exp is None:
            raise ValueError(f"Invalid expires_utc ISO-8601 UTC timestamp: {expires_utc!r}")
        eff_expires = parsed_exp.strftime("%Y-%m-%dT%H:%M:%SZ")
    elif ttl_seconds is not None:
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or ttl_seconds <= 0:
            raise ValueError(f"ttl_seconds must be a positive number, got {ttl_seconds!r}")
        eff_expires = (now_dt + timedelta(seconds=float(ttl_seconds))).strftime("%Y-%m-%dT%H:%M:%SZ")

    root = Path(repo_root).expanduser()
    store_file = _standing_store_path(root, store_path)
    existing, status = _parse_standing_store(store_file, source="repo_store")
    if status in {"corrupt", "schema_mismatch"} and not reset_corrupt:
        raise ValueError(f"Cannot update {status} standing consent store: {store_file}")

    actor_clean = str(actor or "human").strip() or "human"
    grant = StandingConsentGrant(
        capability=cap,
        state="granted",
        scope=scope,  # type: ignore[arg-type]
        repo_ref=canonicalize_repo_ref(root),
        granted_utc=now_iso,
        updated_utc=now_iso,
        revoked_utc=None,
        expires_utc=eff_expires,
        actor=actor_clean,
        schema_version=CONSENT_STORE_SCHEMA_VERSION,
        reason=str(reason or ""),
        source="repo_store",
    )
    updated = dict(existing)
    updated[cap] = grant
    _persist_standing_store(root, store_file, updated, ensure_git_exclude=ensure_git_exclude)
    return grant


def revoke_standing_consent(
    repo_root: str | Path,
    capability: str,
    *,
    actor: str = "human",
    reason: str = "revoked",
    store_path: str | Path | None = None,
    ensure_git_exclude: bool = True,
    reset_corrupt: bool = False,
) -> StandingConsentGrant:
    """Atomically revoke standing consent for *capability*."""
    cap = str(capability).strip()
    if not cap:
        raise ValueError("capability must be a non-empty string")

    now_iso = _utc_now_iso()
    root = Path(repo_root).expanduser()
    store_file = _standing_store_path(root, store_path)
    existing, status = _parse_standing_store(store_file, source="repo_store")
    if status in {"corrupt", "schema_mismatch"} and not reset_corrupt:
        raise ValueError(f"Cannot update {status} standing consent store: {store_file}")

    prev = existing.get(cap)
    actor_clean = str(actor or "human").strip() or "human"
    revoked = StandingConsentGrant(
        capability=cap,
        state="revoked",
        scope=prev.scope if prev is not None else "repo",
        repo_ref=canonicalize_repo_ref(root),
        granted_utc=prev.granted_utc if prev is not None else None,
        updated_utc=now_iso,
        revoked_utc=now_iso,
        expires_utc=prev.expires_utc if prev is not None else None,
        actor=actor_clean,
        schema_version=CONSENT_STORE_SCHEMA_VERSION,
        reason=str(reason or "revoked"),
        source="repo_store",
    )
    updated = dict(existing)
    updated[cap] = revoked
    _persist_standing_store(root, store_file, updated, ensure_git_exclude=ensure_git_exclude)
    return revoked


def check_standing_consent(
    repo_root: str | Path,
    capability: str,
    *,
    store_path: str | Path | None = None,
    global_store_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> StandingConsentCheck:
    """Evaluate standing consent for *capability* with strict fail-closed semantics."""
    cap = str(capability).strip()
    if not cap:
        return StandingConsentCheck(
            allowed=False,
            capability="",
            state="unasked",
            reason="invalid_capability",
        )

    root = Path(repo_root).expanduser()
    airgap, repo_cfg_corrupt = _repo_airgap_status(root)
    if cap in {"cross_project_federation", "federation"} or cap.startswith("federation."):
        if repo_cfg_corrupt:
            return StandingConsentCheck(
                allowed=False,
                capability=cap,
                state="declined",
                reason="repo_config_corrupt",
                corrupt=True,
            )
        if airgap:
            return StandingConsentCheck(
                allowed=False,
                capability=cap,
                state="declined",
                reason="airgap_blocked",
            )

    store_file = _standing_store_path(root, store_path)
    grants, status = _parse_standing_store(store_file, source="repo_store")
    if status == "corrupt":
        return StandingConsentCheck(
            allowed=False,
            capability=cap,
            state="declined",
            reason="corrupt_consent_store",
            corrupt=True,
        )
    if status == "schema_mismatch":
        return StandingConsentCheck(
            allowed=False,
            capability=cap,
            state="unasked",
            reason="schema_version_mismatch",
            corrupt=False,
        )

    grant = grants.get(cap)
    if grant is None and global_store_path is not None:
        gpath = Path(global_store_path).expanduser()
        g_grants, g_status = _parse_standing_store(gpath, source="global_store")
        if g_status == "corrupt":
            return StandingConsentCheck(
                allowed=False,
                capability=cap,
                state="declined",
                reason="corrupt_global_consent_store",
                corrupt=True,
            )
        if g_status == "schema_mismatch":
            return StandingConsentCheck(
                allowed=False,
                capability=cap,
                state="unasked",
                reason="schema_version_mismatch",
            )
        candidate = g_grants.get(cap)
        if candidate is not None and candidate.scope in {"all_local_repos", "global"}:
            grant = candidate

    if grant is None:
        return StandingConsentCheck(
            allowed=False,
            capability=cap,
            state="unasked",
            reason="unconsented",
        )

    if grant.state != "granted":
        return StandingConsentCheck(
            allowed=False,
            capability=cap,
            state=grant.state,
            reason=f"consent_{grant.state}",
            scope=grant.scope,
            grant=grant,
        )

    if grant.is_expired(now_utc=now_utc):
        return StandingConsentCheck(
            allowed=False,
            capability=cap,
            state="expired",
            reason="consent_expired",
            scope=grant.scope,
            expired=True,
            grant=grant,
        )

    return StandingConsentCheck(
        allowed=True,
        capability=cap,
        state="granted",
        reason="standing_consent_granted",
        scope=grant.scope,
        grant=grant,
    )


def list_standing_consents(
    repo_root: str | Path,
    *,
    store_path: str | Path | None = None,
    include_inactive: bool = False,
    now_utc: datetime | None = None,
) -> tuple[StandingConsentGrant, ...]:
    """List standing consent grants (fail-closed: returns empty tuple on corrupt store)."""
    root = Path(repo_root).expanduser()
    store_file = _standing_store_path(root, store_path)
    grants, status = _parse_standing_store(store_file, source="repo_store")
    if status != "ok":
        return ()
    results: list[StandingConsentGrant] = []
    for cap in sorted(grants):
        g = grants[cap]
        is_active = g.state == "granted" and not g.is_expired(now_utc=now_utc)
        if include_inactive or is_active:
            results.append(g)
    return tuple(results)


def standing_consent_status(
    repo_root: str | Path,
    *,
    store_path: str | Path | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Return a structured audit summary of standing consent state for *repo_root*."""
    root = Path(repo_root).expanduser()
    store_file = _standing_store_path(root, store_path)
    grants, status = _parse_standing_store(store_file, source="repo_store")
    airgap, repo_cfg_corrupt = _repo_airgap_status(root)

    active: list[str] = []
    expired: list[str] = []
    revoked: list[str] = []
    declined: list[str] = []

    if status == "ok":
        for cap, g in sorted(grants.items()):
            if g.state == "granted":
                if g.is_expired(now_utc=now_utc):
                    expired.append(cap)
                else:
                    active.append(cap)
            elif g.state == "revoked":
                revoked.append(cap)
            else:
                declined.append(cap)

    common_dir = resolve_git_common_dir(root)
    git_excluded = False
    if common_dir is not None:
        exclude_path = common_dir / "info" / "exclude"
        if exclude_path.is_file():
            try:
                for line in exclude_path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
                    if line.strip() in (".ops/", ".ops", "/.ops/", "/.ops"):
                        git_excluded = True
                        break
            except OSError:
                git_excluded = False

    return {
        "schema_version": CONSENT_STORE_SCHEMA_VERSION,
        "repo_ref": canonicalize_repo_ref(root),
        "store_path": str(store_file),
        "exists": store_file.is_file(),
        "status": status,
        "corrupt": status == "corrupt" or repo_cfg_corrupt,
        "schema_mismatch": status == "schema_mismatch",
        "airgap_mode": airgap,
        "active_capabilities": active,
        "expired_capabilities": expired,
        "revoked_capabilities": revoked,
        "declined_capabilities": declined,
        "grants": {cap: g.to_dict() for cap, g in sorted(grants.items())},
        "git_excluded": git_excluded,
    }
