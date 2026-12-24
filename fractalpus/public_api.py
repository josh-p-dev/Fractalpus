"""Public Python API for Fractalpus v2."""
from __future__ import annotations

import inspect
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ._paths import load_plugin_script
from .capability_discovery import (
    analyze_primitive_gaps,
    export_harness_bridges,
    probe_environment,
)
from .elegance_gate import (
    analyze_file_elegance,
    audit_changed_elegance,
)

API_VERSION: str = "2.0"

PUBLIC_API_SYMBOLS: dict[str, dict[str, str]] = {
    "API_VERSION": {"stability": "stable", "since": "2.0", "kind": "constant"},
    "PUBLIC_API_SYMBOLS": {"stability": "stable", "since": "2.0", "kind": "constant"},
    "OrgHealthSnapshot": {"stability": "stable", "since": "2.0", "kind": "dataclass"},
    "MigrationReport": {"stability": "stable", "since": "2.0", "kind": "dataclass"},
    "OnboardingReport": {"stability": "stable", "since": "2.0", "kind": "dataclass"},
    "FractalpusOrg": {"stability": "stable", "since": "2.0", "kind": "class"},
    "quick_onboard": {"stability": "stable", "since": "2.0", "kind": "function"},
    "migrate_repo_schema": {"stability": "stable", "since": "2.0", "kind": "function"},
    "probe_environment": {"stability": "stable", "since": "2.1", "kind": "function"},
    "analyze_primitive_gaps": {"stability": "stable", "since": "2.1", "kind": "function"},
    "export_harness_bridges": {"stability": "stable", "since": "2.1", "kind": "function"},
    "analyze_file_elegance": {"stability": "stable", "since": "2.1", "kind": "function"},
    "audit_changed_elegance": {"stability": "stable", "since": "2.1", "kind": "function"},
    "status": {"stability": "stable", "since": "3.0", "kind": "function"},
    "doctor": {"stability": "stable", "since": "3.0", "kind": "function"},
}

__all__ = list(PUBLIC_API_SYMBOLS.keys())


