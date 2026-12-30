"""Release train policy configuration and loader."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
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


def _read_json_file(path: Path) -> dict[str, Any]:
    """Read a JSON object from *path*, returning an empty dict on failure."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError, ValueError):
        return {}


def _load_raw_config(repo_root: Path) -> dict[str, Any]:
    """Load merged Fractalpus config using scripts/config_loader.py with JSON fallback."""
    plugin_root = Path(__file__).resolve().parents[2]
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
        except (ImportError, OSError, ValueError, RuntimeError):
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
            if isinstance(data.get("release_train"), dict):
                base_rt = merged.get("release_train")
                if isinstance(base_rt, dict):
                    base_rt.update(data["release_train"])
                else:
                    merged["release_train"] = dict(data["release_train"])
            if isinstance(data.get("github_repo"), str) and data["github_repo"].strip():
                merged["github_repo"] = data["github_repo"].strip()
    return merged


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _coerce_int(value: Any, default: int, *, minimum: int = 0) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, parsed)


def load_policy(
    repo_root: Path | None = None,
    *,
    overrides: dict[str, Any] | None = None,
) -> ReleaseTrainPolicy:
    """Load `ReleaseTrainPolicy` from config files with optional overrides."""
    root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    raw_cfg = _load_raw_config(root)
    section = raw_cfg.get("release_train")
    rt: dict[str, Any] = dict(section) if isinstance(section, dict) else {}

    if overrides:
        for key, value in overrides.items():
            if value is not None:
                rt[key] = value

    default_repo = ""
    if isinstance(raw_cfg.get("github_repo"), str):
        default_repo = raw_cfg["github_repo"].strip()

    defaults = ReleaseTrainPolicy()
    return ReleaseTrainPolicy(
        enabled=_coerce_bool(rt.get("enabled"), defaults.enabled),
        min_commits=_coerce_int(rt.get("min_commits"), defaults.min_commits, minimum=1),
        cooldown_seconds=_coerce_int(
            rt.get("cooldown_seconds"),
            defaults.cooldown_seconds,
            minimum=0,
        ),
        branch=str(rt.get("branch") or defaults.branch).strip() or defaults.branch,
        receipt_dir=(
            str(rt.get("receipt_dir") or defaults.receipt_dir).strip()
            or defaults.receipt_dir
        ),
        require_ci_green=_coerce_bool(
            rt.get("require_ci_green"),
            defaults.require_ci_green,
        ),
        require_parity=_coerce_bool(
            rt.get("require_parity"),
            defaults.require_parity,
        ),
        require_behavioral_delta_gate=_coerce_bool(
            rt.get("require_behavioral_delta_gate"),
            defaults.require_behavioral_delta_gate,
        ),
        require_monotonic_ratchet_gate=_coerce_bool(
            rt.get("require_monotonic_ratchet_gate"),
            defaults.require_monotonic_ratchet_gate,
        ),
        tag_prefix=(
            str(rt.get("tag_prefix") if rt.get("tag_prefix") is not None else defaults.tag_prefix)
        ),
        remote=str(rt.get("remote") or defaults.remote).strip() or defaults.remote,
        github_repo=str(rt.get("github_repo") or default_repo).strip(),
    )
