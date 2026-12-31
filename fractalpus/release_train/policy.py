# cli-only-intentional: reason=release-train-policy-loader expiry=2027-06-30
"""Release train policy configuration and loader."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ReleaseTrainPolicy:
    """Configuration policy controlling autonomous micro-release train behavior."""

    enabled: bool = True
    min_commits: int = 1
    cooldown_seconds: int = 0
    branch: str = "main"
    receipt_dir: str = ".ops/release_train"
    require_ci_green: bool = True
    require_parity: bool = True
    require_behavioral_delta_gate: bool = True
    require_monotonic_ratchet_gate: bool = True
    tag_prefix: str = "v"
    remote: str = "origin"
    github_repo: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


_VALID_POLICY_FIELDS = frozenset(f.name for f in fields(ReleaseTrainPolicy))
# Legitimate sibling keys stored under `release_train` in fractalpus.config.json
# that belong to other release_train modules rather than ReleaseTrainPolicy.
_KNOWN_EXTRA_RELEASE_TRAIN_FIELDS = frozenset({"auto_merge_disjoint_green", "max_batch_size"})


def _read_json_file(path: Path) -> dict[str, Any]:
    """Read a JSON object from *path*, failing closed on invalid JSON or non-dict shape."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid JSON in config file '{path}': {exc}") from exc
    except OSError as exc:
        raise ValueError(f"Unable to read config file '{path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError(  # noqa: TRY004 - policy contract raises ValueError
            f"Config file '{path}' must contain a JSON object, got {type(raw).__name__}"
        )
    return raw


def _validate_candidate_files(repo_root: Path, plugin_root: Path) -> None:
    """Ensure any present config files contain valid JSON objects and valid release_train sections."""
    for candidate in (
        plugin_root / "fractalpus.config.json",
        repo_root / "fractalpus.config.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / ".ops" / "fractalpus.local.json",
    ):
        if candidate.is_file():
            data = _read_json_file(candidate)
            if (
                "release_train" in data
                and data["release_train"] is not None
                and not isinstance(data["release_train"], dict)
            ):
                raise ValueError(
                    f"Config section 'release_train' in '{candidate}' must be a dict, "
                    f"got {type(data['release_train']).__name__}"
                )


def _load_raw_config(repo_root: Path) -> dict[str, Any]:
    """Load merged Fractalpus config using scripts/config_loader.py with JSON fallback."""
    plugin_root = Path(__file__).resolve().parents[2]
    _validate_candidate_files(repo_root, plugin_root)
    config_loader_path = plugin_root / "scripts" / "config_loader.py"
    if config_loader_path.is_file():
        try:
            scripts_dir = str(config_loader_path.parent)
            inserted = False
            if scripts_dir not in sys.path:
                sys.path.insert(0, scripts_dir)
                inserted = True
            try:
                import config_loader  # type: ignore[import-not-found]

                if hasattr(config_loader, "load_config"):
                    loaded = config_loader.load_config(cwd=repo_root)
                    if isinstance(loaded, dict):
                        return loaded
            finally:
                if inserted and scripts_dir in sys.path:
                    sys.path.remove(scripts_dir)
        except (ImportError, OSError, RuntimeError):
            # Fall back to direct JSON loading below when config_loader is unavailable.
            merged = {}

    merged: dict[str, Any] = {}
    for candidate in (
        plugin_root / "fractalpus.config.json",
        repo_root / "fractalpus.config.json",
        repo_root / ".ops" / "fractalpus.json",
        repo_root / ".ops" / "fractalpus.local.json",
    ):
        if candidate.is_file():
            data = _read_json_file(candidate)
            section = data.get("release_train")
            if isinstance(section, dict):
                base_rt = merged.get("release_train")
                if isinstance(base_rt, dict):
                    base_rt.update(section)
                else:
                    merged["release_train"] = dict(section)
            if isinstance(data.get("github_repo"), str) and data["github_repo"].strip():
                merged["github_repo"] = data["github_repo"].strip()
    return merged


def _require_bool(name: str, value: Any, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ValueError(  # noqa: TRY004 - policy contract raises ValueError
            f"Policy field '{name}' must be a boolean, got {type(value).__name__} ({value!r})"
        )
    return value


def _require_int(name: str, value: Any, default: int, *, minimum: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(  # noqa: TRY004 - policy contract raises ValueError
            f"Policy field '{name}' must be an integer, got {type(value).__name__} ({value!r})"
        )
    if value < minimum:
        raise ValueError(f"Policy field '{name}' must be >= {minimum}, got {value}")
    return value


def _require_str(
    name: str,
    value: Any,
    default: str,
    *,
    allow_empty: bool = False,
) -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(  # noqa: TRY004 - policy contract raises ValueError
            f"Policy field '{name}' must be a string, got {type(value).__name__} ({value!r})"
        )
    if allow_empty:
        return value
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"Policy field '{name}' must be a non-empty string")
    return stripped


def load_policy(
    repo_root: Path | None = None,
    *,
    overrides: dict[str, Any] | None = None,
) -> ReleaseTrainPolicy:
    """Load `ReleaseTrainPolicy` from config files with optional overrides."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    raw_cfg = _load_raw_config(root)
    section = raw_cfg.get("release_train")
    if section is not None and not isinstance(section, dict):
        raise ValueError(
            f"Config section 'release_train' must be a dict, got {type(section).__name__}"
        )
    rt: dict[str, Any] = dict(section) if section is not None else {}

    if overrides:
        for key, value in overrides.items():
            if value is not None:
                rt[key] = value

    unknown = sorted(set(rt) - _VALID_POLICY_FIELDS - _KNOWN_EXTRA_RELEASE_TRAIN_FIELDS)
    if unknown:
        raise ValueError(f"Unknown release_train policy field(s): {', '.join(unknown)}")

    default_repo = ""
    if isinstance(raw_cfg.get("github_repo"), str):
        default_repo = raw_cfg["github_repo"].strip()

    defaults = ReleaseTrainPolicy()
    return ReleaseTrainPolicy(
        enabled=_require_bool("enabled", rt.get("enabled"), defaults.enabled),
        min_commits=_require_int("min_commits", rt.get("min_commits"), defaults.min_commits, minimum=1),
        cooldown_seconds=_require_int(
            "cooldown_seconds",
            rt.get("cooldown_seconds"),
            defaults.cooldown_seconds,
            minimum=0,
        ),
        branch=_require_str("branch", rt.get("branch"), defaults.branch),
        receipt_dir=_require_str("receipt_dir", rt.get("receipt_dir"), defaults.receipt_dir),
        require_ci_green=_require_bool(
            "require_ci_green",
            rt.get("require_ci_green"),
            defaults.require_ci_green,
        ),
        require_parity=_require_bool(
            "require_parity",
            rt.get("require_parity"),
            defaults.require_parity,
        ),
        require_behavioral_delta_gate=_require_bool(
            "require_behavioral_delta_gate",
            rt.get("require_behavioral_delta_gate"),
            defaults.require_behavioral_delta_gate,
        ),
        require_monotonic_ratchet_gate=_require_bool(
            "require_monotonic_ratchet_gate",
            rt.get("require_monotonic_ratchet_gate"),
            defaults.require_monotonic_ratchet_gate,
        ),
        tag_prefix=_require_str(
            "tag_prefix",
            rt.get("tag_prefix"),
            defaults.tag_prefix,
            allow_empty=True,
        ),
        remote=_require_str("remote", rt.get("remote"), defaults.remote),
        github_repo=_require_str(
            "github_repo",
            rt.get("github_repo"),
            default_repo,
            allow_empty=True,
        ),
    )
