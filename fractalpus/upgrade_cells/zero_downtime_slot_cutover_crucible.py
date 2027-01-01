"""Zero-downtime A/B slot-store atomic cutover and interruption-healing crucible.

Pure Python 3.10+ standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.slot_store_integrity_verifier import (
    CURRENT_POINTER_FILENAME,
    CUTOVER_JOURNAL_FILENAME,
    INTEGRITY_ALGORITHM,
    MANIFEST_FILENAME,
    PREVIOUS_POINTER_FILENAME,
    REASON_OK,
    REASON_SLOT_CORRUPTED,
    _atomic_write_json,
    _is_link_or_junction,
    _validate_version,
    quarantine_slot,
    verify_slot,
    write_slot_manifest,
)

CUTOVER_SCHEMA = "fractalpus.slot_cutover.v1"
CRUCIBLE_SCHEMA = "fractalpus.slot_cutover_crucible.v1"

REASON_CUTOVER_OK = "CUTOVER_OK"
REASON_CUTOVER_HEALED = "CUTOVER_HEALED"
REASON_NO_VALID_SLOT = "NO_VALID_SLOT"

_POINTER_TMP_SUFFIX = ".tmp"
_TEMP_PREFIXES = (
    f".{CURRENT_POINTER_FILENAME}.",
    f".{PREVIOUS_POINTER_FILENAME}.",
    f".{CUTOVER_JOURNAL_FILENAME}.",
)


def _utc_now_iso() -> str:
    """Return the current UTC timestamp as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def _canonical_sha384(payload: Any) -> str:
    """Compute a deterministic lowercase SHA-384 hex digest for a JSON payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha384(encoded).hexdigest()


def _atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text to ``path`` via temp file + fsync + ``os.replace``."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=_POINTER_TMP_SUFFIX,
        dir=str(parent),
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


def read_pointer(base_dir: Path, pointer_name: str) -> str | None:
    """Read and validate a slot pointer file, returning None if missing or invalid."""
    pointer_path = Path(base_dir) / pointer_name
    if _is_link_or_junction(pointer_path) or not pointer_path.is_file():
        return None
    try:
        raw = pointer_path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    try:
        return _validate_version(raw)
    except (TypeError, ValueError):
        return None


def write_pointer_atomic(base_dir: Path, pointer_name: str, version: str) -> Path:
    """Validate ``version`` and atomically persist ``pointer_name`` under ``base_dir``."""
    validated = _validate_version(version)
    pointer_path = Path(base_dir) / pointer_name
    _atomic_write_text(pointer_path, validated + "\n")
    return pointer_path


def _find_leftover_tmp_files(base_dir: Path) -> list[Path]:
    """Return sorted leftover atomic-write ``.tmp`` files for pointers/journal."""
    base = Path(base_dir)
    if not base.is_dir():
        return []
    found: list[Path] = []
    for entry in base.iterdir():
        if not entry.is_file() or _is_link_or_junction(entry):
            continue
        name = entry.name
        if name.endswith(_POINTER_TMP_SUFFIX) and any(
            name.startswith(prefix) for prefix in _TEMP_PREFIXES
        ):
            found.append(entry)
    return sorted(found, key=lambda p: p.name)


def _read_journal(base_dir: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read and validate the cutover journal.

    Returns ``(journal_or_none, was_corrupt)``.
    """
    journal_path = Path(base_dir) / CUTOVER_JOURNAL_FILENAME
    if not journal_path.exists() and not _is_link_or_junction(journal_path):
        return None, False
    if _is_link_or_junction(journal_path) or not journal_path.is_file():
        return None, True
    try:
        raw = json.loads(journal_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, True
    if not isinstance(raw, dict) or raw.get("schema") != CUTOVER_SCHEMA:
        return None, True
    return raw, False


@dataclass
class CutoverReceipt:
    """Deterministic SHA-384 receipt for an atomic A/B slot cutover."""

    ok: bool
    from_version: str | None
    to_version: str
    slot_digest: str | None
    reason_code: str
    receipt_sha384: str
    quarantined_to: str | None = None
    detail: str = ""
    journal_path: str | None = None
    executed_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class HealingReport:
    """Deterministic report from ``heal_slot_store`` interruption recovery."""

    ok: bool
    reason_code: str
    active_version: str | None
    previous_version: str | None
    active_digest: str | None
    actions: list[str] = field(default_factory=list)
    removed_tmp_files: list[str] = field(default_factory=list)
    quarantined_slots: list[str] = field(default_factory=list)
    journal_recovered: bool = False
    detail: str = ""
    healed_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class CrucibleScenarioResult:
    """Result of a single scenario inside the slot-cutover crucible."""

    name: str
    ok: bool
    reason_code: str
    detail: str = ""
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SlotCutoverCrucibleReport:
    """Aggregate report with deterministic SHA-384 receipt digest."""

    schema: str
    algorithm: str
    ok: bool
    scenarios: list[CrucibleScenarioResult]
    receipt_sha384: str
    executed_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "algorithm": self.algorithm,
            "ok": self.ok,
            "scenarios": [s.to_dict() for s in self.scenarios],
            "receipt_sha384": self.receipt_sha384,
            "executed_at": self.executed_at,
        }


