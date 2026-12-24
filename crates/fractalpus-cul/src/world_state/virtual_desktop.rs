use std::collections::HashMap;
use std::error::Error;
use std::fmt;
use std::sync::{Arc, RwLock};

/// Identifier for a virtual desktop or isolated display space.
#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct DesktopId(String);

impl DesktopId {
    /// Creates a new `DesktopId`.
    pub fn new(id: impl Into<String>) -> Self {
        Self(id.into())
    }

    /// Returns the string slice representation of the desktop ID.
    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl fmt::Display for DesktopId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl From<&str> for DesktopId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

impl From<String> for DesktopId {
    fn from(value: String) -> Self {
        Self::new(value)
    }
}

/// Rectangular screen bounds in virtual desktop coordinates.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct ScreenBounds {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

impl ScreenBounds {
    /// Creates a new `ScreenBounds`.
    pub const fn new(x: i32, y: i32, width: u32, height: u32) -> Self {
        Self {
            x,
            y,
            width,
            height,
        }
    }

    /// Returns `true` when both dimensions are strictly positive.
    pub const fn is_valid(&self) -> bool {
        self.width > 0 && self.height > 0
    }

    /// Returns the area in square pixels using saturating multiplication.
    pub const fn area(&self) -> u64 {
        (self.width as u64).saturating_mul(self.height as u64)
    }

    /// Returns the exclusive right edge in `i64` space to avoid overflow.
    const fn right(&self) -> i64 {
        self.x as i64 + self.width as i64
    }

    /// Returns the exclusive bottom edge in `i64` space to avoid overflow.
    const fn bottom(&self) -> i64 {
        self.y as i64 + self.height as i64
    }

    /// Returns `true` if `(px, py)` falls inside `[x, x + width) x [y, y + height)`.
    pub const fn contains_point(&self, px: i32, py: i32) -> bool {
        let px = px as i64;
        let py = py as i64;
        self.is_valid()
            && px >= self.x as i64
            && px < self.right()
            && py >= self.y as i64
            && py < self.bottom()
    }

    /// Returns `true` if two valid rectangles overlap with non-zero area.
    pub const fn overlaps(&self, other: &Self) -> bool {
        self.is_valid()
            && other.is_valid()
            && (self.x as i64) < other.right()
            && self.right() > other.x as i64
            && (self.y as i64) < other.bottom()
            && self.bottom() > other.y as i64
    }
}

/// Composite key uniquely identifying a surface within a virtual desktop.
#[derive(Clone, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct SurfaceKey {
    pub desktop_id: DesktopId,
    pub surface_id: String,
}

impl SurfaceKey {
    /// Creates a new `SurfaceKey`.
    pub fn new(desktop_id: DesktopId, surface_id: impl Into<String>) -> Self {
        Self {
            desktop_id,
            surface_id: surface_id.into(),
        }
    }
}

/// Descriptor for an isolated surface bound to a specific virtual desktop.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct IsolatedSurface {
    pub desktop_id: DesktopId,
    pub surface_id: String,
    pub bounds: ScreenBounds,
    pub owner: Option<String>,
}

impl IsolatedSurface {
    /// Creates a validated `IsolatedSurface` descriptor.
    pub fn new(
        desktop_id: DesktopId,
        surface_id: impl Into<String>,
        bounds: ScreenBounds,
    ) -> Result<Self, SurfaceError> {
        let surface_id = surface_id.into();
        if desktop_id.as_str().trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("desktop_id"));
        }
        if surface_id.trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("surface_id"));
        }
        if !bounds.is_valid() {
            return Err(SurfaceError::InvalidBounds(bounds));
        }
        Ok(Self {
            desktop_id,
            surface_id,
            bounds,
            owner: None,
        })
    }

    /// Attaches an owner agent or seat identifier to the surface descriptor.
    pub fn with_owner(mut self, owner: impl Into<String>) -> Result<Self, SurfaceError> {
        let owner = owner.into();
        if owner.trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("owner"));
        }
        self.owner = Some(owner);
        Ok(self)
    }

    /// Returns the composite registry key for this surface.
    pub fn key(&self) -> SurfaceKey {
        SurfaceKey::new(self.desktop_id.clone(), self.surface_id.clone())
    }

    /// Returns `true` if both surfaces share the same desktop and overlapping bounds.
    pub fn overlaps_on_same_desktop(&self, other: &Self) -> bool {
        self.desktop_id == other.desktop_id && self.bounds.overlaps(&other.bounds)
    }
}

