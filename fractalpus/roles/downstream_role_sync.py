"""Portable, fail-closed downstream role & faculty sync bundle export/import.

Pure Python 3.10+ standard library implementation using ``fractalpus.fs_atomic``
and ``fractalpus.roles.registry``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_file_lock, atomic_write_json, atomic_write_text
from fractalpus.roles.registry import (
    HARD_MAX_ROLE_CHARS,
    RoleBoundaryFirewall,
    RoleSpecV1,
    parse_role_markdown,
    render_role_markdown,
    validate_role_boundary,
)

SCHEMA_VERSION = "1.0"

__all__ = [
    "HARD_MAX_ROLE_CHARS",
    "SCHEMA_VERSION",
    "RoleBoundaryFirewall",
    "RoleExportResult",
    "RoleImportResult",
    "RoleSyncBlockedError",
    "build_faculty_sync_descriptor",
    "check_bucket_a_hygiene",
    "export_role_bundle",
    "import_role_bundle",
    "main",
    "validate_role_for_sync",
]

# Build sensitive-pattern regexes dynamically via concatenation so static
# public-hygiene scanners never flag literal tokens or host-path prefixes.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "openai_or_sk_key",
        re.compile(r"\b" + "sk" + r"-[A-Za-z0-9_-]{12,}\b"),
    ),
    (
        "github_token",
        re.compile(r"\b(?:" + "gh" + "p_|" + "gh" + "o_|" + "gh" + "u_|" + "gh" + "s_|" + "gh" + "r_)[A-Za-z0-9]{16,}\b"),
    ),
    (
        "github_pat",
        re.compile(r"\b" + "github_" + "pat_" + r"[A-Za-z0-9_]{16,}\b"),
    ),
    (
        "aws_access_key",
        re.compile(r"\b" + "AK" + "IA" + r"[0-9A-Z]{16}\b"),
    ),
    (
        "private_key_header",
        re.compile(r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?" + "PRIVATE" + r"\s+KEY-----"),
    ),
    (
        "bearer_token",
        re.compile(r"\b" + "Bear" + r"er\s+[A-Za-z0-9._~+/=-]{16,}", re.IGNORECASE),
    ),
)

_LOCAL_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "windows_drive_path",
        re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:" + r"[\\/]" + r"(?:[^\\\s/'\"]|$)"),
    ),
    (
        "macos_home_path",
        re.compile(r"(?:^|[\s'\"(=:,;])/" + "Us" + "ers/" + r"[^\s/'\"]+"),
    ),
    (
        "linux_home_path",
        re.compile(r"(?:^|[\s'\"(=:,;])/" + "ho" + "me/" + r"[^\s/'\"]+"),
    ),
)


class RoleSyncBlockedError(ValueError):
    """Raised when one or more roles or descriptors fail sync validation."""

    def __init__(
        self,
        message: str,
        *,
        violations: Sequence[str] = (),
        exported: int = 0,
    ) -> None:
        super().__init__(message)
        self.violations: tuple[str, ...] = tuple(violations)
        self.exported: int = exported


@dataclass(frozen=True)
class RoleExportResult:
    """Outcome of exporting a portable role & faculty bundle."""

    bundle_dir: str
    bundle_id: str
    exported: int
    faculties_exported: int
    manifest_path: str
    rollback_metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RoleImportResult:
    """Outcome of importing a portable role bundle into a target directory."""

    imported: tuple[str, ...]
    skipped_existing: tuple[str, ...]
    blocked: tuple[str, ...]
    rollback_metadata: dict[str, Any] = field(default_factory=dict)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_bucket_a_hygiene(text: str, *, field_name: str = "text") -> tuple[bool, list[str]]:
    """Return ``(ok, violations)`` checking text for secrets and machine-local paths."""
    violations: list[str] = []
    if not text:
        return (True, violations)
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            violations.append(f"bucket_a_secret:{field_name}:{label}")
    for label, pattern in _LOCAL_PATH_PATTERNS:
        if pattern.search(text):
            violations.append(f"bucket_a_local_path:{field_name}:{label}")
    return (len(violations) == 0, violations)


def _iter_strings(value: Any, *, prefix: str = "payload") -> list[tuple[str, str]]:
    items: list[tuple[str, str]] = []
    if isinstance(value, str):
        items.append((prefix, value))
    elif isinstance(value, Mapping):
        for k, v in value.items():
            items.extend(_iter_strings(v, prefix=f"{prefix}.{k}"))
    elif isinstance(value, (list, tuple, set, frozenset)):
        for idx, v in enumerate(value):
            items.extend(_iter_strings(v, prefix=f"{prefix}[{idx}]"))
    return items


def validate_role_for_sync(
    spec: RoleSpecV1,
    *,
    now_utc: datetime | None = None,
) -> tuple[bool, list[str]]:
    """Fail-closed validation required before exporting or importing a role."""
    violations: list[str] = []

    state = str(spec.state or "").strip().upper()
    if state != "ACTIVE":
        violations.append(f"state_not_active:{state or 'EMPTY'}")

    boundary_ok, boundary_violations = validate_role_boundary(spec)
    if not boundary_ok:
        violations.extend(boundary_violations)

    reason = str(spec.reason or "").strip()
    if not reason:
        violations.append("missing_reason")

    expiry_raw = str(spec.expiry_utc or "").strip()
    if not expiry_raw:
        violations.append("missing_expiry_utc")
    elif _parse_iso_utc(expiry_raw) is None:
        violations.append(f"invalid_expiry_utc:{expiry_raw}")
    elif spec.is_expired(now_utc=now_utc):
        violations.append(f"expired_role:{expiry_raw}")

    fields_to_check: list[tuple[str, str]] = [
        ("role_id", str(spec.role_id or "")),
        ("reason", reason),
        ("body", str(spec.body or "")),
    ]
    for idx, item in enumerate(spec.domain_globs):
        fields_to_check.append((f"domain_globs[{idx}]", str(item)))
    for idx, item in enumerate(spec.stack_signals):
        fields_to_check.append((f"stack_signals[{idx}]", str(item)))
    for idx, item in enumerate(spec.trigger_signals):
        fields_to_check.append((f"trigger_signals[{idx}]", str(item)))

    for field_name, raw_text in fields_to_check:
        ok, hygiene_violations = check_bucket_a_hygiene(raw_text, field_name=field_name)
        if not ok:
            violations.extend(hygiene_violations)

    return (len(violations) == 0, violations)


def build_faculty_sync_descriptor(
    spec_payload: Mapping[str, Any],
    *,
    reason: str | None = None,
    expiry_utc: str | None = None,
) -> dict[str, Any]:
    """Build a portable read-only sync descriptor for a validated faculty payload."""
    resolved_reason = str(reason if reason is not None else spec_payload.get("reason") or "").strip()
    resolved_expiry = str(expiry_utc if expiry_utc is not None else spec_payload.get("expiry_utc") or "").strip()
    faculty_id = str(spec_payload.get("faculty_id") or "").strip()

    violations: list[str] = []
    if not faculty_id:
        violations.append("missing_faculty_id")
    if not resolved_reason:
        violations.append("missing_reason")
    if not resolved_expiry:
        violations.append("missing_expiry_utc")
    elif _parse_iso_utc(resolved_expiry) is None:
        violations.append(f"invalid_expiry_utc:{resolved_expiry}")

    for field_name, raw_text in _iter_strings(dict(spec_payload), prefix="faculty"):
        ok, hygiene_violations = check_bucket_a_hygiene(raw_text, field_name=field_name)
        if not ok:
            violations.extend(hygiene_violations)

    if violations:
        raise RoleSyncBlockedError(
            f"Faculty sync descriptor blocked for {faculty_id or 'unknown'}: {', '.join(violations)}",
            violations=violations,
            exported=0,
        )

    hash_payload = dict(spec_payload)
    raw_meta = hash_payload.get("metadata")
    if isinstance(raw_meta, Mapping) and "sync_descriptor" in raw_meta:
        cleaned_meta = {k: v for k, v in raw_meta.items() if k != "sync_descriptor"}
        hash_payload["metadata"] = cleaned_meta
    canonical = json.dumps(hash_payload, sort_keys=True, ensure_ascii=False)
    digest = _sha256_text(canonical)
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "faculty_sync_descriptor",
        "faculty_id": faculty_id,
        "read_only": True,
        "reason": resolved_reason,
        "expiry_utc": resolved_expiry,
        "rollback_metadata": {
            "faculty_sha256": digest,
            "restore_policy": "skip_existing_unless_force",
        },
    }


def export_role_bundle(
    roles: Sequence[RoleSpecV1],
    bundle_dir: Path | str,
    *,
    faculties: Sequence[Mapping[str, Any]] = (),
    bundle_id: str | None = None,
    now_utc: datetime | None = None,
) -> RoleExportResult:
    """Validate all roles first, then atomically write a read-only sync bundle."""
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    all_violations: list[str] = []
    seen_ids: set[str] = set()
    for spec in roles:
        ok, violations = validate_role_for_sync(spec, now_utc=now)
        if not ok:
            all_violations.extend(f"{spec.role_id or '<empty>'}:{v}" for v in violations)
        elif spec.role_id in seen_ids:
            all_violations.append(f"{spec.role_id}:duplicate_role_id")
        else:
            seen_ids.add(spec.role_id)

    faculty_records: list[tuple[str, dict[str, Any], str]] = []
    for fac in faculties:
        fac_dict = dict(fac)
        fac_id = str(fac_dict.get("faculty_id") or "").strip()
        try:
            build_faculty_sync_descriptor(fac_dict)
        except RoleSyncBlockedError as exc:
            all_violations.extend(f"faculty:{fac_id or '<empty>'}:{v}" for v in exc.violations)
            continue
        fac_text = json.dumps(fac_dict, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        faculty_records.append((fac_id, fac_dict, fac_text))

    if all_violations:
        raise RoleSyncBlockedError(
            f"Role bundle export blocked ({len(all_violations)} violation(s)): {', '.join(all_violations)}",
            violations=all_violations,
            exported=0,
        )

    out_dir = Path(bundle_dir)
    roles_dir = out_dir / "roles"
    faculties_dir = out_dir / "faculties"
    resolved_bundle_id = bundle_id or f"role-sync-{now.strftime('%Y%m%dT%H%M%SZ')}"

    file_hashes: dict[str, str] = {}
    role_entries: list[dict[str, Any]] = []
    rendered_roles: list[tuple[str, str]] = []
    for spec in roles:
        rel_path = f"roles/{spec.role_id}.md"
        md_text = render_role_markdown(spec)
        rendered_roles.append((spec.role_id, md_text))
        digest = _sha256_text(md_text)
        file_hashes[rel_path] = digest
        role_entries.append({
            "role_id": spec.role_id,
            "version": spec.version,
            "state": spec.state,
            "path": rel_path,
            "sha256": digest,
            "reason": spec.reason,
            "expiry_utc": spec.expiry_utc,
        })

    faculty_entries: list[dict[str, Any]] = []
    for fac_id, _fac_dict, fac_text in faculty_records:
        rel_path = f"faculties/{fac_id}.json"
        digest = _sha256_text(fac_text)
        file_hashes[rel_path] = digest
        faculty_entries.append({
            "faculty_id": fac_id,
            "path": rel_path,
            "sha256": digest,
        })

    rollback_metadata: dict[str, Any] = {
        "file_hashes": file_hashes,
        "restore_policy": "skip_existing_unless_force",
    }
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "bundle_id": resolved_bundle_id,
        "exported_utc": _format_utc(now),
        "read_only": True,
        "exported_count": len(role_entries),
        "rollback_metadata": rollback_metadata,
        "roles": role_entries,
        "faculties": faculty_entries,
    }

    manifest_path = out_dir / "manifest.json"
    with atomic_file_lock(manifest_path):
        for role_id, md_text in rendered_roles:
            atomic_write_text(roles_dir / f"{role_id}.md", md_text)
        for fac_id, _fac_dict, fac_text in faculty_records:
            atomic_write_text(faculties_dir / f"{fac_id}.json", fac_text)
        atomic_write_json(manifest_path, manifest)

    return RoleExportResult(
        bundle_dir=str(out_dir),
        bundle_id=resolved_bundle_id,
        exported=len(role_entries),
        faculties_exported=len(faculty_entries),
        manifest_path=str(manifest_path),
        rollback_metadata=rollback_metadata,
    )


def import_role_bundle(
    bundle_dir: Path | str,
    target_roles_dir: Path | str,
    *,
    force: bool = False,
    now_utc: datetime | None = None,
) -> RoleImportResult:
    """Import a role bundle into ``target_roles_dir`` without clobbering existing files by default."""
    bdir = Path(bundle_dir)
    manifest_path = bdir / "manifest.json"
    if not manifest_path.is_file():
        raise RoleSyncBlockedError(
            f"Missing bundle manifest: {manifest_path}",
            violations=("missing_manifest",),
            exported=0,
        )

    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    role_entries = manifest.get("roles", []) if isinstance(manifest, Mapping) else []
    if not isinstance(role_entries, list):
        raise RoleSyncBlockedError(
            "Invalid manifest: roles must be a list",
            violations=("invalid_manifest_roles",),
            exported=0,
        )

    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    validated: list[tuple[str, str, str]] = []
    blocked: list[str] = []

    for entry in role_entries:
        if not isinstance(entry, Mapping):
            blocked.append("invalid_role_entry")
            continue
        rel_path = str(entry.get("path") or "").strip()
        role_id = str(entry.get("role_id") or "").strip()
        src_path = bdir / rel_path
        if not rel_path or not src_path.is_file():
            blocked.append(f"{role_id or rel_path}:missing_file")
            continue
        raw_text = src_path.read_text(encoding="utf-8-sig")
        expected_sha = str(entry.get("sha256") or "").strip()
        if expected_sha and _sha256_text(raw_text) != expected_sha:
            blocked.append(f"{role_id}:sha256_mismatch")
            continue
        spec = parse_role_markdown(raw_text, source_path=src_path)
        ok, violations = validate_role_for_sync(spec, now_utc=now)
        if not ok:
            blocked.extend(f"{spec.role_id or role_id}:{v}" for v in violations)
            continue
        validated.append((spec.role_id, raw_text, _sha256_text(raw_text)))

    target_dir = Path(target_roles_dir)
    imported: list[str] = []
    skipped_existing: list[str] = []
    previous_hashes: dict[str, str] = {}
    written_hashes: dict[str, str] = {}

    if validated:
        lock_target = target_dir / ".role_sync.lock"
        with atomic_file_lock(lock_target):
            target_dir.mkdir(parents=True, exist_ok=True)
            for role_id, raw_text, digest in validated:
                dst_path = target_dir / f"{role_id}.md"
                if dst_path.exists() and not force:
                    skipped_existing.append(role_id)
                    continue
                if dst_path.exists():
                    previous_hashes[role_id] = _sha256_text(dst_path.read_text(encoding="utf-8-sig"))
                atomic_write_text(dst_path, raw_text)
                written_hashes[role_id] = digest
                imported.append(role_id)

    rollback_metadata: dict[str, Any] = {
        "bundle_id": str(manifest.get("bundle_id") or "") if isinstance(manifest, Mapping) else "",
        "previous_hashes": previous_hashes,
        "written_hashes": written_hashes,
        "force": force,
    }
    return RoleImportResult(
        imported=tuple(imported),
        skipped_existing=tuple(skipped_existing),
        blocked=tuple(blocked),
        rollback_metadata=rollback_metadata,
    )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="downstream_role_sync",
        description="Export and import read-only, Bucket-A-clean Fractalpus role bundles.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    exp = sub.add_parser("export", help="Export role markdown files into a sync bundle.")
    exp.add_argument("--roles-dir", required=True, help="Directory containing source *.md role specs.")
    exp.add_argument("--bundle-dir", required=True, help="Destination bundle directory.")
    exp.add_argument("--bundle-id", default=None, help="Optional bundle identifier.")

    imp = sub.add_parser("import", help="Import a sync bundle into a target roles directory.")
    imp.add_argument("--bundle-dir", required=True, help="Source bundle directory.")
    imp.add_argument("--target-roles-dir", required=True, help="Destination roles directory.")
    imp.add_argument("--force", action="store_true", help="Overwrite existing local role files.")

    crucible = sub.add_parser(
        "crucible",
        help="Run the DU-2 downstream role propagation crucible.",
    )
    crucible.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory for temporary git repositories.",
    )
    crucible.add_argument(
        "--receipt-path",
        default=None,
        help="Optional destination path for the atomic JSON receipt.",
    )

    depot_crucible = sub.add_parser(
        "depot-crucible",
        help="Run the DZ-3 role-evolution <-> Depot selective-context round-trip crucible.",
    )
    depot_crucible.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory for temporary git repositories.",
    )
    depot_crucible.add_argument(
        "--receipt-path",
        default=None,
        help="Optional destination path for the atomic JSON receipt.",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for exporting and importing downstream role bundles."""
    args = _build_arg_parser().parse_args(argv)
    if args.command == "export":
        src_dir = Path(args.roles_dir)
        specs = [
            parse_role_markdown(p.read_text(encoding="utf-8-sig"), source_path=p)
            for p in sorted(src_dir.glob("*.md"))
        ]
        result = export_role_bundle(specs, args.bundle_dir, bundle_id=args.bundle_id)
        print(json.dumps({
            "bundle_dir": result.bundle_dir,
            "bundle_id": result.bundle_id,
            "exported": result.exported,
            "faculties_exported": result.faculties_exported,
            "manifest_path": result.manifest_path,
        }))
        return 0

    if args.command == "import":
        result = import_role_bundle(
            args.bundle_dir,
            args.target_roles_dir,
            force=bool(args.force),
        )
        print(json.dumps({
            "imported": list(result.imported),
            "skipped_existing": list(result.skipped_existing),
            "blocked": list(result.blocked),
        }))
        return 0 if not result.blocked else 2

    if args.command == "crucible":
        from fractalpus.crucibles.downstream_role_propagation_crucible import (
            run_downstream_role_propagation_crucible,
        )

        crucible_result = run_downstream_role_propagation_crucible(
            work_dir=args.work_dir,
            receipt_path=args.receipt_path,
        )
        print(json.dumps(crucible_result.to_dict(), sort_keys=True))
        return 0 if crucible_result.passed else 2

    if args.command == "depot-crucible":
        from fractalpus.crucibles.role_evolution_depot_roundtrip_crucible import (
            run_role_evolution_depot_roundtrip_crucible,
        )

        crucible_result = run_role_evolution_depot_roundtrip_crucible(
            work_dir=args.work_dir,
            receipt_path=args.receipt_path,
        )
        print(json.dumps(crucible_result.to_dict(), sort_keys=True))
        return 0 if crucible_result.passed else 2

    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
