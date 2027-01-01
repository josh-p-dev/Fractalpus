"""DU-2 downstream role propagation crucible using real temporary git repositories.

Verifies live export of ``ACTIVE`` evolved specialist roles from a Fractalpus
source repository, fail-closed firewall blocking of ``DRAFT``, oversized, and
secret-tainted roles, and non-clobbering idempotent import into a clean
downstream repository with local sentinel preservation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.roles.downstream_role_sync import (
    RoleSyncBlockedError,
    export_role_bundle,
    import_role_bundle,
    validate_role_for_sync,
)
from fractalpus.roles.registry import (
    HARD_MAX_ROLE_CHARS,
    RoleSpecV1,
    parse_role_markdown,
    render_role_markdown,
)

SCHEMA_VERSION = "1.0"
CRUCIBLE_NAME = "du2-downstream-role-propagation-crucible"

_SENTINEL_ROLE_ID = "du2-specialist-sentinel"
_NEW_ROLE_ID = "du2-specialist-new"
_DRAFT_ROLE_ID = "du2-draft-role"
_OVERSIZED_ROLE_ID = "du2-oversized-role"
_SECRET_ROLE_ID = "du2-secret-role"
_SENTINEL_MARKER = "DU2_LOCAL_SENTINEL_PRESERVED_MARKER_V1"

__all__ = [
    "CRUCIBLE_NAME",
    "SCHEMA_VERSION",
    "CrucibleResult",
    "DownstreamRolePropagationReceipt",
    "main",
    "run_downstream_role_propagation_crucible",
]


@dataclass(frozen=True)
class DownstreamRolePropagationReceipt:
    """Typed receipt emitted by the DU-2 downstream role propagation crucible."""

    schema_version: str
    crucible_name: str
    started_utc: str
    completed_utc: str
    source_commit_sha: str
    downstream_commit_sha: str
    bundle_id: str
    active_exported: int
    faculties_exported: int
    active_imported: int
    skipped_existing_count: int
    draft_blocked: int
    tainted_blocked: int
    oversized_blocked: int
    secret_tainted_blocked: int
    local_sentinel_preserved: bool
    sentinel_role_id: str
    sentinel_sha256_before: str
    sentinel_sha256_after: str
    idempotent_reimport_ok: bool
    imported_role_ids: tuple[str, ...]
    skipped_existing_ids: tuple[str, ...]
    violations: tuple[str, ...]
    receipt_path: str
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this receipt."""
        return {
            "schema_version": self.schema_version,
            "crucible_name": self.crucible_name,
            "started_utc": self.started_utc,
            "completed_utc": self.completed_utc,
            "source_commit_sha": self.source_commit_sha,
            "downstream_commit_sha": self.downstream_commit_sha,
            "bundle_id": self.bundle_id,
            "active_exported": self.active_exported,
            "faculties_exported": self.faculties_exported,
            "active_imported": self.active_imported,
            "skipped_existing_count": self.skipped_existing_count,
            "draft_blocked": self.draft_blocked,
            "tainted_blocked": self.tainted_blocked,
            "oversized_blocked": self.oversized_blocked,
            "secret_tainted_blocked": self.secret_tainted_blocked,
            "local_sentinel_preserved": self.local_sentinel_preserved,
            "sentinel_role_id": self.sentinel_role_id,
            "sentinel_sha256_before": self.sentinel_sha256_before,
            "sentinel_sha256_after": self.sentinel_sha256_after,
            "idempotent_reimport_ok": self.idempotent_reimport_ok,
            "imported_role_ids": list(self.imported_role_ids),
            "skipped_existing_ids": list(self.skipped_existing_ids),
            "violations": list(self.violations),
            "receipt_path": self.receipt_path,
            "passed": self.passed,
        }