/// Errors produced by virtual desktop descriptors and `MultiSurfaceRegistry`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SurfaceError {
    EmptyIdentifier(&'static str),
    InvalidBounds(ScreenBounds),
    Conflict {
        desktop_id: DesktopId,
        surface_id: String,
        existing_owner: String,
        requested_owner: String,
    },
    NotFound {
        desktop_id: DesktopId,
        surface_id: String,
    },
    NotOwner {
        desktop_id: DesktopId,
        surface_id: String,
        existing_owner: String,
        requested_owner: String,
    },
    InvalidLeaseTtl(u64),
    LockPoisoned,
}

impl fmt::Display for SurfaceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::EmptyIdentifier(field) => write!(f, "{field} must not be empty"),
            Self::InvalidBounds(bounds) => write!(
                f,
                "invalid screen bounds ({}, {}, {}x{})",
                bounds.x, bounds.y, bounds.width, bounds.height
            ),
            Self::Conflict {
                desktop_id,
                surface_id,
                existing_owner,
                requested_owner,
            } => write!(
                f,
                "surface ({desktop_id}, {surface_id}) owned by {existing_owner}, cannot assign to {requested_owner}"
            ),
            Self::NotFound {
                desktop_id,
                surface_id,
            } => write!(f, "surface ({desktop_id}, {surface_id}) is not registered"),
            Self::NotOwner {
                desktop_id,
                surface_id,
                existing_owner,
                requested_owner,
            } => write!(
                f,
                "surface ({desktop_id}, {surface_id}) owned by {existing_owner}, cannot release as {requested_owner}"
            ),
            Self::InvalidLeaseTtl(ttl) => {
                write!(f, "lease ttl_ms must be greater than zero, got {ttl}")
            }
            Self::LockPoisoned => f.write_str("multi-surface registry lock is poisoned"),
        }
    }
}

impl Error for SurfaceError {}

/// Thread-safe registry mapping `(desktop_id, surface_id)` to an owning agent or seat.
#[derive(Clone, Debug, Default)]
pub struct MultiSurfaceRegistry {
    inner: Arc<RwLock<HashMap<SurfaceKey, String>>>,
}

impl MultiSurfaceRegistry {
    /// Creates an empty `MultiSurfaceRegistry`.
    pub fn new() -> Self {
        Self::default()
    }

