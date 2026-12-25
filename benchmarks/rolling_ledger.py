"""Rolling-window hot context ledger for PCP and shift handoffs.

Maintains a bounded (~20k-token default) hot context ledger at
``.ops/rolling_ledger.jsonl`` paired with a searchable graveyard at
``.ops/rolling_ledger_graveyard.jsonl``.

Pure Python standard library implementation with no external dependencies.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import json
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:
    fcntl = None  # type: ignore[assignment]

def _load_sibling_loader() -> Any:
    """Load `scripts/_sibling_loader.py` without mutating `sys.path`."""
    existing = sys.modules.get("_sibling_loader")
    if existing is not None:
        return existing
    import importlib.util as _importlib_util

    loader_path = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
    spec = _importlib_util.spec_from_file_location("_sibling_loader", loader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load _sibling_loader from {loader_path}")
    mod = _importlib_util.module_from_spec(spec)
    sys.modules["_sibling_loader"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_sibling_loader", None)
        raise
    return mod


try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _load_sibling_loader().try_load_sibling_module(
            "summary_emitter", base_dir=Path(__file__).resolve().parent.parent / "scripts"
        )
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":")) + "\n")

VALID_TYPES: tuple[str, ...] = ("decision", "receipt", "dead_end", "open_thread")
DEFAULT_LEDGER_PATH = Path(".ops/rolling_ledger.jsonl")
DEFAULT_GRAVEYARD_PATH = Path(".ops/rolling_ledger_graveyard.jsonl")
DEFAULT_BUDGET_TOKENS = 20_000


def _utc_now_iso() -> str:
    """Return the current UTC time in compact ISO-8601 format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def estimate_tokens(text: str) -> int:
    """Approximate token count for a string (~4 characters per token)."""
    if not text:
        return 0
    return max(1, len(text) // 4)


def entry_tokens(entry: dict[str, Any]) -> int:
    """Estimate the token footprint of a ledger entry."""
    parts = [str(entry.get("type", "")), str(entry.get("content", ""))]
    refs = entry.get("refs") or []
    tags = entry.get("tags") or []
    if refs:
        parts.append(" ".join(str(r) for r in refs))
    if tags:
        parts.append(" ".join(str(t) for t in tags))
    return estimate_tokens(" ".join(p for p in parts if p))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Read a JSONL file into a list of dicts, ignoring blank lines."""
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            entries.append(json.loads(stripped))
    return entries


_DEFAULT_LOCK_TIMEOUT_S = 2.0
_LOCK_RETRY_INTERVAL_S = 0.01


def _lock_path_for(path: Path) -> Path:
    """Return the sidecar advisory lock file path for ``path``."""
    return path.with_name(f"{path.name}.lock")


@contextlib.contextmanager
def _file_lock(path: Path, timeout_s: float = _DEFAULT_LOCK_TIMEOUT_S) -> Iterator[None]:
    """Acquire an advisory cross-process sidecar lock for ``path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = _lock_path_for(path)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    locked = False
    try:
        if msvcrt is not None:
            deadline = time.monotonic() + max(0.0, timeout_s)
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK, None):
                        raise
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring lock for {path} after {timeout_s:.2f}s"
                        ) from exc
                    time.sleep(_LOCK_RETRY_INTERVAL_S)
        elif fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
        yield
    finally:
        if locked:
            try:
                if msvcrt is not None:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                elif fcntl is not None:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _write_jsonl_unlocked(path: Path, entries: list[dict[str, Any]]) -> None:
    """Atomically replace ``path`` via temp file + fsync + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            for entry in entries:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _write_jsonl(path: Path, entries: list[dict[str, Any]]) -> None:
    """Overwrite a JSONL file atomically under a cross-process sidecar lock."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        _write_jsonl_unlocked(path, entries)


def _append_jsonl_unlocked(path: Path, entries: list[dict[str, Any]]) -> None:
    """Append entries to a JSONL file with flush + fsync (caller holds lock)."""
    if not entries:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        for entry in entries:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _append_jsonl(path: Path, entries: list[dict[str, Any]]) -> None:
    """Append entries to a JSONL file under a cross-process sidecar lock."""
    if not entries:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with _file_lock(path):
        _append_jsonl_unlocked(path, entries)


