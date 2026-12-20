//! Core perception snapshot types, binding validation, and bounded reader store.
//!
//! Pure `std` Rust 2021 implementation with no external dependencies.

use std::fmt;
use std::ops::Deref;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, RwLock};

/// 2D coordinate transform for a captured surface.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Transform2D {
    pub origin_x: i32,
    pub origin_y: i32,
    /// DPI scale in permille (e.g. `1000` = 1.0x).
    pub scale_dpi: u32,
    /// Clockwise rotation in 90-degree increments (`0..=3`).
    pub rotation_quarter_turns: u8,
}

/// Axis-aligned rectangle in surface pixel coordinates.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub struct Rect {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
}

impl Rect {
    /// Returns `true` if the point `(x, y)` lies inside this rectangle.
    ///
    /// Uses widening `u64` arithmetic so boundary checks never overflow.
    pub fn contains(&self, x: u32, y: u32) -> bool {
        let rx0 = u64::from(self.x);
        let ry0 = u64::from(self.y);
        let rx1 = rx0.saturating_add(u64::from(self.width));
        let ry1 = ry0.saturating_add(u64::from(self.height));
        let px = u64::from(x);
        let py = u64::from(y);
        px >= rx0 && px < rx1 && py >= ry0 && py < ry1
    }

    /// Returns `true` if `self` and `other` share at least one pixel.
    ///
    /// Empty rectangles (zero width or height) never intersect anything.
    pub fn intersects(&self, other: &Rect) -> bool {
        if self.width == 0 || self.height == 0 || other.width == 0 || other.height == 0 {
            return false;
        }
        let ax0 = u64::from(self.x);
        let ay0 = u64::from(self.y);
        let ax1 = ax0.saturating_add(u64::from(self.width));
        let ay1 = ay0.saturating_add(u64::from(self.height));

        let bx0 = u64::from(other.x);
        let by0 = u64::from(other.y);
        let bx1 = bx0.saturating_add(u64::from(other.width));
        let by1 = by0.saturating_add(u64::from(other.height));

        ax0 < bx1 && bx0 < ax1 && ay0 < by1 && by0 < ay1
    }

    /// Returns the area in pixels using saturating `u64` multiplication.
    pub fn area(&self) -> u64 {
        u64::from(self.width).saturating_mul(u64::from(self.height))
    }
}

/// Cause recorded when a surface snapshot is invalidated.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum InvalidationCause {
    DirtyRegion,
    MoveRegion,
    FocusChanged,
    OcclusionChanged,
    ModalOpened,
    ScrollUncertain,
    LayoutChanged,
    ModelBindingChanged,
    Expired,
    CaptureLoss,
    TopologyChanged,
}

impl InvalidationCause {
    /// Returns `false` only for pixel-scoped causes (`DirtyRegion`, `MoveRegion`)
    /// and `true` for all semantic/lifecycle/topology invalidations.
    pub fn is_non_pixel(&self) -> bool {
        !matches!(self, Self::DirtyRegion | Self::MoveRegion)
    }
}

/// Errors produced by snapshot validation, leasing, and perception operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PerceptionError {
    ScopeDenied,
    ReaderCapacityExhausted,
    Invalidated(InvalidationCause),
    Expired,
    BindingMismatch(&'static str),
    InvalidDimensions,
    EmptyCrop,
    OutOfBounds,
    SubscriptionNotFound,
    BudgetExceeded(&'static str),
    Unavailable(&'static str),
    IdentityCheckFailed(&'static str),
}

impl fmt::Display for PerceptionError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::ScopeDenied => write!(f, "scope denied"),
            Self::ReaderCapacityExhausted => write!(f, "reader capacity exhausted"),
            Self::Invalidated(cause) => write!(f, "snapshot invalidated: {cause:?}"),
            Self::Expired => write!(f, "snapshot expired"),
            Self::BindingMismatch(field) => write!(f, "binding mismatch on {field}"),
            Self::InvalidDimensions => write!(f, "invalid dimensions"),
            Self::EmptyCrop => write!(f, "empty crop"),
            Self::OutOfBounds => write!(f, "out of bounds"),
            Self::SubscriptionNotFound => write!(f, "subscription not found"),
            Self::BudgetExceeded(kind) => write!(f, "budget exceeded: {kind}"),
            Self::Unavailable(reason) => write!(f, "unavailable: {reason}"),
            Self::IdentityCheckFailed(reason) => write!(f, "identity check failed: {reason}"),
        }
    }
}

