"""Hardware seat broker with strict input purity gating and shared world-state fabric.

Coordinates concurrent disjoint hardware seats across isolated Windows virtual
desktops (`windows_isolated`) and Linux uinput seats (`linux_uinput`) while
forbidding shortcut/scripting APIs and Desktop-1 hijacking.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any


class SeatPlane(str, Enum):
    """Supported hardware-input seat planes."""

    WINDOWS_ISOLATED = "windows_isolated"
    LINUX_UINPUT = "linux_uinput"
    DOCKER_GPU_SEAT = "docker_gpu_seat"


BANNED_INPUT_SHORTCUTS: tuple[str, ...] = (
    "bpy",
    "wm_settext",
    "cdp runtime.evaluate",
    "cdp",
    "fluidsynth",
    "reaper -renderproject",
    "osc",
    "urllib",
)

ALLOWED_HARDWARE_INPUT_METHODS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_down",
        "key_up",
        "send_input",
        "uinput",
    }
)


class InputPurityError(ValueError):
    """Raised when a non-hardware shortcut or disallowed input method is attempted."""


def validate_input_purity(method: str) -> None:
    """Validate that an input method is a genuine OS hardware input primitive.

    Rejects banned shortcut/scripting/IPC drivers (case-insensitive) and any
    unrecognized method outside ``ALLOWED_HARDWARE_INPUT_METHODS``.
    """
    if not isinstance(method, str) or not method.strip():
        raise InputPurityError("Input method must be a non-empty string")

    raw_lower = method.strip().lower()
    for banned in BANNED_INPUT_SHORTCUTS:
        if banned in raw_lower:
            raise InputPurityError(
                f"Banned non-hardware input shortcut rejected: {method!r} (matched {banned!r})"
            )

    if raw_lower not in ALLOWED_HARDWARE_INPUT_METHODS:
        raise InputPurityError(
            f"Unrecognized hardware input method rejected: {method!r}; "
            f"allowed={sorted(ALLOWED_HARDWARE_INPUT_METHODS)}"
        )


def input_purity_gate(method: str) -> str:
    """Enforce input purity and return the normalized hardware input method name."""
    validate_input_purity(method)
    return method.strip().lower()


@dataclass(frozen=True)
class SeatLease:
    """Active lease representing an exclusively owned hardware seat."""

    seat_id: str
    plane: SeatPlane
    surface_id: str
    display_id: int
    isolated: bool
    acquired_at_ms: int
    owner_id: str


@dataclass(frozen=True)
class WorldStateEntry:
    """Single seat's published entry in the shared Blood S0 World-State Fabric."""

    seat_id: str
    plane: SeatPlane
    revision: int
    dirty_tiles: tuple[str, ...]
    frame_hash: str
    timestamp_ms: int

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["plane"] = self.plane.value
        payload["dirty_tiles"] = list(self.dirty_tiles)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> WorldStateEntry:
        return cls(
            seat_id=str(data["seat_id"]),
            plane=SeatPlane(str(data["plane"])),
            revision=int(data["revision"]),
            dirty_tiles=tuple(str(tile) for tile in data.get("dirty_tiles", ())),
            frame_hash=str(data["frame_hash"]),
            timestamp_ms=int(data["timestamp_ms"]),
        )


def _now_ms() -> int:
    return int(time.time() * 1000)


