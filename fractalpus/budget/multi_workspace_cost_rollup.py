"""Cross-workspace token and exact-Decimal dollar cost-attribution rollup.

Pure Python 3.10+ standard library implementation. Preserves micro-dollar
precision using ``decimal.Decimal`` arithmetic (never floating-point math) and
deduplicates events idempotently by ``event_id`` across all workspace sources.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

__all__ = [
    "MultiWorkspaceCostReport",
    "WorkspaceCostRecord",
    "rollup_multi_workspace_costs",
]

_ZERO = Decimal(0)
_MIN_USD_SCALE = 6

SourceValue = Path | str | Sequence["WorkspaceCostRecord | Mapping[str, Any]"]
RollupSources = (
    Mapping[str, SourceValue]
    | Sequence["tuple[str, SourceValue] | WorkspaceCostRecord"]
)


def _format_usd(val: Decimal) -> str:
    """Format a finite Decimal USD amount as a plain fixed-point string."""
    if not isinstance(val, Decimal) or not val.is_finite():
        raise ValueError(f"Expected finite Decimal USD value, got {val!r}")
    if val == _ZERO:
        return "0.000000"
    text = format(val, "f")
    if "." not in text:
        return f"{text}.000000"
    whole, frac = text.split(".", 1)
    if len(frac) < _MIN_USD_SCALE:
        frac = frac.ljust(_MIN_USD_SCALE, "0")
    elif len(frac) > _MIN_USD_SCALE:
        stripped = frac.rstrip("0")
        frac = stripped.ljust(_MIN_USD_SCALE, "0")
    return f"{whole}.{frac}"


def _parse_non_neg_int(raw: Any, *, field_name: str) -> int:
    if raw is None:
        return 0
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a non-negative integer, got bool")  # noqa: TRY004
    if isinstance(raw, int):
        if raw < 0:
            raise ValueError(f"{field_name} must be non-negative, got {raw}")
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return 0
        try:
            parsed = int(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"{field_name} must be a non-negative integer, got {raw!r}"
            ) from exc
        if parsed < 0:
            raise ValueError(f"{field_name} must be non-negative, got {parsed}")
        return parsed
    raise ValueError(
        f"{field_name} must be a non-negative integer, got {type(raw).__name__}"
    )


def _parse_non_neg_decimal(raw: Any, *, field_name: str) -> Decimal:
    if isinstance(raw, bool):
        raise ValueError(f"{field_name} must be a non-negative number, got bool")  # noqa: TRY004
    if isinstance(raw, str) and not raw.strip():
        raise ValueError(f"{field_name} must not be blank")
    try:
        dec = raw if isinstance(raw, Decimal) else Decimal(str(raw))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} is not a valid Decimal: {raw!r}") from exc
    if not dec.is_finite():
        raise ValueError(f"{field_name} must be finite, got {raw!r}")
    if dec < _ZERO:
        raise ValueError(f"{field_name} must be non-negative, got {raw!r}")
    return dec


def _parse_ts_utc(data: Mapping[str, Any]) -> str:
    raw_ts = data.get("ts_utc")
    if raw_ts is None:
        raw_ts = data.get("timestamp")
    if raw_ts is None:
        raw_ts = data.get("ts")
    if raw_ts is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(raw_ts, bool):
        raise ValueError("ts_utc must not be bool")  # noqa: TRY004
    if isinstance(raw_ts, (int, float)):
        epoch = float(raw_ts)
        if not math.isfinite(epoch):
            raise ValueError(f"ts_utc epoch must be finite, got {raw_ts!r}")
        return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat()
    if isinstance(raw_ts, str):
        cleaned = raw_ts.strip()
        if not cleaned:
            raise ValueError("ts_utc must not be blank")
        return cleaned
    raise ValueError(f"ts_utc must be str or numeric epoch, got {type(raw_ts).__name__}")


def _clean_label(raw: Any, *, default: str) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str):
        raise ValueError(f"Expected string label, got {type(raw).__name__}")  # noqa: TRY004
    cleaned = raw.strip()
    return cleaned if cleaned else default


@dataclass(frozen=True)
class WorkspaceCostRecord:
    """Single normalized, exact-Decimal token and cost attribution event."""

    workspace_id: str
    event_id: str
    epic: str
    role: str
    input_tokens: int
    output_tokens: int
    cached_tokens: int
    cost_usd: Decimal
    ts_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation with exact USD string."""
        return {
            "workspace_id": self.workspace_id,
            "event_id": self.event_id,
            "epic": self.epic,
            "role": self.role,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": _format_usd(self.cost_usd),
            "ts_utc": self.ts_utc,
        }

    @classmethod
    def from_mapping(
        cls,
        data: Mapping[str, Any],
        *,
        default_workspace_id: str = "",
    ) -> WorkspaceCostRecord:
        """Validate and construct a ``WorkspaceCostRecord`` from a mapping."""
        if not isinstance(data, Mapping):
            raise ValueError(f"Expected mapping record, got {type(data).__name__}")  # noqa: TRY004

        raw_ws = data.get("workspace_id")
        if raw_ws is None:
            ws_id = default_workspace_id.strip()
        elif isinstance(raw_ws, str):
            ws_id = raw_ws.strip() or default_workspace_id.strip()
        else:
            raise ValueError(
                f"workspace_id must be a string, got {type(raw_ws).__name__}"
            )
        if not ws_id:
            raise ValueError("workspace_id must be a non-empty string")

        raw_event_id = data.get("event_id")
        if not isinstance(raw_event_id, str) or not raw_event_id.strip():
            raise ValueError("event_id must be a non-empty string")
        event_id = raw_event_id.strip()

        epic = _clean_label(data.get("epic"), default="unknown")
        role = _clean_label(data.get("role"), default="unknown")

        input_tokens = _parse_non_neg_int(
            data.get("input_tokens"), field_name="input_tokens"
        )
        output_tokens = _parse_non_neg_int(
            data.get("output_tokens"), field_name="output_tokens"
        )
        cached_tokens = _parse_non_neg_int(
            data.get("cached_tokens"), field_name="cached_tokens"
        )

        raw_cost = data.get("cost_usd")
        if raw_cost is None:
            raw_cost = data.get("realized_spend_usd")
        cost_usd = (
            _ZERO
            if raw_cost is None
            else _parse_non_neg_decimal(raw_cost, field_name="cost_usd")
        )

        ts_utc = _parse_ts_utc(data)

        return cls(
            workspace_id=ws_id,
            event_id=event_id,
            epic=epic,
            role=role,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cost_usd=cost_usd,
            ts_utc=ts_utc,
        )


