"""Checksummed, tamper-evident cross-harness Mission Handoff packets.

Pure Python 3.10+ stdlib. Composes `MissionHandoffPacket` from
`fractalpus.sovereign.harness_adapter` with canonical SHA-256 verification and
cross-harness semantic equivalence checks.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.sovereign.harness_adapter import (
    MissionHandoffPacket,
    _load_mission_handoff,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _canonical_json_bytes(payload: Mapping[str, Any]) -> bytes:
    filtered = {k: v for k, v in payload.items() if k != "sha256"}
    serialized = json.dumps(
        filtered,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return serialized.encode("utf-8")


def compute_handoff_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest over sorted-key JSON excluding `sha256`."""
    return hashlib.sha256(_canonical_json_bytes(payload)).hexdigest()


@dataclass(frozen=True, slots=True)
class ChecksummedMissionHandoff:
    """Tamper-evident mission handoff packet shared across executive substrates."""

    created_at_utc: str
    source_substrate: str
    target_substrate: str
    mission: MissionHandoffPacket
    schema_version: str = "1.0"
    active_epic: int | None = None
    active_issue: int | None = None
    branch: str = ""
    owned_globs: tuple[str, ...] = ()
    context_digest: str = ""
    metadata: Mapping[str, Any] = field(default_factory=dict)
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "created_at_utc": self.created_at_utc,
            "source_substrate": self.source_substrate,
            "target_substrate": self.target_substrate,
            "mission": self.mission.to_dict(),
            "active_epic": self.active_epic,
            "active_issue": self.active_issue,
            "branch": self.branch,
            "owned_globs": list(self.owned_globs),
            "context_digest": self.context_digest,
            "metadata": dict(self.metadata),
            "sha256": self.sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ChecksummedMissionHandoff:
        raw_mission = data.get("mission")
        if not isinstance(raw_mission, Mapping):
            raise TypeError("ChecksummedMissionHandoff requires a 'mission' mapping")
        raw_rev = raw_mission.get("revision")
        revision = (
            int(raw_rev)
            if isinstance(raw_rev, int) and not isinstance(raw_rev, bool)
            else None
        )
        mission = MissionHandoffPacket(
            harness_id=str(raw_mission.get("harness_id") or ""),
            repo_root=str(raw_mission.get("repo_root") or ""),
            mission_path=str(raw_mission.get("mission_path") or ""),
            mission_exists=bool(raw_mission.get("mission_exists", False)),
            project=str(raw_mission.get("project") or ""),
            revision=revision,
            goal_mode=bool(raw_mission.get("goal_mode", False)),
            stop_condition=str(raw_mission.get("stop_condition") or ""),
            current_md_path=str(raw_mission.get("current_md_path") or ""),
        )
        raw_globs = data.get("owned_globs") or ()
        owned_globs = tuple(str(g) for g in raw_globs)
        raw_meta = data.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
        raw_epic = data.get("active_epic")
        active_epic = (
            int(raw_epic)
            if isinstance(raw_epic, int) and not isinstance(raw_epic, bool)
            else None
        )
        raw_issue = data.get("active_issue")
        active_issue = (
            int(raw_issue)
            if isinstance(raw_issue, int) and not isinstance(raw_issue, bool)
            else None
        )
        return cls(
            schema_version=str(data.get("schema_version") or "1.0"),
            created_at_utc=str(data.get("created_at_utc") or ""),
            source_substrate=str(data.get("source_substrate") or ""),
            target_substrate=str(data.get("target_substrate") or ""),
            mission=mission,
            active_epic=active_epic,
            active_issue=active_issue,
            branch=str(data.get("branch") or ""),
            owned_globs=owned_globs,
            context_digest=str(data.get("context_digest") or ""),
            metadata=meta,
            sha256=str(data.get("sha256") or ""),
        )


def build_checksummed_handoff(
    repo_root: Path,
    *,
    source_substrate: str,
    target_substrate: str,
    active_epic: int | None = None,
    active_issue: int | None = None,
    branch: str = "",
    owned_globs: Sequence[str] = (),
    context_digest: str = "",
    metadata: Mapping[str, Any] | None = None,
    mission_path: Path | None = None,
) -> ChecksummedMissionHandoff:
    """Build and SHA-256 seal a cross-harness mission handoff packet."""
    mission = _load_mission_handoff(
        harness_id=target_substrate,
        repo_root=Path(repo_root),
        mission_path=mission_path,
    )
    unsigned = ChecksummedMissionHandoff(
        schema_version="1.0",
        created_at_utc=_utc_now_iso(),
        source_substrate=source_substrate,
        target_substrate=target_substrate,
        mission=mission,
        active_epic=active_epic,
        active_issue=active_issue,
        branch=branch,
        owned_globs=tuple(str(g) for g in owned_globs),
        context_digest=context_digest,
        metadata=dict(metadata) if metadata is not None else {},
        sha256="",
    )
    digest = compute_handoff_sha256(unsigned.to_dict())
    return ChecksummedMissionHandoff(
        schema_version=unsigned.schema_version,
        created_at_utc=unsigned.created_at_utc,
        source_substrate=unsigned.source_substrate,
        target_substrate=unsigned.target_substrate,
        mission=unsigned.mission,
        active_epic=unsigned.active_epic,
        active_issue=unsigned.active_issue,
        branch=unsigned.branch,
        owned_globs=unsigned.owned_globs,
        context_digest=unsigned.context_digest,
        metadata=unsigned.metadata,
        sha256=digest,
    )