class RollingLedger:
    """Manage a token-bounded rolling context ledger with graveyard eviction."""

    def __init__(
        self,
        ledger_path: Path | str = DEFAULT_LEDGER_PATH,
        graveyard_path: Path | str | None = None,
        budget_tokens: int = DEFAULT_BUDGET_TOKENS,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        if graveyard_path is None:
            self.graveyard_path = self.ledger_path.with_name(
                f"{self.ledger_path.stem}_graveyard{self.ledger_path.suffix}"
            )
        else:
            self.graveyard_path = Path(graveyard_path)
        self.budget_tokens = int(budget_tokens)

    def load_active(self) -> list[dict[str, Any]]:
        """Load all entries currently stored in the active hot ledger."""
        return _read_jsonl(self.ledger_path)

    def load_graveyard(self) -> list[dict[str, Any]]:
        """Load all evicted entries stored in the graveyard."""
        return _read_jsonl(self.graveyard_path)

    def append(
        self,
        entry_type: str,
        content: str,
        *,
        refs: list[str] | None = None,
        tags: list[str] | None = None,
        pinned: bool = False,
        timestamp: str | None = None,
        auto_compact: bool = True,
    ) -> dict[str, Any]:
        """Append a new entry to the active ledger and optionally compact."""
        if entry_type not in VALID_TYPES:
            raise ValueError(
                f"Invalid entry_type {entry_type!r}. Expected one of: {', '.join(VALID_TYPES)}"
            )
        entry: dict[str, Any] = {
            "id": uuid.uuid4().hex[:12],
            "type": entry_type,
            "content": str(content),
            "refs": list(refs) if refs else [],
            "tags": list(tags) if tags else [],
            "pinned": bool(pinned),
            "timestamp": timestamp or _utc_now_iso(),
        }
        entry["tokens"] = entry_tokens(entry)
        _append_jsonl(self.ledger_path, [entry])
        if auto_compact:
            self.compact()
        return entry

    def compact(self, budget_tokens: int | None = None) -> dict[str, int]:
        """Evict dead ends and oldest non-pinned overflow entries to the graveyard."""
        budget = self.budget_tokens if budget_tokens is None else int(budget_tokens)
        now = _utc_now_iso()

        # Pass 2 helper: enforce token budget by evicting oldest non-pinned entries first.
        def _item_tokens(item: dict[str, Any]) -> int:
            raw = item.get("tokens")
            if isinstance(raw, int) and raw >= 0:
                return raw
            return entry_tokens(item)

        kept: list[dict[str, Any]] = []
        evicted: list[dict[str, Any]] = []
        total_tokens = 0

        with _file_lock(self.ledger_path):
            entries = self.load_active()

            # Pass 1: Evict all dead_end entries unconditionally.
            for item in entries:
                if item.get("type") == "dead_end":
                    evicted_item = dict(item)
                    evicted_item["evicted_reason"] = "dead_end"
                    evicted_item["evicted_at"] = now
                    evicted.append(evicted_item)
                else:
                    kept.append(item)

            total_tokens = sum(_item_tokens(item) for item in kept)
            while total_tokens > budget:
                drop_idx = next(
                    (i for i, item in enumerate(kept) if not item.get("pinned", False)),
                    None,
                )
                if drop_idx is None:
                    # Only pinned entries remain; keep them intact.
                    break
                dropped = kept.pop(drop_idx)
                total_tokens -= _item_tokens(dropped)
                evicted_item = dict(dropped)
                evicted_item["evicted_reason"] = "budget_overflow"
                evicted_item["evicted_at"] = now
                evicted.append(evicted_item)

            _write_jsonl_unlocked(self.ledger_path, kept)

        _append_jsonl(self.graveyard_path, evicted)
        return {
            "kept": len(kept),
            "evicted": len(evicted),
            "active_tokens": total_tokens,
        }

    def window(
        self,
        budget_tokens: int | None = None,
        entry_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return active hot-window entries within the token budget."""
        if entry_type is not None and entry_type not in VALID_TYPES:
            raise ValueError(
                f"Invalid entry_type {entry_type!r}. Expected one of: {', '.join(VALID_TYPES)}"
            )
        budget = self.budget_tokens if budget_tokens is None else int(budget_tokens)
        active = [
            item
            for item in self.load_active()
            if item.get("type") != "dead_end"
            and (entry_type is None or item.get("type") == entry_type)
        ]

        selected: list[dict[str, Any]] = []
        used = 0
        # Walk newest-first so the returned hot window prioritizes recent context,
        # then restore chronological order for readability.
        for item in reversed(active):
            cost = item.get("tokens")
            if not isinstance(cost, int) or cost < 0:
                cost = entry_tokens(item)
            if selected and used + cost > budget:
                continue
            if not selected and cost > budget and not item.get("pinned", False):
                continue
            selected.append(item)
            used += cost
        selected.reverse()
        return selected

    def search_graveyard(
        self,
        query: str = "",
        entry_type: str | None = None,
    ) -> list[dict[str, Any]]:
        """Search evicted graveyard entries by case-insensitive keyword and/or type."""
        if entry_type is not None and entry_type not in VALID_TYPES:
            raise ValueError(
                f"Invalid entry_type {entry_type!r}. Expected one of: {', '.join(VALID_TYPES)}"
            )
        needle = (query or "").strip().lower()
        matches: list[dict[str, Any]] = []
        for item in self.load_graveyard():
            if entry_type is not None and item.get("type") != entry_type:
                continue
            if not needle:
                matches.append(item)
                continue
            haystack_parts = [
                str(item.get("id", "")),
                str(item.get("content", "")),
                " ".join(str(r) for r in (item.get("refs") or [])),
                " ".join(str(t) for t in (item.get("tags") or [])),
            ]
            if needle in " ".join(haystack_parts).lower():
                matches.append(item)
        return matches

    def render(
        self,
        budget_tokens: int | None = None,
        title: str = "Rolling Context Ledger",
    ) -> str:
        """Render a compact markdown view suitable for PCP and shift handoffs."""
        budget = self.budget_tokens if budget_tokens is None else int(budget_tokens)
        entries = self.window(budget_tokens=budget)
        used = sum(
            item["tokens"] if isinstance(item.get("tokens"), int) else entry_tokens(item)
            for item in entries
        )
        lines: list[str] = [
            f"# {title}",
            "",
            f"- Hot window: {len(entries)} entries (~{used}/{budget} tokens)",
        ]

        sections = (
            ("decision", "Decisions"),
            ("open_thread", "Open Threads"),
            ("receipt", "Receipts"),
        )
        for sec_type, sec_label in sections:
            group = [item for item in entries if item.get("type") == sec_type]
            if not group:
                continue
            lines.append("")
            lines.append(f"## {sec_label}")
            for item in group:
                meta: list[str] = []
                if item.get("pinned"):
                    meta.append("pinned")
                if item.get("tags"):
                    meta.extend(f"#{t}" for t in item["tags"])
                if item.get("refs"):
                    meta.extend(str(r) for r in item["refs"])
                suffix = f" ({', '.join(meta)})" if meta else ""
                lines.append(f"- [{item.get('timestamp', '')}] {item.get('content', '')}{suffix}")
        return "\n".join(lines) + "\n"

    def summary(self, budget_tokens: int | None = None) -> dict[str, Any]:
        """Return compact stats for the hot window and graveyard."""
        budget = self.budget_tokens if budget_tokens is None else int(budget_tokens)
        active = self.window(budget_tokens=budget)
        active_tokens = sum(
            item["tokens"] if isinstance(item.get("tokens"), int) else entry_tokens(item)
            for item in active
        )
        pinned_count = sum(1 for item in active if item.get("pinned", False))
        by_type: dict[str, int] = {t: 0 for t in ("decision", "open_thread", "receipt")}
        for item in active:
            t = item.get("type")
            if isinstance(t, str):
                by_type[t] = by_type.get(t, 0) + 1
        return {
            "active_count": len(active),
            "active_tokens": active_tokens,
            "budget_tokens": budget,
            "pinned_count": pinned_count,
            "by_type": by_type,
            "graveyard_count": len(self.load_graveyard()),
        }

    def format_summary(self, budget_tokens: int | None = None) -> str:
        """Return a single compact summary line for the hot window and graveyard."""
        stats = self.summary(budget_tokens=budget_tokens)
        by_type = stats["by_type"]
        return (
            f"active={stats['active_count']} "
            f"tokens={stats['active_tokens']}/{stats['budget_tokens']} "
            f"pinned={stats['pinned_count']} "
            f"graveyard={stats['graveyard_count']} "
            f"decision={by_type.get('decision', 0)} "
            f"open_thread={by_type.get('open_thread', 0)} "
            f"receipt={by_type.get('receipt', 0)}"
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Manage a token-bounded rolling context ledger for PCP and shift handoffs."
    )
    parser.add_argument(
        "--ledger",
        default=str(DEFAULT_LEDGER_PATH),
        help="Path to the active rolling ledger JSONL file.",
    )
    parser.add_argument(
        "--graveyard",
        default=None,
        help="Optional path to the graveyard JSONL file.",
    )
    parser.add_argument(
        "--budget",
        type=int,
        default=DEFAULT_BUDGET_TOKENS,
        help=f"Hot window token budget (default: {DEFAULT_BUDGET_TOKENS}).",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_append = sub.add_parser("append", help="Append an entry to the rolling ledger.")
    p_append.add_argument("--type", required=True, choices=VALID_TYPES, dest="entry_type")
    p_append.add_argument("--content", required=True, help="Compact summary or content text.")
    p_append.add_argument("--ref", action="append", default=[], dest="refs")
    p_append.add_argument("--tag", action="append", default=[], dest="tags")
    p_append.add_argument("--pinned", action="store_true")
    p_append.add_argument("--no-compact", action="store_true")

    p_window = sub.add_parser("window", help="List active hot-window entries.")
    p_window.add_argument("--type", default=None, choices=VALID_TYPES, dest="entry_type")
    p_window.add_argument("--budget", type=int, default=None, dest="sub_budget")
    p_window.add_argument("--json", action="store_true", dest="as_json")
    p_window.add_argument("--summary", action="store_true", help="Print compact summary stats.")

    p_grave = sub.add_parser(
        "graveyard", aliases=["search"], help="Search evicted graveyard entries."
    )
    p_grave.add_argument("--query", default="")
    p_grave.add_argument("--type", default=None, choices=VALID_TYPES, dest="entry_type")
    p_grave.add_argument("--json", action="store_true", dest="as_json")

    p_render = sub.add_parser("render", help="Render compact markdown for PCP/shift handoffs.")
    p_render.add_argument("--budget", type=int, default=None, dest="sub_budget")
    p_render.add_argument("--title", default="Rolling Context Ledger")
    p_render.add_argument("--summary", action="store_true", help="Print compact summary line.")

    p_compact = sub.add_parser("compact", help="Evict dead ends and overflow to the graveyard.")
    p_compact.add_argument("--budget", type=int, default=None, dest="sub_budget")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for rolling_ledger."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    ledger = RollingLedger(
        ledger_path=args.ledger,
        graveyard_path=args.graveyard,
        budget_tokens=args.budget,
    )

    if args.command == "append":
        entry = ledger.append(
            args.entry_type,
            args.content,
            refs=args.refs,
            tags=args.tags,
            pinned=args.pinned,
            auto_compact=not args.no_compact,
        )
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    if args.command == "compact":
        stats = ledger.compact(budget_tokens=args.sub_budget)
        print(json.dumps(stats, ensure_ascii=False))
        return 0

    if args.command == "window":
        if args.summary:
            if args.as_json:
                emit_summary(ledger.summary(budget_tokens=args.sub_budget))
            else:
                print(ledger.format_summary(budget_tokens=args.sub_budget))
            return 0
        entries = ledger.window(budget_tokens=args.sub_budget, entry_type=args.entry_type)
        if args.as_json:
            print(json.dumps(entries, ensure_ascii=False))
        else:
            for item in entries:
                print(
                    f"[{item.get('type')}] {item.get('timestamp', '')} "
                    f"{item.get('content', '')}"
                )
        return 0

    if args.command in ("graveyard", "search"):
        entries = ledger.search_graveyard(query=args.query, entry_type=args.entry_type)
        if args.as_json:
            print(json.dumps(entries, ensure_ascii=False))
        else:
            for item in entries:
                reason = item.get("evicted_reason", "evicted")
                print(
                    f"[{item.get('type')}/{reason}] {item.get('timestamp', '')} "
                    f"{item.get('content', '')}"
                )
        return 0

    if args.command == "render":
        if args.summary:
            print(ledger.format_summary(budget_tokens=args.sub_budget))
            return 0
        print(ledger.render(budget_tokens=args.sub_budget, title=args.title), end="")
        return 0

    parser.print_usage(sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