    /// Registers ownership of `(desktop_id, surface_id)` for `owner`.
    ///
    /// Re-registering with the same `owner` is idempotent and returns `Ok(())`.
    /// Registering a surface already owned by a different owner returns `SurfaceError::Conflict`.
    pub fn register(
        &self,
        desktop_id: DesktopId,
        surface_id: impl Into<String>,
        owner: impl Into<String>,
    ) -> Result<(), SurfaceError> {
        let surface_id = surface_id.into();
        let owner = owner.into();
        if desktop_id.as_str().trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("desktop_id"));
        }
        if surface_id.trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("surface_id"));
        }
        if owner.trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("owner"));
        }

        let key = SurfaceKey::new(desktop_id.clone(), surface_id.clone());
        let mut map = self.inner.write().map_err(|_| SurfaceError::LockPoisoned)?;
        if let Some(existing) = map.get(&key) {
            if existing == &owner {
                return Ok(());
            }
            return Err(SurfaceError::Conflict {
                desktop_id,
                surface_id,
                existing_owner: existing.clone(),
                requested_owner: owner,
            });
        }
        map.insert(key, owner);
        Ok(())
    }

    /// Looks up the current owner of `(desktop_id, surface_id)`.
    pub fn lookup(
        &self,
        desktop_id: &DesktopId,
        surface_id: &str,
    ) -> Result<Option<String>, SurfaceError> {
        let key = SurfaceKey::new(desktop_id.clone(), surface_id);
        let map = self.inner.read().map_err(|_| SurfaceError::LockPoisoned)?;
        Ok(map.get(&key).cloned())
    }

    /// Returns `Some(existing_owner)` if `(desktop_id, surface_id)` is owned by another agent/seat.
    pub fn conflict(
        &self,
        desktop_id: &DesktopId,
        surface_id: &str,
        owner: &str,
    ) -> Result<Option<String>, SurfaceError> {
        match self.lookup(desktop_id, surface_id)? {
            Some(existing) if existing != owner => Ok(Some(existing)),
            _ => Ok(None),
        }
    }

    /// Releases ownership of `(desktop_id, surface_id)` if owned by `owner`.
    pub fn release(
        &self,
        desktop_id: &DesktopId,
        surface_id: &str,
        owner: &str,
    ) -> Result<(), SurfaceError> {
        let key = SurfaceKey::new(desktop_id.clone(), surface_id);
        let mut map = self.inner.write().map_err(|_| SurfaceError::LockPoisoned)?;
        match map.get(&key) {
            None => Err(SurfaceError::NotFound {
                desktop_id: desktop_id.clone(),
                surface_id: surface_id.to_string(),
            }),
            Some(existing) if existing != owner => Err(SurfaceError::NotOwner {
                desktop_id: desktop_id.clone(),
                surface_id: surface_id.to_string(),
                existing_owner: existing.clone(),
                requested_owner: owner.to_string(),
            }),
            Some(_) => {
                map.remove(&key);
                Ok(())
            }
        }
    }

    /// Lists all `(surface_id, owner)` entries registered on `desktop_id`, sorted by `surface_id`.
    pub fn list_by_desktop(
        &self,
        desktop_id: &DesktopId,
    ) -> Result<Vec<(String, String)>, SurfaceError> {
        let map = self.inner.read().map_err(|_| SurfaceError::LockPoisoned)?;
        let mut entries: Vec<(String, String)> = map
            .iter()
            .filter(|(key, _)| &key.desktop_id == desktop_id)
            .map(|(key, owner)| (key.surface_id.clone(), owner.clone()))
            .collect();
        entries.sort_by(|a, b| a.0.cmp(&b.0));
        Ok(entries)
    }

    /// Releases all surfaces registered on `desktop_id` owned by `owner`.
    ///
    /// Returns the sorted list of released `surface_id` values without affecting other owners
    /// or other virtual desktops.
    pub fn teardown_owner(
        &self,
        desktop_id: &DesktopId,
        owner: &str,
    ) -> Result<Vec<String>, SurfaceError> {
        let mut map = self.inner.write().map_err(|_| SurfaceError::LockPoisoned)?;
        let to_remove: Vec<SurfaceKey> = map
            .iter()
            .filter(|(key, existing)| &key.desktop_id == desktop_id && existing.as_str() == owner)
            .map(|(key, _)| key.clone())
            .collect();
        let mut released = Vec::with_capacity(to_remove.len());
        for key in to_remove {
            released.push(key.surface_id.clone());
            map.remove(&key);
        }
        released.sort();
        Ok(released)
    }

    /// Returns the total number of registered surfaces across all desktops.
    pub fn len(&self) -> Result<usize, SurfaceError> {
        let map = self.inner.read().map_err(|_| SurfaceError::LockPoisoned)?;
        Ok(map.len())
    }

    /// Returns `true` if no surfaces are currently registered.
    pub fn is_empty(&self) -> Result<bool, SurfaceError> {
        Ok(self.len()? == 0)
    }
}

/// Win32 extended window style flag preventing window activation on show/place.
pub const WS_EX_NOACTIVATE: u32 = 0x0800_0000;

/// Window placement and activation policy for virtual-desktop surfaces.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct PlacementPolicy {
    /// Win32 extended window style flags (defaults to `WS_EX_NOACTIVATE`).
    pub ex_style_flags: u32,
    /// Whether placement is allowed to switch the user's active desktop.
    pub switch_active_desktop: bool,
    /// Whether placement is allowed to steal foreground focus.
    pub steal_foreground_focus: bool,
}

impl PlacementPolicy {
    /// Non-activating placement using `WS_EX_NOACTIVATE`, never switching the active desktop
    /// or stealing foreground focus.
    pub const fn no_activate() -> Self {
        Self {
            ex_style_flags: WS_EX_NOACTIVATE,
            switch_active_desktop: false,
            steal_foreground_focus: false,
        }
    }

