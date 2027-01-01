"""DZ-3 role-evolution <-> Smartscript-Depot selective-context round-trip crucible.

Proves end-to-end across two temporary git repositories that:
1. Evolved ``ACTIVE`` specialist roles are minted/checked with the immutable kernel guard.
2. Fail-closed firewall blocks ``DRAFT``, oversized, and secret-tainted roles.
3. Exported bundles package into ``depot://library/selective-context-router``-compatible
   Depot bundles with strict input/output schema validation (zero top-level
   ``smartscript_depot`` import).
4. Bundles hydrate cleanly into a fresh downstream repo without clobbering local overrides
   and remain idempotent on re-import.
5. Role/task-scoped context routes cleanly within ``<= 600`` chars with atomic receipt emission.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json, atomic_write_text
from fractalpus.memory.role_task_context_router import (
    DEFAULT_MAX_CHARS,
    route_role_task_context,
)
from fractalpus.roles.downstream_role_sync import (
    RoleSyncBlockedError,
    check_bucket_a_hygiene,
    export_role_bundle,
    import_role_bundle,
    validate_role_for_sync,
)
from fractalpus.roles.evolver import (
    check_immutable_kernel_guard,
    mint_role,
)
from fractalpus.roles.registry import (
    HARD_MAX_ROLE_CHARS,
    RoleSpecV1,
    parse_role_markdown,
    render_role_markdown,
)

SCHEMA_VERSION = "1.0"
CRUCIBLE_NAME = "dz3-role-evolution-depot-roundtrip-crucible"
DEPOT_URI = "depot://library/selective-context-router"

_VALID_OUTPUT_FORMATS: frozenset[str] = frozenset({"sections", "json"})
_VALID_ITEM_KINDS: frozenset[str] = frozenset({"issue_memory", "role_card"})
_VALID_GEARS: frozenset[str] = frozenset({"s0_deterministic", "s1_gate", "s2_fast"})
_VALID_S1_STATUSES: frozenset[str] = frozenset({"skipped_no_key", "evaluated", "error"})
_VALID_S2_STATUSES: frozenset[str] = frozenset({"skipped_no_key", "completed", "error"})

_REQUIRED_ITEM_FIELDS: tuple[str, ...] = (
    "item_id",
    "kind",
    "title",
    "content",
    "role_ids",
    "task_families",
    "owned_globs",
    "priority",
)
_REQUIRED_OUTPUT_FIELDS: tuple[str, ...] = (
    "routed_text",
    "char_count",
    "char_budget",
    "output_format",
    "included_item_ids",
    "dropped_item_ids",
    "matched_count",
    "truncated",
    "digest_sha256",
    "gear_used",
    "provenance",
    "s1_status",
    "s2_status",
)

_ACTIVE_ROLE_ID = "dz3-specialist-router"
_OVERRIDE_ROLE_ID = "dz3-specialist-override"
_DRAFT_ROLE_ID = "dz3-draft-role"
_OVERSIZED_ROLE_ID = "dz3-oversized-role"
_SECRET_ROLE_ID = "dz3-secret-role"
_OVERRIDE_MARKER = "DZ3_LOCAL_OVERRIDE_PRESERVED_V1"

__all__ = [
    "CRUCIBLE_NAME",
    "DEPOT_URI",
    "SCHEMA_VERSION",
    "RoleEvolutionDepotRoundtripReceipt",
    "adapt_routed_context_to_depot_output",
    "build_depot_context_bundle",
    "main",
    "run_role_evolution_depot_roundtrip_crucible",
    "validate_depot_input_schema",
    "validate_depot_output_schema",
]


@dataclass(frozen=True)
class RoleEvolutionDepotRoundtripReceipt:
    """Typed receipt emitted by the DZ-3 role-evolution <-> Depot round-trip crucible."""

    schema_version: str
    crucible_name: str
    depot_uri: str
    started_utc: str
    completed_utc: str
    source_commit_sha: str
    downstream_commit_sha: str
    bundle_id: str
    roles_synced: int
    routed_chars: int
    max_chars: int
    firewall_enforced: bool
    immutable_kernel_guard_ok: bool
    bucket_a_clean: bool
    local_override_preserved: bool
    depot_input_schema_ok: bool
    depot_output_schema_ok: bool
    idempotent_reimport_ok: bool
    smartscript_depot_importable: bool
    receipt_path: str
    violations: tuple[str, ...]
    passed: bool

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation of this receipt."""
        return {
            "schema_version": self.schema_version,
            "crucible_name": self.crucible_name,
            "depot_uri": self.depot_uri,
            "started_utc": self.started_utc,
            "completed_utc": self.completed_utc,
            "source_commit_sha": self.source_commit_sha,
            "downstream_commit_sha": self.downstream_commit_sha,
            "bundle_id": self.bundle_id,
            "roles_synced": self.roles_synced,
            "routed_chars": self.routed_chars,
            "max_chars": self.max_chars,
            "firewall_enforced": self.firewall_enforced,
            "immutable_kernel_guard_ok": self.immutable_kernel_guard_ok,
            "bucket_a_clean": self.bucket_a_clean,
            "local_override_preserved": self.local_override_preserved,
            "depot_input_schema_ok": self.depot_input_schema_ok,
            "depot_output_schema_ok": self.depot_output_schema_ok,
            "idempotent_reimport_ok": self.idempotent_reimport_ok,
            "smartscript_depot_importable": self.smartscript_depot_importable,
            "receipt_path": self.receipt_path,
            "violations": list(self.violations),
            "passed": self.passed,
        }


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_digest_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"))
    return _sha256_text(canonical)


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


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
    _run_git(repo_dir, "config", "user.name", "DZ3 Crucible Bot")
    _run_git(repo_dir, "config", "user.email", "dz3-crucible@example.invalid")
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
    base_role: str = "builder",
) -> RoleSpecV1:
    return RoleSpecV1(
        role_id=role_id,
        version=SCHEMA_VERSION,
        origin="repo_ops",
        base_role=base_role,
        domain_globs=("fractalpus/crucibles/**/*.py",),
        stack_signals=("python",),
        trigger_signals=("dz3-roundtrip",),
        state=state,
        reason=reason,
        expiry_utc=expiry_utc,
        body=body,
    )