impl std::error::Error for PerceptionError {}

/// Expected binding metadata a caller requires a snapshot to satisfy.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BindingExpectation {
    pub session_id: u64,
    pub permitted_scope: String,
    pub display_topology_gen: u64,
    pub window_lifetime_id: u64,
    pub surface_revision: u64,
    pub binding_id: u64,
    pub record_revision: u64,
    pub transform: Transform2D,
}

/// Immutable captured frame and its associated binding/invalidation metadata.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SurfaceSnapshot {
    pub session_id: u64,
    pub permitted_scope: String,
    pub display_topology_gen: u64,
    pub window_lifetime_id: u64,
    pub surface_revision: u64,
    pub transform: Transform2D,
    pub binding_id: u64,
    pub record_revision: u64,
    pub captured_at_us: u64,
    pub freshness_ttl_us: u64,
    pub move_rects: Vec<Rect>,
    pub dirty_rects: Vec<Rect>,
    pub width: u32,
    pub height: u32,
    pub pixels_rgba: Vec<u8>,
    pub invalidation_causes: Vec<InvalidationCause>,
}

impl SurfaceSnapshot {
    /// Returns `true` if the snapshot age at `now_us` meets or exceeds `freshness_ttl_us`.
    pub fn is_expired(&self, now_us: u64) -> bool {
        now_us.saturating_sub(self.captured_at_us) >= self.freshness_ttl_us
    }

    /// Validates all binding fields, freshness, and non-pixel invalidation causes.
    ///
    /// Even when `pixels_rgba` is byte-identical to a previous capture, any non-pixel
    /// invalidation cause in `invalidation_causes` returns `Err(PerceptionError::Invalidated(cause))`.
    pub fn validate_binding(
        &self,
        expected: &BindingExpectation,
        now_us: u64,
    ) -> Result<(), PerceptionError> {
        if self.session_id != expected.session_id {
            return Err(PerceptionError::BindingMismatch("session_id"));
        }
        if self.permitted_scope != expected.permitted_scope {
            return Err(PerceptionError::BindingMismatch("permitted_scope"));
        }
        if self.display_topology_gen != expected.display_topology_gen {
            return Err(PerceptionError::BindingMismatch("display_topology_gen"));
        }
        if self.window_lifetime_id != expected.window_lifetime_id {
            return Err(PerceptionError::BindingMismatch("window_lifetime_id"));
        }
        if self.surface_revision != expected.surface_revision {
            return Err(PerceptionError::BindingMismatch("surface_revision"));
        }
        if self.binding_id != expected.binding_id {
            return Err(PerceptionError::BindingMismatch("binding_id"));
        }
        if self.record_revision != expected.record_revision {
            return Err(PerceptionError::BindingMismatch("record_revision"));
        }
        if self.transform != expected.transform {
            return Err(PerceptionError::BindingMismatch("transform"));
        }
        if self.is_expired(now_us) {
            return Err(PerceptionError::Expired);
        }
        if let Some(cause) = self
            .invalidation_causes
            .iter()
            .copied()
            .find(|c| c.is_non_pixel())
        {
            return Err(PerceptionError::Invalidated(cause));
        }
        Ok(())
    }

    /// Returns `true` if `pixels_rgba.len()` exactly equals `width * height * 4`
    /// without overflowing `usize`.
    pub fn pixel_len_valid(&self) -> bool {
        let Some(pixels) = (self.width as usize).checked_mul(self.height as usize) else {
            return false;
        };
        let Some(expected_len) = pixels.checked_mul(4) else {
            return false;
        };
        self.pixels_rgba.len() == expected_len
    }
}

/// Bounded lease keeping a snapshot alive and holding one reader slot until dropped.
#[derive(Debug)]
pub struct ReaderLease {
    snapshot: Arc<SurfaceSnapshot>,
    active_counter: Arc<AtomicUsize>,
}

impl ReaderLease {
    /// Returns a reference to the leased snapshot `Arc`.
    pub fn snapshot(&self) -> &Arc<SurfaceSnapshot> {
        &self.snapshot
    }
}

impl Deref for ReaderLease {
    type Target = SurfaceSnapshot;

    fn deref(&self) -> &Self::Target {
        self.snapshot.as_ref()
    }
}

impl Drop for ReaderLease {
    fn drop(&mut self) {
        self.active_counter.fetch_sub(1, Ordering::Release);
    }
}