@dataclass(frozen=True)
class MultiWorkspaceCostReport:
    """Deterministic cross-workspace cost-attribution rollup report."""

    total_events: int
    total_input_tokens: int
    total_output_tokens: int
    total_cached_tokens: int
    total_cost_usd: Decimal
    per_workspace: dict[str, dict[str, Any]]
    per_epic: dict[str, dict[str, Any]]
    per_role: dict[str, dict[str, Any]]
    duplicate_events_skipped: int
    corrupt_lines_skipped: int
    warnings: tuple[str, ...]
    generated_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        """Return a deterministic JSON-serializable report dictionary."""
        return {
            "total_events": self.total_events,
            "total_input_tokens": self.total_input_tokens,
            "total_output_tokens": self.total_output_tokens,
            "total_cached_tokens": self.total_cached_tokens,
            "total_cost_usd": _format_usd(self.total_cost_usd),
            "per_workspace": {
                key: dict(self.per_workspace[key])
                for key in sorted(self.per_workspace)
            },
            "per_epic": {
                key: dict(self.per_epic[key]) for key in sorted(self.per_epic)
            },
            "per_role": {
                key: dict(self.per_role[key]) for key in sorted(self.per_role)
            },
            "duplicate_events_skipped": self.duplicate_events_skipped,
            "corrupt_lines_skipped": self.corrupt_lines_skipped,
            "warnings": list(self.warnings),
            "generated_at_utc": self.generated_at_utc,
        }


