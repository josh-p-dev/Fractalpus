"""Zero-config end-user project SmartScripts bootstrap & consent helper.

Integrates ``smartscript_depot`` 0.4.0 (``PackRegistry``, ``Depot``,
``verify_manifest_static``, ``StaticProofCertificateV1``) via
``fractalpus.bridges.ssdepot_v040_adapter`` when available (with direct
``smartscript_depot`` fallback, and sterile stdlib JSON fallback when
``smartscript_depot`` is not installed).
Consolidates the 5 drop-in polyglot stack adapter cells under
``fractalpus/onboarding_cells/adapters/`` (Python, Rust, Node/TS, Go, Blood)
plus Godot (``project.godot``) and generic Git fallback to seed portable,
zero-hardcoded-absolute-path composable ``S0 -> S1 -> S2`` SmartScripts into
``<repo>/.ops/smartscripts/`` and refresh ``capability_index.json``.

Performance contract:
- First run: ``<50ms`` on typical repositories.
- Repeat runs: ``<2ms`` idempotent no-op via ``.bootstrap_marker.json``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    build_repo_file_index,
    detect_polyglot_stacks,
)
from fractalpus.smartscripts.capability_index import (
    SMARTSCRIPT_V2_SCHEMA,
    CapabilityIndex,
    CapabilityIndexError,
)

__all__ = [
    "BOOTSTRAP_MARKER_FILENAME",
    "BOOTSTRAP_SCHEMA_VERSION",
    "DOWNSTREAM_EVOLUTION_CONFIG_FILENAME",
    "READ_ONLY_CONSTITUTION_REFS",
    "build_downstream_evolution_config",
    "build_smartscripts_consent_notice",
    "detect_project_stacks",
    "ensure_project_smartscripts",
    "get_smartscripts_auto_activate_state",
    "is_smartscripts_auto_activate_enabled",
    "record_smartscripts_auto_activate_choice",
]

BOOTSTRAP_SCHEMA_VERSION = "fractalpus.smartscripts.bootstrap.v1"
BOOTSTRAP_MARKER_FILENAME = ".bootstrap_marker.json"
CAPABILITY_INDEX_FILENAME = "capability_index.json"
DOWNSTREAM_EVOLUTION_CONFIG_FILENAME = "constitution_evolution.json"
READ_ONLY_CONSTITUTION_REFS: tuple[str, ...] = (
    "depot://constitution/constitution-review",
    "depot://constitution/constitution-drift",
    "depot://constitution/constitution-amend",
    "depot://constitution/constitution-evolve",
)


def build_downstream_evolution_config() -> dict[str, Any]:
    """Return starter downstream read-only constitution evolution config (kept strictly in ``.ops/``)."""
    return {
        "schema_version": "fractalpus.downstream.constitution_evolution.v1",
        "read_only": True,
        "scope": "local_ops_only",
        "domain_ip_public_leakage_allowed": False,
        "constitution_refs": list(READ_ONLY_CONSTITUTION_REFS),
        "immutable_safety_kernel_protected": True,
    }

# Top-level marker files hashed for <1ms repeat-run fingerprint checks.
_FAST_MARKER_FILES: tuple[str, ...] = (
    "pyproject.toml",
    "setup.py",
    "setup.cfg",
    "requirements.txt",
    "package.json",
    "tsconfig.json",
    "Cargo.toml",
    "go.mod",
    "package.blood",
    "workspace.blood",
    "project.godot",
    "export_presets.cfg",
)

_STACK_VERIFY_COMMANDS: dict[str, tuple[str, list[str], list[str]]] = {
    "python": ("stack-python-verify", ["pytest -q"], ["ruff check ."]),
    "rust": ("stack-rust-verify", ["cargo test --quiet"], ["cargo clippy --all-targets"]),
    "node_ts": ("stack-node-ts-verify", ["npm test"], ["npm run lint"]),
    "go": ("stack-go-verify", ["go test ./..."], ["go vet ./..."]),
    "blood": ("stack-blood-verify", ["blood test"], ["blood check"]),
    "godot": ("stack-godot-verify", ["godot --headless --quit --path ."], []),
    "git": ("stack-git-verify", ["git status --short"], ["git diff --check"]),
}


def _require_repo_root(repo_root: Any) -> Path:
    if not isinstance(repo_root, (str, Path)):
        raise ValueError("repo_root must be a str or Path")  # noqa: TRY004
    if isinstance(repo_root, str) and not repo_root.strip():
        raise ValueError("repo_root must be a non-empty path")
    return Path(repo_root).expanduser().resolve()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load_ssdepot_backend() -> dict[str, Any]:
    """Resolve the smartscript_depot 0.4.0 backend.

    Prefers ``fractalpus.bridges.ssdepot_v040_adapter`` when present, falls back
    to importing ``smartscript_depot`` directly, and returns an unavailable
    descriptor only when ``smartscript_depot`` itself is not installed.
    """
    try:
        from fractalpus.bridges import ssdepot_v040_adapter as _adapter

        is_avail = getattr(_adapter, "is_depot_available", None)
        if callable(is_avail) and is_avail():
            version = getattr(_adapter, "DEPOT_VERSION", None)
            if version is None:
                try:
                    import smartscript_depot as _ssd

                    version = getattr(_ssd, "__version__", None)
                except ImportError:
                    version = None
            return {
                "available": True,
                "mode": "adapter",
                "adapter": _adapter,
                "version": str(version) if version is not None else None,
            }
    except ImportError:
        pass

    try:
        from smartscript_depot import (
            Depot,
            PackRegistry,
            StaticProofCertificateV1,
            VerificationPolicy,
            __version__,
            verify_manifest_static,
        )

        return {
            "available": True,
            "mode": "direct",
            "PackRegistry": PackRegistry,
            "Depot": Depot,
            "verify_manifest_static": verify_manifest_static,
            "VerificationPolicy": VerificationPolicy,
            "StaticProofCertificateV1": StaticProofCertificateV1,
            "version": str(__version__),
        }
    except ImportError:
        return {
            "available": False,
            "mode": "sterile",
            "version": None,
        }


def _compact_proof_certificate(pack_id: str, cert_or_report: Any) -> dict[str, Any] | None:
    """Extract a compact, JSON-serializable certificate summary dict."""
    if cert_or_report is None:
        return None
    if isinstance(cert_or_report, dict):
        return {
            "pack_id": pack_id,
            "schema_version": str(cert_or_report.get("schema_version", "")),
            "verified": cert_or_report.get("verified", False) is True,
            "verdict": str(cert_or_report.get("verdict", "")),
            "certificate_sha256": str(cert_or_report.get("certificate_sha256", "")),
            "manifest_sha256": str(cert_or_report.get("manifest_sha256", "")),
        }
    cert = getattr(cert_or_report, "certificate", cert_or_report)
    if cert is None:
        return None
    if isinstance(cert, dict):
        return _compact_proof_certificate(pack_id, cert)
    return {
        "pack_id": pack_id,
        "schema_version": str(getattr(cert, "schema_version", "")),
        "verified": getattr(cert, "verified", False) is True,
        "verdict": str(getattr(cert, "verdict", "")),
        "certificate_sha256": str(getattr(cert, "certificate_sha256", "")),
        "manifest_sha256": str(getattr(cert, "manifest_sha256", "")),
    }


def _verify_and_register_with_depot(
    store_dir: Path,
    packs: list[dict[str, Any]],
) -> tuple[bool, str | None, list[dict[str, Any]], list[str]]:
    """Verify seeded packs and register *store_dir* with ``smartscript_depot`` 0.4.0.

    Returns ``(calls_ssdepot, depot_version, proof_certificates, depot_discovered_packs)``.
    """
    backend = _load_ssdepot_backend()
    if not backend.get("available"):
        return False, None, [], []

    depot_version: str | None = backend.get("version")
    certificates: list[dict[str, Any]] = []
    discovered_ids: list[str] = []

    if backend["mode"] == "adapter":
        adapter = backend["adapter"]
        registry = adapter.create_pack_registry(include_defaults=False, discover_plugins=False)
        registry.register_root("project", store_dir)
        adapter.create_depot(registry=registry, verify=False, discover_plugins=False)
        for item in registry.list_packs():
            if isinstance(item, dict):
                discovered_ids.append(str(item.get("id") or item.get("uri") or ""))
            else:
                discovered_ids.append(str(getattr(item, "id", item)))
        for pack in packs:
            pack_id = str(pack["capability_id"])
            cert_res = adapter.verify_manifest_certificate(pack)
            compact = _compact_proof_certificate(pack_id, cert_res)
            if compact is not None:
                certificates.append(compact)
    else:
        PackRegistry = backend["PackRegistry"]
        Depot = backend["Depot"]
        verify_manifest_static = backend["verify_manifest_static"]
        VerificationPolicy = backend["VerificationPolicy"]

        registry = PackRegistry(include_defaults=False, discover_plugins=False)
        registry.register_root("project", store_dir)
        Depot(registry=registry, verify=False, discover_plugins=False)
        for item in registry.list_packs():
            if isinstance(item, dict):
                discovered_ids.append(str(item.get("id") or item.get("uri") or ""))
            else:
                discovered_ids.append(str(getattr(item, "id", item)))

        policy = VerificationPolicy(initial_taint=())
        for pack in packs:
            pack_id = str(pack["capability_id"])
            report = verify_manifest_static(pack, policy=policy)
            compact = _compact_proof_certificate(pack_id, report)
            if compact is not None:
                certificates.append(compact)

    return True, depot_version, certificates, discovered_ids


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
            fh.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _safe_load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _compute_fast_repo_fingerprint(repo_root: Path) -> str:
    """Compute a <0.5ms fingerprint of top-level stack markers for repeat-run skipping."""
    parts: list[str] = [BOOTSTRAP_SCHEMA_VERSION]
    for name in _FAST_MARKER_FILES:
        candidate = repo_root / name
        try:
            st = candidate.stat()
            parts.append(f"{name}:{st.st_size}:{int(st.st_mtime_ns)}")
        except OSError:
            continue
    # Include presence of .git directory/file for generic git fallback
    if (repo_root / ".git").exists():
        parts.append(".git:present")
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


def detect_project_stacks(repo_root: Path | str) -> list[PolyglotStackDetection]:
    """Detect repository stacks using all 5 onboarding adapter cells + Godot + Git fallback."""
    root = _require_repo_root(repo_root)
    file_index = build_repo_file_index(root, max_files=2000)
    detections = list(detect_polyglot_stacks(root, index=file_index))
    seen_ids = {d.stack_id.strip().lower() for d in detections}

    # Godot detection (project.godot / export_presets.cfg / .gd / .tscn)
    if "godot" not in seen_ids:
        godot_projects = file_index.find_files_named("project.godot")
        godot_exports = file_index.find_files_named("export_presets.cfg")
        gd_files = file_index.files_with_ext(".gd", limit=3)
        tscn_files = file_index.files_with_ext(".tscn", limit=3)
        evidence = (godot_projects + godot_exports + gd_files + tscn_files)[:5]
        if evidence:
            detections.append(
                PolyglotStackDetection(
                    stack_id="godot",
                    display_name="Godot",
                    confidence=0.96 if godot_projects else 0.80,
                    detected_tools=["godot"],
                    test_commands=["godot --headless --quit --path ."],
                    lint_commands=[],
                    build_commands=["godot --headless --quit --path ."],
                    marker_evidence=evidence,
                    source="project_bootstrap:godot",
                )
            )
            seen_ids.add("godot")

    # Generic Git fallback when no language stack was detected
    if not detections:
        git_evidence = [".git"] if (root / ".git").exists() else []
        detections.append(
            PolyglotStackDetection(
                stack_id="git",
                display_name="Git (Generic)",
                confidence=0.50,
                detected_tools=["git"],
                test_commands=["git status --short"],
                lint_commands=["git diff --check"],
                build_commands=[],
                marker_evidence=git_evidence,
                source="project_bootstrap:git_fallback",
            )
        )

    return detections


def _build_portable_core_packs() -> list[dict[str, Any]]:
    """Return portable, zero-absolute-path core S0 -> S1 -> S2 SmartScript packs."""
    return [
        {
            "schema_version": SMARTSCRIPT_V2_SCHEMA,
            "capability_id": "ship-and-verify",
            "name": "ship-and-verify",
            "intent": "Verify working tree hygiene, run project tests, and prepare a clean ship check",
            "portable": True,
            "gear_chain": ["S0", "S1", "S2"],
            "tags": ["core", "ship", "verify", "portable"],
            "inputs": ["repo_root"],
            "outputs": ["verify_report"],
            "steps": [
                {
                    "id": "s0_git_status",
                    "gear": "S0",
                    "kind": "shell",
                    "command": "git status --short",
                    "description": "Deterministic working tree status check",
                },
                {
                    "id": "s1_diff_hygiene",
                    "gear": "S1",
                    "kind": "shell",
                    "command": "git diff --check",
                    "description": "Check whitespace and patch hygiene",
                },
                {
                    "id": "s2_ship_summary",
                    "gear": "S2",
                    "kind": "compose",
                    "command": "git log -n 3 --oneline",
                    "description": "Summarize recent commits for ship readiness",
                },
            ],
        },
        {
            "schema_version": SMARTSCRIPT_V2_SCHEMA,
            "capability_id": "host-health",
            "name": "host-health",
            "intent": "Check local repository and branch health without external calls",
            "portable": True,
            "gear_chain": ["S0", "S1", "S2"],
            "tags": ["core", "health", "diagnostics", "portable"],
            "inputs": ["repo_root"],
            "outputs": ["health_report"],
            "steps": [
                {
                    "id": "s0_branch_check",
                    "gear": "S0",
                    "kind": "shell",
                    "command": "git rev-parse --abbrev-ref HEAD",
                    "description": "Inspect active git branch",
                },
                {
                    "id": "s1_status_porcelain",
                    "gear": "S1",
                    "kind": "shell",
                    "command": "git status --porcelain",
                    "description": "Inspect dirty file count",
                },
            ],
        },
        {
            "schema_version": SMARTSCRIPT_V2_SCHEMA,
            "capability_id": "shift-handoff",
            "name": "shift-handoff",
            "intent": "Capture concise git branch, diff stat, and recent commit state for shift handoff",
            "portable": True,
            "gear_chain": ["S0", "S1", "S2"],
            "tags": ["core", "handoff", "continuity", "portable"],
            "inputs": ["repo_root"],
            "outputs": ["handoff_summary"],
            "steps": [
                {
                    "id": "s0_diff_stat",
                    "gear": "S0",
                    "kind": "shell",
                    "command": "git diff --stat",
                    "description": "Capture uncommitted diff summary",
                },
                {
                    "id": "s1_recent_commits",
                    "gear": "S1",
                    "kind": "shell",
                    "command": "git log -n 5 --oneline",
                    "description": "Capture recent commit history",
                },
            ],
        },
    ]


def _build_stack_verify_pack(detection: PolyglotStackDetection) -> dict[str, Any]:
    """Build a portable, zero-absolute-path verify/test pack for a detected stack."""
    if not isinstance(detection.stack_id, str) or not detection.stack_id.strip():
        raise ValueError("detection.stack_id must be a non-empty str")
    confidence = detection.confidence
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise ValueError("detection.confidence must be a finite float between 0.0 and 1.0")  # noqa: TRY004
    if not math.isfinite(confidence) or not (0.0 <= confidence <= 1.0):
        raise ValueError("detection.confidence must be a finite float between 0.0 and 1.0")
    sid = detection.stack_id.strip().lower()
    default_id, default_tests, default_lints = _STACK_VERIFY_COMMANDS.get(
        sid,
        (f"stack-{sid}-verify", ["git status --short"], []),
    )
    test_cmds = list(detection.test_commands) or list(default_tests)
    lint_cmds = list(detection.lint_commands) or list(default_lints)

    steps: list[dict[str, Any]] = []
    for idx, cmd in enumerate(lint_cmds[:2], start=1):
        steps.append(
            {
                "id": f"s0_lint_{idx}",
                "gear": "S0",
                "kind": "shell",
                "command": str(cmd),
                "description": f"Run {detection.display_name} lint check",
            }
        )
    for idx, cmd in enumerate(test_cmds[:2], start=1):
        steps.append(
            {
                "id": f"s1_test_{idx}",
                "gear": "S1",
                "kind": "shell",
                "command": str(cmd),
                "description": f"Run {detection.display_name} test suite",
            }
        )
    if not steps:
        steps.append(
            {
                "id": "s0_status",
                "gear": "S0",
                "kind": "shell",
                "command": "git status --short",
                "description": "Fallback repository status check",
            }
        )

    return {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "capability_id": default_id,
        "name": default_id,
        "intent": f"Verify and test {detection.display_name} project changes using portable relative commands",
        "portable": True,
        "stack_id": sid,
        "gear_chain": ["S0", "S1", "S2"],
        "tags": ["stack", sid, "verify", "test", "portable"],
        "inputs": ["repo_root"],
        "outputs": ["verify_report"],
        "steps": steps,
    }


def get_smartscripts_auto_activate_state(repo_root: Path | str) -> bool | None:
    """Return ``True``/``False`` if ``smartscripts.auto_activate`` is explicitly set, else ``None``."""
    root = _require_repo_root(repo_root)
    cfg = _safe_load_json(root / ".ops" / "fractalpus.json")
    section = cfg.get("smartscripts")
    if isinstance(section, dict) and isinstance(section.get("auto_activate"), bool):
        return bool(section["auto_activate"])
    return None


def is_smartscripts_auto_activate_enabled(repo_root: Path | str) -> bool:
    """Return ``True`` only when ``smartscripts.auto_activate`` is explicitly ``True``."""
    return get_smartscripts_auto_activate_state(repo_root) is True


def record_smartscripts_auto_activate_choice(
    repo_root: Path | str,
    enabled: bool,
) -> Path:
    """Persist the user's explicit ``smartscripts.auto_activate`` choice in ``.ops/fractalpus.json``."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be a bool")  # noqa: TRY004
    root = _require_repo_root(repo_root)
    cfg_path = root / ".ops" / "fractalpus.json"
    cfg = _safe_load_json(cfg_path)
    section = cfg.get("smartscripts")
    if not isinstance(section, dict):
        section = {}
    section["auto_activate"] = bool(enabled)
    section["auto_activate_decided_utc"] = _utc_now_iso()
    cfg["smartscripts"] = section
    _atomic_write_json(cfg_path, cfg)
    return cfg_path