/// Single-writer snapshot store with a fixed cap on concurrent `ReaderLease`s.
#[derive(Debug)]
pub struct SnapshotStore {
    latest: Option<Arc<SurfaceSnapshot>>,
    active_readers: Arc<AtomicUsize>,
    max_readers: usize,
}

impl SnapshotStore {
    /// Creates a new empty store allowing at most `max_readers` concurrent leases.
    pub fn new(max_readers: usize) -> Self {
        Self {
            latest: None,
            active_readers: Arc::new(AtomicUsize::new(0)),
            max_readers,
        }
    }

    /// Publishes a new snapshot as the latest version and returns its shared handle.
    pub fn publish(&mut self, snapshot: SurfaceSnapshot) -> Arc<SurfaceSnapshot> {
        let arc = Arc::new(snapshot);
        self.latest = Some(Arc::clone(&arc));
        arc
    }

    /// Acquires a bounded reader lease for the latest snapshot if the scope matches
    /// and a reader slot is available.
    pub fn acquire_reader(&mut self, requester_scope: &str) -> Result<ReaderLease, PerceptionError> {
        let Some(latest) = self.latest.as_ref() else {
            return Err(PerceptionError::Unavailable("no_snapshot"));
        };
        if latest.permitted_scope != requester_scope {
            return Err(PerceptionError::ScopeDenied);
        }
        let current = self.active_readers.load(Ordering::Acquire);
        if current >= self.max_readers {
            return Err(PerceptionError::ReaderCapacityExhausted);
        }
        self.active_readers.fetch_add(1, Ordering::AcqRel);
        Ok(ReaderLease {
            snapshot: Arc::clone(latest),
            active_counter: Arc::clone(&self.active_readers),
        })
    }

    /// Returns the number of currently active reader leases.
    pub fn active_readers(&self) -> usize {
        self.active_readers.load(Ordering::Acquire)
    }

    /// Returns the maximum number of concurrent reader leases allowed.
    pub fn max_readers(&self) -> usize {
        self.max_readers
    }

    /// Returns the `surface_revision` of the latest published snapshot, if any.
    pub fn latest_revision(&self) -> Option<u64> {
        self.latest.as_ref().map(|s| s.surface_revision)
    }

    /// Clones the latest snapshot with an incremented `surface_revision` and appends
    /// `cause` so stale bindings fail even when pixel bytes are unchanged.
    pub fn invalidate_latest(&mut self, cause: InvalidationCause) -> Option<Arc<SurfaceSnapshot>> {
        let mut next = self.latest.as_ref()?.as_ref().clone();
        next.surface_revision = next.surface_revision.saturating_add(1);
        next.invalidation_causes.push(cause);
        Some(self.publish(next))
    }
}

/// Metrics snapshot for `SharedSnapshotStore`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct SharedSnapshotMetrics {
    pub hits: u64,
    pub skips: u64,
    pub publishes: u64,
    pub stale_lease_rejections: u64,
    pub epoch: u64,
}

/// Thread-safe bounded lease keeping a shared snapshot alive and holding one
/// reader slot until dropped.
#[derive(Debug)]
pub struct SharedSnapshotLease {
    store_id: u64,
    snapshot: Arc<SurfaceSnapshot>,
    epoch: u64,
    active_counter: Arc<AtomicUsize>,
}

impl SharedSnapshotLease {
    /// Returns the ID of the [`SharedSnapshotStore`] that issued this lease.
    pub fn store_id(&self) -> u64 {
        self.store_id
    }

    /// Returns a reference to the leased snapshot `Arc`.
    pub fn snapshot(&self) -> &Arc<SurfaceSnapshot> {
        &self.snapshot
    }

    /// Returns the store epoch at which this lease was acquired.
    pub fn epoch(&self) -> u64 {
        self.epoch
    }

    /// Returns `true` if this lease's epoch matches `current_epoch`.
    pub fn is_fresh(&self, current_epoch: u64) -> bool {
        self.epoch == current_epoch
    }
}

impl Deref for SharedSnapshotLease {
    type Target = SurfaceSnapshot;

    fn deref(&self) -> &Self::Target {
        self.snapshot.as_ref()
    }
}

impl Drop for SharedSnapshotLease {
    fn drop(&mut self) {
        self.active_counter.fetch_sub(1, Ordering::Release);
    }
}

