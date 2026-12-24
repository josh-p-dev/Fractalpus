use std::collections::HashMap;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};

use super::arbiter::SeatArbiter;
use super::types::ObjectKey;

pub use crate::world_state::SurfaceRef;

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
            next_seat_id: AtomicUsize::new(0),
            disjoint_ops: AtomicU64::new(0),
            object_ops: AtomicU64::new(0),
            active_surface_count: AtomicUsize::new(0),
        }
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
