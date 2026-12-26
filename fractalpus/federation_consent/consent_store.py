"""Fail-closed consent store for local cross-project Fractalpus federation.

Pure Python 3.10+ stdlib only. Safe under ``python -I``. Zero network calls.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Literal

CONSENT_STATES: frozenset[str] = frozenset({"unasked", "granted", "declined"})
CONSENT_SCOPES: frozenset[str] = frozenset({"none", "all_local_repos", "selected_peer_repos"})
DEFAULT_GLOBAL_CONSENT_REL: Path = Path(".config/fractalpus/consent.json")
DEFAULT_FEDERATION_DIR_REL: Path = Path(".config/fractalpus/federation")

ConsentState = Literal["unasked", "granted", "declined"]
ConsentScope = Literal["none", "all_local_repos", "selected_peer_repos"]

_DRIVE_LETTER_RE = re.compile(r"^[A-Za-z]:[/\\]")
_REPO_CONFIG_REL = Path(".ops") / "fractalpus.json"
_ONBOARDING_STATE_REL = Path(".ops") / "federation_onboarding_state.json"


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