class _Bucket:
    __slots__ = (
        "cached_tokens",
        "cost_usd",
        "events",
        "input_tokens",
        "output_tokens",
    )

    def __init__(self) -> None:
        self.events = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.cost_usd = _ZERO

    def add(self, rec: WorkspaceCostRecord) -> None:
        self.events += 1
        self.input_tokens += rec.input_tokens
        self.output_tokens += rec.output_tokens
        self.cached_tokens += rec.cached_tokens
        self.cost_usd += rec.cost_usd

    def to_dict(self) -> dict[str, Any]:
        return {
            "events": self.events,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": _format_usd(self.cost_usd),
        }


def _finalize_buckets(buckets: Mapping[str, _Bucket]) -> dict[str, dict[str, Any]]:
    return {key: buckets[key].to_dict() for key in sorted(buckets)}


def _record_from_source_item(
    item: Any,
    *,
    workspace_id: str,
) -> WorkspaceCostRecord:
    if isinstance(item, WorkspaceCostRecord):
        _parse_non_neg_decimal(item.cost_usd, field_name="cost_usd")
        return item
    if isinstance(item, Mapping):
        return WorkspaceCostRecord.from_mapping(
            item, default_workspace_id=workspace_id
        )
    raise ValueError(
        f"Expected WorkspaceCostRecord or mapping, got {type(item).__name__}"
    )


def _iter_normalized_sources(
    sources: RollupSources,
) -> list[tuple[str, SourceValue | WorkspaceCostRecord]]:
    if isinstance(sources, Mapping):
        return [(str(ws_id), src) for ws_id, src in sources.items()]
    if isinstance(sources, (str, bytes, Path)):
        raise ValueError(  # noqa: TRY004
            "sources must be a mapping or sequence of (workspace_id, source) / "
            "WorkspaceCostRecord items"
        )
    items: list[tuple[str, SourceValue | WorkspaceCostRecord]] = []
    for entry in sources:
        if isinstance(entry, WorkspaceCostRecord):
            items.append((entry.workspace_id, entry))
        elif isinstance(entry, tuple) and len(entry) == 2:
            ws_id, src = entry
            items.append((str(ws_id), src))
        else:
            raise ValueError(
                "Each sequence entry must be a (workspace_id, source) 2-tuple "
                f"or WorkspaceCostRecord, got {type(entry).__name__}"
            )
    return items