@dataclass
class OrgHealthSnapshot:
    """Health check snapshot for a Fractalpus repository."""

    repo_root: str
    ok: bool
    schema_version: str
    checks: dict[str, bool] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MigrationReport:
    """Report for a schema migration or rollback operation."""

    repo_root: str
    ok: bool
    dry_run: bool
    changed: bool
    from_schema: str
    to_schema: str
    backup_path: str | None = None
    rolled_back: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class OnboardingReport:
    """Report for a repository onboarding operation."""

    repo_root: str
    ok: bool
    elapsed_ms: float
    airgap: bool
    schema_version: str
    created_files: list[str] = field(default_factory=list)
    doctor_ok: bool = False
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _read_json_safe(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    if not path.is_file():
        return None, None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None, f"{path.name} must contain a JSON object"
        return data, None
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"Failed to parse {path.name}: {exc}"


def _extract_schema_version(config: dict[str, Any] | None) -> str:
    if not config:
        return "unknown"
    raw = config.get("schema_version")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return "1.0"


class FractalpusOrg:
    """High-level programmatic interface for a Fractalpus-managed repository."""

    def __init__(self, repo_root: str | Path) -> None:
        self.repo_root: Path = Path(repo_root).expanduser().resolve()

    def _paths(self) -> dict[str, Path]:
        ops_dir = self.repo_root / ".ops"
        return {
            "ops_dir": ops_dir,
            "fractalpus_json": ops_dir / "fractalpus.json",
            "mission_json": ops_dir / "MISSION.json",
            "current_md": ops_dir / "CURRENT.md",
            "agents_md": self.repo_root / "AGENTS.md",
        }

    def status(self) -> dict[str, Any]:
        """Read `.ops/fractalpus.json`, `.ops/MISSION.json`, `.ops/CURRENT.md`, and `AGENTS.md`."""
        paths = self._paths()
        files_present = {
            "ops_dir": paths["ops_dir"].is_dir(),
            "fractalpus_json": paths["fractalpus_json"].is_file(),
            "mission_json": paths["mission_json"].is_file(),
            "current_md": paths["current_md"].is_file(),
            "agents_md": paths["agents_md"].is_file(),
        }
        config_data, config_err = _read_json_safe(paths["fractalpus_json"])
        mission_data, mission_err = _read_json_safe(paths["mission_json"])

        schema_version = _extract_schema_version(config_data)
        initialized = files_present["ops_dir"] and files_present["fractalpus_json"]
        mission_status = (
            mission_data.get("status")
            if isinstance(mission_data, dict)
            else None
        )

        warnings: list[str] = []
        if config_err:
            warnings.append(config_err)
        if mission_err:
            warnings.append(mission_err)

        return {
            "repo_root": str(self.repo_root),
            "initialized": initialized,
            "schema_version": schema_version,
            "files_present": files_present,
            "mission_status": mission_status,
            "warnings": warnings,
        }

    def doctor(self) -> OrgHealthSnapshot:
        """Validate repo structure, `.ops/fractalpus.json` (1.0/2.0), and core org files."""
        paths = self._paths()
        warnings: list[str] = []
        details: dict[str, Any] = {}

        repo_exists = self.repo_root.is_dir()
        ops_dir_ok = paths["ops_dir"].is_dir()
        fractalpus_exists = paths["fractalpus_json"].is_file()
        mission_exists = paths["mission_json"].is_file()
        current_exists = paths["current_md"].is_file()
        agents_exists = paths["agents_md"].is_file()

        config_data, config_err = _read_json_safe(paths["fractalpus_json"])
        if config_err:
            warnings.append(config_err)
        elif not fractalpus_exists:
            warnings.append("Missing .ops/fractalpus.json")

        schema_version = _extract_schema_version(config_data)
        schema_valid = False
        if config_data is not None:
            if schema_version in ("1.0", "2.0"):
                schema_valid = True
            else:
                warnings.append(f"Unsupported schema_version: {schema_version}")

        mission_data, mission_err = _read_json_safe(paths["mission_json"])
        if mission_err:
            warnings.append(mission_err)
        elif not mission_exists:
            warnings.append("Missing .ops/MISSION.json")

        if not current_exists:
            warnings.append("Missing .ops/CURRENT.md")
        if not agents_exists:
            warnings.append("Missing AGENTS.md")

        checks = {
            "repo_root_exists": repo_exists,
            "ops_dir_exists": ops_dir_ok,
            "fractalpus_json_exists": fractalpus_exists,
            "fractalpus_json_valid": config_data is not None,
            "schema_supported": schema_valid,
            "mission_json_exists": mission_exists,
            "mission_json_valid": mission_data is not None,
            "current_md_exists": current_exists,
            "agents_md_exists": agents_exists,
        }
        ok = all(checks.values())
        details["checks_passed"] = sum(1 for v in checks.values() if v)
        details["checks_total"] = len(checks)
        if mission_data is not None:
            details["mission_status"] = mission_data.get("status")

        return OrgHealthSnapshot(
            repo_root=str(self.repo_root),
            ok=ok,
            schema_version=schema_version,
            checks=checks,
            warnings=warnings,
            details=details,
        )

    def migrate(
        self,
        *,
        target_schema: str = "2.0",
        dry_run: bool = True,
        rollback: bool = False,
    ) -> MigrationReport:
        """Lazily delegate schema migration or rollback to `scripts/migrations.py`."""
        current_status = self.status()
        from_schema = str(current_status.get("schema_version", "unknown"))
        warnings: list[str] = []

        try:
            mod = load_plugin_script("migrations")
        except ImportError as exc:
            return MigrationReport(
                repo_root=str(self.repo_root),
                ok=False,
                dry_run=dry_run,
                changed=False,
                from_schema=from_schema,
                to_schema=target_schema,
                backup_path=None,
                rolled_back=False,
                warnings=[f"migrations script unavailable: {exc}"],
            )

        if rollback:
            fn = getattr(mod, "rollback_migration", None)
            if not callable(fn):
                return MigrationReport(
                    repo_root=str(self.repo_root),
                    ok=False,
                    dry_run=dry_run,
                    changed=False,
                    from_schema=from_schema,
                    to_schema=target_schema,
                    backup_path=None,
                    rolled_back=False,
                    warnings=["rollback_migration is not available in scripts/migrations.py"],
                )
            sig = inspect.signature(fn).parameters
            kwargs: dict[str, Any] = {}
            if "dry_run" in sig:
                kwargs["dry_run"] = dry_run
            res = fn(self.repo_root, **kwargs)
        else:
            fn = getattr(mod, "migrate_to_v2", None)
            if not callable(fn):
                return MigrationReport(
                    repo_root=str(self.repo_root),
                    ok=False,
                    dry_run=dry_run,
                    changed=False,
                    from_schema=from_schema,
                    to_schema=target_schema,
                    backup_path=None,
                    rolled_back=False,
                    warnings=["migrate_to_v2 is not available in scripts/migrations.py"],
                )
            sig = inspect.signature(fn).parameters
            kwargs = {}
            if "target_schema" in sig:
                kwargs["target_schema"] = target_schema
            if "dry_run" in sig:
                kwargs["dry_run"] = dry_run
            res = fn(self.repo_root, **kwargs)

        if isinstance(res, MigrationReport):
            return res
        if isinstance(res, dict):
            return MigrationReport(
                repo_root=str(res.get("repo_root", self.repo_root)),
                ok=bool(res.get("ok", False)),
                dry_run=bool(res.get("dry_run", dry_run)),
                changed=bool(res.get("changed", False)),
                from_schema=str(res.get("from_schema", from_schema)),
                to_schema=str(res.get("to_schema", target_schema)),
                backup_path=res.get("backup_path"),
                rolled_back=bool(res.get("rolled_back", rollback)),
                warnings=list(res.get("warnings", warnings)),
            )

        return MigrationReport(
            repo_root=str(self.repo_root),
            ok=bool(res),
            dry_run=dry_run,
            changed=False,
            from_schema=from_schema,
            to_schema=target_schema,
            backup_path=None,
            rolled_back=rollback,
            warnings=warnings,
        )

    def onboard(
        self,
        *,
        airgap: bool = False,
        target_schema: str = "2.0",
        dry_run: bool = False,
    ) -> OnboardingReport:
        """Lazily delegate repo onboarding to `scripts/quick_onboard.py`."""
        started = time.perf_counter()
        try:
            mod = load_plugin_script("quick_onboard")
        except ImportError as exc:
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return OnboardingReport(
                repo_root=str(self.repo_root),
                ok=False,
                elapsed_ms=elapsed_ms,
                airgap=airgap,
                schema_version=target_schema,
                created_files=[],
                doctor_ok=False,
                warnings=[f"quick_onboard script unavailable: {exc}"],
            )

        fn = getattr(mod, "quick_onboard_repo", None)
        if not callable(fn):
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            return OnboardingReport(
                repo_root=str(self.repo_root),
                ok=False,
                elapsed_ms=elapsed_ms,
                airgap=airgap,
                schema_version=target_schema,
                created_files=[],
                doctor_ok=False,
                warnings=["quick_onboard_repo is not available in scripts/quick_onboard.py"],
            )

        sig = inspect.signature(fn).parameters
        kwargs: dict[str, Any] = {}
        if "airgap" in sig:
            kwargs["airgap"] = airgap
        if "target_schema" in sig:
            kwargs["target_schema"] = target_schema
        if "dry_run" in sig:
            kwargs["dry_run"] = dry_run
        res = fn(self.repo_root, **kwargs)
        elapsed_ms = (time.perf_counter() - started) * 1000.0

        if isinstance(res, OnboardingReport):
            return res
        if isinstance(res, dict):
            return OnboardingReport(
                repo_root=str(res.get("repo_root", self.repo_root)),
                ok=bool(res.get("ok", False)),
                elapsed_ms=float(res.get("elapsed_ms", elapsed_ms)),
                airgap=bool(res.get("airgap", airgap)),
                schema_version=str(res.get("schema_version", target_schema)),
                created_files=list(res.get("created_files", [])),
                doctor_ok=bool(res.get("doctor_ok", False)),
                warnings=list(res.get("warnings", [])),
            )

        doctor_ok = self.doctor().ok if not dry_run else False
        return OnboardingReport(
            repo_root=str(self.repo_root),
            ok=bool(res),
            elapsed_ms=elapsed_ms,
            airgap=airgap,
            schema_version=target_schema,
            created_files=[],
            doctor_ok=doctor_ok,
            warnings=[],
        )

    def export_api_manifest(self) -> dict[str, Any]:
        """Return the public API manifest for this repository."""
        return {
            "api_version": API_VERSION,
            "symbols": PUBLIC_API_SYMBOLS,
            "repo_root": str(self.repo_root),
        }


def quick_onboard(
    repo_root: str | Path,
    *,
    airgap: bool = False,
    target_schema: str = "2.0",
    dry_run: bool = False,
) -> OnboardingReport:
    """Onboard a repository using `FractalpusOrg.onboard`."""
    return FractalpusOrg(repo_root).onboard(
        airgap=airgap,
        target_schema=target_schema,
        dry_run=dry_run,
    )


def migrate_repo_schema(
    repo_root: str | Path,
    *,
    target_schema: str = "2.0",
    dry_run: bool = True,
    rollback: bool = False,
) -> MigrationReport:
    """Migrate or roll back a repository schema using `FractalpusOrg.migrate`."""
    return FractalpusOrg(repo_root).migrate(
        target_schema=target_schema,
        dry_run=dry_run,
        rollback=rollback,
    )


def status(repo_root: str | Path | None = None) -> dict[str, Any]:
    """Read Fractalpus repository status lazily via `fractalpus.status_reader.read_status`."""
    from .status_reader import read_status

    return read_status(repo_root)


def doctor(repo_root: str | Path | None = None, fix: bool = False) -> dict[str, Any]:
    """Run Fractalpus health diagnostics lazily via `fractalpus.doctor.run_doctor`."""
    from .doctor import run_doctor

    return run_doctor(repo_root, fix=fix)