    /// Returns `true` when `WS_EX_NOACTIVATE` is set and placement does not disrupt the user.
    pub const fn is_non_disruptive(&self) -> bool {
        (self.ex_style_flags & WS_EX_NOACTIVATE) != 0
            && !self.switch_active_desktop
            && !self.steal_foreground_focus
    }
}

impl Default for PlacementPolicy {
    fn default() -> Self {
        Self::no_activate()
    }
}

/// Outcome of planning or placing an isolated surface on a virtual desktop.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct PlacementProbeResult {
    pub surface: IsolatedSurface,
    pub owner: String,
    pub policy: PlacementPolicy,
    pub active_desktop_unchanged: bool,
    pub focus_stolen: bool,
}

/// RAII guard that releases a placed surface when dropped.
#[derive(Debug)]
pub struct PlacementGuard {
    registry: MultiSurfaceRegistry,
    desktop_id: DesktopId,
    surface_id: String,
    owner: String,
    released: bool,
}

impl PlacementGuard {
    /// Returns the desktop ID of the guarded surface.
    pub fn desktop_id(&self) -> &DesktopId {
        &self.desktop_id
    }

    /// Returns the surface ID of the guarded surface.
    pub fn surface_id(&self) -> &str {
        &self.surface_id
    }

    /// Returns the owning agent ID.
    pub fn owner(&self) -> &str {
        &self.owner
    }

    /// Explicitly releases the surface before drop.
    pub fn release(mut self) -> Result<(), SurfaceError> {
        self.released = true;
        self.registry
            .release(&self.desktop_id, &self.surface_id, &self.owner)
    }
}

impl Drop for PlacementGuard {
    fn drop(&mut self) {
        if !self.released {
            let _ = self
                .registry
                .release(&self.desktop_id, &self.surface_id, &self.owner);
            self.released = true;
        }
    }
}

/// Non-destructive multi-agent virtual-desktop placement and teardown probe.
///
/// Tracks the user's `active_desktop` without mutating or switching it, and coordinates
/// `WS_EX_NOACTIVATE` surface ownership through `MultiSurfaceRegistry`.
#[derive(Clone, Debug)]
pub struct VirtualDesktopProbe {
    active_desktop: DesktopId,
    registry: MultiSurfaceRegistry,
}

impl VirtualDesktopProbe {
    /// Creates a new `VirtualDesktopProbe` anchored to the user's current `active_desktop`.
    pub fn new(active_desktop: DesktopId, registry: MultiSurfaceRegistry) -> Self {
        Self {
            active_desktop,
            registry,
        }
    }

    /// Returns the user's active desktop ID (never mutated by placement operations).
    pub fn active_desktop(&self) -> &DesktopId {
        &self.active_desktop
    }

    /// Returns a reference to the backing `MultiSurfaceRegistry`.
    pub fn registry(&self) -> &MultiSurfaceRegistry {
        &self.registry
    }

    /// Places `surface` on its target `DesktopId` with `PlacementPolicy::no_activate()`
    /// without switching the active desktop or stealing foreground focus.
    ///
    /// Returns `SurfaceError::Conflict` if another agent already owns `(desktop_id, surface_id)`.
    pub fn place_no_activate(
        &self,
        surface: IsolatedSurface,
        owner: impl Into<String>,
    ) -> Result<PlacementProbeResult, SurfaceError> {
        let owner = owner.into();
        let policy = PlacementPolicy::no_activate();
        self.registry
            .register(surface.desktop_id.clone(), surface.surface_id.clone(), owner.clone())?;
        let owned_surface = surface.with_owner(owner.clone())?;
        Ok(PlacementProbeResult {
            surface: owned_surface,
            owner,
            policy,
            active_desktop_unchanged: true,
            focus_stolen: false,
        })
    }

    /// Places `surface` with `PlacementPolicy::no_activate()` and returns an RAII guard
    /// that releases ownership on drop.
    pub fn place_no_activate_guard(
        &self,
        surface: IsolatedSurface,
        owner: impl Into<String>,
    ) -> Result<(PlacementProbeResult, PlacementGuard), SurfaceError> {
        let result = self.place_no_activate(surface, owner)?;
        let guard = PlacementGuard {
            registry: self.registry.clone(),
            desktop_id: result.surface.desktop_id.clone(),
            surface_id: result.surface.surface_id.clone(),
            owner: result.owner.clone(),
            released: false,
        };
        Ok((result, guard))
    }