def _build_cutover_receipt_digest(
    *,
    ok: bool,
    from_version: str | None,
    to_version: str,
    slot_digest: str | None,
    reason_code: str,
    detail: str,
) -> str:
    return _canonical_sha384(
        {
            "schema": CUTOVER_SCHEMA,
            "algorithm": INTEGRITY_ALGORITHM,
            "ok": ok,
            "from_version": from_version,
            "to_version": to_version,
            "slot_digest": slot_digest,
            "reason_code": reason_code,
            "detail": detail,
        }
    )


def _write_journal(
    base_dir: Path,
    *,
    state: str,
    active_version: str | None,
    previous_version: str | None,
    active_digest: str | None,
    last_reason_code: str,
    detail: str = "",
) -> Path:
    journal_path = Path(base_dir) / CUTOVER_JOURNAL_FILENAME
    payload = {
        "schema": CUTOVER_SCHEMA,
        "algorithm": INTEGRITY_ALGORITHM,
        "state": state,
        "active_version": active_version,
        "previous_version": previous_version,
        "active_digest": active_digest,
        "last_reason_code": last_reason_code,
        "detail": detail,
        "updated_at": _utc_now_iso(),
    }
    _atomic_write_json(journal_path, payload)
    return journal_path


def atomic_cutover_slot(
    base_dir: Path,
    candidate_version: str,
    *,
    quarantine_invalid: bool = True,
    require_manifest: bool = True,
) -> CutoverReceipt:
    """Verify ``candidate_version`` and atomically cut over ``current.ptr``.

    Fails closed without touching ``current.ptr`` or ``previous.ptr`` if the
    candidate slot fails SHA-384 manifest verification.
    """
    base = Path(base_dir)
    base.mkdir(parents=True, exist_ok=True)
    validated_candidate = _validate_version(candidate_version)
    from_version = read_pointer(base, CURRENT_POINTER_FILENAME)
    previous_version = read_pointer(base, PREVIOUS_POINTER_FILENAME)

    candidate_path = base / validated_candidate
    verification = verify_slot(
        candidate_path,
        version=validated_candidate,
        require_manifest=require_manifest,
    )
    if not verification.ok:
        quarantined_to: str | None = None
        if quarantine_invalid:
            dest = quarantine_slot(
                base,
                validated_candidate,
                reason=REASON_SLOT_CORRUPTED,
                active_version=from_version,
                rollback_version=previous_version,
                detail=verification.detail,
            )
            if dest is not None:
                quarantined_to = str(dest)
        detail = f"candidate verification failed: {verification.detail}"
        receipt_sha384 = _build_cutover_receipt_digest(
            ok=False,
            from_version=from_version,
            to_version=validated_candidate,
            slot_digest=verification.actual_digest,
            reason_code=REASON_SLOT_CORRUPTED,
            detail=detail,
        )
        return CutoverReceipt(
            ok=False,
            from_version=from_version,
            to_version=validated_candidate,
            slot_digest=verification.actual_digest,
            reason_code=REASON_SLOT_CORRUPTED,
            receipt_sha384=receipt_sha384,
            quarantined_to=quarantined_to,
            detail=detail,
        )

    slot_digest = verification.actual_digest
    journal_path = _write_journal(
        base,
        state="swapping",
        active_version=from_version,
        previous_version=previous_version,
        active_digest=slot_digest,
        last_reason_code=REASON_CUTOVER_OK,
        detail=f"cutover {from_version} -> {validated_candidate}",
    )

    if from_version is not None and from_version != validated_candidate:
        write_pointer_atomic(base, PREVIOUS_POINTER_FILENAME, from_version)
        new_previous = from_version
    else:
        new_previous = previous_version

    write_pointer_atomic(base, CURRENT_POINTER_FILENAME, validated_candidate)

    _write_journal(
        base,
        state="committed",
        active_version=validated_candidate,
        previous_version=new_previous,
        active_digest=slot_digest,
        last_reason_code=REASON_CUTOVER_OK,
        detail=f"committed {from_version} -> {validated_candidate}",
    )

    detail = f"atomic cutover committed: {from_version} -> {validated_candidate}"
    receipt_sha384 = _build_cutover_receipt_digest(
        ok=True,
        from_version=from_version,
        to_version=validated_candidate,
        slot_digest=slot_digest,
        reason_code=REASON_CUTOVER_OK,
        detail=detail,
    )
    return CutoverReceipt(
        ok=True,
        from_version=from_version,
        to_version=validated_candidate,
        slot_digest=slot_digest,
        reason_code=REASON_CUTOVER_OK,
        receipt_sha384=receipt_sha384,
        detail=detail,
        journal_path=str(journal_path),
    )


