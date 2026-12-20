//! Dirty-tile spatial index using zero-copy FNV-1a 64-bit tile hashing.
//!
//! Pure `std` Rust 2021 implementation with no external dependencies.

use std::collections::{HashMap, HashSet};

use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

const FNV_OFFSET_BASIS: u64 = 0xcbf29ce484222325;
const FNV_PRIME: u64 = 0x100000001b3;

/// Grid coordinate identifying a single tile in a partitioned frame.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct TileCoord {
    pub col: u32,
    pub row: u32,
}

/// Summary of dirty vs. skipped tiles produced by indexing a snapshot.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TileUpdateSummary {
    pub total_tiles: usize,
    pub dirty_tiles: Vec<TileCoord>,
    pub dirty_rects: Vec<Rect>,
    pub skipped_tiles: usize,
    pub generation: u64,
}

/// Tracks per-tile FNV-1a 64-bit fingerprints across successive snapshots
/// without cloning the full pixel buffer.
#[derive(Debug, Clone)]
pub struct DirtyTileIndex {
    tile_size: u32,
    generation: u64,
    frame_size: Option<(u32, u32)>,
    tile_hashes: HashMap<TileCoord, u64>,
    last_dirty: HashSet<TileCoord>,
}

impl DirtyTileIndex {
    /// Creates a new dirty-tile index with the given square `tile_size` in pixels.
    ///
    /// Rejects `tile_size == 0` with `PerceptionError::InvalidDimensions`.
    pub fn new(tile_size: u32) -> Result<Self, PerceptionError> {
        if tile_size == 0 {
            return Err(PerceptionError::InvalidDimensions);
        }
        Ok(Self {
            tile_size,
            generation: 0,
            frame_size: None,
            tile_hashes: HashMap::new(),
            last_dirty: HashSet::new(),
        })
    }

    /// Returns the configured tile side length in pixels.
    pub fn tile_size(&self) -> u32 {
        self.tile_size
    }

    /// Returns the number of snapshots indexed since creation or last `clear`.
    pub fn generation(&self) -> u64 {
        self.generation
    }

    /// Partitions `snapshot`'s RGBA buffer into `tile_size x tile_size` tiles
    /// (clamping edge tiles), hashes each tile directly from `&[u8]` slices,
    /// and returns which tiles changed since the previous frame.
    ///
    /// If the frame dimensions changed, the cached tile fingerprints are cleared
    /// so all tiles in the new frame are reported dirty.
    pub fn index_snapshot(
        &mut self,
        snapshot: &SurfaceSnapshot,
    ) -> Result<TileUpdateSummary, PerceptionError> {
        if !snapshot.pixel_len_valid() {
            return Err(PerceptionError::InvalidDimensions);
        }

        let dims = (snapshot.width, snapshot.height);
        if self.frame_size != Some(dims) {
            self.tile_hashes.clear();
            self.frame_size = Some(dims);
        }

        let cols = dims.0.div_ceil(self.tile_size);
        let rows = dims.1.div_ceil(self.tile_size);
        let stride = (dims.0 as usize) * 4;

        let mut dirty_tiles = Vec::new();
        let mut dirty_rects = Vec::new();
        let mut last_dirty = HashSet::new();
        let mut skipped_tiles = 0usize;
        let mut total_tiles = 0usize;

        for row in 0..rows {
            for col in 0..cols {
                let coord = TileCoord { col, row };
                let rect = self.tile_rect(dims.0, dims.1, coord)?;
                let hash = hash_tile_rgba(&snapshot.pixels_rgba, stride, rect);
                total_tiles += 1;

                match self.tile_hashes.insert(coord, hash) {
                    Some(prev) if prev == hash => {
                        skipped_tiles += 1;
                    }
                    _ => {
                        dirty_tiles.push(coord);
                        dirty_rects.push(rect);
                        last_dirty.insert(coord);
                    }
                }
            }
        }

        self.last_dirty = last_dirty;
        self.generation = self.generation.saturating_add(1);

        Ok(TileUpdateSummary {
            total_tiles,
            dirty_tiles,
            dirty_rects,
            skipped_tiles,
            generation: self.generation,
        })
    }