    /// Releases a single surface owned by `owner`.
    pub fn teardown_surface(
        &self,
        desktop_id: &DesktopId,
        surface_id: &str,
        owner: &str,
    ) -> Result<(), SurfaceError> {
        self.registry.release(desktop_id, surface_id, owner)
    }

    /// Deterministically releases all surfaces owned by `owner` on `desktop_id`.
    pub fn teardown_owner(
        &self,
        desktop_id: &DesktopId,
        owner: &str,
    ) -> Result<Vec<String>, SurfaceError> {
        self.registry.teardown_owner(desktop_id, owner)
    }
}

/// Time-bounded Reason+Expiry lease policy required for isolated virtual desktops.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DesktopLeasePolicy {
    pub reason: String,
    pub issued_at_ms: u64,
    pub expires_at_ms: u64,
}

impl DesktopLeasePolicy {
    /// Creates a new `DesktopLeasePolicy` with a non-empty `reason` and strictly positive `ttl_ms`.
    ///
    /// Uses saturating addition when computing `expires_at_ms`.
    pub fn new(
        reason: impl Into<String>,
        issued_at_ms: u64,
        ttl_ms: u64,
    ) -> Result<Self, SurfaceError> {
        let reason = reason.into();
        if reason.trim().is_empty() {
            return Err(SurfaceError::EmptyIdentifier("reason"));
        }
        if ttl_ms == 0 {
            return Err(SurfaceError::InvalidLeaseTtl(ttl_ms));
        }
        Ok(Self {
            reason,
            issued_at_ms,
            expires_at_ms: issued_at_ms.saturating_add(ttl_ms),
        })
    }

    /// Returns `true` when the lease is expired (fail-closed: `now_ms >= self.expires_at_ms`).
    pub fn is_expired(&self, now_ms: u64) -> bool {
        now_ms >= self.expires_at_ms
    }

    /// Returns the remaining milliseconds before expiry, saturating at `0`.
    pub fn remaining_ms(&self, now_ms: u64) -> u64 {
        self.expires_at_ms.saturating_sub(now_ms)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn desktop_lease_policy_creation_and_expiry_bounds() {
        let lease = DesktopLeasePolicy::new("isolated test run", 1_000, 500).unwrap();
        assert_eq!(lease.reason, "isolated test run");
        assert_eq!(lease.issued_at_ms, 1_000);
        assert_eq!(lease.expires_at_ms, 1_500);
        assert!(!lease.is_expired(1_000));
        assert!(!lease.is_expired(1_499));
        // Fail-closed boundary: exact expiry timestamp is expired.
        assert!(lease.is_expired(1_500));
        assert!(lease.is_expired(2_000));
        assert_eq!(lease.remaining_ms(1_000), 500);
        assert_eq!(lease.remaining_ms(1_499), 1);
        assert_eq!(lease.remaining_ms(1_500), 0);
        assert_eq!(lease.remaining_ms(2_000), 0);
    }

    #[test]
    fn desktop_lease_policy_rejects_empty_reason_and_zero_ttl() {
        assert_eq!(
            DesktopLeasePolicy::new("", 100, 50),
            Err(SurfaceError::EmptyIdentifier("reason"))
        );
        assert_eq!(
            DesktopLeasePolicy::new("   \t\n ", 100, 50),
            Err(SurfaceError::EmptyIdentifier("reason"))
        );
        assert_eq!(
            DesktopLeasePolicy::new("valid reason", 100, 0),
            Err(SurfaceError::InvalidLeaseTtl(0))
        );
    }

    #[test]
    fn desktop_lease_policy_saturates_expiry_on_overflow() {
        let lease = DesktopLeasePolicy::new("max ttl", u64::MAX - 10, 100).unwrap();
        assert_eq!(lease.expires_at_ms, u64::MAX);
        assert!(!lease.is_expired(u64::MAX - 1));
        assert!(lease.is_expired(u64::MAX));
        assert_eq!(lease.remaining_ms(u64::MAX - 5), 5);
    }
}