class HardwareSeatBroker:
    """Thread-safe broker for disjoint isolated hardware seats and shared world state."""

    def __init__(self, state_path: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._leases: dict[str, SeatLease] = {}
        self._active_displays: dict[tuple[SeatPlane, int], str] = {}
        self._next_display_id: dict[SeatPlane, int] = {
            SeatPlane.WINDOWS_ISOLATED: 2,
            SeatPlane.LINUX_UINPUT: 100,
            SeatPlane.DOCKER_GPU_SEAT: 100,
        }
        self._world_state: dict[str, WorldStateEntry] = {}
        self._revision = 0
        self._dispatch_log: list[dict[str, Any]] = []
        self._state_path = Path(state_path) if state_path is not None else None
        if self._state_path is not None and self._state_path.exists():
            self._load_state_locked()

    def _load_state_locked(self) -> None:
        assert self._state_path is not None
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        self._revision = int(raw.get("revision", 0))
        entries = raw.get("entries", {})
        for seat_id, item in entries.items():
            self._world_state[seat_id] = WorldStateEntry.from_dict(item)

    def _persist_state_locked(self) -> None:
        if self._state_path is None:
            return
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "revision": self._revision,
            "entries": {seat_id: entry.to_dict() for seat_id, entry in self._world_state.items()},
        }
        tmp_path = self._state_path.with_suffix(self._state_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        tmp_path.replace(self._state_path)

    def acquire_seat(
        self,
        plane: SeatPlane | str = SeatPlane.WINDOWS_ISOLATED,
        *,
        owner_id: str | None = None,
        surface_id: str | None = None,
        display_id: int | None = None,
        desktop_id: int | None = None,
        is_primary_desktop: bool = False,
        isolated: bool = True,
        seat_id: str | None = None,
    ) -> SeatLease:
        """Allocate a disjoint hardware seat lease.

        Explicitly refuses Desktop-1 / primary interactive desktop hijacking
        whenever ``isolated=True``.
        """
        resolved_plane = SeatPlane(plane)
        if isolated and (is_primary_desktop or desktop_id == 1 or display_id == 1):
            raise PermissionError(
                "Refusing to hijack Desktop-1 / primary interactive desktop when isolated=True"
            )

        with self._lock:
            resolved_seat_id = seat_id or f"{resolved_plane.value}-{uuid.uuid4().hex[:12]}"
            if resolved_seat_id in self._leases:
                raise ValueError(f"Seat {resolved_seat_id!r} is already leased")

            chosen_display = display_id
            if chosen_display is None:
                candidate = self._next_display_id[resolved_plane]
                while (resolved_plane, candidate) in self._active_displays or (
                    isolated and candidate == 1
                ):
                    candidate += 1
                chosen_display = candidate
                self._next_display_id[resolved_plane] = candidate + 1
            elif (resolved_plane, chosen_display) in self._active_displays:
                holder = self._active_displays[(resolved_plane, chosen_display)]
                raise ValueError(
                    f"Display {chosen_display} on plane {resolved_plane.value!r} "
                    f"is already leased by {holder!r}"
                )

            lease = SeatLease(
                seat_id=resolved_seat_id,
                plane=resolved_plane,
                surface_id=surface_id or f"surface-{resolved_plane.value}-{chosen_display}",
                display_id=chosen_display,
                isolated=isolated,
                acquired_at_ms=_now_ms(),
                owner_id=owner_id or resolved_seat_id,
            )
            self._leases[resolved_seat_id] = lease
            self._active_displays[(resolved_plane, chosen_display)] = resolved_seat_id
            return lease

    def release_seat(self, seat_id: str) -> bool:
        """Release a previously leased seat, returning True if it was active."""
        with self._lock:
            lease = self._leases.pop(seat_id, None)
            if lease is None:
                return False
            self._active_displays.pop((lease.plane, lease.display_id), None)
            if lease.display_id >= 2 and lease.display_id < self._next_display_id[lease.plane]:
                self._next_display_id[lease.plane] = lease.display_id
            return True

    def active_leases(self) -> list[SeatLease]:
        """Return a snapshot of all currently leased seats."""
        with self._lock:
            return list(self._leases.values())

    def dispatch_hardware_input(
        self,
        seat_id: str,
        method: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Gate and record a genuine OS hardware input dispatch for a leased seat."""
        normalized_method = input_purity_gate(method)
        with self._lock:
            lease = self._leases.get(seat_id)
            if lease is None:
                raise KeyError(f"Seat {seat_id!r} is not currently leased")
            event = {
                "seat_id": lease.seat_id,
                "plane": lease.plane.value,
                "surface_id": lease.surface_id,
                "display_id": lease.display_id,
                "method": normalized_method,
                "payload": dict(payload) if payload is not None else {},
                "input_purity_verified": True,
                "timestamp_ms": _now_ms(),
            }
            self._dispatch_log.append(event)
            return event

    def publish_world_state(
        self,
        seat_id: str,
        *,
        plane: SeatPlane | str | None = None,
        dirty_tiles: tuple[str, ...] | list[str] = (),
        frame_hash: str,
        timestamp_ms: int | None = None,
    ) -> WorldStateEntry:
        """Publish a frame update into the shared Blood S0 World-State Fabric."""
        with self._lock:
            resolved_plane: SeatPlane
            if plane is not None:
                resolved_plane = SeatPlane(plane)
            elif seat_id in self._leases:
                resolved_plane = self._leases[seat_id].plane
            else:
                raise KeyError(f"Cannot infer plane for unleased seat {seat_id!r}")

            self._revision += 1
            entry = WorldStateEntry(
                seat_id=seat_id,
                plane=resolved_plane,
                revision=self._revision,
                dirty_tiles=tuple(str(tile) for tile in dirty_tiles),
                frame_hash=str(frame_hash),
                timestamp_ms=_now_ms() if timestamp_ms is None else int(timestamp_ms),
            )
            self._world_state[seat_id] = entry
            self._persist_state_locked()
            return entry

    def read_world_state(self, seat_id: str) -> WorldStateEntry | None:
        """Read the latest shared world-state entry for ``seat_id``."""
        with self._lock:
            return self._world_state.get(seat_id)

    def snapshot_world_state(self) -> dict[str, WorldStateEntry]:
        """Return a shallow copy of the entire shared world-state fabric."""
        with self._lock:
            return dict(self._world_state)

    def dispatch_history(self) -> list[dict[str, Any]]:
        """Return a snapshot of all verified hardware input dispatches."""
        with self._lock:
            return list(self._dispatch_log)

    def create_docker_seat_runtime(self, **kwargs: Any) -> DockerSeatRuntime:
        """Instantiate a ``DockerSeatRuntime`` wired to this broker's plane."""
        return DockerSeatRuntime(**kwargs)


def build_ghost_handsd_bench_command(
    *,
    binary: str = "ghost-handsd",
    addr: str = "127.0.0.1:0",
    iterations: int = 10,
    plane: SeatPlane | str = SeatPlane.WINDOWS_ISOLATED,
) -> list[str]:
    """Build the CLI invocation for running a real hardware-input ``ghost-handsd`` bench."""
    resolved_plane = SeatPlane(plane)
    return [
        binary,
        "bench",
        "--addr",
        addr,
        "--iterations",
        str(int(iterations)),
        "--plane",
        resolved_plane.value,
    ]


def run_ghost_handsd_bench(
    *,
    binary: str = "ghost-handsd",
    addr: str = "127.0.0.1:0",
    iterations: int = 10,
    plane: SeatPlane | str = SeatPlane.WINDOWS_ISOLATED,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute ``ghost-handsd bench`` and parse its JSON result."""
    cmd = build_ghost_handsd_bench_command(
        binary=binary,
        addr=addr,
        iterations=iterations,
        plane=plane,
    )
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=True,
        timeout=timeout_s,
    )
    return json.loads(proc.stdout)


from fractalpus.ghost_hands.docker_seat_runtime import DockerSeatRuntime

