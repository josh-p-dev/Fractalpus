from __future__ import annotations

import asyncio
import contextlib
import contextvars
from dataclasses import dataclass, field
import gzip
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, AsyncIterator, Callable, Iterator


_CURRENT_ACTOR: contextvars.ContextVar[ActorContext | None] = contextvars.ContextVar(
    "fractalpus_cockpit_current_actor",
    default=None,
)

_ARCHIVE_PATTERN_TEMPLATE = r"^{stem}\.(\d+)\.(\d+)\.jsonl(\.gz)?$"

logger = logging.getLogger(__name__)


def _validate_cost_usd(cost_usd: Any) -> float | None:
    """Validate explicit null-vs-0 cost semantics.

    - ``None`` means unmeasured/unknown (serialized as JSON ``null``).
    - ``0.0`` means verified free (serialized as JSON ``0.0``).
    - ``bool`` is rejected with ``TypeError`` (since ``bool`` subclasses ``int``).
    """
    if cost_usd is None:
        return None
    if isinstance(cost_usd, bool):
        raise TypeError("cost_usd must be float | int | None, not bool")
    if isinstance(cost_usd, (int, float)):
        return float(cost_usd)
    raise TypeError(f"cost_usd must be float | int | None, got {type(cost_usd).__name__}")


@dataclass(frozen=True)
class ActorContext:
    """Async-safe attribution context bound to a task/coroutine."""

    actor_id: str
    level: str = "L3"
    role: str = "worker"
    lane_id: str = ""
    task_id: str = ""
    correlation_id: str = ""
    correlation_kind: str = "direct"


def current_actor() -> ActorContext | None:
    """Return the active ActorContext for the current execution context."""
    return _CURRENT_ACTOR.get()


def set_actor(actor: ActorContext) -> contextvars.Token[ActorContext | None]:
    """Bind ``actor`` in the current ContextVar and return a reset token."""
    return _CURRENT_ACTOR.set(actor)


def reset_actor(token: contextvars.Token[ActorContext | None]) -> None:
    """Restore the previous ActorContext using ``token``."""
    _CURRENT_ACTOR.reset(token)


@contextlib.contextmanager
def actor_context(
    actor: ActorContext | None = None,
    **kwargs: Any,
) -> Iterator[ActorContext]:
    """Temporarily bind or override the current ActorContext."""
    base = actor if actor is not None else _CURRENT_ACTOR.get()
    if base is None:
        if "actor_id" not in kwargs:
            raise ValueError("actor_id is required when no active ActorContext exists")
        ctx = ActorContext(**kwargs)
    elif kwargs:
        ctx = ActorContext(
            actor_id=kwargs.get("actor_id", base.actor_id),
            level=kwargs.get("level", base.level),
            role=kwargs.get("role", base.role),
            lane_id=kwargs.get("lane_id", base.lane_id),
            task_id=kwargs.get("task_id", base.task_id),
            correlation_id=kwargs.get("correlation_id", base.correlation_id),
            correlation_kind=kwargs.get("correlation_kind", base.correlation_kind),
        )
    else:
        ctx = base
    token = set_actor(ctx)
    try:
        yield ctx
    finally:
        reset_actor(token)


@dataclass
class SwarmEvent:
    """Immutable-schema event record written to the JSONL ledger and SSE stream."""

    event_id: int
    timestamp: float
    event_type: str
    actor_id: str
    level: str
    role: str
    lane_id: str
    task_id: str
    correlation_id: str
    correlation_kind: str
    cost_usd: float | None
    status: str
    payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.cost_usd = _validate_cost_usd(self.cost_usd)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "actor_id": self.actor_id,
            "level": self.level,
            "role": self.role,
            "lane_id": self.lane_id,
            "task_id": self.task_id,
            "correlation_id": self.correlation_id,
            "correlation_kind": self.correlation_kind,
            "cost_usd": self.cost_usd,
            "status": self.status,
            "payload": self.payload,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> SwarmEvent:
        cost_raw = d.get("cost_usd", None)
        cost_val = _validate_cost_usd(cost_raw)
        payload = d.get("payload")
        if payload is None:
            payload = {}
        return cls(
            event_id=int(d["event_id"]),
            timestamp=float(d["timestamp"]),
            event_type=str(d["event_type"]),
            actor_id=str(d.get("actor_id", "")),
            level=str(d.get("level", "")),
            role=str(d.get("role", "")),
            lane_id=str(d.get("lane_id", "")),
            task_id=str(d.get("task_id", "")),
            correlation_id=str(d.get("correlation_id", "")),
            correlation_kind=str(d.get("correlation_kind", "direct")),
            cost_usd=cost_val,
            status=str(d.get("status", "ok")),
            payload=dict(payload),
        )


