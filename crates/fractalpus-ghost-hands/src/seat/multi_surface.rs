use std::collections::{HashMap, HashSet};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};

use super::arbiter::SeatArbiter;
use super::types::ObjectKey;

pub use crate::world_state::SurfaceRef;

/// Hardware-input execution plane for an isolated seat.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum SeatPlane {
    /// Windows isolated/synthetic seat plane (non-Desktop-1).
    WindowsIsolated,
    /// WSL2/Docker GPU X11/Wayland + `uinput` plane.
    LinuxUinput,
}

impl SeatPlane {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::WindowsIsolated => "windows_isolated",
            Self::LinuxUinput => "linux_uinput",
        }
    }
}

/// Request to lease an isolated hardware-input seat.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SeatLeaseRequest {
    pub seat_id: u64,
    pub plane: SeatPlane,
    pub display_id: u32,
    pub desktop_id: u32,
    pub is_primary_desktop: bool,
    pub surface_id: SurfaceId,
}

/// Active exclusive lease on an isolated hardware-input seat.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HardwareSeatLease {
    pub seat_id: u64,
    pub plane: SeatPlane,
    pub display_id: u32,
    pub desktop_id: u32,
    pub surface_id: SurfaceId,
    pub input_method: String,
}

/// Shared Blood S0 World-State Fabric publication record for a seat.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct WorldStateFabricEntry {
    pub revision: u64,
    pub dirty_tiles: usize,
    pub frame_hash: u64,
    pub timestamp_ms: u64,
    pub seat_id: u64,
    pub plane: SeatPlane,
}

const BANNED_SHORTCUT_PATTERNS: &[&str] = &[
    "bpy",
    "wm_settext",
    "cdp",
    "runtime.evaluate",
    "fluidsynth",
    "reaper -renderproject",
    "osc",
    "urllib",
];

const ALLOWED_HARDWARE_METHODS: &[&str] = &[
    "mouse_move",
    "mouse_click",
    "mouse_drag",
    "mouse_scroll",
    "key_press",
    "send_input",
    "uinput",
];

/// Input purity gate: enforces genuine hardware-input methods and rejects
/// banned scripting/API shortcuts (`bpy`, `WM_SETTEXT`, `CDP Runtime.evaluate`,
/// `fluidsynth`, `reaper -renderproject`, `osc`, `urllib`, etc.).
pub fn validate_input_purity(method: &str) -> Result<(), String> {
    let normalized = method.trim().to_ascii_lowercase();
    if normalized.is_empty() {
        return Err("input_purity_rejected: empty input method".to_string());
    }
    for banned in BANNED_SHORTCUT_PATTERNS {
        if normalized.contains(banned) {
            return Err(format!(
                "input_purity_rejected: banned shortcut method '{method}' matched '{banned}'"
            ));
        }
    }
    if ALLOWED_HARDWARE_METHODS.contains(&normalized.as_str()) {
        Ok(())
    } else {
        Err(format!(
            "input_purity_rejected: unrecognized non-hardware method '{method}'"
        ))
    }
}

/// Identifies a distinct display/window surface for concurrent arbitration.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct SurfaceId {
    pub display_id: u32,
    pub hwnd: u64,
}

impl SurfaceId {
    pub const fn new(display_id: u32, hwnd: u64) -> Self {
        Self { display_id, hwnd }
    }
}

impl From<SurfaceId> for SurfaceRef {
    fn from(id: SurfaceId) -> Self {
        SurfaceRef::from_display_hwnd(id.display_id, id.hwnd)
    }
}

impl From<&SurfaceRef> for SurfaceId {
    fn from(s: &SurfaceRef) -> Self {
        SurfaceId::new(s.display_id, s.hwnd)
    }
}

impl From<SurfaceRef> for SurfaceId {
    fn from(s: SurfaceRef) -> Self {
        SurfaceId::new(s.display_id, s.hwnd)
    }
}

struct SurfaceEntry {
    arbiter: Mutex<SeatArbiter>,
    object_locks: RwLock<HashMap<ObjectKey, Arc<Mutex<()>>>>,
}

impl SurfaceEntry {
    fn new(seat_id: usize) -> Self {
        Self {
            arbiter: Mutex::new(SeatArbiter::new(seat_id)),
            object_locks: RwLock::new(HashMap::new()),
        }
    }

    fn object_lock(&self, key: &ObjectKey) -> Arc<Mutex<()>> {
        if let Ok(locks) = self.object_locks.read() {
            if let Some(lock) = locks.get(key) {
                return Arc::clone(lock);
            }
        }
        let mut locks = self
            .object_locks
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        Arc::clone(
            locks
                .entry(key.clone())
                .or_insert_with(|| Arc::new(Mutex::new(()))),
        )
    }
}

/// Thread-safe arbiter registry allowing disjoint `(display_id, hwnd)` surfaces
/// to execute concurrently while serializing conflicting writes to the same
/// `(SurfaceId, ObjectKey)` atomically.
pub struct MultiSurfaceArbiter {
    surfaces: RwLock<HashMap<SurfaceId, Arc<SurfaceEntry>>>,
    leased_seats: Mutex<HashSet<u64>>,
    world_state_fabric: RwLock<HashMap<u64, WorldStateFabricEntry>>,
    next_seat_id: AtomicUsize,
    disjoint_ops: AtomicU64,
    object_ops: AtomicU64,
    active_surface_count: AtomicUsize,
}