static NEXT_STORE_ID: AtomicU64 = AtomicU64::new(1);

/// Cloneable, `Send + Sync` snapshot store supporting shared readers, epoch
/// freshness checks, and atomic hit/skip/publish/stale-rejection metrics.
#[derive(Debug, Clone)]
pub struct SharedSnapshotStore {
    store_id: u64,
    latest: Arc<RwLock<Option<Arc<SurfaceSnapshot>>>>,
    epoch: Arc<AtomicU64>,
    active_readers: Arc<AtomicUsize>,
    max_readers: usize,
    hits: Arc<AtomicU64>,
    skips: Arc<AtomicU64>,
    publishes: Arc<AtomicU64>,
    stale_lease_rejections: Arc<AtomicU64>,
}

impl SharedSnapshotStore {
    /// Creates a new empty shared store allowing at most `max_readers` concurrent leases.
    pub fn new(max_readers: usize) -> Self {
        Self {
            store_id: NEXT_STORE_ID.fetch_add(1, Ordering::Relaxed),
            latest: Arc::new(RwLock::new(None)),
            epoch: Arc::new(AtomicU64::new(0)),
            active_readers: Arc::new(AtomicUsize::new(0)),
            max_readers,
            hits: Arc::new(AtomicU64::new(0)),
            skips: Arc::new(AtomicU64::new(0)),
            publishes: Arc::new(AtomicU64::new(0)),
            stale_lease_rejections: Arc::new(AtomicU64::new(0)),
        }
    }

    /// Returns the unique identifier of this store instance.
    pub fn store_id(&self) -> u64 {
        self.store_id
    }

    /// Publishes a new snapshot, advances the epoch, and returns `(handle, new_epoch)`.
    pub fn publish(&self, snapshot: SurfaceSnapshot) -> (Arc<SurfaceSnapshot>, u64) {
        let arc = Arc::new(snapshot);
        let mut guard = self
            .latest
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        *guard = Some(Arc::clone(&arc));
        let new_epoch = self.epoch.fetch_add(1, Ordering::AcqRel).saturating_add(1);
        self.publishes.fetch_add(1, Ordering::Relaxed);
        (arc, new_epoch)
    }

    /// Returns the current store epoch/generation counter.
    pub fn epoch(&self) -> u64 {
        self.epoch.load(Ordering::Acquire)
    }

    /// Acquires a bounded shared reader lease for the latest snapshot if the
    /// scope matches and a reader slot is available.
    pub fn acquire_reader(
        &self,
        requester_scope: &str,
    ) -> Result<SharedSnapshotLease, PerceptionError> {
        let (snapshot, epoch) = {
            let guard = self
                .latest
                .read()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            let Some(latest) = guard.as_ref() else {
                return Err(PerceptionError::Unavailable("no_snapshot"));
            };
            if latest.permitted_scope != requester_scope {
                return Err(PerceptionError::ScopeDenied);
            }
            (Arc::clone(latest), self.epoch.load(Ordering::Acquire))
        };

        self.acquire_slot()?;
        self.hits.fetch_add(1, Ordering::Relaxed);
        Ok(SharedSnapshotLease {
            store_id: self.store_id,
            snapshot,
            epoch,
            active_counter: Arc::clone(&self.active_readers),
        })
    }

    /// Acquires a bounded shared reader lease only if the current store epoch is
    /// at least `min_epoch`; otherwise increments `stale_lease_rejections` and
    /// returns `Err(PerceptionError::Expired)`.
    pub fn acquire_if_fresh(
        &self,
        requester_scope: &str,
        min_epoch: u64,
    ) -> Result<SharedSnapshotLease, PerceptionError> {
        let current_epoch = self.epoch.load(Ordering::Acquire);
        if current_epoch < min_epoch {
            self.stale_lease_rejections.fetch_add(1, Ordering::Relaxed);
            return Err(PerceptionError::Expired);
        }
        self.acquire_reader(requester_scope)
    }

    /// Returns `true` if `lease` belongs to this store and is still at its current epoch.
    pub fn validate_lease(&self, lease: &SharedSnapshotLease) -> bool {
        lease.store_id == self.store_id && lease.is_fresh(self.epoch.load(Ordering::Acquire))
    }

    /// Records `skipped` unchanged tiles in store metrics.
    pub fn record_tile_skip(&self, skipped: u64) {
        self.skips.fetch_add(skipped, Ordering::Relaxed);
    }