def verify_handoff_checksum(packet: ChecksummedMissionHandoff) -> tuple[bool, str]:
    """Verify the canonical SHA-256 digest of a handoff packet."""
    if not packet.sha256:
        return False, "missing sha256 checksum"
    expected = compute_handoff_sha256(packet.to_dict())
    if packet.sha256 != expected:
        return (
            False,
            f"sha256 mismatch: expected {expected}, got {packet.sha256}",
        )
    return True, "ok"


def write_handoff_packet(packet: ChecksummedMissionHandoff, path: Path) -> Path:
    """Write a checksummed handoff packet to disk as canonical JSON."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(packet.to_dict(), indent=2, sort_keys=True, ensure_ascii=True) + "\n",
        encoding="utf-8",
    )
    return target


def validate_mission_status_contract(
    mission_data: Mapping[str, Any] | None,
    *,
    expected_scope_repo: str | None = None,
) -> tuple[bool, str]:
    """Fail-closed validation of a mission status contract.

    Requires:
      - ``status == "active"``
      - ``superseded_by is None``
      - matching ``scope_repo`` when ``expected_scope_repo`` is provided
    """
    if not isinstance(mission_data, Mapping):
        return False, "mission contract missing or not a JSON object"
    status = str(mission_data.get("status") or "").strip().lower()
    if status != "active":
        return False, f"mission status is {status!r}; expected 'active'"
    superseded_by = mission_data.get("superseded_by")
    if superseded_by is not None:
        return (
            False,
            f"mission is superseded by {superseded_by!r}; expected superseded_by to be null",
        )
    if expected_scope_repo is not None:
        actual_repo = str(mission_data.get("scope_repo") or "").strip()
        expected_repo = expected_scope_repo.strip()
        if not actual_repo:
            return (
                False,
                f"mission missing scope_repo; expected {expected_repo!r}",
            )
        if actual_repo.lower() != expected_repo.lower():
            return (
                False,
                f"mission scope_repo mismatch: got {actual_repo!r}, expected {expected_repo!r}",
            )
    return True, "ok"


def read_and_verify_handoff(
    path: Path,
    *,
    expected_scope_repo: str | None = None,
    require_active_mission: bool = False,
) -> tuple[ChecksummedMissionHandoff, bool, str]:
    """Read a handoff packet from disk, verify its checksum, and optionally enforce mission contract."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise TypeError(f"Handoff file {path} must contain a JSON object")
    packet = ChecksummedMissionHandoff.from_dict(raw)
    ok, reason = verify_handoff_checksum(packet)
    if not ok:
        return packet, False, reason
    if require_active_mission or expected_scope_repo is not None:
        contract: Mapping[str, Any] | None = None
        embedded = packet.metadata.get("mission_contract")
        if isinstance(embedded, Mapping):
            contract = embedded
        elif packet.mission.mission_path:
            mission_file = Path(packet.mission.mission_path)
            if mission_file.is_file():
                try:
                    loaded = json.loads(mission_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError) as exc:
                    return packet, False, f"failed to read mission contract: {exc}"
                if isinstance(loaded, Mapping):
                    contract = loaded
        contract_ok, contract_reason = validate_mission_status_contract(
            contract,
            expected_scope_repo=expected_scope_repo,
        )
        if not contract_ok:
            return packet, False, contract_reason
    return packet, True, "ok"


def check_cross_harness_equivalence(
    packet_a: ChecksummedMissionHandoff,
    packet_b: ChecksummedMissionHandoff,
) -> tuple[bool, list[str]]:
    """Verify two handoff packets carry identical mission semantics across harnesses.

    Ignores substrate-specific labels (`source_substrate`, `target_substrate`,
    `mission.harness_id`), timestamps (`created_at_utc`), and packet `sha256`.
    """
    diffs: list[str] = []
    comparisons: tuple[tuple[str, Any, Any], ...] = (
        ("schema_version", packet_a.schema_version, packet_b.schema_version),
        ("mission.repo_root", packet_a.mission.repo_root, packet_b.mission.repo_root),
        ("mission.mission_path", packet_a.mission.mission_path, packet_b.mission.mission_path),
        ("mission.mission_exists", packet_a.mission.mission_exists, packet_b.mission.mission_exists),
        ("mission.project", packet_a.mission.project, packet_b.mission.project),
        ("mission.revision", packet_a.mission.revision, packet_b.mission.revision),
        ("mission.goal_mode", packet_a.mission.goal_mode, packet_b.mission.goal_mode),
        ("mission.stop_condition", packet_a.mission.stop_condition, packet_b.mission.stop_condition),
        ("mission.current_md_path", packet_a.mission.current_md_path, packet_b.mission.current_md_path),
        ("active_epic", packet_a.active_epic, packet_b.active_epic),
        ("active_issue", packet_a.active_issue, packet_b.active_issue),
        ("branch", packet_a.branch, packet_b.branch),
        ("owned_globs", packet_a.owned_globs, packet_b.owned_globs),
        ("context_digest", packet_a.context_digest, packet_b.context_digest),
    )
    for field_name, val_a, val_b in comparisons:
        if val_a != val_b:
            diffs.append(f"{field_name}: {val_a!r} != {val_b!r}")
    return len(diffs) == 0, diffs


__all__ = [
    "ChecksummedMissionHandoff",
    "build_checksummed_handoff",
    "check_cross_harness_equivalence",
    "compute_handoff_sha256",
    "read_and_verify_handoff",
    "validate_mission_status_contract",
    "verify_handoff_checksum",
    "write_handoff_packet",
]