def format_sse_frame(frame: dict[str, Any] | SwarmEvent) -> bytes:
    """Serialize a frame dict or SwarmEvent as standard UTF-8 SSE bytes."""
    if isinstance(frame, SwarmEvent):
        event_name = frame.event_type
        event_id: int | None = frame.event_id
        data_obj: Any = frame.to_dict()
    else:
        event_name = str(frame.get("event", "message"))
        raw_id = frame.get("id")
        event_id = int(raw_id) if raw_id is not None else None
        if "data" in frame:
            data_obj = frame["data"]
        else:
            data_obj = {k: v for k, v in frame.items() if k not in ("event", "id")}

    data_json = json.dumps(data_obj, separators=(",", ":"), ensure_ascii=False)
    lines: list[str] = []
    if event_id is not None:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_name}")
    lines.append(f"data: {data_json}")
    return ("\n".join(lines) + "\n\n").encode("utf-8")


class EventSubscriber:
    """Bounded SSE subscriber with drop-oldest backpressure and overflow frames."""

    def __init__(self, maxsize: int = 256, *, min_live_id: int = 0) -> None:
        self._queue: asyncio.Queue[SwarmEvent] = asyncio.Queue(maxsize=max(1, int(maxsize)))
        self._replay_buffer: list[SwarmEvent] = []
        self._min_live_id: int = min_live_id
        self.dropped_count: int = 0
        self.pending_overflow: int = 0
        self.last_event_id: int = min_live_id

    def _enqueue_replay(self, events: list[SwarmEvent]) -> None:
        self._replay_buffer.extend(events)
        if events:
            self.last_event_id = max(self.last_event_id, events[-1].event_id)

    def push(self, event: SwarmEvent) -> None:
        """Non-blocking push; drops oldest queued live event when full."""
        if event.event_id <= self._min_live_id:
            return
        if self._queue.full():
            try:
                self._queue.get_nowait()
                self.dropped_count += 1
                self.pending_overflow += 1
            except asyncio.QueueEmpty:
                pass
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped_count += 1
            self.pending_overflow += 1
            return
        if event.event_id > self.last_event_id:
            self.last_event_id = event.event_id

    async def next_frame(self, timeout: float | None = None) -> dict[str, Any]:
        """Return the next SSE frame dict, prioritizing replay then overflow notices."""
        if self._replay_buffer:
            ev = self._replay_buffer.pop(0)
            if ev.event_id > self.last_event_id:
                self.last_event_id = ev.event_id
            return {"event": ev.event_type, "id": ev.event_id, "data": ev.to_dict()}

        if self.pending_overflow > 0:
            dropped = self.pending_overflow
            self.pending_overflow = 0
            return {
                "event": "overflow",
                "dropped_count": dropped,
                "total_dropped": self.dropped_count,
                "last_event_id": self.last_event_id,
            }

        if timeout is None:
            ev = await self._queue.get()
        else:
            ev = await asyncio.wait_for(self._queue.get(), timeout=timeout)
        if ev.event_id > self.last_event_id:
            self.last_event_id = ev.event_id
        return {"event": ev.event_type, "id": ev.event_id, "data": ev.to_dict()}


def _parse_event_line(raw_line: bytes) -> SwarmEvent | None:
    line = raw_line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line.decode("utf-8"))
        if not isinstance(obj, dict):
            return None
        return SwarmEvent.from_dict(obj)
    except Exception:
        return None