    /// Returns a point-in-time snapshot of the store's metrics.
    pub fn metrics(&self) -> SharedSnapshotMetrics {
        SharedSnapshotMetrics {
            hits: self.hits.load(Ordering::Relaxed),
            skips: self.skips.load(Ordering::Relaxed),
            publishes: self.publishes.load(Ordering::Relaxed),
            stale_lease_rejections: self.stale_lease_rejections.load(Ordering::Relaxed),
            epoch: self.epoch.load(Ordering::Acquire),
        }
    }

    /// Returns the number of currently active shared reader leases.
    pub fn active_readers(&self) -> usize {
        self.active_readers.load(Ordering::Acquire)
    }

    /// Returns the `surface_revision` of the latest published snapshot, if any.
    pub fn latest_revision(&self) -> Option<u64> {
        let guard = self
            .latest
            .read()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        guard.as_ref().map(|s| s.surface_revision)
    }

    /// Clones the latest snapshot with an incremented `surface_revision`, appends
    /// `cause`, publishes it as the new epoch, and returns `(handle, new_epoch)`.
    ///
    /// Performs read-modify-publish under a single write lock so concurrent
    /// invalidations cannot lose causes or overwrite newer captures.
    pub fn invalidate_latest(
        &self,
        cause: InvalidationCause,
    ) -> Option<(Arc<SurfaceSnapshot>, u64)> {
        let mut guard = self
            .latest
            .write()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut next = guard.as_ref()?.as_ref().clone();
        next.surface_revision = next.surface_revision.saturating_add(1);
        next.invalidation_causes.push(cause);
        let arc = Arc::new(next);
        *guard = Some(Arc::clone(&arc));
        let new_epoch = self.epoch.fetch_add(1, Ordering::AcqRel).saturating_add(1);
        self.publishes.fetch_add(1, Ordering::Relaxed);
        Some((arc, new_epoch))
    }