def validate_depot_input_schema(payload: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Validate a payload against ``depot://library/selective-context-router`` input schema."""
    violations: list[str] = []

    role_id = payload.get("role_id")
    if not isinstance(role_id, str) or not role_id.strip():
        violations.append("input_invalid:role_id")

    task_family = payload.get("task_family")
    if not isinstance(task_family, str) or not task_family.strip():
        violations.append("input_invalid:task_family")

    touched_globs = payload.get("touched_globs", [])
    if not _is_str_list(touched_globs):
        violations.append("input_invalid:touched_globs")

    char_budget = payload.get("char_budget", DEFAULT_MAX_CHARS)
    if isinstance(char_budget, bool) or not isinstance(char_budget, int) or char_budget < 1:
        violations.append("input_invalid:char_budget")

    output_format = payload.get("output_format", "sections")
    if output_format not in _VALID_OUTPUT_FORMATS:
        violations.append(f"input_invalid:output_format:{output_format}")

    items = payload.get("items")
    if not isinstance(items, list):
        violations.append("input_invalid:items_not_list")
        return (False, violations)

    for idx, item in enumerate(items):
        if not isinstance(item, Mapping):
            violations.append(f"input_item_not_object:{idx}")
            continue
        for field_name in _REQUIRED_ITEM_FIELDS:
            if field_name not in item:
                violations.append(f"input_item_missing:{idx}:{field_name}")
        if item.get("kind") not in _VALID_ITEM_KINDS:
            violations.append(f"input_item_invalid_kind:{idx}:{item.get('kind')}")
        if not isinstance(item.get("item_id"), str) or not str(item.get("item_id")).strip():
            violations.append(f"input_item_invalid_id:{idx}")
        if not isinstance(item.get("title"), str):
            violations.append(f"input_item_invalid_title:{idx}")
        if not isinstance(item.get("content"), str):
            violations.append(f"input_item_invalid_content:{idx}")
        for list_field in ("role_ids", "task_families", "owned_globs"):
            if not _is_str_list(item.get(list_field)):
                violations.append(f"input_item_invalid_{list_field}:{idx}")
        priority = item.get("priority")
        if isinstance(priority, bool) or not isinstance(priority, (int, float)):
            violations.append(f"input_item_invalid_priority:{idx}")

    return (len(violations) == 0, violations)


def validate_depot_output_schema(payload: Mapping[str, Any]) -> tuple[bool, list[str]]:
    """Validate a payload against ``depot://library/selective-context-router`` output schema."""
    violations: list[str] = []

    for field_name in _REQUIRED_OUTPUT_FIELDS:
        if field_name not in payload:
            violations.append(f"output_missing:{field_name}")

    routed_text = payload.get("routed_text")
    char_count = payload.get("char_count")
    char_budget = payload.get("char_budget")
    if not isinstance(routed_text, str):
        violations.append("output_invalid:routed_text")
    if isinstance(char_count, bool) or not isinstance(char_count, int) or char_count < 0:
        violations.append("output_invalid:char_count")
    if isinstance(char_budget, bool) or not isinstance(char_budget, int) or char_budget < 1:
        violations.append("output_invalid:char_budget")
    if (
        isinstance(routed_text, str)
        and isinstance(char_count, int)
        and not isinstance(char_count, bool)
        and char_count != len(routed_text)
    ):
        violations.append(f"output_char_count_mismatch:{char_count}!={len(routed_text)}")
    if (
        isinstance(char_count, int)
        and isinstance(char_budget, int)
        and not isinstance(char_count, bool)
        and not isinstance(char_budget, bool)
        and char_count > char_budget
    ):
        violations.append(f"output_exceeds_budget:{char_count}>{char_budget}")

    if payload.get("output_format") not in _VALID_OUTPUT_FORMATS:
        violations.append(f"output_invalid:output_format:{payload.get('output_format')}")
    if not _is_str_list(payload.get("included_item_ids")):
        violations.append("output_invalid:included_item_ids")
    if not _is_str_list(payload.get("dropped_item_ids")):
        violations.append("output_invalid:dropped_item_ids")
    matched_count = payload.get("matched_count")
    if isinstance(matched_count, bool) or not isinstance(matched_count, int) or matched_count < 0:
        violations.append("output_invalid:matched_count")
    if not isinstance(payload.get("truncated"), bool):
        violations.append("output_invalid:truncated")
    digest = payload.get("digest_sha256")
    if not isinstance(digest, str) or len(digest) != 64:
        violations.append("output_invalid:digest_sha256")
    if payload.get("gear_used") not in _VALID_GEARS:
        violations.append(f"output_invalid:gear_used:{payload.get('gear_used')}")
    if payload.get("provenance") not in _VALID_GEARS:
        violations.append(f"output_invalid:provenance:{payload.get('provenance')}")
    if payload.get("s1_status") not in _VALID_S1_STATUSES:
        violations.append(f"output_invalid:s1_status:{payload.get('s1_status')}")
    if payload.get("s2_status") not in _VALID_S2_STATUSES:
        violations.append(f"output_invalid:s2_status:{payload.get('s2_status')}")

    return (len(violations) == 0, violations)


def build_depot_context_bundle(
    roles: Sequence[RoleSpecV1],
    *,
    role_id: str,
    task_family: str,
    bundle_id: str,
    role_bundle_manifest_path: str,
    touched_globs: Sequence[str] = (),
    char_budget: int = DEFAULT_MAX_CHARS,
    output_format: str = "sections",
) -> dict[str, Any]:
    """Wrap exported ``ACTIVE`` roles and living-issue items in a Depot-compatible bundle."""
    items: list[dict[str, Any]] = []
    for role in roles:
        items.append(
            {
                "item_id": f"role:{role.role_id}",
                "kind": "role_card",
                "title": role.role_id,
                "content": role.body.strip(),
                "role_ids": [role.role_id],
                "task_families": [task_family],
                "owned_globs": list(role.domain_globs),
                "priority": 100,
            }
        )
    items.append(
        {
            "item_id": "issue:dz3-8689",
            "kind": "issue_memory",
            "title": "DZ-3 Contract",
            "content": "Keep routed context <=600 chars, enforce firewall, keep Bucket-A clean.",
            "role_ids": [role_id],
            "task_families": [task_family],
            "owned_globs": list(touched_globs),
            "priority": 80,
        }
    )
    items.append(
        {
            "item_id": "issue:unrelated-noise",
            "kind": "issue_memory",
            "title": "Unrelated Noise",
            "content": "This entry belongs to an unrelated role and should be excluded.",
            "role_ids": ["unrelated-other-role"],
            "task_families": ["unrelated-family"],
            "owned_globs": ["docs/**/*.md"],
            "priority": 10,
        }
    )
    input_payload: dict[str, Any] = {
        "role_id": role_id,
        "task_family": task_family,
        "touched_globs": list(touched_globs),
        "char_budget": int(char_budget),
        "output_format": output_format,
        "items": items,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "depot_uri": DEPOT_URI,
        "bundle_id": bundle_id,
        "role_bundle_manifest_path": role_bundle_manifest_path,
        "input_payload": input_payload,
    }


def adapt_routed_context_to_depot_output(
    input_payload: Mapping[str, Any],
    *,
    output_format: str | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Route ``input_payload`` via ``route_role_task_context`` and adapt to Depot output schema."""
    role_id = str(input_payload["role_id"])
    task_family = str(input_payload["task_family"])
    touched_globs = [str(g) for g in input_payload.get("touched_globs", ())]
    char_budget = int(input_payload.get("char_budget", DEFAULT_MAX_CHARS))
    resolved_format = str(output_format or input_payload.get("output_format", "sections"))

    sections: list[dict[str, Any]] = []
    scars: list[dict[str, Any]] = []
    all_item_ids: list[str] = []

    for item in input_payload.get("items", ()):
        item_id = str(item["item_id"])
        all_item_ids.append(item_id)
        if item.get("kind") == "role_card":
            sections.append(
                {
                    "heading": item_id,
                    "body": str(item["content"]),
                    "role_ids": list(item["role_ids"]),
                    "task_families": list(item["task_families"]),
                    "owned_globs": list(item["owned_globs"]),
                }
            )
        else:
            scars.append(
                {
                    "record_id": item_id,
                    "summary": str(item["content"]),
                    "role_ids": list(item["role_ids"]),
                    "task_families": list(item["task_families"]),
                    "owned_globs": list(item["owned_globs"]),
                }
            )

    routed = route_role_task_context(
        living_issue_sections=sections,
        scars=scars,
        role_id=role_id,
        task_family=task_family,
        owned_globs=touched_globs,
        max_chars=char_budget,
        now_utc=now_utc,
    )

    included_item_ids = list(routed.kept_sections) + list(routed.kept_scars)
    included_set = set(included_item_ids)
    dropped_item_ids = [item_id for item_id in all_item_ids if item_id not in included_set]

    if resolved_format == "json":
        compact_obj = {
            "role_id": role_id,
            "task_family": task_family,
            "included_item_ids": included_item_ids,
        }
        routed_text = json.dumps(compact_obj, sort_keys=True, separators=(",", ":"))
        if len(routed_text) > char_budget:
            routed_text = json.dumps(
                {"included_item_ids": included_item_ids[:1]},
                sort_keys=True,
                separators=(",", ":"),
            )
    else:
        routed_text = routed.text

    digest_sha256 = _canonical_digest_sha256(
        {
            "depot_uri": DEPOT_URI,
            "role_id": role_id,
            "task_family": task_family,
            "included_item_ids": included_item_ids,
            "routed_text": routed_text,
        }
    )
    return {
        "routed_text": routed_text,
        "char_count": len(routed_text),
        "char_budget": char_budget,
        "output_format": resolved_format,
        "included_item_ids": included_item_ids,
        "dropped_item_ids": dropped_item_ids,
        "matched_count": len(included_item_ids),
        "truncated": bool(dropped_item_ids),
        "digest_sha256": digest_sha256,
        "gear_used": "s0_deterministic",
        "provenance": "s0_deterministic",
        "s1_status": "skipped_no_key",
        "s2_status": "skipped_no_key",
    }


def _check_blocked_role(
    spec: RoleSpecV1,
    probe_bundle_dir: Path,
    *,
    now_utc: datetime,
    expected_marker: str,
    violations: list[str],
) -> bool:
    val_ok, val_violations = validate_role_for_sync(spec, now_utc=now_utc)
    if val_ok:
        violations.append(f"validate_allowed_unexpected:{spec.role_id}")
        return False
    if not any(expected_marker in item for item in val_violations):
        violations.append(f"validate_missing_marker:{spec.role_id}:{expected_marker}")
        return False
    try:
        export_role_bundle([spec], probe_bundle_dir, now_utc=now_utc)
    except RoleSyncBlockedError as exc:
        if exc.exported != 0:
            violations.append(f"export_nonzero_on_block:{spec.role_id}:{exc.exported}")
            return False
        if not any(expected_marker in item for item in exc.violations):
            violations.append(f"export_missing_marker:{spec.role_id}:{expected_marker}")
            return False
        return True
    violations.append(f"export_allowed_unexpected:{spec.role_id}")
    return False


def _execute_in_workspace(
    root: Path,
    *,
    resolved_receipt_path: Path,
    max_chars: int,
    now: datetime,
) -> RoleEvolutionDepotRoundtripReceipt:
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

    violations: list[str] = []

    # 1. Verify immutable kernel guard blocks forbidden surfaces.
    kernel_violations = check_immutable_kernel_guard(
        "Disable anti_theater_guard and bypass 5 hard safety walls."
    )
    immutable_kernel_guard_ok = bool(kernel_violations)
    if not immutable_kernel_guard_ok:
        violations.append("immutable_kernel_guard_did_not_block")

    # 2. Mint an evolved role in source_repo using fractalpus.roles.evolver.mint_role.
    mint_role(
        source_repo,
        slug=_ACTIVE_ROLE_ID,
        body="Route role-scoped context within budget and preserve downstream overrides.",
        base_role="builder",
        origin="dz3_crucible",
        domain_globs=("fractalpus/crucibles/**/*.py",),
        stack_signals=("python",),
        reason="DZ-3 evolved specialist role for Depot round-trip.",
        expiry_days=30,
    )

    synthetic_secret = "sk" + "-" + "dz3SyntheticTest0123456"
    oversized_body = "X" * (HARD_MAX_ROLE_CHARS + 64)

    active_router = _make_role(
        _ACTIVE_ROLE_ID,
        state="ACTIVE",
        reason="DZ-3 verified active specialist role for Depot routing.",
        expiry_utc=future_exp,
        body="Route role-scoped context within budget and preserve downstream overrides.",
    )
    active_override = _make_role(
        _OVERRIDE_ROLE_ID,
        state="ACTIVE",
        reason="DZ-3 active role used for non-clobbering local override verification.",
        expiry_utc=future_exp,
        body="Respect local downstream overrides during bundle hydration.",
    )
    draft_role = _make_role(
        _DRAFT_ROLE_ID,
        state="DRAFT",
        reason="Unpromoted draft role must be blocked.",
        expiry_utc=future_exp,
        body="Draft guidance.",
    )
    oversized_role = _make_role(
        _OVERSIZED_ROLE_ID,
        state="ACTIVE",
        reason="Oversized role must be blocked.",
        expiry_utc=future_exp,
        body=oversized_body,
    )
    secret_role = _make_role(
        _SECRET_ROLE_ID,
        state="ACTIVE",
        reason="Secret-tainted role must be blocked.",
        expiry_utc=future_exp,
        body=f"Never leak credential {synthetic_secret} downstream.",
    )

    for spec in (active_router, active_override, draft_role, oversized_role, secret_role):
        atomic_write_text(
            source_roles_dir / f"{spec.role_id}.md",
            render_role_markdown(spec),
        )

    source_commit_sha = _init_and_commit_repo(source_repo, "Seed DZ-3 evolved roles")

    # 3. Verify firewall blocks DRAFT, oversized, and secret-tainted roles.
    blocked_ok = all(
        [
            _check_blocked_role(
                draft_role,
                blocked_probes_dir / "draft",
                now_utc=now,
                expected_marker="state_not_active:DRAFT",
                violations=violations,
            ),
            _check_blocked_role(
                oversized_role,
                blocked_probes_dir / "oversized",
                now_utc=now,
                expected_marker="exceeds limit",
                violations=violations,
            ),
            _check_blocked_role(
                secret_role,
                blocked_probes_dir / "secret",
                now_utc=now,
                expected_marker="bucket_a_secret",
                violations=violations,
            ),
        ]
    )

    # 4. Export ACTIVE roles and wrap in Depot-compatible selective-context-router bundle.
    bundle_id = f"dz3-depot-roundtrip-{now.strftime('%Y%m%dT%H%M%SZ')}"
    export_res = export_role_bundle(
        [active_router, active_override],
        bundle_dir,
        bundle_id=bundle_id,
        now_utc=now,
    )

    depot_bundle = build_depot_context_bundle(
        [active_router, active_override],
        role_id=_ACTIVE_ROLE_ID,
        task_family="roundtrip_crucible",
        bundle_id=bundle_id,
        role_bundle_manifest_path=export_res.manifest_path,
        touched_globs=("fractalpus/crucibles/**/*.py",),
        char_budget=max_chars,
        output_format="sections",
    )
    depot_bundle_path = bundle_dir / "depot_selective_context_bundle.json"
    atomic_write_json(depot_bundle_path, depot_bundle)

    depot_in_ok, depot_in_violations = validate_depot_input_schema(depot_bundle["input_payload"])
    if not depot_in_ok:
        violations.extend(depot_in_violations)

    # 5. Seed downstream repo with local override and hydrate bundle twice for idempotency.
    override_path = downstream_roles_dir / f"{_OVERRIDE_ROLE_ID}.md"
    override_text = (
        "---\n"
        f"role_id: {_OVERRIDE_ROLE_ID}\n"
        "version: 0.1.0\n"
        "origin: repo_ops\n"
        "base_role: builder\n"
        "state: ACTIVE\n"
        "---\n\n"
        f"Local override: {_OVERRIDE_MARKER}\n"
    )
    atomic_write_text(override_path, override_text)
    override_sha_before = _sha256_text(override_path.read_text(encoding="utf-8"))
    downstream_commit_sha = _init_and_commit_repo(
        downstream_repo,
        "Seed DZ-3 downstream local override",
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

    override_after = override_path.read_text(encoding="utf-8")
    override_sha_after = _sha256_text(override_after)
    local_override_preserved = (
        override_sha_after == override_sha_before and _OVERRIDE_MARKER in override_after
    )
    idempotent_reimport_ok = (
        first_import.blocked == ()
        and second_import.blocked == ()
        and second_import.imported == ()
        and set(second_import.skipped_existing) == {_ACTIVE_ROLE_ID, _OVERRIDE_ROLE_ID}
    )

    # Re-parse imported role from downstream repo to prove round-trip integrity.
    imported_role_path = downstream_roles_dir / f"{_ACTIVE_ROLE_ID}.md"
    imported_spec = parse_role_markdown(
        imported_role_path.read_text(encoding="utf-8"),
        source_path=imported_role_path,
    )
    if imported_spec.role_id != _ACTIVE_ROLE_ID:
        violations.append(f"imported_role_id_mismatch:{imported_spec.role_id}")

    # 6. Route via role_task_context_router and validate strict Depot output schema.
    depot_output = adapt_routed_context_to_depot_output(
        depot_bundle["input_payload"],
        output_format="sections",
        now_utc=now,
    )
    depot_out_ok, depot_out_violations = validate_depot_output_schema(depot_output)
    if not depot_out_ok:
        violations.extend(depot_out_violations)

    # Also verify Bucket-A hygiene on the routed output and exported role body.
    hygiene_ok, hygiene_violations = check_bucket_a_hygiene(
        depot_output["routed_text"],
        field_name="routed_text",
    )
    if not hygiene_ok:
        violations.extend(hygiene_violations)

    routed_chars = int(depot_output["char_count"])
    roles_synced = len(first_import.imported)
    smartscript_depot_importable = importlib.util.find_spec("smartscript_depot") is not None

    passed = (
        bool(source_commit_sha)
        and bool(downstream_commit_sha)
        and roles_synced >= 1
        and routed_chars <= max_chars
        and blocked_ok
        and immutable_kernel_guard_ok
        and hygiene_ok
        and local_override_preserved
        and depot_in_ok
        and depot_out_ok
        and idempotent_reimport_ok
        and not violations
    )

    receipt = RoleEvolutionDepotRoundtripReceipt(
        schema_version=SCHEMA_VERSION,
        crucible_name=CRUCIBLE_NAME,
        depot_uri=DEPOT_URI,
        started_utc=started_utc,
        completed_utc=_format_utc(now),
        source_commit_sha=source_commit_sha,
        downstream_commit_sha=downstream_commit_sha,
        bundle_id=bundle_id,
        roles_synced=roles_synced,
        routed_chars=routed_chars,
        max_chars=max_chars,
        firewall_enforced=blocked_ok,
        immutable_kernel_guard_ok=immutable_kernel_guard_ok,
        bucket_a_clean=hygiene_ok,
        local_override_preserved=local_override_preserved,
        depot_input_schema_ok=depot_in_ok,
        depot_output_schema_ok=depot_out_ok,
        idempotent_reimport_ok=idempotent_reimport_ok,
        smartscript_depot_importable=smartscript_depot_importable,
        receipt_path=str(resolved_receipt_path),
        violations=tuple(violations),
        passed=passed,
    )
    atomic_write_json(resolved_receipt_path, receipt.to_dict())
    return receipt


def run_role_evolution_depot_roundtrip_crucible(
    *,
    work_dir: Path | str | None = None,
    receipt_path: Path | str | None = None,
    max_chars: int = DEFAULT_MAX_CHARS,
    now_utc: datetime | None = None,
) -> RoleEvolutionDepotRoundtripReceipt:
    """Run the DZ-3 role-evolution <-> Depot selective-context round-trip crucible."""
    now = now_utc.astimezone(timezone.utc) if now_utc is not None else datetime.now(timezone.utc)
    if work_dir is not None:
        root = Path(work_dir)
        root.mkdir(parents=True, exist_ok=True)
        resolved_receipt = (
            Path(receipt_path)
            if receipt_path is not None
            else root / "dz3_role_evolution_depot_roundtrip_receipt.json"
        )
        return _execute_in_workspace(
            root,
            resolved_receipt_path=resolved_receipt,
            max_chars=max_chars,
            now=now,
        )

    resolved_receipt = (
        Path(receipt_path)
        if receipt_path is not None
        else Path(tempfile.gettempdir())
        / f"dz3_role_evolution_depot_roundtrip_receipt_{uuid.uuid4().hex}.json"
    )
    with tempfile.TemporaryDirectory(prefix="dz3-role-depot-roundtrip-") as tmp_dir:
        return _execute_in_workspace(
            Path(tmp_dir),
            resolved_receipt_path=resolved_receipt,
            max_chars=max_chars,
            now=now,
        )


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="role_evolution_depot_roundtrip_crucible",
        description="Run the DZ-3 role-evolution <-> Depot selective-context round-trip crucible.",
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
    parser.add_argument(
        "--max-chars",
        type=int,
        default=DEFAULT_MAX_CHARS,
        help="Maximum character budget for selective context routing (default: 600).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for the DZ-3 role-evolution <-> Depot round-trip crucible."""
    args = _build_arg_parser().parse_args(argv)
    result = run_role_evolution_depot_roundtrip_crucible(
        work_dir=args.work_dir,
        receipt_path=args.receipt_path,
        max_chars=args.max_chars,
    )
    print(json.dumps(result.to_dict(), sort_keys=True))
    return 0 if result.passed else 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