    /// Computes the pixel-space rectangle for `coord` within a `width x height` frame,
    /// clamping edge tiles to the frame boundary.
    pub fn tile_rect(&self, width: u32, height: u32, coord: TileCoord) -> Result<Rect, PerceptionError> {
        if width == 0 || height == 0 {
            return Err(PerceptionError::InvalidDimensions);
        }
        let x = coord
            .col
            .checked_mul(self.tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        let y = coord
            .row
            .checked_mul(self.tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        if x >= width || y >= height {
            return Err(PerceptionError::OutOfBounds);
        }
        let w = (width - x).min(self.tile_size);
        let h = (height - y).min(self.tile_size);
        Ok(Rect {
            x,
            y,
            width: w,
            height: h,
        })
    }

    /// Returns the cached FNV-1a 64-bit hash for `coord`, if present.
    pub fn tile_hash(&self, coord: TileCoord) -> Option<u64> {
        self.tile_hashes.get(&coord).copied()
    }

    /// Returns `true` if `coord` was marked dirty in the most recent `index_snapshot` call.
    pub fn is_dirty_in_last(&self, coord: TileCoord) -> bool {
        self.last_dirty.contains(&coord)
    }

    /// Clears cached tile fingerprints, last-dirty set, and frame dimensions.
    pub fn clear(&mut self) {
        self.frame_size = None;
        self.tile_hashes.clear();
        self.last_dirty.clear();
    }
}

fn hash_tile_rgba(pixels: &[u8], stride: usize, rect: Rect) -> u64 {
    let mut hash = FNV_OFFSET_BASIS;
    let x_start = (rect.x as usize) * 4;
    let row_bytes = (rect.width as usize) * 4;
    let y_start = rect.y as usize;
    let y_end = y_start + (rect.height as usize);

    for y in y_start..y_end {
        let offset = y * stride + x_start;
        let slice = &pixels[offset..offset + row_bytes];
        for &byte in slice {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(FNV_PRIME);
        }
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::perception::snapshot::Transform2D;

    fn make_snapshot(width: u32, height: u32, fill: u8) -> SurfaceSnapshot {
        SurfaceSnapshot {
            session_id: 1,
            permitted_scope: "window:test".to_string(),
            display_topology_gen: 1,
            window_lifetime_id: 1,
            surface_revision: 1,
            transform: Transform2D {
                origin_x: 0,
                origin_y: 0,
                scale_dpi: 1000,
                rotation_quarter_turns: 0,
            },
            binding_id: 1,
            record_revision: 1,
            captured_at_us: 0,
            freshness_ttl_us: 1_000,
            move_rects: vec![],
            dirty_rects: vec![],
            width,
            height,
            pixels_rgba: vec![fill; (width as usize) * (height as usize) * 4],
            invalidation_causes: vec![],
        }
    }

    #[test]
    fn rejects_zero_tile_size() {
        assert_eq!(
            DirtyTileIndex::new(0).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
    }

    #[test]
    fn tracks_dirty_unchanged_edge_clamping_and_resize() {
        let mut idx = DirtyTileIndex::new(4).unwrap();
        assert_eq!(idx.tile_size(), 4);
        assert_eq!(idx.generation(), 0);

        // 6x5 frame => 2x2 tiles with clamped right/bottom edges.
        let mut snap = make_snapshot(6, 5, 10);
        let first = idx.index_snapshot(&snap).unwrap();
        assert_eq!(first.total_tiles, 4);
        assert_eq!(first.dirty_tiles.len(), 4);
        assert_eq!(first.skipped_tiles, 0);
        assert_eq!(first.generation, 1);
        assert_eq!(
            idx.tile_rect(6, 5, TileCoord { col: 1, row: 1 }).unwrap(),
            Rect {
                x: 4,
                y: 4,
                width: 2,
                height: 1,
            }
        );

        // Unchanged frame => all tiles skipped.
        let second = idx.index_snapshot(&snap).unwrap();
        assert_eq!(second.dirty_tiles.len(), 0);
        assert_eq!(second.skipped_tiles, 4);
        assert_eq!(second.generation, 2);
        assert!(!idx.is_dirty_in_last(TileCoord { col: 0, row: 0 }));

        // Mutate a single pixel in tile (1, 0).
        let px_offset = 5 * 4;
        snap.pixels_rgba[px_offset] = 255;
        let third = idx.index_snapshot(&snap).unwrap();
        assert_eq!(third.dirty_tiles, vec![TileCoord { col: 1, row: 0 }]);
        assert_eq!(third.skipped_tiles, 3);
        assert!(idx.is_dirty_in_last(TileCoord { col: 1, row: 0 }));
        assert!(!idx.is_dirty_in_last(TileCoord { col: 0, row: 0 }));
        assert!(idx.tile_hash(TileCoord { col: 1, row: 0 }).is_some());

        // Resize invalidates cache => all tiles dirty again.
        let resized = make_snapshot(8, 4, 10);
        let fourth = idx.index_snapshot(&resized).unwrap();
        assert_eq!(fourth.total_tiles, 2);
        assert_eq!(fourth.dirty_tiles.len(), 2);
        assert_eq!(fourth.skipped_tiles, 0);
        assert_eq!(fourth.generation, 4);

        idx.clear();
        assert_eq!(idx.tile_hash(TileCoord { col: 0, row: 0 }), None);
        assert!(!idx.is_dirty_in_last(TileCoord { col: 0, row: 0 }));
    }
}