def rollup_multi_workspace_costs(
    sources: RollupSources,
    *,
    fail_closed: bool = False,
    receipt_path: Path | str | None = None,
) -> MultiWorkspaceCostReport:
    """Aggregate token and exact-Decimal cost records across multiple workspaces.

    Parameters
    ----------
    sources:
        Either a mapping ``{workspace_id: path_or_records}`` or a sequence of
        ``(workspace_id, path_or_records)`` tuples / ``WorkspaceCostRecord``
        instances.
    fail_closed:
        When ``True``, raise ``FileNotFoundError`` for missing JSONL files and
        ``ValueError`` for corrupt JSONL lines or invalid records. When
        ``False``, skip invalid lines/items, record warnings, and continue.
    receipt_path:
        Optional output path where the deterministic JSON report is written
        atomically via ``fractalpus.fs_atomic.atomic_write_json``.
    """
    seen_event_ids: set[str] = set()
    duplicate_events_skipped = 0
    corrupt_lines_skipped = 0
    warnings: list[str] = []

    total_events = 0
    total_input_tokens = 0
    total_output_tokens = 0
    total_cached_tokens = 0
    total_cost_usd = _ZERO

    per_workspace: dict[str, _Bucket] = {}
    per_epic: dict[str, _Bucket] = {}
    per_role: dict[str, _Bucket] = {}

    def _ingest(rec: WorkspaceCostRecord) -> None:
        nonlocal duplicate_events_skipped
        nonlocal total_events
        nonlocal total_input_tokens
        nonlocal total_output_tokens
        nonlocal total_cached_tokens
        nonlocal total_cost_usd

        if rec.event_id in seen_event_ids:
            duplicate_events_skipped += 1
            return
        seen_event_ids.add(rec.event_id)

        total_events += 1
        total_input_tokens += rec.input_tokens
        total_output_tokens += rec.output_tokens
        total_cached_tokens += rec.cached_tokens
        total_cost_usd += rec.cost_usd

        per_workspace.setdefault(rec.workspace_id, _Bucket()).add(rec)
        per_epic.setdefault(rec.epic, _Bucket()).add(rec)
        per_role.setdefault(rec.role, _Bucket()).add(rec)

    for ws_id, source in _iter_normalized_sources(sources):
        if isinstance(source, WorkspaceCostRecord):
            try:
                _parse_non_neg_decimal(source.cost_usd, field_name="cost_usd")
            except ValueError as exc:
                if fail_closed:
                    raise
                corrupt_lines_skipped += 1
                warnings.append(f"[{ws_id}] invalid record: {exc}")
                continue
            _ingest(source)
            continue

        if isinstance(source, (Path, str)):
            path = Path(source)
            if not path.is_file():
                msg = f"[{ws_id}] missing JSONL source: {path}"
                if fail_closed:
                    raise FileNotFoundError(msg)
                warnings.append(msg)
                continue
            with path.open("r", encoding="utf-8") as fh:
                for line_no, raw_line in enumerate(fh, start=1):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        parsed = json.loads(stripped)
                        if not isinstance(parsed, Mapping):
                            raise ValueError(  # noqa: TRY004
                                f"expected JSON object, got {type(parsed).__name__}"
                            )
                        record = WorkspaceCostRecord.from_mapping(
                            parsed, default_workspace_id=ws_id
                        )
                    except (json.JSONDecodeError, TypeError, ValueError) as exc:
                        msg = f"[{ws_id}] {path}:{line_no}: corrupt record: {exc}"
                        if fail_closed:
                            raise ValueError(msg) from exc
                        corrupt_lines_skipped += 1
                        warnings.append(msg)
                        continue
                    _ingest(record)
            continue

        if isinstance(source, Sequence) and not isinstance(source, (bytes, bytearray)):
            for idx, item in enumerate(source):
                try:
                    record = _record_from_source_item(item, workspace_id=ws_id)
                except (TypeError, ValueError) as exc:
                    msg = f"[{ws_id}] item[{idx}]: invalid record: {exc}"
                    if fail_closed:
                        raise ValueError(msg) from exc
                    corrupt_lines_skipped += 1
                    warnings.append(msg)
                    continue
                _ingest(record)
            continue

        msg = f"[{ws_id}] unsupported source type: {type(source).__name__}"
        if fail_closed:
            raise ValueError(msg)
        corrupt_lines_skipped += 1
        warnings.append(msg)

    report = MultiWorkspaceCostReport(
        total_events=total_events,
        total_input_tokens=total_input_tokens,
        total_output_tokens=total_output_tokens,
        total_cached_tokens=total_cached_tokens,
        total_cost_usd=total_cost_usd,
        per_workspace=_finalize_buckets(per_workspace),
        per_epic=_finalize_buckets(per_epic),
        per_role=_finalize_buckets(per_role),
        duplicate_events_skipped=duplicate_events_skipped,
        corrupt_lines_skipped=corrupt_lines_skipped,
        warnings=tuple(warnings),
        generated_at_utc=datetime.now(timezone.utc).isoformat(),
    )

    if receipt_path is not None:
        from fractalpus.fs_atomic import atomic_write_json

        atomic_write_json(receipt_path, report.to_dict(), indent=2, sort_keys=True)

    return report
