use std::collections::{BTreeMap, BTreeSet};

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct SurfaceId(pub u64);

/// Canonical unified identifier for a window surface across `world_state`, `seat`, and `router`.
#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct SurfaceRef {
    pub desktop_id: String,
    pub display_id: u32,
    pub hwnd: u64,
    pub incarnation: u64,
}

impl SurfaceRef {
    pub fn new(
        desktop_id: impl Into<String>,
        display_id: u32,
        hwnd: u64,
        incarnation: u64,
    ) -> Self {
        Self {
            desktop_id: desktop_id.into(),
            display_id,
            hwnd,
            incarnation,
        }
    }

    pub fn from_hwnd(hwnd: u64) -> Self {
        Self {
            desktop_id: String::new(),
            display_id: 0,
            hwnd,
            incarnation: 0,
        }
    }

    pub fn from_display_hwnd(display_id: u32, hwnd: u64) -> Self {
        Self {
            desktop_id: String::new(),
            display_id,
            hwnd,
            incarnation: 0,
        }
    }
}

impl From<SurfaceId> for SurfaceRef {
    fn from(id: SurfaceId) -> Self {
        Self::from_hwnd(id.0)
    }
}

impl From<u64> for SurfaceRef {
    fn from(hwnd: u64) -> Self {
        Self::from_hwnd(hwnd)
    }
}

impl From<&SurfaceRef> for SurfaceId {
    fn from(s: &SurfaceRef) -> Self {
        SurfaceId(s.hwnd)
    }
}

impl From<SurfaceRef> for SurfaceId {
    fn from(s: SurfaceRef) -> Self {
        SurfaceId(s.hwnd)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct ElementId(pub u64);

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct Rect {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

impl Rect {
    pub fn is_empty(&self) -> bool {
        self.width == 0 || self.height == 0
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub struct TileCoord {
    pub tx: i32,
    pub ty: i32,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SurfaceState {
    pub id: SurfaceId,
    pub bounds: Rect,
    pub title: String,
    pub generation: u64,
    pub visible: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ElementState {
    pub id: ElementId,
    pub surface_id: SurfaceId,
    pub bounds: Rect,
    pub role: String,
    pub name: String,
    pub generation: u64,
    pub enabled: bool,
}

#[derive(Clone, Debug)]
pub struct WorldState {
    revision: u64,
    tile_size: u32,
    surfaces: BTreeMap<SurfaceId, SurfaceState>,
    elements: BTreeMap<ElementId, ElementState>,
    dirty: BTreeSet<TileCoord>,
}

impl WorldState {
    pub fn new(tile_size: u32) -> Self {
        assert!(tile_size > 0, "tile_size must be > 0");
        Self {
            revision: 0,
            tile_size,
            surfaces: BTreeMap::new(),
            elements: BTreeMap::new(),
            dirty: BTreeSet::new(),
        }
    }

    pub fn revision(&self) -> u64 {
        self.revision
    }

    pub fn tile_size(&self) -> u32 {
        self.tile_size
    }

    pub fn is_stale(&self, expected_revision: u64) -> bool {
        expected_revision != self.revision
    }

    pub fn surface(&self, id: SurfaceId) -> Option<&SurfaceState> {
        self.surfaces.get(&id)
    }

    pub fn element(&self, id: ElementId) -> Option<&ElementState> {
        self.elements.get(&id)
    }

    pub fn upsert_surface(
        &mut self,
        id: SurfaceId,
        bounds: Rect,
        title: impl Into<String>,
        visible: bool,
    ) -> u64 {
        self.bump_revision();
        let generation = self.revision;
        let state = SurfaceState {
            id,
            bounds,
            title: title.into(),
            generation,
            visible,
        };
        if let Some(prev) = self.surfaces.insert(id, state) {
            self.record_dirty_tiles(prev.bounds);
        }
        self.record_dirty_tiles(bounds);
        generation
    }

    pub fn remove_surface(&mut self, id: SurfaceId) -> Option<SurfaceState> {
        self.bump_revision();
        let removed = self.surfaces.remove(&id)?;
        self.record_dirty_tiles(removed.bounds);

        let child_ids: Vec<ElementId> = self
            .elements
            .iter()
            .filter_map(|(&eid, elem)| (elem.surface_id == id).then_some(eid))
            .collect();
        for eid in child_ids {
            if let Some(elem) = self.elements.remove(&eid) {
                self.record_dirty_tiles(elem.bounds);
            }
        }
        Some(removed)
    }

    pub fn upsert_element(
        &mut self,
        id: ElementId,
        surface_id: SurfaceId,
        bounds: Rect,
        role: impl Into<String>,
        name: impl Into<String>,
        enabled: bool,
    ) -> u64 {
        self.bump_revision();
        let generation = self.revision;
        let state = ElementState {
            id,
            surface_id,
            bounds,
            role: role.into(),
            name: name.into(),
            generation,
            enabled,
        };
        if let Some(prev) = self.elements.insert(id, state) {
            self.record_dirty_tiles(prev.bounds);
        }
        self.record_dirty_tiles(bounds);
        generation
    }

    pub fn remove_element(&mut self, id: ElementId) -> Option<ElementState> {
        self.bump_revision();
        let removed = self.elements.remove(&id)?;
        self.record_dirty_tiles(removed.bounds);
        Some(removed)
    }

    pub fn mark_dirty_rect(&mut self, rect: Rect) {
        self.bump_revision();
        self.record_dirty_tiles(rect);
    }

    pub fn dirty_tiles(&self) -> &BTreeSet<TileCoord> {
        &self.dirty
    }

    pub fn drain_dirty_tiles(&mut self) -> BTreeSet<TileCoord> {
        std::mem::take(&mut self.dirty)
    }

    fn bump_revision(&mut self) {
        self.revision = self
            .revision
            .checked_add(1)
            .expect("world state revision exhausted");
    }

    fn record_dirty_tiles(&mut self, rect: Rect) {
        if rect.is_empty() {
            return;
        }
        let tile = i64::from(self.tile_size);
        let x0 = i64::from(rect.x);
        let y0 = i64::from(rect.y);
        let x1 = x0 + i64::from(rect.width) - 1;
        let y1 = y0 + i64::from(rect.height) - 1;

        let tx0 = x0.div_euclid(tile) as i32;
        let ty0 = y0.div_euclid(tile) as i32;
        let tx1 = x1.div_euclid(tile) as i32;
        let ty1 = y1.div_euclid(tile) as i32;

        for ty in ty0..=ty1 {
            for tx in tx0..=tx1 {
                self.dirty.insert(TileCoord { tx, ty });
            }
        }
    }
}