def build_smartscripts_consent_notice(repo_root: Path | str) -> str:
    """Return a one-time non-blocking opt-in consent notice when ``smartscripts.auto_activate`` is unset."""
    state = get_smartscripts_auto_activate_state(repo_root)
    if state is not None:
        return ""
    return (
        "[SMARTSCRIPTS_AUTO_ACTIVATE_CONSENT] Portable SmartScripts were seeded in `.ops/smartscripts/`. "
        "Enable automatic SmartScript activation (`smartscripts.auto_activate: true`) in `.ops/fractalpus.json`? "
        "This notice appears once until you choose yes/no."
    )


def ensure_project_smartscripts(
    repo_root: Path | str,
    *,
    force: bool = False,
) -> dict[str, Any]:
    """Ensure portable, stack-matched SmartScripts and ``capability_index.json`` exist for *repo_root*.

    Fast-path: when ``.bootstrap_marker.json`` matches the current repo fingerprint
    and ``capability_index.json`` exists, returns in ``<2ms`` as an idempotent no-op.
    """
    t0 = time.perf_counter()
    if not isinstance(force, bool):
        raise ValueError("force must be a bool")  # noqa: TRY004
    root = _require_repo_root(repo_root)
    store_dir = root / ".ops" / "smartscripts"
    marker_path = store_dir / BOOTSTRAP_MARKER_FILENAME
    index_path = store_dir / CAPABILITY_INDEX_FILENAME

    fingerprint = _compute_fast_repo_fingerprint(root)
    auto_activate = get_smartscripts_auto_activate_state(root)
    consent_notice = (
        ""
        if auto_activate is not None
        else (
            "[SMARTSCRIPTS_AUTO_ACTIVATE_CONSENT] Portable SmartScripts were seeded in `.ops/smartscripts/`. "
            "Enable automatic SmartScript activation (`smartscripts.auto_activate: true`) in `.ops/fractalpus.json`? "
            "This notice appears once until you choose yes/no."
        )
    )

    if not force and marker_path.is_file() and index_path.is_file():
        marker = _safe_load_json(marker_path)
        if marker.get("fingerprint") == fingerprint:
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            return {
                "schema_version": BOOTSTRAP_SCHEMA_VERSION,
                "status": "noop",
                "cached": True,
                "fingerprint": fingerprint,
                "stacks": list(marker.get("stacks") or []),
                "seeded_packs": list(marker.get("seeded_packs") or []),
                "capability_index_path": str(index_path),
                "auto_activate": auto_activate,
                "consent_notice": consent_notice,
                "calls_ssdepot": bool(marker.get("calls_ssdepot", False)),
                "depot_version": marker.get("depot_version"),
                "proof_certificates": list(marker.get("proof_certificates") or []),
                "depot_discovered_packs": list(marker.get("depot_discovered_packs") or []),
                "elapsed_ms": elapsed_ms,
            }

    detections = detect_project_stacks(root)
    packs = _build_portable_core_packs()
    for det in detections:
        packs.append(_build_stack_verify_pack(det))

    store_dir.mkdir(parents=True, exist_ok=True)
    cap_index = CapabilityIndex(index_path)
    if index_path.is_file():
        try:
            cap_index.load()
        except (CapabilityIndexError, OSError, ValueError):
            cap_index = CapabilityIndex(index_path)

    seeded_ids: list[str] = []
    for pack in packs:
        pack_id = str(pack["capability_id"])
        pack_filename = f"{pack_id}.smartscript.json"
        pack_path = store_dir / pack_filename
        _atomic_write_json(pack_path, pack)
        # Store relative artifact_path inside capability_index.json so zero absolute paths leak.
        cap_index.promote(
            pack,
            capability_id=pack_id,
            intent=str(pack.get("intent", "")),
            artifact_path=pack_filename,
            tags=tuple(pack.get("tags") or ()),
            metadata={"portable": True, "stack_id": pack.get("stack_id", "core")},
        )
        seeded_ids.append(pack_id)

    cap_index.save()

    evolution_cfg_path = root / ".ops" / DOWNSTREAM_EVOLUTION_CONFIG_FILENAME
    evolution_cfg = build_downstream_evolution_config()
    if not evolution_cfg_path.is_file() or force:
        _atomic_write_json(evolution_cfg_path, evolution_cfg)

    calls_ssdepot, depot_version, proof_certificates, depot_discovered_packs = (
        _verify_and_register_with_depot(store_dir, packs)
    )

    stack_ids = [d.stack_id for d in detections]
    marker_payload = {
        "schema_version": BOOTSTRAP_SCHEMA_VERSION,
        "fingerprint": fingerprint,
        "stacks": stack_ids,
        "seeded_packs": seeded_ids,
        "constitution_refs": list(READ_ONLY_CONSTITUTION_REFS),
        "evolution_config_path": str(evolution_cfg_path),
        "calls_ssdepot": calls_ssdepot,
        "depot_version": depot_version,
        "proof_certificates": proof_certificates,
        "depot_discovered_packs": depot_discovered_packs,
        "updated_utc": _utc_now_iso(),
    }
    _atomic_write_json(marker_path, marker_payload)

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        "schema_version": BOOTSTRAP_SCHEMA_VERSION,
        "status": "seeded",
        "cached": False,
        "fingerprint": fingerprint,
        "stacks": stack_ids,
        "seeded_packs": seeded_ids,
        "capability_index_path": str(index_path),
        "constitution_refs": list(READ_ONLY_CONSTITUTION_REFS),
        "evolution_config_path": str(evolution_cfg_path),
        "auto_activate": auto_activate,
        "consent_notice": consent_notice,
        "calls_ssdepot": calls_ssdepot,
        "depot_version": depot_version,
        "proof_certificates": proof_certificates,
        "depot_discovered_packs": depot_discovered_packs,
        "elapsed_ms": elapsed_ms,
    }