def _file_stat_key(path: Path) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_dev, st.st_ino, st.st_size)
    except OSError:
        return None


class EventBus:
    """Append-only JSONL event bus with batched fsync, crash-safe rotation, and SSE fan-out."""

    format_sse_frame = staticmethod(format_sse_frame)

    def __init__(
        self,
        ledger_path: str | Path,
        *,
        fsync_every_lines: int = 10,
        fsync_interval_s: float = 1.0,
        max_ledger_bytes: int = 10 * 1024 * 1024,
        client_queue_maxsize: int = 256,
        rotate_gzip: bool = True,
        on_event: Callable[[SwarmEvent], Any] | None = None,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.fsync_every_lines = max(1, int(fsync_every_lines))
        self.fsync_interval_s = max(0.01, float(fsync_interval_s))
        self.max_ledger_bytes = max(1, int(max_ledger_bytes))
        self.client_queue_maxsize = max(1, int(client_queue_maxsize))
        self.rotate_gzip = bool(rotate_gzip)
        self.on_event = on_event

        self._archive_re = re.compile(
            _ARCHIVE_PATTERN_TEMPLATE.format(stem=re.escape(self.ledger_path.stem))
        )
        self._next_event_id: int = 1
        self._rotation_seq: int = 0
        self._running: bool = False
        self._stopped: bool = False

        self._writer_queue: asyncio.Queue[tuple[int, bytes] | None] = asyncio.Queue()
        self._writer_task: asyncio.Task[None] | None = None
        self._writer_error: BaseException | None = None
        self._flush_event: asyncio.Event = asyncio.Event()
        self._rotate_lock: asyncio.Lock = asyncio.Lock()
        self._fd: int | None = None
        self._bytes_written: int = 0

        self.callback_errors: int = 0
        self.last_callback_error: BaseException | None = None
        self._callback_queue: asyncio.Queue[SwarmEvent | None] = asyncio.Queue()
        self._callback_task: asyncio.Task[None] | None = None

        self._in_flight: dict[int, SwarmEvent] = {}
        self._subscribers: list[EventSubscriber] = []

    def _list_archives(self) -> list[tuple[int, int, Path]]:
        """Return rotated archives sorted chronologically by (ts_ms, seq)."""
        parent = self.ledger_path.parent
        if not parent.exists():
            return []
        found: list[tuple[int, int, Path]] = []
        try:
            entries = list(parent.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.is_file():
                continue
            m = self._archive_re.match(entry.name)
            if not m:
                continue
            ts_ms = int(m.group(1))
            seq = int(m.group(2))
            found.append((ts_ms, seq, entry))
        found.sort(key=lambda item: (item[0], item[1], item[2].name))
        return found

    def _read_events_from_file(self, path: Path, last_event_id: int) -> list[SwarmEvent]:
        events: list[SwarmEvent] = []
        if not path.exists():
            return events
        opener = gzip.open if path.suffix == ".gz" else open
        try:
            with opener(path, "rb") as fh:
                for raw_line in fh:
                    if not raw_line.endswith(b"\n"):
                        # Skip potentially partial trailing line
                        ev = _parse_event_line(raw_line)
                        if ev is not None and ev.event_id > last_event_id:
                            events.append(ev)
                        continue
                    ev = _parse_event_line(raw_line)
                    if ev is not None and ev.event_id > last_event_id:
                        events.append(ev)
        except OSError:
            return events
        except EOFError:
            return events
        return events

    def read_events_since(self, last_event_id: int = 0) -> list[SwarmEvent]:
        """Read all rotated archives + active ledger for event_id > last_event_id."""
        seen: dict[int, SwarmEvent] = {}
        for _, _, archive_path in self._list_archives():
            for ev in self._read_events_from_file(archive_path, last_event_id):
                seen[ev.event_id] = ev
        for ev in self._read_events_from_file(self.ledger_path, last_event_id):
            seen[ev.event_id] = ev
        return [seen[eid] for eid in sorted(seen)]

    def _open_ledger_fd(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_APPEND | os.O_WRONLY
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        self._fd = os.open(str(self.ledger_path), flags, 0o644)
        try:
            self._bytes_written = os.fstat(self._fd).st_size
        except OSError:
            self._bytes_written = 0

    def _close_ledger_fd(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                os.fsync(fd)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass

    def _flush_pending_batch(self, batch: list[tuple[int, bytes]]) -> None:
        if not batch:
            return
        if self._fd is None:
            self._open_ledger_fd()
        assert self._fd is not None
        data = b"".join(line for _, line in batch)
        view = memoryview(data)
        total = 0
        while total < len(data):
            written = os.write(self._fd, view[total:])
            total += written
        self._bytes_written += total
        try:
            os.fsync(self._fd)
        except OSError:
            pass
        for event_id, _ in batch:
            self._in_flight.pop(event_id, None)

    def _ensure_callback_task(self) -> None:
        if self.on_event is not None and (
            self._callback_task is None or self._callback_task.done()
        ):
            self._callback_task = asyncio.create_task(self._callback_loop())

    async def _callback_loop(self) -> None:
        while True:
            ev = await self._callback_queue.get()
            if ev is None:
                break
            callback = self.on_event
            if callback is None:
                continue
            try:
                await asyncio.to_thread(callback, ev)
            except Exception as exc:
                self.callback_errors += 1
                self.last_callback_error = exc
                logger.exception(
                    "EventBus on_event callback failed for event_id=%s",
                    ev.event_id,
                )

    async def _writer_loop(self) -> None:
        pending: list[tuple[int, bytes]] = []
        last_fsync = time.monotonic()
        stop_requested = False

        try:
            while not stop_requested:
                timeout = max(0.01, self.fsync_interval_s - (time.monotonic() - last_fsync))
                try:
                    item = await asyncio.wait_for(self._writer_queue.get(), timeout=timeout)
                except asyncio.TimeoutError:
                    item = None
                    if pending:
                        self._flush_pending_batch(pending)
                        pending.clear()
                        last_fsync = time.monotonic()
                    continue

                if item is None:
                    stop_requested = True
                else:
                    pending.append(item)

                # Drain any already-queued items without blocking
                while True:
                    try:
                        nxt = self._writer_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if nxt is None:
                        stop_requested = True
                        break
                    pending.append(nxt)

                now = time.monotonic()
                if pending and (
                    stop_requested
                    or len(pending) >= self.fsync_every_lines
                    or (now - last_fsync) >= self.fsync_interval_s
                    or self._flush_event.is_set()
                ):
                    self._flush_pending_batch(pending)
                    pending.clear()
                    last_fsync = now

            if pending:
                self._flush_pending_batch(pending)
                pending.clear()
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            self._writer_error = exc
            self._running = False
            raise

    async def start(self) -> None:
        """Idempotently initialize the ledger and start the background writer task."""
        if self._running:
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        existing = self.read_events_since(0)
        if existing:
            self._next_event_id = max(self._next_event_id, existing[-1].event_id + 1)
        archives = self._list_archives()
        if archives:
            self._rotation_seq = max(self._rotation_seq, max(seq for _, seq, _ in archives))
        self._stopped = False
        self._writer_error = None
        self._open_ledger_fd()
        self._running = True
        self._writer_task = asyncio.create_task(self._writer_loop())
        self._ensure_callback_task()

    async def stop(self) -> None:
        """Idempotently drain all queued events, fsync, and close the ledger."""
        if self._stopped and not self._running:
            return
        self._running = False
        self._stopped = True
        if self._writer_task is not None:
            await self._writer_queue.put(None)
            try:
                await self._writer_task
            finally:
                self._writer_task = None
        if self._callback_task is not None:
            await self._callback_queue.put(None)
            try:
                await self._callback_task
            finally:
                self._callback_task = None
        self._close_ledger_fd()

    async def emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        cost_usd: float | None = None,
        status: str = "ok",
        actor: ActorContext | None = None,
        lane_id: str | None = None,
        task_id: str | None = None,
        correlation_id: str | None = None,
        correlation_kind: str | None = None,
    ) -> SwarmEvent:
        """Emit an event with synchronous actor attribution before any await."""
        # Capture actor context synchronously BEFORE any await point.
        ctx = actor if actor is not None else _CURRENT_ACTOR.get()
        validated_cost = _validate_cost_usd(cost_usd)

        if self._stopped and not self._running:
            raise RuntimeError("EventBus has been stopped")
        if self._writer_error is not None:
            raise RuntimeError(
                f"EventBus persistence failed: {self._writer_error}"
            ) from self._writer_error
        if not self._running:
            await self.start()
        if self._writer_task is None or self._writer_task.done():
            raise RuntimeError("EventBus writer task is not running")

        event_id = self._next_event_id
        self._next_event_id += 1

        ev = SwarmEvent(
            event_id=event_id,
            timestamp=time.time(),
            event_type=str(event_type),
            actor_id=ctx.actor_id if ctx is not None else "",
            level=ctx.level if ctx is not None else "",
            role=ctx.role if ctx is not None else "",
            lane_id=lane_id if lane_id is not None else (ctx.lane_id if ctx is not None else ""),
            task_id=task_id if task_id is not None else (ctx.task_id if ctx is not None else ""),
            correlation_id=(
                correlation_id
                if correlation_id is not None
                else (ctx.correlation_id if ctx is not None else "")
            ),
            correlation_kind=(
                correlation_kind
                if correlation_kind is not None
                else (ctx.correlation_kind if ctx is not None else "direct")
            ),
            cost_usd=validated_cost,
            status=str(status),
            payload=dict(payload) if payload is not None else {},
        )

        raw_line = (
            json.dumps(ev.to_dict(), separators=(",", ":"), ensure_ascii=False) + "\n"
        ).encode("utf-8")

        self._in_flight[ev.event_id] = ev
        self._writer_queue.put_nowait((ev.event_id, raw_line))

        for sub in tuple(self._subscribers):
            sub.push(ev)

        if self.on_event is not None:
            self._ensure_callback_task()
            self._callback_queue.put_nowait(ev)

        return ev

    async def rotate_ledger(self) -> Path:
        """Crash-safe ledger rotation (flush -> fsync -> close -> os.replace -> reopen)."""
        async with self._rotate_lock:
            if not self._running and not self._stopped:
                await self.start()

            # Stop writer task temporarily so queued lines are completely flushed
            # and the fd is closed BEFORE os.replace (required on Windows).
            was_running = self._running
            if self._writer_task is not None:
                self._flush_event.set()
                await self._writer_queue.put(None)
                await self._writer_task
                self._writer_task = None
                self._flush_event.clear()

            self._close_ledger_fd()

            ts_ms = int(time.time() * 1000)
            self._rotation_seq += 1
            seq = self._rotation_seq
            archive_jsonl = self.ledger_path.parent / (
                f"{self.ledger_path.stem}.{ts_ms}.{seq:06d}.jsonl"
            )

            try:
                if self.ledger_path.exists():
                    os.replace(self.ledger_path, archive_jsonl)
                else:
                    archive_jsonl.write_bytes(b"")

                final_archive = archive_jsonl
                if self.rotate_gzip:
                    tmp_gz = archive_jsonl.with_suffix(".jsonl.gz.tmp")
                    gz_path = archive_jsonl.with_suffix(".jsonl.gz")
                    with open(archive_jsonl, "rb") as src, gzip.open(tmp_gz, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    with open(tmp_gz, "r+b") as fh:
                        fh.flush()
                        os.fsync(fh.fileno())
                    os.replace(tmp_gz, gz_path)
                    try:
                        archive_jsonl.unlink()
                    except OSError:
                        pass
                    final_archive = gz_path

                if was_running:
                    self._open_ledger_fd()
                    self._writer_task = asyncio.create_task(self._writer_loop())
            except BaseException as exc:
                if was_running:
                    try:
                        if self._fd is None:
                            self._open_ledger_fd()
                        if self._writer_task is None or self._writer_task.done():
                            self._writer_task = asyncio.create_task(self._writer_loop())
                    except BaseException as recover_exc:
                        self._running = False
                        self._writer_error = exc
                        logger.exception(
                            "EventBus failed to recover writer after rotation failure: %s",
                            recover_exc,
                        )
                raise

            return final_archive

    def subscribe(
        self,
        *,
        last_event_id: int | None = None,
        maxsize: int | None = None,
    ) -> EventSubscriber:
        """Create a bounded subscriber, optionally replaying events > last_event_id."""
        qmax = self.client_queue_maxsize if maxsize is None else maxsize
        if last_event_id is None:
            min_live_id = self._next_event_id - 1
            sub = EventSubscriber(maxsize=qmax, min_live_id=min_live_id)
            self._subscribers.append(sub)
            return sub

        # Merge persisted ledger events + in-flight events > last_event_id
        merged: dict[int, SwarmEvent] = {}
        for ev in self.read_events_since(last_event_id):
            merged[ev.event_id] = ev
        for eid, ev in self._in_flight.items():
            if eid > last_event_id:
                merged[eid] = ev

        ordered = [merged[eid] for eid in sorted(merged)]
        min_live_id = ordered[-1].event_id if ordered else last_event_id
        sub = EventSubscriber(maxsize=qmax, min_live_id=min_live_id)
        if ordered:
            sub._enqueue_replay(ordered)
        self._subscribers.append(sub)
        return sub

    def unsubscribe(self, subscriber: EventSubscriber) -> None:
        """Remove a subscriber from live fan-out."""
        try:
            self._subscribers.remove(subscriber)
        except ValueError:
            pass

    async def tail_ledger(
        self,
        *,
        last_event_id: int = 0,
        poll_interval_s: float = 0.02,
    ) -> AsyncIterator[SwarmEvent]:
        """Inode-aware async ledger tailer that handles atomic rename rotations."""
        last_seen_id = int(last_event_id)
        offset = 0
        last_dev_ino: tuple[int, int] | None = None
        last_archives = tuple(p.name for _, _, p in self._list_archives())
        stat_info = _file_stat_key(self.ledger_path)
        if stat_info is not None:
            last_dev_ino = (stat_info[0], stat_info[1])
            offset = stat_info[2]

        # Initial catch-up across rotated archives + active ledger
        initial = self.read_events_since(last_seen_id)
        for ev in initial:
            if ev.event_id > last_seen_id:
                last_seen_id = ev.event_id
                yield ev

        while True:
            await asyncio.sleep(poll_interval_s)

            current_archives = tuple(p.name for _, _, p in self._list_archives())
            stat_info = _file_stat_key(self.ledger_path)

            rotated_or_truncated = current_archives != last_archives
            if stat_info is not None:
                dev_ino = (stat_info[0], stat_info[1])
                size = stat_info[2]
                if last_dev_ino is not None and dev_ino != last_dev_ino:
                    rotated_or_truncated = True
                elif size < offset:
                    rotated_or_truncated = True
            else:
                dev_ino = None
                size = 0

            if rotated_or_truncated:
                # Re-sync across archives + active ledger to guarantee 0 lost / 0 duplicate events
                last_archives = current_archives
                pre_stat = _file_stat_key(self.ledger_path)
                if pre_stat is not None:
                    last_dev_ino = (pre_stat[0], pre_stat[1])
                    offset = pre_stat[2]
                else:
                    last_dev_ino = None
                    offset = 0
                for ev in self.read_events_since(last_seen_id):
                    if ev.event_id > last_seen_id:
                        last_seen_id = ev.event_id
                        yield ev
                continue

            if stat_info is None or size <= offset:
                continue

            # Open, read complete newline-terminated lines, and close immediately (Windows-safe)
            try:
                with open(self.ledger_path, "rb") as fh:
                    fh.seek(offset)
                    chunk = fh.read()
            except OSError:
                continue

            last_nl = chunk.rfind(b"\n")
            if last_nl == -1:
                continue

            complete = chunk[: last_nl + 1]
            offset += len(complete)
            last_dev_ino = dev_ino

            for raw_line in complete.splitlines():
                ev = _parse_event_line(raw_line)
                if ev is not None and ev.event_id > last_seen_id:
                    last_seen_id = ev.event_id
                    yield ev
