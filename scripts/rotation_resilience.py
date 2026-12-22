"""Durable, idempotent rotation phase journal and validation helpers."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator

if os.name == "nt":
    import msvcrt
else:
    import fcntl

SCHEMA_VERSION = "1.0"
ROTATION_PHASES = (
    "handoff_written",
    "successor_booted",
    "ack_recorded",
    "descendants_adopted",
    "smoke_verified",
    "retire_allowed",
)
REQUIRED_HANDOFF_FIELDS = (
    "old_cid",
    "new_cid",
    "phase",
    "handoff_digest",
    "adopted_descendants",
)
DEFAULT_MAX_ACK_AGE_SECONDS = 300.0
_MAX_FUTURE_SKEW_SECONDS = 60.0
_PHASE_INDEX: dict[str, int] = {phase: idx for idx, phase in enumerate(ROTATION_PHASES)}


class RotationError(ValueError):
    """Raised when a rotation handoff, ACK, smoke check, or transition is invalid."""


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_ack_timestamp(ack: dict[str, Any]) -> tuple[float | None, str | None]:
    """Return (epoch_seconds, error_message) from recorded_epoch or ack_utc."""
    if "recorded_epoch" in ack and ack["recorded_epoch"] is not None:
        raw_epoch = ack["recorded_epoch"]
        if isinstance(raw_epoch, bool) or not isinstance(raw_epoch, (int, float)):
            return None, "ack.recorded_epoch must be a number"
        return float(raw_epoch), None

    raw_utc = ack.get("ack_utc")
    if _is_non_empty_str(raw_utc):
        text = str(raw_utc).strip()
        if text.endswith("Z"):
            text = f"{text[:-1]}+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None, "ack.ack_utc must be valid ISO-8601"
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp(), None

    return None, "ack must include recorded_epoch or ISO-8601 ack_utc"


def _is_passing_smoke(entry: Any) -> bool:
    if entry is True:
        return True
    if isinstance(entry, dict):
        if entry.get("ok") is True:
            return True
        if entry.get("status") == "passed":
            return True
    return False


def compute_handoff_digest(payload: dict[str, Any]) -> str:
    """Compute a deterministic SHA-256 hex digest of immutable handoff fields."""
    canonical = {
        k: v for k, v in payload.items() if k not in ("handoff_digest", "phase")
    }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON to path via temp file, fsync, and os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(data, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json(path: Path) -> dict[str, Any]:
    """Read a JSON object from path, raising RotationError on failure."""
    target = Path(path)
    if not target.is_file():
        raise RotationError(f"JSON file not found: {target}")
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise RotationError(f"Unable to read JSON file {target}: {exc}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RotationError(f"Invalid JSON in {target}: {exc}") from exc
    if not isinstance(data, dict):
        raise RotationError(f"Expected JSON object in {target}")
    return data


def validate_handoff_payload(payload: Any) -> list[str]:
    """Validate a handoff payload dictionary and return a list of errors."""
    if not isinstance(payload, dict) or not payload:
        return ["handoff payload must be a non-empty dict"]

    errors: list[str] = []
    for field in ("old_cid", "new_cid", "phase", "handoff_digest"):
        if not _is_non_empty_str(payload.get(field)):
            errors.append(f"handoff.{field} must be a non-empty string")

    phase = payload.get("phase")
    if _is_non_empty_str(phase) and phase not in _PHASE_INDEX:
        errors.append(
            f"handoff.phase {phase!r} is invalid; expected one of {ROTATION_PHASES}"
        )

    adopted = payload.get("adopted_descendants")
    if not isinstance(adopted, list):
        errors.append("handoff.adopted_descendants must be a list of non-empty strings")
    else:
        for idx, cid in enumerate(adopted):
            if not _is_non_empty_str(cid):
                errors.append(
                    f"handoff.adopted_descendants[{idx}] must be a non-empty string"
                )

    if not errors:
        expected_digest = compute_handoff_digest(payload)
        if payload.get("handoff_digest") != expected_digest:
            errors.append(
                "handoff.handoff_digest does not match canonical handoff contents"
            )

    return errors


def validate_successor_ack(
    handoff: dict[str, Any],
    ack: Any,
    *,
    max_age_seconds: float = DEFAULT_MAX_ACK_AGE_SECONDS,
    now_utc: float | None = None,
) -> list[str]:
    """Validate successor ACK identity, digest, staleness, and clock skew."""
    if not isinstance(ack, dict):
        return ["ack must be a dict"]

    errors: list[str] = []
    if ack.get("handoff_digest") != handoff.get("handoff_digest"):
        errors.append("ack.handoff_digest does not match handoff.handoff_digest")

    if ack.get("new_cid") != handoff.get("new_cid"):
        errors.append("ack.new_cid does not match handoff.new_cid")

    if "old_cid" in ack and ack.get("old_cid") != handoff.get("old_cid"):
        errors.append("ack.old_cid does not match handoff.old_cid")

    ts, ts_error = _parse_ack_timestamp(ack)
    if ts_error is not None or ts is None:
        errors.append(ts_error or "ack timestamp missing")
        return errors

    now = time.time() if now_utc is None else float(now_utc)
    if now - ts > max_age_seconds:
        errors.append(
            f"ack is stale (age={now - ts:.3f}s > max_age_seconds={max_age_seconds:.3f}s)"
        )
    if ts - now > _MAX_FUTURE_SKEW_SECONDS:
        errors.append(
            f"ack timestamp is too far in the future (skew={ts - now:.3f}s > {_MAX_FUTURE_SKEW_SECONDS:.3f}s)"
        )

    return errors


def validate_descendant_smokes(
    handoff: dict[str, Any],
    smoke_results: Any,
) -> list[str]:
    """Validate that the successor and every adopted descendant have passing smoke entries."""
    adopted = handoff.get("adopted_descendants", [])
    if not isinstance(adopted, list):
        return ["handoff.adopted_descendants must be a list"]
    if not isinstance(smoke_results, dict):
        return ["smoke_results must be a dict mapping CID to pass status"]

    errors: list[str] = []
    new_cid = handoff.get("new_cid")
    if _is_non_empty_str(new_cid):
        if new_cid not in smoke_results:
            errors.append(f"missing smoke result for successor {new_cid!r}")
        elif not _is_passing_smoke(smoke_results[new_cid]):
            errors.append(f"smoke check failed for successor {new_cid!r}")

    for cid in adopted:
        if cid not in smoke_results:
            errors.append(f"missing smoke result for adopted descendant {cid!r}")
        elif not _is_passing_smoke(smoke_results[cid]):
            errors.append(f"smoke check failed for adopted descendant {cid!r}")
    return errors


def _stranded_descendants(
    handoff: dict[str, Any],
    smoke_results: Any,
) -> list[str]:
    adopted = handoff.get("adopted_descendants", [])
    if not isinstance(adopted, list):
        return []
    if not isinstance(smoke_results, dict):
        return [cid for cid in adopted if _is_non_empty_str(cid)]
    return [
        cid
        for cid in adopted
        if _is_non_empty_str(cid)
        and (cid not in smoke_results or not _is_passing_smoke(smoke_results[cid]))
    ]


class RotationJournal:
    """Durable JSON-backed journal tracking rotation phases per old_cid."""

    def __init__(self, journal_path: Path | str) -> None:
        self.journal_path = Path(journal_path)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Serialize journal read-modify-write transactions across processes."""
        lock_path = self.journal_path.with_suffix(self.journal_path.suffix + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                lock_file.seek(0)
                if lock_path.stat().st_size == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict[str, Any]:
        """Load the journal from disk, returning an empty v1.0 structure if absent."""
        if not self.journal_path.exists():
            return {"schema_version": SCHEMA_VERSION, "records": {}}
        data = read_json(self.journal_path)
        if not isinstance(data.get("records"), dict):
            raise RotationError(f"Journal {self.journal_path} has invalid 'records'")
        return data

    def save(self, data: dict[str, Any]) -> None:
        """Persist the journal atomically to disk."""
        atomic_write_json(self.journal_path, data)

    def record_phase(
        self,
        handoff: dict[str, Any],
        phase: str,
        *,
        ack: dict[str, Any] | None = None,
        smoke_results: dict[str, Any] | None = None,
        max_age_seconds: float = DEFAULT_MAX_ACK_AGE_SECONDS,
        now_utc: float | None = None,
    ) -> dict[str, Any]:
        """Validate and durably record a rotation phase transition."""
        handoff_errors = validate_handoff_payload(handoff)
        if handoff_errors:
            raise RotationError("; ".join(handoff_errors))
        if phase not in _PHASE_INDEX:
            raise RotationError(
                f"Invalid phase {phase!r}; expected one of {ROTATION_PHASES}"
            )

        with self._locked():
            data = self.load()
            records: dict[str, Any] = data["records"]
            old_cid = handoff["old_cid"]
            new_cid = handoff["new_cid"]
            digest = handoff["handoff_digest"]
            existing = records.get(old_cid)

            target_idx = _PHASE_INDEX[phase]
            if isinstance(existing, dict):
                existing_phase = existing.get("phase")
                existing_idx = _PHASE_INDEX.get(existing_phase, -1)
                same_identity = (
                    existing.get("new_cid") == new_cid
                    and existing.get("handoff_digest") == digest
                )
                if not same_identity:
                    raise RotationError(
                        f"old_cid {old_cid!r} already has a rotation record with a "
                        f"different new_cid/handoff_digest"
                    )
                if existing_idx >= target_idx:
                    # Allow explicit ACK evidence refresh without regressing phase.
                    if phase == "ack_recorded" and ack is not None:
                        ack_errors = validate_successor_ack(
                            handoff,
                            ack,
                            max_age_seconds=max_age_seconds,
                            now_utc=now_utc,
                        )
                        if ack_errors:
                            raise RotationError("; ".join(ack_errors))
                        updated = dict(existing)
                        updated["ack"] = dict(ack)
                        updated["updated_epoch"] = (
                            time.time() if now_utc is None else float(now_utc)
                        )
                        records[old_cid] = updated
                        data["schema_version"] = SCHEMA_VERSION
                        self.save(data)
                        return updated
                    return existing
                if target_idx != existing_idx + 1:
                    expected_next = ROTATION_PHASES[existing_idx + 1]
                    raise RotationError(
                        f"Cannot transition old_cid {old_cid!r} from {existing_phase!r} "
                        f"to {phase!r}; expected {expected_next!r}"
                    )
            else:
                if target_idx != 0:
                    raise RotationError(
                        f"Cannot start old_cid {old_cid!r} at {phase!r}; "
                        f"must begin at {ROTATION_PHASES[0]!r}"
                    )

            effective_ack = (
                ack
                if ack is not None
                else (existing.get("ack") if isinstance(existing, dict) else None)
            )
            effective_smokes = (
                smoke_results
                if smoke_results is not None
                else (existing.get("smoke_results") if isinstance(existing, dict) else None)
            )

            if target_idx >= _PHASE_INDEX["ack_recorded"]:
                ack_errors = validate_successor_ack(
                    handoff,
                    effective_ack,
                    max_age_seconds=max_age_seconds,
                    now_utc=now_utc,
                )
                if ack_errors:
                    raise RotationError("; ".join(ack_errors))

            if target_idx >= _PHASE_INDEX["smoke_verified"]:
                smoke_errors = validate_descendant_smokes(handoff, effective_smokes)
                if smoke_errors:
                    raise RotationError("; ".join(smoke_errors))

            if phase == "retire_allowed":
                retire_errors = validate_successor_ack(
                    handoff,
                    effective_ack,
                    max_age_seconds=max_age_seconds,
                    now_utc=now_utc,
                ) + validate_descendant_smokes(handoff, effective_smokes)
                if retire_errors:
                    raise RotationError("; ".join(retire_errors))

            recorded_at = time.time() if now_utc is None else float(now_utc)
            record: dict[str, Any] = {
                "old_cid": old_cid,
                "new_cid": new_cid,
                "phase": phase,
                "handoff_digest": digest,
                "handoff": dict(handoff),
                "adopted_descendants": list(handoff["adopted_descendants"]),
                "ack": dict(effective_ack) if isinstance(effective_ack, dict) else None,
                "smoke_results": (
                    dict(effective_smokes) if isinstance(effective_smokes, dict) else None
                ),
                "retire_completed": False,
                "updated_epoch": recorded_at,
            }
            records[old_cid] = record
            data["schema_version"] = SCHEMA_VERSION
            self.save(data)
            return record

    def mark_retired(
        self,
        old_cid: str,
        *,
        max_age_seconds: float = DEFAULT_MAX_ACK_AGE_SECONDS,
        now_utc: float | None = None,
    ) -> dict[str, Any]:
        """Durably record that teardown for old_cid has completed."""
        with self._locked():
            data = self.load()
            record = data["records"].get(old_cid)
            if not isinstance(record, dict):
                raise RotationError(f"no rotation record found for old_cid {old_cid!r}")
            if record.get("retire_completed") is True:
                return record
            if record.get("phase") != "retire_allowed":
                raise RotationError(
                    f"phase is {record.get('phase')!r}; must be 'retire_allowed' before marking retired"
                )
            handoff = record.get("handoff")
            errors = validate_handoff_payload(handoff)
            if not errors:
                assert isinstance(handoff, dict)
                errors.extend(
                    validate_successor_ack(
                        handoff,
                        record.get("ack"),
                        max_age_seconds=max_age_seconds,
                        now_utc=now_utc,
                    )
                )
                errors.extend(
                    validate_descendant_smokes(handoff, record.get("smoke_results"))
                )
            if errors:
                raise RotationError("; ".join(errors))
            record["retire_completed"] = True
            record["retired_epoch"] = time.time() if now_utc is None else float(now_utc)
            record["updated_epoch"] = record["retired_epoch"]
            data["schema_version"] = SCHEMA_VERSION
            self.save(data)
            return record

    def verify_retire_allowed(
        self,
        old_cid: str,
        *,
        max_age_seconds: float = DEFAULT_MAX_ACK_AGE_SECONDS,
        now_utc: float | None = None,
    ) -> dict[str, Any]:
        """Check whether old_cid is strictly cleared for retirement."""
        data = self.load()
        record = data["records"].get(old_cid)
        if not isinstance(record, dict):
            return {
                "allowed": False,
                "old_cid": old_cid,
                "phase": None,
                "errors": [f"no rotation record found for old_cid {old_cid!r}"],
            }

        phase = record.get("phase")
        errors: list[str] = []
        handoff = record.get("handoff")
        handoff_errors = validate_handoff_payload(handoff)
        if handoff_errors:
            errors.extend(handoff_errors)
        else:
            errors.extend(
                validate_successor_ack(
                    handoff,
                    record.get("ack"),
                    max_age_seconds=max_age_seconds,
                    now_utc=now_utc,
                )
            )
            errors.extend(
                validate_descendant_smokes(handoff, record.get("smoke_results"))
            )

        if phase != "retire_allowed":
            errors.append(
                f"phase is {phase!r}; must be 'retire_allowed' before retiring"
            )
        if record.get("retire_completed") is True:
            errors.append(f"old_cid {old_cid!r} has already completed retirement")

        return {
            "allowed": len(errors) == 0,
            "old_cid": old_cid,
            "phase": phase,
            "errors": errors,
        }

    def recover(
        self,
        old_cid: str,
        *,
        max_age_seconds: float = DEFAULT_MAX_ACK_AGE_SECONDS,
        now_utc: float | None = None,
    ) -> dict[str, Any]:
        """Determine the safe recovery action for old_cid at its current phase."""
        data = self.load()
        record = data["records"].get(old_cid)
        if not isinstance(record, dict):
            return {
                "old_cid": old_cid,
                "current_phase": None,
                "next_phase": None,
                "action": "blocked",
                "adopted_descendants": [],
                "stranded_descendants": [],
                "errors": [f"no rotation record found for old_cid {old_cid!r}"],
            }

        handoff = record.get("handoff")
        phase = record.get("phase")
        adopted = (
            list(handoff.get("adopted_descendants", []))
            if isinstance(handoff, dict)
            and isinstance(handoff.get("adopted_descendants"), list)
            else []
        )
        stranded = (
            _stranded_descendants(handoff, record.get("smoke_results"))
            if isinstance(handoff, dict)
            else []
        )

        handoff_errors = validate_handoff_payload(handoff)
        if handoff_errors or phase not in _PHASE_INDEX:
            errors = list(handoff_errors)
            if phase not in _PHASE_INDEX:
                errors.append(f"invalid recorded phase {phase!r}")
            return {
                "old_cid": old_cid,
                "current_phase": phase,
                "next_phase": None,
                "action": "blocked",
                "adopted_descendants": adopted,
                "stranded_descendants": stranded,
                "errors": errors,
            }

        assert isinstance(handoff, dict)
        phase_idx = _PHASE_INDEX[phase]
        errors: list[str] = []

        if phase_idx >= _PHASE_INDEX["ack_recorded"]:
            errors.extend(
                validate_successor_ack(
                    handoff,
                    record.get("ack"),
                    max_age_seconds=max_age_seconds,
                    now_utc=now_utc,
                )
            )
        if phase_idx >= _PHASE_INDEX["smoke_verified"]:
            errors.extend(
                validate_descendant_smokes(handoff, record.get("smoke_results"))
            )

        if phase == "retire_allowed":
            if errors:
                return {
                    "old_cid": old_cid,
                    "current_phase": phase,
                    "next_phase": "smoke_verified" if stranded else "ack_recorded",
                    "action": "blocked",
                    "adopted_descendants": adopted,
                    "stranded_descendants": stranded,
                    "errors": errors,
                }
            if record.get("retire_completed") is True:
                return {
                    "old_cid": old_cid,
                    "current_phase": phase,
                    "next_phase": None,
                    "action": "noop_already_retired",
                    "adopted_descendants": adopted,
                    "stranded_descendants": [],
                    "errors": [],
                }
            return {
                "old_cid": old_cid,
                "current_phase": phase,
                "next_phase": None,
                "action": "retire_pending",
                "adopted_descendants": adopted,
                "stranded_descendants": [],
                "errors": [],
            }

        if errors:
            return {
                "old_cid": old_cid,
                "current_phase": phase,
                "next_phase": phase,
                "action": "blocked",
                "adopted_descendants": adopted,
                "stranded_descendants": stranded,
                "errors": errors,
            }

        next_phase = ROTATION_PHASES[phase_idx + 1]
        return {
            "old_cid": old_cid,
            "current_phase": phase,
            "next_phase": next_phase,
            "action": "resume",
            "adopted_descendants": adopted,
            "stranded_descendants": stranded,
            "errors": [],
        }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify or recover a Fractalpus rotation journal entry."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    for cmd in ("verify", "recover"):
        sub = subparsers.add_parser(cmd)
        sub.add_argument("--journal", required=True, help="Path to rotation journal JSON")
        sub.add_argument("--old-cid", required=True, help="Outgoing conversation ID")
        sub.add_argument(
            "--max-age-seconds",
            type=float,
            default=DEFAULT_MAX_ACK_AGE_SECONDS,
            help=f"Maximum ACK age in seconds (default: {DEFAULT_MAX_ACK_AGE_SECONDS})",
        )

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for verify and recover subcommands."""
    args = _build_parser().parse_args(argv)
    journal = RotationJournal(args.journal)
    if args.command == "verify":
        result = journal.verify_retire_allowed(
            args.old_cid, max_age_seconds=args.max_age_seconds
        )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0 if result["allowed"] else 1

    result = journal.recover(args.old_cid, max_age_seconds=args.max_age_seconds)
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["action"] in ("resume", "retire_pending", "noop_already_retired") else 1


if __name__ == "__main__":
    raise SystemExit(main())