CrucibleResult = DownstreamRolePropagationReceipt


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _run_git(repo_dir: Path, *args: str) -> str:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("git executable not found on PATH")
    proc = subprocess.run(
        [git_bin, *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_and_commit_repo(repo_dir: Path, message: str) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run_git(repo_dir, "init")
    _run_git(repo_dir, "config", "user.name", "DU2 Crucible Bot")
    _run_git(repo_dir, "config", "user.email", "du2-crucible@example.invalid")
    _run_git(repo_dir, "add", "-A")
    _run_git(repo_dir, "commit", "-m", message)
    return _run_git(repo_dir, "rev-parse", "HEAD")


def _make_role(
    role_id: str,
    *,
    state: str,
    reason: str,
    expiry_utc: str,
    body: str,
    base_role: str = "reviewer",
) -> RoleSpecV1:
    return RoleSpecV1(
        role_id=role_id,
        version=SCHEMA_VERSION,
        origin="repo_ops",
        base_role=base_role,
        domain_globs=("src/**/*.py",),
        stack_signals=("python",),
        trigger_signals=("du2-sync",),
        state=state,
        reason=reason,
        expiry_utc=expiry_utc,
        body=body,
    )


def _check_blocked_role(
    spec: RoleSpecV1,
    probe_bundle_dir: Path,
    *,
    now_utc: datetime,
    expected_marker: str,
    violations: list[str],
) -> bool:
    """Verify both validate_role_for_sync and export_role_bundle block ``spec``."""
    val_ok, val_violations = validate_role_for_sync(spec, now_utc=now_utc)
    if val_ok:
        violations.append(f"validate_allowed_unexpected:{spec.role_id}")
        return False

    val_matched = any(expected_marker in item for item in val_violations)
    if not val_matched:
        violations.append(f"validate_missing_marker:{spec.role_id}:{expected_marker}")
        return False

    try:
        export_role_bundle([spec], probe_bundle_dir, now_utc=now_utc)
    except RoleSyncBlockedError as exc:
        if exc.exported != 0:
            violations.append(f"export_nonzero_on_block:{spec.role_id}:{exc.exported}")
            return False
        exp_matched = any(expected_marker in item for item in exc.violations)
        if not exp_matched:
            violations.append(f"export_missing_marker:{spec.role_id}:{expected_marker}")
            return False
        violations.extend(exc.violations)
        return True

    violations.append(f"export_allowed_unexpected:{spec.role_id}")
    return False


def _execute_in_workspace(
    root: Path,
    *,
    resolved_receipt_path: Path,
    now: datetime,
) -> DownstreamRolePropagationReceipt:
    started_utc = _format_utc(now)
    future_exp = _format_utc(now + timedelta(days=30))
    source_repo = root / "source_repo"
    source_roles_dir = source_repo / ".ops" / "roles"
    downstream_repo = root / "downstream_repo"
    downstream_roles_dir = downstream_repo / ".ops" / "roles"
    bundle_dir = root / "bundle"
    blocked_probes_dir = root / "blocked_probes"

    source_roles_dir.mkdir(parents=True, exist_ok=True)
    downstream_roles_dir.mkdir(parents=True, exist_ok=True)

    # Synthetic secret built strictly via concatenation (zero literal secrets).
    synthetic_secret = "sk" + "-" + "abcDEF1234567890"
    oversized_body = "B" * (HARD_MAX_ROLE_CHARS + 120)

    active_new = _make_role(
        _NEW_ROLE_ID,
        state="ACTIVE",
        reason="DU-2 verified active specialist role for clean propagation.",
        expiry_utc=future_exp,
        body="Inspect diffs thoroughly and confirm focused tests pass before approval.",
    )
    active_sentinel = _make_role(
        _SENTINEL_ROLE_ID,
        state="ACTIVE",
        reason="DU-2 verified active specialist role used for sentinel collision check.",
        expiry_utc=future_exp,
        body="Audit boundary contracts and keep downstream local overrides intact.",
    )
    draft_role = _make_role(
        _DRAFT_ROLE_ID,
        state="DRAFT",
        reason="Unpromoted draft role must never export downstream.",
        expiry_utc=future_exp,
        body="Draft guidance pending evaluation.",
    )
    oversized_role = _make_role(
        _OVERSIZED_ROLE_ID,
        state="ACTIVE",
        reason="Oversized role exceeding HARD_MAX_ROLE_CHARS must be blocked.",
        expiry_utc=future_exp,
        body=oversized_body,
    )
    secret_role = _make_role(
        _SECRET_ROLE_ID,
        state="ACTIVE",
        reason="Secret-tainted role must be blocked by Bucket-A hygiene.",
        expiry_utc=future_exp,
        body=f"Never export credential {synthetic_secret} in a role spec.",
    )

    valid_faculty: dict[str, Any] = {
        "faculty_id": "du2-faculty-propagation",
        "domain": "verification",
        "reason": "Validated DU-2 faculty descriptor for read-only downstream sync.",
        "expiry_utc": future_exp,
        "summary": "Check git provenance and idempotent role imports.",
    }

    for spec in (active_new, active_sentinel, draft_role, oversized_role, secret_role):
        (source_roles_dir / f"{spec.role_id}.md").write_text(
            render_role_markdown(spec),
            encoding="utf-8",
        )

    source_commit_sha = _init_and_commit_repo(source_repo, "Seed DU-2 source roles")

    # Round-trip parse from the committed source repository.
    loaded_active_new = parse_role_markdown(
        (source_roles_dir / f"{_NEW_ROLE_ID}.md").read_text(encoding="utf-8"),
        source_path=source_roles_dir / f"{_NEW_ROLE_ID}.md",
    )
    loaded_active_sentinel = parse_role_markdown(
        (source_roles_dir / f"{_SENTINEL_ROLE_ID}.md").read_text(encoding="utf-8"),
        source_path=source_roles_dir / f"{_SENTINEL_ROLE_ID}.md",
    )
    loaded_draft = parse_role_markdown(
        (source_roles_dir / f"{_DRAFT_ROLE_ID}.md").read_text(encoding="utf-8"),
        source_path=source_roles_dir / f"{_DRAFT_ROLE_ID}.md",
    )
    loaded_oversized = parse_role_markdown(
        (source_roles_dir / f"{_OVERSIZED_ROLE_ID}.md").read_text(encoding="utf-8"),
        source_path=source_roles_dir / f"{_OVERSIZED_ROLE_ID}.md",
    )
    loaded_secret = parse_role_markdown(
        (source_roles_dir / f"{_SECRET_ROLE_ID}.md").read_text(encoding="utf-8"),
        source_path=source_roles_dir / f"{_SECRET_ROLE_ID}.md",
    )

    violations: list[str] = []
    draft_blocked = 0
    oversized_blocked = 0
    secret_tainted_blocked = 0
    tainted_blocked = 0

    if _check_blocked_role(
        loaded_draft,
        blocked_probes_dir / "draft",
        now_utc=now,
        expected_marker="state_not_active:DRAFT",
        violations=violations,
    ):
        draft_blocked += 1

    if _check_blocked_role(
        loaded_oversized,
        blocked_probes_dir / "oversized",
        now_utc=now,
        expected_marker="exceeds limit",
        violations=violations,
    ):
        oversized_blocked += 1
        tainted_blocked += 1

    if _check_blocked_role(
        loaded_secret,
        blocked_probes_dir / "secret",
        now_utc=now,
        expected_marker="bucket_a_secret",
        violations=violations,
    ):
        secret_tainted_blocked += 1
        tainted_blocked += 1

    bundle_id = f"du2-role-sync-{now.strftime('%Y%m%dT%H%M%SZ')}"
    export_res = export_role_bundle(
        [loaded_active_new, loaded_active_sentinel],
        bundle_dir,
        faculties=[valid_faculty],
        bundle_id=bundle_id,
        now_utc=now,
    )

    # Seed downstream repo with a local sentinel override for _SENTINEL_ROLE_ID.
    sentinel_path = downstream_roles_dir / f"{_SENTINEL_ROLE_ID}.md"
    sentinel_text = (
        "---\n"
        f"role_id: {_SENTINEL_ROLE_ID}\n"
        "version: 0.1.0\n"
        "origin: repo_ops\n"
        "base_role: reviewer\n"
        "state: ACTIVE\n"
        "---\n\n"
        f"Local downstream override: {_SENTINEL_MARKER}\n"
    )
    sentinel_path.write_text(sentinel_text, encoding="utf-8")
    sentinel_sha256_before = _sha256_text(sentinel_path.read_text(encoding="utf-8"))
    downstream_commit_sha = _init_and_commit_repo(
        downstream_repo,
        "Seed DU-2 downstream local sentinel role",
    )

    first_import = import_role_bundle(
        bundle_dir,
        downstream_roles_dir,
        force=False,
        now_utc=now,
    )
    second_import = import_role_bundle(
        bundle_dir,
        downstream_roles_dir,
        force=False,
        now_utc=now,
    )

    sentinel_after_text = sentinel_path.read_text(encoding="utf-8")
    sentinel_sha256_after = _sha256_text(sentinel_after_text)
    local_sentinel_preserved = (
        sentinel_sha256_after == sentinel_sha256_before
        and _SENTINEL_MARKER in sentinel_after_text
    )

    idempotent_reimport_ok = (
        first_import.blocked == ()
        and second_import.blocked == ()
        and second_import.imported == ()
        and set(second_import.skipped_existing) == {_NEW_ROLE_ID, _SENTINEL_ROLE_ID}
    )

    passed = (
        bool(source_commit_sha)
        and bool(downstream_commit_sha)
        and export_res.exported == 2
        and export_res.faculties_exported == 1
        and draft_blocked == 1
        and oversized_blocked == 1
        and secret_tainted_blocked == 1
        and tainted_blocked == 2
        and first_import.imported == (_NEW_ROLE_ID,)
        and first_import.skipped_existing == (_SENTINEL_ROLE_ID,)
        and first_import.blocked == ()
        and local_sentinel_preserved
        and idempotent_reimport_ok
    )

    completed_utc = _format_utc(now)
    receipt = DownstreamRolePropagationReceipt(
        schema_version=SCHEMA_VERSION,
        crucible_name=CRUCIBLE_NAME,
        started_utc=started_utc,
        completed_utc=completed_utc,
        source_commit_sha=source_commit_sha,
        downstream_commit_sha=downstream_commit_sha,
        bundle_id=export_res.bundle_id,
        active_exported=export_res.exported,
        faculties_exported=export_res.faculties_exported,
        active_imported=len(first_import.imported),
        skipped_existing_count=len(first_import.skipped_existing),
        draft_blocked=draft_blocked,
        tainted_blocked=tainted_blocked,
        oversized_blocked=oversized_blocked,
        secret_tainted_blocked=secret_tainted_blocked,
        local_sentinel_preserved=local_sentinel_preserved,
        sentinel_role_id=_SENTINEL_ROLE_ID,
        sentinel_sha256_before=sentinel_sha256_before,
        sentinel_sha256_after=sentinel_sha256_after,
        idempotent_reimport_ok=idempotent_reimport_ok,
        imported_role_ids=first_import.imported,
        skipped_existing_ids=first_import.skipped_existing,
        violations=tuple(violations),
        receipt_path=str(resolved_receipt_path),
        passed=passed,
    )
    atomic_write_json(resolved_receipt_path, receipt.to_dict())
    return receipt


def run_downstream_role_propagation_crucible(
    *,
    work_dir: Path | str | None = None,
    receipt_path: Path | str | None = None,
    now_utc: datetime | None = None,
) -> DownstreamRolePropagationReceipt:
    """Run the DU-2 downstream role propagation crucible and emit an atomic receipt."""
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    if work_dir is not None:
        root = Path(work_dir)
        root.mkdir(parents=True, exist_ok=True)
        resolved_receipt = (
            Path(receipt_path)
            if receipt_path is not None
            else root / "du2_downstream_role_propagation_receipt.json"
        )
        return _execute_in_workspace(root, resolved_receipt_path=resolved_receipt, now=now)

    resolved_receipt = (
        Path(receipt_path)
        if receipt_path is not None
        else Path(tempfile.gettempdir())
        / f"du2_downstream_role_propagation_receipt_{uuid.uuid4().hex}.json"
    )
    with tempfile.TemporaryDirectory(prefix="du2-role-propagation-") as tmp_dir:
        return _execute_in_workspace(
            Path(tmp_dir),
            resolved_receipt_path=resolved_receipt,
            now=now,
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="downstream_role_propagation_crucible",
        description="Run the DU-2 downstream role propagation crucible.",
    )
    parser.add_argument(
        "--work-dir",
        default=None,
        help="Optional working directory to preserve temporary git repositories and bundle.",
    )
    parser.add_argument(
        "--receipt-path",
        default=None,
        help="Optional destination path for the atomic JSON crucible receipt.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the DU-2 downstream role propagation crucible."""
    args = _build_arg_parser().parse_args(argv)
    result = run_downstream_role_propagation_crucible(
        work_dir=args.work_dir,
        receipt_path=args.receipt_path,
    )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.passed else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