def heal_slot_store(
    base_dir: Path,
    *,
    quarantine_incomplete: bool = True,
) -> HealingReport:
    """Detect and deterministically heal interrupted slot-store upgrades.

    Recovers from:
    1. Leftover ``.tmp`` pointer/journal files.
    2. Missing or corrupt ``current.ptr`` when ``previous.ptr`` points to a
       SHA-384-verified slot.
    3. Corrupt or half-written ``.cutover_journal.json``.
    4. Unverified/incomplete staging slot left behind by a mid-staging crash.
    """
    base = Path(base_dir)
    actions: list[str] = []
    removed_tmp: list[str] = []
    quarantined_slots: list[str] = []
    journal_recovered = False

    # 1. Remove leftover atomic-write .tmp files.
    for tmp_path in _find_leftover_tmp_files(base):
        try:
            tmp_path.unlink(missing_ok=True)
            removed_tmp.append(tmp_path.name)
            actions.append(f"removed_tmp:{tmp_path.name}")
        except OSError:
            continue

    # 2. Read and validate journal.
    journal, journal_corrupt = _read_journal(base)

    # 3. Validate current.ptr and previous.ptr against SHA-384 manifests.
    current_ver = read_pointer(base, CURRENT_POINTER_FILENAME)
    previous_ver = read_pointer(base, PREVIOUS_POINTER_FILENAME)

    current_res = (
        verify_slot(base / current_ver, version=current_ver, require_manifest=True)
        if current_ver is not None
        else None
    )
    previous_res = (
        verify_slot(base / previous_ver, version=previous_ver, require_manifest=True)
        if previous_ver is not None
        else None
    )

    healed_active: str | None = None
    healed_digest: str | None = None
    healed_previous: str | None = previous_ver

    if current_res is not None and current_res.ok:
        healed_active = current_ver
        healed_digest = current_res.actual_digest
    elif previous_res is not None and previous_res.ok:
        write_pointer_atomic(base, CURRENT_POINTER_FILENAME, previous_ver)
        healed_active = previous_ver
        healed_digest = previous_res.actual_digest
        actions.append(f"restored_current_from_previous:{previous_ver}")
    elif journal is not None:
        j_active = journal.get("active_version")
        if isinstance(j_active, str) and j_active:
            try:
                j_ver = _validate_version(j_active)
            except (TypeError, ValueError):
                j_ver = None
            if j_ver is not None:
                j_res = verify_slot(base / j_ver, version=j_ver, require_manifest=True)
                if j_res.ok:
                    write_pointer_atomic(base, CURRENT_POINTER_FILENAME, j_ver)
                    healed_active = j_ver
                    healed_digest = j_res.actual_digest
                    actions.append(f"restored_current_from_journal:{j_ver}")

    if healed_active is None:
        return HealingReport(
            ok=False,
            reason_code=REASON_NO_VALID_SLOT,
            active_version=None,
            previous_version=healed_previous,
            active_digest=None,
            actions=actions,
            removed_tmp_files=removed_tmp,
            quarantined_slots=quarantined_slots,
            journal_recovered=journal_corrupt,
            detail="no SHA-384-verified slot available for recovery",
        )

    # 4. Quarantine incomplete/unverified non-protected slots if requested.
    if quarantine_incomplete and base.is_dir():
        protected = {v for v in (healed_active, healed_previous) if v is not None}
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            if (
                not entry.is_dir()
                or entry.name.startswith(".")
                or _is_link_or_junction(entry)
                or entry.name in protected
            ):
                continue
            slot_res = verify_slot(entry, version=entry.name, require_manifest=True)
            if not slot_res.ok:
                dest = quarantine_slot(
                    base,
                    entry.name,
                    reason=REASON_SLOT_CORRUPTED,
                    active_version=healed_active,
                    rollback_version=healed_previous,
                    detail=f"healing quarantined incomplete slot: {slot_res.detail}",
                )
                if dest is not None:
                    quarantined_slots.append(entry.name)
                    actions.append(f"quarantined_incomplete:{entry.name}")

    # 5. Rewrite journal if corrupt or stuck in non-committed state.
    if journal_corrupt or (journal is not None and journal.get("state") != "committed"):
        _write_journal(
            base,
            state="committed",
            active_version=healed_active,
            previous_version=healed_previous,
            active_digest=healed_digest,
            last_reason_code=REASON_CUTOVER_HEALED,
            detail="healed interrupted cutover journal",
        )
        journal_recovered = True
        actions.append("recovered_cutover_journal")

    reason_code = REASON_CUTOVER_HEALED if actions else REASON_OK
    return HealingReport(
        ok=True,
        reason_code=reason_code,
        active_version=healed_active,
        previous_version=healed_previous,
        active_digest=healed_digest,
        actions=actions,
        removed_tmp_files=removed_tmp,
        quarantined_slots=quarantined_slots,
        journal_recovered=journal_recovered,
        detail=f"slot store verified at {healed_active}",
    )


