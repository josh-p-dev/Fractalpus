"""Zero-restart hot-reload watcher for MCP tool and resource catalogs.

Tracks ``upgrade_epoch.json`` and SmartScript manifest files using
content-hash fingerprinting so identical rewrites never emit spurious
notifications. Pure Python 3.10+ stdlib only.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

TOOLS_LIST_CHANGED_METHOD = "notifications/tools/list_changed"
RESOURCES_LIST_CHANGED_METHOD = "notifications/resources/list_changed"

DEFAULT_POLL_INTERVAL_S = 0.05
DEFAULT_DEBOUNCE_S = 0.05

NotificationListener = Callable[[dict[str, Any]], Any]


def build_tools_list_changed_notification() -> dict[str, str]:
    """Build an MCP JSON-RPC 2.0 ``notifications/tools/list_changed`` notification."""
    return {
        "jsonrpc": "2.0",
        "method": TOOLS_LIST_CHANGED_METHOD,
    }


def build_resources_list_changed_notification() -> dict[str, str]:
    """Build an MCP JSON-RPC 2.0 ``notifications/resources/list_changed`` notification."""
    return {
        "jsonrpc": "2.0",
        "method": RESOURCES_LIST_CHANGED_METHOD,
    }


@dataclass(frozen=True)
class FileFingerprint:
    """Stat + SHA-256 content fingerprint for a single watched file."""

    mtime_ns: int
    size: int
    sha256: str


@dataclass(frozen=True)
class HotReloadEvent:
    """Describes a detected delta on watched epoch or SmartScript manifest files."""

    epoch_changed: bool
    changed_manifests: tuple[str, ...] = ()
    removed_manifests: tuple[str, ...] = ()
    timestamp: float = field(default_factory=time.time)

    @property
    def tools_changed(self) -> bool:
        return self.epoch_changed or bool(self.changed_manifests) or bool(self.removed_manifests)

    @property
    def resources_changed(self) -> bool:
        return bool(self.changed_manifests) or bool(self.removed_manifests)

    @property
    def changed_paths(self) -> tuple[str, ...]:
        return self.changed_manifests + self.removed_manifests


ChangeCallback = Callable[[HotReloadEvent], Any]


def _fingerprint_file(path: Path) -> FileFingerprint | None:
    """Compute a ``FileFingerprint`` for ``path``, returning ``None`` if unreadable."""
    try:
        st = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None
    return FileFingerprint(mtime_ns=st.st_mtime_ns, size=st.st_size, sha256=digest)


def _content_changed(prev: FileFingerprint | None, curr: FileFingerprint | None) -> bool:
    """Return True only when presence or SHA-256 content actually changed."""
    if prev is None and curr is None:
        return False
    if prev is None or curr is None:
        return True
    return prev.sha256 != curr.sha256


class HotReloadWatcher:
    """Daemon-thread watcher for ``upgrade_epoch.json`` and SmartScript manifests."""

    def __init__(
        self,
        *,
        epoch_path: Path | None = None,
        manifest_dirs: Iterable[Path] = (),
        manifest_patterns: tuple[str, ...] = ("*.json", "*.toml", "*.yaml", "*.yml"),
        poll_interval_s: float = DEFAULT_POLL_INTERVAL_S,
        debounce_s: float = DEFAULT_DEBOUNCE_S,
    ) -> None:
        self.epoch_path = Path(epoch_path).resolve() if epoch_path is not None else None
        self.manifest_dirs = tuple(Path(d).resolve() for d in manifest_dirs)
        self.manifest_patterns = tuple(manifest_patterns)
        self.poll_interval_s = max(0.01, float(poll_interval_s))
        self.debounce_s = max(0.0, float(debounce_s))

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

        self._epoch_fp: FileFingerprint | None = None
        self._manifest_fps: dict[str, FileFingerprint] = {}

        self._listeners: list[NotificationListener] = []
        self._change_callbacks: list[ChangeCallback] = []
        self._pending_event: HotReloadEvent | None = None
        self._pending_since: float | None = None

    def register_listener(self, listener: NotificationListener) -> None:
        """Subscribe a JSON-RPC notification callback (stdio or HTTP session)."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    def unregister_listener(self, listener: NotificationListener) -> None:
        """Unsubscribe a previously registered notification callback."""
        with self._lock:
            try:
                self._listeners.remove(listener)
            except ValueError:
                pass

    def register_change_callback(self, callback: ChangeCallback) -> None:
        """Register an internal catalog-refresh callback invoked before notifications."""
        with self._lock:
            if callback not in self._change_callbacks:
                self._change_callbacks.append(callback)

    def unregister_change_callback(self, callback: ChangeCallback) -> None:
        """Remove a previously registered change callback."""
        with self._lock:
            try:
                self._change_callbacks.remove(callback)
            except ValueError:
                pass

    def _scan_manifest_paths(self) -> dict[str, FileFingerprint]:
        fps: dict[str, FileFingerprint] = {}
        for directory in self.manifest_dirs:
            if not directory.is_dir():
                continue
            for pattern in self.manifest_patterns:
                try:
                    candidates = sorted(directory.rglob(pattern))
                except OSError:
                    continue
                for path in candidates:
                    if not path.is_file():
                        continue
                    fp = _fingerprint_file(path)
                    if fp is not None:
                        fps[str(path)] = fp
        return fps

    def snapshot_baseline(self) -> None:
        """Capture the initial baseline fingerprints without emitting events."""
        epoch_fp = _fingerprint_file(self.epoch_path) if self.epoch_path is not None else None
        manifest_fps = self._scan_manifest_paths()
        with self._lock:
            self._epoch_fp = epoch_fp
            self._manifest_fps = manifest_fps
            self._pending_event = None
            self._pending_since = None

    def check_once(self) -> HotReloadEvent | None:
        """Compare current fingerprints against baseline and return a delta if any."""
        curr_epoch = _fingerprint_file(self.epoch_path) if self.epoch_path is not None else None
        curr_manifests = self._scan_manifest_paths()

        with self._lock:
            prev_epoch = self._epoch_fp
            prev_manifests = self._manifest_fps

            epoch_changed = _content_changed(prev_epoch, curr_epoch)
            changed: list[str] = []
            removed: list[str] = []

            for key, fp in curr_manifests.items():
                if _content_changed(prev_manifests.get(key), fp):
                    changed.append(key)
            for key in prev_manifests:
                if key not in curr_manifests:
                    removed.append(key)

            # Always advance stored fingerprints (even if only mtime changed)
            self._epoch_fp = curr_epoch
            self._manifest_fps = curr_manifests

        if not epoch_changed and not changed and not removed:
            return None

        return HotReloadEvent(
            epoch_changed=epoch_changed,
            changed_manifests=tuple(sorted(changed)),
            removed_manifests=tuple(sorted(removed)),
        )

    def _merge_events(self, existing: HotReloadEvent | None, incoming: HotReloadEvent) -> HotReloadEvent:
        if existing is None:
            return incoming
        return HotReloadEvent(
            epoch_changed=existing.epoch_changed or incoming.epoch_changed,
            changed_manifests=tuple(sorted(set(existing.changed_manifests) | set(incoming.changed_manifests))),
            removed_manifests=tuple(sorted(set(existing.removed_manifests) | set(incoming.removed_manifests))),
            timestamp=incoming.timestamp,
        )

    def dispatch_event(self, event: HotReloadEvent) -> None:
        """Invoke change callbacks and emit MCP JSON-RPC 2.0 notifications."""
        with self._lock:
            callbacks = list(self._change_callbacks)
            listeners = list(self._listeners)

        for cb in callbacks:
            try:
                cb(event)
            except Exception as exc:  # noqa: BLE001 - fail-open listener isolation
                logger.warning("Hot-reload change callback failed: %s", exc)

        notifications: list[dict[str, str]] = []
        if event.tools_changed:
            notifications.append(build_tools_list_changed_notification())
        if event.resources_changed:
            notifications.append(build_resources_list_changed_notification())

        for note in notifications:
            for listener in listeners:
                try:
                    listener(dict(note))
                except Exception as exc:  # noqa: BLE001 - fail-open listener isolation
                    logger.warning("Hot-reload notification listener failed: %s", exc)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            event = self.check_once()
            now = time.monotonic()
            to_dispatch: HotReloadEvent | None = None

            with self._lock:
                if event is not None:
                    self._pending_event = self._merge_events(self._pending_event, event)
                    self._pending_since = now
                if (
                    self._pending_event is not None
                    and self._pending_since is not None
                    and (now - self._pending_since) >= self.debounce_s
                ):
                    to_dispatch = self._pending_event
                    self._pending_event = None
                    self._pending_since = None

            if to_dispatch is not None:
                self.dispatch_event(to_dispatch)

            self._stop_event.wait(self.poll_interval_s)

    def start(self) -> None:
        """Start the background daemon watcher thread (idempotent)."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self.snapshot_baseline()
            thread = threading.Thread(
                target=self._run_loop,
                name="fractalpus-mcp-hot-reload",
                daemon=True,
            )
            self._thread = thread
            thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Signal the watcher thread to stop and wait for clean exit."""
        self._stop_event.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    @property
    def is_running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()


__all__ = [
    "DEFAULT_DEBOUNCE_S",
    "DEFAULT_POLL_INTERVAL_S",
    "RESOURCES_LIST_CHANGED_METHOD",
    "TOOLS_LIST_CHANGED_METHOD",
    "ChangeCallback",
    "FileFingerprint",
    "HotReloadEvent",
    "HotReloadWatcher",
    "NotificationListener",
    "build_resources_list_changed_notification",
    "build_tools_list_changed_notification",
]