impl Default for MultiSurfaceArbiter {
    fn default() -> Self {
        Self::new()
    }
}

impl MultiSurfaceArbiter {
    pub fn new() -> Self {
        Self {
            surfaces: RwLock::new(HashMap::new()),
            leased_seats: Mutex::new(HashSet::new()),
            world_state_fabric: RwLock::new(HashMap::new()),
            next_seat_id: AtomicUsize::new(0),
            disjoint_ops: AtomicU64::new(0),
            object_ops: AtomicU64::new(0),
            active_surface_count: AtomicUsize::new(0),
        }
    }

    /// Acquires an exclusive, disjoint hardware-input seat lease.
    /// Rejects Desktop-1 / primary interactive desktop hijacking and enforces
    /// `validate_input_purity`. There is intentionally no arbitrary seat cap.
    pub fn acquire_seat(
        &self,
        req: SeatLeaseRequest,
        input_method: &str,
    ) -> Result<HardwareSeatLease, String> {
        if req.display_id == 0 || req.desktop_id == 1 || req.is_primary_desktop {
            return Err(format!(
                "desktop_isolation_rejected: cannot lease primary desktop (display_id={}, desktop_id={}, is_primary={})",
                req.display_id, req.desktop_id, req.is_primary_desktop
            ));
        }
        validate_input_purity(input_method)?;

        let mut leased = self
            .leased_seats
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if !leased.insert(req.seat_id) {
            return Err(format!(
                "seat_collision: seat_id {} is already leased",
                req.seat_id
            ));
        }
        // Ensure surface entry exists for this seat.
        let _ = self.get_or_create_surface(req.surface_id);

        Ok(HardwareSeatLease {
            seat_id: req.seat_id,
            plane: req.plane,
            display_id: req.display_id,
            desktop_id: req.desktop_id,
            surface_id: req.surface_id,
            input_method: input_method.trim().to_ascii_lowercase(),
        })
    }

    /// Releases a previously leased hardware-input seat. Returns `true` if held.
    pub fn release_seat(&self, seat_id: u64) -> bool {
        let mut leased = self
            .leased_seats
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        leased.remove(&seat_id)
    }

    /// Number of currently leased hardware-input seats.
    pub fn active_seat_count(&self) -> usize {
        self.leased_seats
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .len()
    }

    /// Publishes a Shared Blood S0 World-State Fabric entry for `entry.seat_id`.
    pub fn publish_world_state(&self, entry: WorldStateFabricEntry) {
        let mut fabric = self
            .world_state_fabric
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        fabric.insert(entry.seat_id, entry);
    }

    /// Reads the latest World-State Fabric entry for `seat_id`.
    pub fn read_world_state(&self, seat_id: u64) -> Option<WorldStateFabricEntry> {
        let fabric = self
            .world_state_fabric
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        fabric.get(&seat_id).copied()
    }

    /// Lists all published World-State Fabric entries.
    pub fn list_world_state(&self) -> Vec<WorldStateFabricEntry> {
        let fabric = self
            .world_state_fabric
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        fabric.values().copied().collect()
    }

    fn get_or_create_surface(&self, surface: SurfaceId) -> Arc<SurfaceEntry> {
        if let Ok(map) = self.surfaces.read() {
            if let Some(entry) = map.get(&surface) {
                return Arc::clone(entry);
            }
        }

        let mut map = self
            .surfaces
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if let Some(entry) = map.get(&surface) {
            return Arc::clone(entry);
        }

        let seat_id = self.next_seat_id.fetch_add(1, Ordering::Relaxed);
        let entry = Arc::new(SurfaceEntry::new(seat_id));
        map.insert(surface, Arc::clone(&entry));
        self.active_surface_count.store(map.len(), Ordering::Release);
        entry
    }

    /// Executes `f` with exclusive access to `surface`'s `SeatArbiter`.
    /// Calls targeting disjoint `SurfaceId`s run in parallel without blocking each other.
    pub fn with_surface<R, F>(&self, surface: SurfaceId, f: F) -> R
    where
        F: FnOnce(&mut SeatArbiter) -> R,
    {
        let entry = self.get_or_create_surface(surface);
        let mut guard = entry
            .arbiter
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        self.disjoint_ops.fetch_add(1, Ordering::Relaxed);
        f(&mut guard)
    }

    /// Alias for [`Self::with_surface`] for call sites preferring explicit arbiter naming.
    pub fn execute_with_arbiter<R, F>(&self, surface: SurfaceId, f: F) -> R
    where
        F: FnOnce(&mut SeatArbiter) -> R,
    {
        self.with_surface(surface, f)
    }