def _create_verified_slot(base_dir: Path, version: str, files: dict[str, bytes]) -> str:
    """Create a slot directory with payload files and write its SHA-384 manifest."""
    slot = base_dir / version
    slot.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        target = slot / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    manifest = write_slot_manifest(slot, version=version)
    return str(manifest["slot_digest"])


def run_zero_downtime_slot_cutover_crucible(
    work_dir: Path | None = None,
) -> SlotCutoverCrucibleReport:
    """Run all A/B cutover, crash-healing, and tamper-rejection scenarios."""
    if work_dir is None:
        with tempfile.TemporaryDirectory(prefix="gr3-slot-crucible-") as tmp:
            return run_zero_downtime_slot_cutover_crucible(Path(tmp))

    root = Path(work_dir)
    root.mkdir(parents=True, exist_ok=True)
    scenarios: list[CrucibleScenarioResult] = []

    # Scenario 1: Clean atomic A/B cutover (alpha -> beta)
    s1 = root / "s1_clean_ab"
    v1_digest = _create_verified_slot(s1, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    v2_digest = _create_verified_slot(s1, "slot-beta", {"app.py": b"SLOT = 'beta'\n"})
    r1_init = atomic_cutover_slot(s1, "slot-alpha")
    r1_swap = atomic_cutover_slot(s1, "slot-beta")
    s1_ok = (
        r1_init.ok
        and r1_swap.ok
        and r1_swap.from_version == "slot-alpha"
        and r1_swap.to_version == "slot-beta"
        and r1_swap.slot_digest == v2_digest
        and read_pointer(s1, CURRENT_POINTER_FILENAME) == "slot-beta"
        and read_pointer(s1, PREVIOUS_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="clean_ab_cutover",
            ok=s1_ok,
            reason_code=r1_swap.reason_code,
            detail=r1_swap.detail,
            evidence={
                "v1_digest": v1_digest,
                "v2_digest": v2_digest,
                "receipt_sha384": r1_swap.receipt_sha384,
            },
        )
    )

    # Scenario 2: Mid-staging incomplete slot crash
    s2 = root / "s2_mid_staging"
    _create_verified_slot(s2, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s2, "slot-alpha")
    partial = s2 / "slot-beta"
    partial.mkdir(parents=True, exist_ok=True)
    (partial / "partial.bin").write_bytes(b"half-written")
    h2 = heal_slot_store(s2, quarantine_incomplete=True)
    s2_ok = (
        h2.ok
        and h2.active_version == "slot-alpha"
        and "slot-beta" in h2.quarantined_slots
        and read_pointer(s2, CURRENT_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="heal_mid_staging_write",
            ok=s2_ok,
            reason_code=h2.reason_code,
            detail=h2.detail,
            evidence={"quarantined_slots": h2.quarantined_slots},
        )
    )

    # Scenario 3: Leftover .tmp pointer files
    s3 = root / "s3_leftover_tmp"
    _create_verified_slot(s3, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s3, "slot-alpha")
    leftover = s3 / f".{CURRENT_POINTER_FILENAME}.crash.tmp"
    leftover.write_text("slot-stale\n", encoding="utf-8")
    h3 = heal_slot_store(s3)
    s3_ok = (
        h3.ok
        and h3.active_version == "slot-alpha"
        and leftover.name in h3.removed_tmp_files
        and not leftover.exists()
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="heal_leftover_tmp_files",
            ok=s3_ok,
            reason_code=h3.reason_code,
            detail=h3.detail,
            evidence={"removed_tmp_files": h3.removed_tmp_files},
        )
    )

    # Scenario 4: Corrupt/missing current.ptr with intact previous.ptr
    s4 = root / "s4_corrupt_current_ptr"
    _create_verified_slot(s4, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    _create_verified_slot(s4, "slot-beta", {"app.py": b"SLOT = 'beta'\n"})
    atomic_cutover_slot(s4, "slot-alpha")
    atomic_cutover_slot(s4, "slot-beta")
    (s4 / CURRENT_POINTER_FILENAME).write_text("../escape\n", encoding="utf-8")
    h4 = heal_slot_store(s4)
    s4_ok = (
        h4.ok
        and h4.active_version == "slot-alpha"
        and read_pointer(s4, CURRENT_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="heal_corrupt_current_ptr",
            ok=s4_ok,
            reason_code=h4.reason_code,
            detail=h4.detail,
            evidence={"restored_active": h4.active_version},
        )
    )

    # Scenario 5: Half-written cutover journal
    s5 = root / "s5_corrupt_journal"
    _create_verified_slot(s5, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s5, "slot-alpha")
    (s5 / CUTOVER_JOURNAL_FILENAME).write_text('{"schema": "half-wr', encoding="utf-8")
    h5 = heal_slot_store(s5)
    s5_ok = h5.ok and h5.journal_recovered and h5.active_version == "slot-alpha"
    scenarios.append(
        CrucibleScenarioResult(
            name="heal_corrupt_journal",
            ok=s5_ok,
            reason_code=h5.reason_code,
            detail=h5.detail,
            evidence={"journal_recovered": h5.journal_recovered},
        )
    )

    # Scenario 6: Tampered staging slot rejection (1-bit flip)
    s6 = root / "s6_tamper_bitflip"
    _create_verified_slot(s6, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s6, "slot-alpha")
    _create_verified_slot(s6, "slot-beta", {"app.py": b"SLOT = 'beta'\n"})
    payload_file = s6 / "slot-beta" / "app.py"
    raw = bytearray(payload_file.read_bytes())
    raw[0] ^= 0x01
    payload_file.write_bytes(bytes(raw))
    r6 = atomic_cutover_slot(s6, "slot-beta", quarantine_invalid=True)
    s6_ok = (
        not r6.ok
        and r6.reason_code == REASON_SLOT_CORRUPTED
        and r6.quarantined_to is not None
        and read_pointer(s6, CURRENT_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="reject_tampered_bitflip",
            ok=s6_ok,
            reason_code=r6.reason_code,
            detail=r6.detail,
            evidence={"quarantined_to": r6.quarantined_to},
        )
    )

    # Scenario 7: Missing manifest rejection
    s7 = root / "s7_missing_manifest"
    _create_verified_slot(s7, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s7, "slot-alpha")
    _create_verified_slot(s7, "slot-beta", {"app.py": b"SLOT = 'beta'\n"})
    (s7 / "slot-beta" / MANIFEST_FILENAME).unlink()
    r7 = atomic_cutover_slot(s7, "slot-beta", quarantine_invalid=True)
    s7_ok = (
        not r7.ok
        and r7.reason_code == REASON_SLOT_CORRUPTED
        and read_pointer(s7, CURRENT_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="reject_missing_manifest",
            ok=s7_ok,
            reason_code=r7.reason_code,
            detail=r7.detail,
            evidence={"quarantined_to": r7.quarantined_to},
        )
    )

    # Scenario 8: Unexpected file rejection
    s8 = root / "s8_unexpected_file"
    _create_verified_slot(s8, "slot-alpha", {"app.py": b"SLOT = 'alpha'\n"})
    atomic_cutover_slot(s8, "slot-alpha")
    _create_verified_slot(s8, "slot-beta", {"app.py": b"SLOT = 'beta'\n"})
    (s8 / "slot-beta" / "injected.bin").write_bytes(b"rogue")
    r8 = atomic_cutover_slot(s8, "slot-beta", quarantine_invalid=True)
    s8_ok = (
        not r8.ok
        and r8.reason_code == REASON_SLOT_CORRUPTED
        and read_pointer(s8, CURRENT_POINTER_FILENAME) == "slot-alpha"
    )
    scenarios.append(
        CrucibleScenarioResult(
            name="reject_unexpected_file",
            ok=s8_ok,
            reason_code=r8.reason_code,
            detail=r8.detail,
            evidence={"quarantined_to": r8.quarantined_to},
        )
    )

    all_ok = all(s.ok for s in scenarios)
    digest = _canonical_sha384(
        {
            "schema": CRUCIBLE_SCHEMA,
            "algorithm": INTEGRITY_ALGORITHM,
            "ok": all_ok,
            "scenarios": [
                {"name": s.name, "ok": s.ok, "reason_code": s.reason_code} for s in scenarios
            ],
        }
    )
    return SlotCutoverCrucibleReport(
        schema=CRUCIBLE_SCHEMA,
        algorithm=INTEGRITY_ALGORITHM,
        ok=all_ok,
        scenarios=scenarios,
        receipt_sha384=digest,
    )