    fn acquire_slot(&self) -> Result<(), PerceptionError> {
        loop {
            let current = self.active_readers.load(Ordering::Acquire);
            if current >= self.max_readers {
                return Err(PerceptionError::ReaderCapacityExhausted);
            }
            if self
                .active_readers
                .compare_exchange_weak(current, current + 1, Ordering::AcqRel, Ordering::Acquire)
                .is_ok()
            {
                return Ok(());
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample_transform() -> Transform2D {
        Transform2D {
            origin_x: 10,
            origin_y: -20,
            scale_dpi: 1500,
            rotation_quarter_turns: 0,
        }
    }

    fn sample_snapshot() -> SurfaceSnapshot {
        SurfaceSnapshot {
            session_id: 1,
            permitted_scope: "window:editor".to_string(),
            display_topology_gen: 2,
            window_lifetime_id: 3,
            surface_revision: 4,
            transform: sample_transform(),
            binding_id: 5,
            record_revision: 6,
            captured_at_us: 1_000,
            freshness_ttl_us: 500,
            move_rects: vec![],
            dirty_rects: vec![],
            width: 2,
            height: 2,
            pixels_rgba: vec![0u8; 16],
            invalidation_causes: vec![],
        }
    }

    fn matching_expectation(snap: &SurfaceSnapshot) -> BindingExpectation {
        BindingExpectation {
            session_id: snap.session_id,
            permitted_scope: snap.permitted_scope.clone(),
            display_topology_gen: snap.display_topology_gen,
            window_lifetime_id: snap.window_lifetime_id,
            surface_revision: snap.surface_revision,
            binding_id: snap.binding_id,
            record_revision: snap.record_revision,
            transform: snap.transform,
        }
    }

    #[test]
    fn rect_contains_intersects_area() {
        let r = Rect {
            x: 10,
            y: 20,
            width: 5,
            height: 4,
        };
        assert!(r.contains(10, 20));
        assert!(r.contains(14, 23));
        assert!(!r.contains(15, 20));
        assert!(!r.contains(10, 24));
        assert_eq!(r.area(), 20);

        let overlap = Rect {
            x: 14,
            y: 23,
            width: 2,
            height: 2,
        };
        assert!(r.intersects(&overlap));

        let adjacent = Rect {
            x: 15,
            y: 20,
            width: 2,
            height: 2,
        };
        assert!(!r.intersects(&adjacent));

        let empty = Rect {
            x: 10,
            y: 20,
            width: 0,
            height: 4,
        };
        assert!(!r.intersects(&empty));

        let edge = Rect {
            x: u32::MAX,
            y: u32::MAX,
            width: u32::MAX,
            height: u32::MAX,
        };
        assert!(edge.contains(u32::MAX, u32::MAX));
        assert!(edge.area() > 0);
    }

    #[test]
    fn invalidation_cause_is_non_pixel() {
        assert!(!InvalidationCause::DirtyRegion.is_non_pixel());
        assert!(!InvalidationCause::MoveRegion.is_non_pixel());
        assert!(InvalidationCause::FocusChanged.is_non_pixel());
        assert!(InvalidationCause::OcclusionChanged.is_non_pixel());
        assert!(InvalidationCause::ModalOpened.is_non_pixel());
        assert!(InvalidationCause::ScrollUncertain.is_non_pixel());
        assert!(InvalidationCause::LayoutChanged.is_non_pixel());
        assert!(InvalidationCause::ModelBindingChanged.is_non_pixel());
        assert!(InvalidationCause::Expired.is_non_pixel());
        assert!(InvalidationCause::CaptureLoss.is_non_pixel());
        assert!(InvalidationCause::TopologyChanged.is_non_pixel());
    }

    #[test]
    fn validate_binding_and_expiry() {
        let mut snap = sample_snapshot();
        let expected = matching_expectation(&snap);
        assert!(snap.pixel_len_valid());
        assert!(snap.validate_binding(&expected, 1_499).is_ok());
        assert!(snap.is_expired(1_500));
        assert_eq!(
            snap.validate_binding(&expected, 1_500),
            Err(PerceptionError::Expired)
        );

        let mut bad_expected = expected.clone();
        bad_expected.binding_id = 999;
        assert_eq!(
            snap.validate_binding(&bad_expected, 1_100),
            Err(PerceptionError::BindingMismatch("binding_id"))
        );

        snap.invalidation_causes.push(InvalidationCause::DirtyRegion);
        assert!(snap.validate_binding(&expected, 1_100).is_ok());

        // Identical pixel bytes with a non-pixel invalidation cause must fail.
        let pixels_before = snap.pixels_rgba.clone();
        snap.invalidation_causes.push(InvalidationCause::FocusChanged);
        assert_eq!(snap.pixels_rgba, pixels_before);
        assert_eq!(
            snap.validate_binding(&expected, 1_100),
            Err(PerceptionError::Invalidated(InvalidationCause::FocusChanged))
        );
    }

    #[test]
    fn snapshot_store_capacity_drop_and_invalidate() {
        let mut store = SnapshotStore::new(2);
        assert_eq!(store.max_readers(), 2);
        assert_eq!(store.active_readers(), 0);
        assert_eq!(store.latest_revision(), None);
        assert_eq!(
            store.acquire_reader("window:editor").unwrap_err(),
            PerceptionError::Unavailable("no_snapshot")
        );

        let snap = sample_snapshot();
        let expected = matching_expectation(&snap);
        store.publish(snap);
        assert_eq!(store.latest_revision(), Some(4));

        assert_eq!(
            store.acquire_reader("window:other").unwrap_err(),
            PerceptionError::ScopeDenied
        );

        let lease1 = store.acquire_reader("window:editor").unwrap();
        let lease2 = store.acquire_reader("window:editor").unwrap();
        assert_eq!(store.active_readers(), 2);
        assert_eq!(lease1.snapshot().surface_revision, 4);
        assert_eq!(lease2.surface_revision, 4);
        assert_eq!(
            store.acquire_reader("window:editor").unwrap_err(),
            PerceptionError::ReaderCapacityExhausted
        );

        drop(lease1);
        assert_eq!(store.active_readers(), 1);
        let lease3 = store.acquire_reader("window:editor").unwrap();
        assert_eq!(store.active_readers(), 2);
        drop(lease2);
        drop(lease3);
        assert_eq!(store.active_readers(), 0);

        let invalidated = store
            .invalidate_latest(InvalidationCause::ModalOpened)
            .unwrap();
        assert_eq!(invalidated.surface_revision, 5);
        assert_eq!(
            invalidated.invalidation_causes,
            vec![InvalidationCause::ModalOpened]
        );
        assert_eq!(store.latest_revision(), Some(5));
        assert_eq!(
            invalidated.validate_binding(&expected, 1_100),
            Err(PerceptionError::BindingMismatch("surface_revision"))
        );
    }
}