    /// Executes `f` while holding the atomic per-`(surface, key)` lock.
    /// Conflicting calls on the same `(surface, key)` serialize; calls on
    /// disjoint surfaces or disjoint keys execute concurrently.
    pub fn execute_on_object<R, F>(&self, surface: SurfaceId, key: &ObjectKey, f: F) -> R
    where
        F: FnOnce() -> R,
    {
        let entry = self.get_or_create_surface(surface);
        let lock = entry.object_lock(key);
        let _guard = lock
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        self.object_ops.fetch_add(1, Ordering::Relaxed);
        f()
    }

    /// Total number of `with_surface` / `execute_with_arbiter` invocations.
    pub fn disjoint_ops(&self) -> u64 {
        self.disjoint_ops.load(Ordering::Relaxed)
    }

    /// Total number of `execute_on_object` invocations.
    pub fn object_ops(&self) -> u64 {
        self.object_ops.load(Ordering::Relaxed)
    }

    /// Number of distinct surfaces registered in this arbiter.
    pub fn active_surface_count(&self) -> usize {
        self.active_surface_count.load(Ordering::Acquire)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::thread;

    fn isolated_req(seat_id: u64, plane: SeatPlane) -> SeatLeaseRequest {
        SeatLeaseRequest {
            seat_id,
            plane,
            display_id: 2,
            desktop_id: 2,
            is_primary_desktop: false,
            surface_id: SurfaceId::new(2, 0x1000 + seat_id),
        }
    }

    #[test]
    fn concurrent_disjoint_seat_leasing_has_zero_collisions() {
        let arbiter = Arc::new(MultiSurfaceArbiter::new());
        let mut handles = Vec::new();
        for seat_id in 1..=16u64 {
            let a = Arc::clone(&arbiter);
            let plane = if seat_id % 2 == 0 {
                SeatPlane::LinuxUinput
            } else {
                SeatPlane::WindowsIsolated
            };
            handles.push(thread::spawn(move || {
                let lease = a
                    .acquire_seat(isolated_req(seat_id, plane), "send_input")
                    .expect("disjoint seat lease should succeed");
                assert_eq!(lease.seat_id, seat_id);
                assert!(
                    a.acquire_seat(isolated_req(seat_id, plane), "send_input")
                        .is_err(),
                    "duplicate seat lease must collide and fail"
                );
            }));
        }
        for h in handles {
            h.join().expect("lease thread panicked");
        }
        assert_eq!(arbiter.active_seat_count(), 16);
        assert!(arbiter.release_seat(1));
        assert!(!arbiter.release_seat(1));
        assert_eq!(arbiter.active_seat_count(), 15);
    }

    #[test]
    fn desktop_one_and_primary_desktop_are_rejected() {
        let arbiter = MultiSurfaceArbiter::new();

        let bad_display = SeatLeaseRequest {
            display_id: 0,
            ..isolated_req(100, SeatPlane::WindowsIsolated)
        };
        assert!(arbiter.acquire_seat(bad_display, "send_input").is_err());

        let bad_desktop = SeatLeaseRequest {
            desktop_id: 1,
            ..isolated_req(101, SeatPlane::WindowsIsolated)
        };
        assert!(arbiter.acquire_seat(bad_desktop, "send_input").is_err());

        let bad_primary = SeatLeaseRequest {
            is_primary_desktop: true,
            ..isolated_req(102, SeatPlane::LinuxUinput)
        };
        assert!(arbiter.acquire_seat(bad_primary, "uinput").is_err());
    }

    #[test]
    fn input_purity_gate_enforces_hardware_only() {
        let banned = [
            "bpy",
            "WM_SETTEXT",
            "CDP Runtime.evaluate",
            "fluidsynth",
            "reaper -renderproject",
            "osc",
            "urllib",
            "",
        ];
        for m in banned {
            assert!(
                validate_input_purity(m).is_err(),
                "expected banned method '{m}' to be rejected"
            );
        }

        let allowed = [
            "mouse_move",
            "mouse_click",
            "mouse_drag",
            "mouse_scroll",
            "key_press",
            "send_input",
            "uinput",
        ];
        for m in allowed {
            assert!(
                validate_input_purity(m).is_ok(),
                "expected hardware method '{m}' to be accepted"
            );
        }
    }

    #[test]
    fn world_state_fabric_publish_read_and_list() {
        let arbiter = MultiSurfaceArbiter::new();
        let entry1 = WorldStateFabricEntry {
            revision: 7,
            dirty_tiles: 3,
            frame_hash: 0xDEAD_BEEF_CAFE_BABE,
            timestamp_ms: 1_700_000_000_000,
            seat_id: 10,
            plane: SeatPlane::WindowsIsolated,
        };
        let entry2 = WorldStateFabricEntry {
            revision: 9,
            dirty_tiles: 5,
            frame_hash: 0x1234_5678_9ABC_DEF0,
            timestamp_ms: 1_700_000_000_016,
            seat_id: 20,
            plane: SeatPlane::LinuxUinput,
        };
        arbiter.publish_world_state(entry1);
        arbiter.publish_world_state(entry2);

        assert_eq!(arbiter.read_world_state(10), Some(entry1));
        assert_eq!(arbiter.read_world_state(20), Some(entry2));
        assert_eq!(arbiter.read_world_state(999), None);
        assert_eq!(arbiter.list_world_state().len(), 2);
    }
}
