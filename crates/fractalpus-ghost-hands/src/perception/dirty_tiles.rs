//! Dirty-tile spatial index using zero-copy FNV-1a 64-bit tile hashing.
//!
//! Pure `std` Rust 2021 implementation with no external dependencies.

use std::collections::{BTreeSet, HashMap, HashSet, VecDeque};

use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

const FNV_OFFSET_BASIS: u64 = 0xcbf29ce484222325;
const FNV_PRIME: u64 = 0x100000001b3;

const WY_SEED: u64 = 0x243f_6a88_85a3_08d3;
const WY_PRIME0: u64 = 0x9e37_79b9_7f4a_7c15;
const WY_PRIME1: u64 = 0xbf58_476d_1ce4_e5b9;
const WY_PRIME2: u64 = 0x94d0_49bb_1331_11eb;
const WY_PRIME3: u64 = 0xd6e8_feb8_6659_fd93;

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

    /// Indexes a strided BGRA (4 bytes/pixel) frame directly without copying,
    /// swapping channels, or cloning a `SurfaceSnapshot`.
    ///
    /// When `hint_dirty_rects` is `Some(rects)` and the frame dimensions match the
    /// cached frame size, only tiles intersecting at least one rectangle in `rects`
    /// are hashed; all other tiles are skipped without reading their pixels.
    /// An empty `Some(&[])` hint skips every tile when dimensions are unchanged.
    /// On the first frame or after a resize, the cache is reset and the full frame
    /// is scanned regardless of `hint_dirty_rects`.
    pub fn index_strided_bgra(
        &mut self,
        width: u32,
        height: u32,
        stride_bytes: usize,
        bgra_pixels: &[u8],
        hint_dirty_rects: Option<&[Rect]>,
    ) -> Result<TileUpdateSummary, PerceptionError> {
        if width == 0 || height == 0 {
            return Err(PerceptionError::InvalidDimensions);
        }
        let row_bytes = (width as usize)
            .checked_mul(4)
            .ok_or(PerceptionError::InvalidDimensions)?;
        if stride_bytes < row_bytes {
            return Err(PerceptionError::InvalidDimensions);
        }
        let min_len = (height as usize - 1)
            .checked_mul(stride_bytes)
            .and_then(|s| s.checked_add(row_bytes))
            .ok_or(PerceptionError::InvalidDimensions)?;
        if bgra_pixels.len() < min_len {
            return Err(PerceptionError::InvalidDimensions);
        }

        let dims = (width, height);
        let full_scan = if self.frame_size != Some(dims) {
            self.tile_hashes.clear();
            self.frame_size = Some(dims);
            true
        } else {
            hint_dirty_rects.is_none()
        };

        let cols = dims.0.div_ceil(self.tile_size);
        let rows = dims.1.div_ceil(self.tile_size);

        let mut dirty_tiles = Vec::new();
        let mut dirty_rects = Vec::new();
        let mut last_dirty = HashSet::new();
        let mut skipped_tiles = 0usize;
        let mut total_tiles = 0usize;

        for row in 0..rows {
            for col in 0..cols {
                let coord = TileCoord { col, row };
                let rect = self.tile_rect(dims.0, dims.1, coord)?;
                total_tiles += 1;

                if !full_scan {
                    if let Some(hints) = hint_dirty_rects {
                        if !hints.iter().any(|h| rect.intersects(h)) {
                            skipped_tiles += 1;
                            continue;
                        }
                    }
                }

                let hash = hash_strided_tile_fast(
                    bgra_pixels,
                    stride_bytes,
                    rect.x,
                    rect.y,
                    rect.width,
                    rect.height,
                );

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

    /// Coalesces the dirty tiles from the most recent `index_snapshot` call into
    /// 4-adjacent connected bounding regions. Returns an empty `Vec` if no frame
    /// has been indexed yet.
    pub fn coalesce_last_dirty(&self) -> Result<Vec<CoalescedDirtyRegion>, PerceptionError> {
        let Some((frame_width, frame_height)) = self.frame_size else {
            return Ok(Vec::new());
        };
        let mut dirty: Vec<TileCoord> = self.last_dirty.iter().copied().collect();
        dirty.sort();
        coalesce_dirty_tiles(&dirty, self.tile_size, frame_width, frame_height)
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

#[inline]
fn wy_mix(a: u64, b: u64) -> u64 {
    let wide = u128::from(a).wrapping_mul(u128::from(b));
    (wide as u64) ^ ((wide >> 64) as u64)
}

#[inline]
fn read_u64_le(bytes: &[u8]) -> u64 {
    let mut buf = [0u8; 8];
    buf.copy_from_slice(&bytes[..8]);
    u64::from_le_bytes(buf)
}

/// Fast SIMD-friendly chunked 64-bit tile hasher (32-byte 4-lane unrolled + 8-byte
/// + trailing bytes with WYHASH-style folded mixing and avalanche finalizer)
/// operating directly on strided `&[u8]` BGRA/RGBA buffers (4 bytes per pixel).
///
/// Pure `std`, zero allocations, deterministic, and independent of row padding
/// bytes outside `[x..x+w]`. Out-of-bounds rows terminate safely without panicking.
pub fn hash_strided_tile_fast(
    pixels: &[u8],
    stride_bytes: usize,
    x: u32,
    y: u32,
    w: u32,
    h: u32,
) -> u64 {
    let dims_seed = (u64::from(w) << 32) | u64::from(h);
    let mut acc0 = WY_SEED ^ wy_mix(dims_seed, WY_PRIME0);
    let mut acc1 = WY_SEED.rotate_left(17) ^ wy_mix(dims_seed, WY_PRIME1);
    let mut acc2 = WY_SEED.rotate_left(31) ^ wy_mix(dims_seed, WY_PRIME2);
    let mut acc3 = WY_SEED.rotate_left(47) ^ wy_mix(dims_seed, WY_PRIME3);

    if w == 0 || h == 0 {
        let mut out = wy_mix(acc0 ^ acc1, acc2 ^ acc3);
        out ^= out >> 30;
        out = out.wrapping_mul(WY_PRIME1);
        out ^= out >> 27;
        out = out.wrapping_mul(WY_PRIME2);
        out ^= out >> 31;
        return out;
    }

    let Some(x_start) = (x as usize).checked_mul(4) else {
        return 0;
    };
    let Some(row_bytes) = (w as usize).checked_mul(4) else {
        return 0;
    };
    let y_start = y as usize;
    let Some(y_end) = y_start.checked_add(h as usize) else {
        return 0;
    };

    for row_idx in y_start..y_end {
        let Some(offset) = row_idx
            .checked_mul(stride_bytes)
            .and_then(|base| base.checked_add(x_start))
        else {
            break;
        };
        let Some(end) = offset.checked_add(row_bytes) else {
            break;
        };
        let Some(row_slice) = pixels.get(offset..end) else {
            break;
        };

        let mut chunks32 = row_slice.chunks_exact(32);
        for chunk in &mut chunks32 {
            let w0 = read_u64_le(&chunk[0..8]);
            let w1 = read_u64_le(&chunk[8..16]);
            let w2 = read_u64_le(&chunk[16..24]);
            let w3 = read_u64_le(&chunk[24..32]);

            acc0 = wy_mix(acc0 ^ w0, WY_PRIME0).rotate_left(27);
            acc1 = wy_mix(acc1 ^ w1, WY_PRIME1).rotate_left(31);
            acc2 = wy_mix(acc2 ^ w2, WY_PRIME2).rotate_left(29);
            acc3 = wy_mix(acc3 ^ w3, WY_PRIME3).rotate_left(33);
        }

        let mut chunks8 = chunks32.remainder().chunks_exact(8);
        let mut toggle = false;
        for chunk in &mut chunks8 {
            let word = read_u64_le(chunk);
            if toggle {
                acc1 = wy_mix(acc1 ^ word, WY_PRIME1).rotate_left(23);
            } else {
                acc0 = wy_mix(acc0 ^ word, WY_PRIME0).rotate_left(19);
            }
            toggle = !toggle;
        }

        let tail = chunks8.remainder();
        if !tail.is_empty() {
            let mut tail_word = 0u64;
            for (i, &b) in tail.iter().enumerate() {
                tail_word |= u64::from(b) << (i * 8);
            }
            acc2 = wy_mix(acc2 ^ tail_word, WY_PRIME2 ^ (tail.len() as u64)).rotate_left(17);
        }

        // Row separator fold so row transpositions produce distinct hashes.
        acc3 = wy_mix(acc3.wrapping_add(row_idx as u64), WY_PRIME3).rotate_left(13);
    }

    let mut out = wy_mix(acc0 ^ acc2, acc1 ^ acc3) ^ wy_mix(dims_seed, acc0.wrapping_add(acc1));
    out ^= out >> 30;
    out = out.wrapping_mul(WY_PRIME1);
    out ^= out >> 27;
    out = out.wrapping_mul(WY_PRIME2);
    out ^= out >> 31;
    out
}

fn validate_rgba8_buffer(
    width: u32,
    height: u32,
    pixels_rgba: &[u8],
) -> Result<(), PerceptionError> {
    if width == 0 || height == 0 {
        return Err(PerceptionError::InvalidDimensions);
    }
    let expected_len = (width as usize)
        .checked_mul(height as usize)
        .and_then(|px| px.checked_mul(4))
        .ok_or(PerceptionError::InvalidDimensions)?;
    if pixels_rgba.len() != expected_len {
        return Err(PerceptionError::InvalidDimensions);
    }
    Ok(())
}

fn hash_contiguous_rgba8(pixels_rgba: &[u8]) -> u64 {
    let mut hash = FNV_OFFSET_BASIS;
    for &byte in pixels_rgba {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(FNV_PRIME);
    }
    hash
}

/// Computes a deterministic 64-bit horizontal gradient difference hash (`dHash`)
/// over a tightly packed RGBA8 buffer using fixed-point integer luma conversion.
pub fn compute_dhash_rgba8(
    width: u32,
    height: u32,
    pixels_rgba: &[u8],
) -> Result<u64, PerceptionError> {
    validate_rgba8_buffer(width, height, pixels_rgba)?;

    let w = width as usize;
    let h = height as usize;
    let mut grid = [[0u32; 9]; 8];

    for (row, grid_row) in grid.iter_mut().enumerate() {
        let y0 = (row * h) / 8;
        let y1 = (((row + 1) * h) / 8).max(y0 + 1).min(h);
        for (col, cell) in grid_row.iter_mut().enumerate() {
            let x0 = (col * w) / 9;
            let x1 = (((col + 1) * w) / 9).max(x0 + 1).min(w);
            let mut sum = 0u64;
            let mut count = 0u64;
            for y in y0..y1 {
                let row_off = y * w * 4;
                for x in x0..x1 {
                    let off = row_off + x * 4;
                    let r = u64::from(pixels_rgba[off]);
                    let g = u64::from(pixels_rgba[off + 1]);
                    let b = u64::from(pixels_rgba[off + 2]);
                    let luma = (77 * r + 150 * g + 29 * b) >> 8;
                    sum += luma;
                    count += 1;
                }
            }
            *cell = (sum / count) as u32;
        }
    }

    let mut hash = 0u64;
    for (row, grid_row) in grid.iter().enumerate() {
        for col in 0..8 {
            if grid_row[col] > grid_row[col + 1] {
                hash |= 1u64 << (row * 8 + col);
            }
        }
    }
    Ok(hash)
}

/// Returns the Hamming distance (number of differing bits) between two 64-bit hashes.
pub fn hamming_distance(a: u64, b: u64) -> u32 {
    (a ^ b).count_ones()
}

/// Returns `true` if `prev_dhash` and `curr_dhash` differ by at most `max_hamming` bits.
pub fn is_perceptually_unchanged(prev_dhash: u64, curr_dhash: u64, max_hamming: u32) -> bool {
    hamming_distance(prev_dhash, curr_dhash) <= max_hamming
}

/// Result of evaluating a tile buffer against the cached FNV-1a and `dHash` baseline.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TileDiffDecision {
    ExactMatch {
        fnv_hash: u64,
    },
    PerceptuallyUnchanged {
        fnv_hash: u64,
        dhash: u64,
        prev_dhash: u64,
        hamming: u32,
    },
    Changed {
        fnv_hash: u64,
        dhash: u64,
        prev_dhash: Option<u64>,
        hamming: Option<u32>,
    },
}

/// Two-stage tile diff gate combining exact FNV-1a short-circuiting with a
/// perceptual `dHash` Hamming threshold.
#[derive(Debug, Clone)]
pub struct TileDiffGate {
    max_hamming: u32,
    states: HashMap<TileCoord, (u64, u64)>,
}

impl TileDiffGate {
    /// Creates a new `TileDiffGate` allowing up to `max_hamming` differing `dHash` bits
    /// before reporting a tile as changed.
    pub fn new(max_hamming: u32) -> Self {
        Self {
            max_hamming,
            states: HashMap::new(),
        }
    }

    /// Returns the configured maximum Hamming distance for perceptual equality.
    pub fn max_hamming(&self) -> u32 {
        self.max_hamming
    }

    /// Evaluates a tightly packed RGBA8 tile buffer against the cached state for `coord`.
    pub fn evaluate_tile(
        &mut self,
        coord: TileCoord,
        width: u32,
        height: u32,
        pixels_rgba: &[u8],
    ) -> Result<TileDiffDecision, PerceptionError> {
        validate_rgba8_buffer(width, height, pixels_rgba)?;

        let fnv_hash = hash_contiguous_rgba8(pixels_rgba);
        if let Some(&(prev_fnv, prev_dhash)) = self.states.get(&coord) {
            if prev_fnv == fnv_hash {
                return Ok(TileDiffDecision::ExactMatch { fnv_hash });
            }

            let dhash = compute_dhash_rgba8(width, height, pixels_rgba)?;
            let hamming = hamming_distance(prev_dhash, dhash);
            if hamming <= self.max_hamming {
                // Keep baseline dHash to prevent cumulative perceptual drift while caching the exact FNV.
                self.states.insert(coord, (fnv_hash, prev_dhash));
                return Ok(TileDiffDecision::PerceptuallyUnchanged {
                    fnv_hash,
                    dhash,
                    prev_dhash,
                    hamming,
                });
            }

            self.states.insert(coord, (fnv_hash, dhash));
            return Ok(TileDiffDecision::Changed {
                fnv_hash,
                dhash,
                prev_dhash: Some(prev_dhash),
                hamming: Some(hamming),
            });
        }

        let dhash = compute_dhash_rgba8(width, height, pixels_rgba)?;
        self.states.insert(coord, (fnv_hash, dhash));
        Ok(TileDiffDecision::Changed {
            fnv_hash,
            dhash,
            prev_dhash: None,
            hamming: None,
        })
    }

    /// Clears all cached per-tile fingerprints.
    pub fn clear(&mut self) {
        self.states.clear();
    }
}

/// Connected bounding region formed by coalescing 4-adjacent dirty tiles.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CoalescedDirtyRegion {
    pub bbox_px: Rect,
    pub tile_count: usize,
    pub padded_from_px: Option<(u32, u32)>,
    pub tile_coords: Vec<TileCoord>,
}

/// Groups 4-adjacent dirty tiles into deterministic connected bounding regions
/// clamped to `frame_width x frame_height`.
///
/// Sets `padded_from_px` to `Some((raw_w, raw_h))` whenever the un-clamped tile
/// bounding box extends past the frame bounds or encloses non-dirty tile cells
/// inside the component's bounding rectangle.
pub fn coalesce_dirty_tiles(
    dirty_tiles: &[TileCoord],
    tile_size: u32,
    frame_width: u32,
    frame_height: u32,
) -> Result<Vec<CoalescedDirtyRegion>, PerceptionError> {
    if tile_size == 0 || frame_width == 0 || frame_height == 0 {
        return Err(PerceptionError::InvalidDimensions);
    }
    if dirty_tiles.is_empty() {
        return Ok(Vec::new());
    }

    let mut remaining: BTreeSet<TileCoord> = BTreeSet::new();
    for &coord in dirty_tiles {
        let x = coord
            .col
            .checked_mul(tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        let y = coord
            .row
            .checked_mul(tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        if x >= frame_width || y >= frame_height {
            return Err(PerceptionError::OutOfBounds);
        }
        remaining.insert(coord);
    }

    let mut regions = Vec::new();
    while let Some(&start) = remaining.iter().next() {
        remaining.remove(&start);
        let mut queue = VecDeque::new();
        queue.push_back(start);

        let mut tile_coords = Vec::new();
        let mut min_col = start.col;
        let mut max_col = start.col;
        let mut min_row = start.row;
        let mut max_row = start.row;

        while let Some(curr) = queue.pop_front() {
            tile_coords.push(curr);
            min_col = min_col.min(curr.col);
            max_col = max_col.max(curr.col);
            min_row = min_row.min(curr.row);
            max_row = max_row.max(curr.row);

            let neighbors = [
                curr.col.checked_sub(1).map(|col| TileCoord { col, row: curr.row }),
                curr.col.checked_add(1).map(|col| TileCoord { col, row: curr.row }),
                curr.row.checked_sub(1).map(|row| TileCoord { col: curr.col, row }),
                curr.row.checked_add(1).map(|row| TileCoord { col: curr.col, row }),
            ];
            for next in neighbors.into_iter().flatten() {
                if remaining.remove(&next) {
                    queue.push_back(next);
                }
            }
        }

        tile_coords.sort();

        let raw_x = min_col
            .checked_mul(tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        let raw_y = min_row
            .checked_mul(tile_size)
            .ok_or(PerceptionError::OutOfBounds)?;
        let raw_end_x = max_col
            .checked_add(1)
            .and_then(|c| c.checked_mul(tile_size))
            .ok_or(PerceptionError::OutOfBounds)?;
        let raw_end_y = max_row
            .checked_add(1)
            .and_then(|r| r.checked_mul(tile_size))
            .ok_or(PerceptionError::OutOfBounds)?;

        let raw_w = raw_end_x - raw_x;
        let raw_h = raw_end_y - raw_y;
        let clamped_end_x = raw_end_x.min(frame_width);
        let clamped_end_y = raw_end_y.min(frame_height);

        let bbox_px = Rect {
            x: raw_x,
            y: raw_y,
            width: clamped_end_x - raw_x,
            height: clamped_end_y - raw_y,
        };

        let span_cols = (max_col - min_col + 1) as usize;
        let span_rows = (max_row - min_row + 1) as usize;
        let tile_count = tile_coords.len();
        let covers_full_rect = span_cols
            .checked_mul(span_rows)
            .is_some_and(|cells| cells == tile_count);
        let overflows_frame = raw_end_x > frame_width || raw_end_y > frame_height;
        let padded_from_px = if overflows_frame || !covers_full_rect {
            Some((raw_w, raw_h))
        } else {
            None
        };

        regions.push(CoalescedDirtyRegion {
            bbox_px,
            tile_count,
            padded_from_px,
            tile_coords,
        });
    }

    regions.sort_by_key(|r| (r.bbox_px.y, r.bbox_px.x, r.tile_coords[0]));
    Ok(regions)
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

    #[test]
    fn hash_strided_tile_fast_deterministic_and_boundary_sensitive() {
        // 11 pixels wide => 44 bytes per row (one 32-byte chunk + one 8-byte chunk + 4-byte tail).
        let w = 11u32;
        let h = 3u32;
        let stride = 64usize;
        let mut buf = vec![0x3au8; stride * (h as usize)];

        let base = hash_strided_tile_fast(&buf, stride, 0, 0, w, h);
        assert_eq!(base, hash_strided_tile_fast(&buf, stride, 0, 0, w, h));

        // Flip a byte at head (0), 32-byte chunk boundary (31, 32),
        // 8-byte chunk boundary (39, 40), and tail (43).
        for byte_pos in [0usize, 31, 32, 39, 40, 43] {
            let mut mutated = buf.clone();
            mutated[byte_pos] ^= 0x01;
            let h_mut = hash_strided_tile_fast(&mutated, stride, 0, 0, w, h);
            assert_ne!(
                base, h_mut,
                "expected hash change when flipping byte {byte_pos}"
            );
        }

        // Flip a byte on the last row's tail as well.
        buf[2 * stride + 43] ^= 0x80;
        assert_ne!(base, hash_strided_tile_fast(&buf, stride, 0, 0, w, h));
    }

    #[test]
    fn hash_strided_tile_fast_ignores_strided_padding() {
        let w = 10u32;
        let h = 4u32;
        let row_bytes = (w as usize) * 4;
        let stride = row_bytes + 24;
        let mut buf_a = vec![0x11u8; stride * (h as usize)];
        let mut buf_b = vec![0x11u8; stride * (h as usize)];

        for row in 0..(h as usize) {
            for p in row_bytes..stride {
                buf_a[row * stride + p] = 0x00;
                buf_b[row * stride + p] = 0xff;
            }
        }

        assert_eq!(
            hash_strided_tile_fast(&buf_a, stride, 0, 0, w, h),
            hash_strided_tile_fast(&buf_b, stride, 0, 0, w, h)
        );
    }

    #[test]
    fn index_strided_bgra_full_unchanged_and_padding() {
        let mut idx = DirtyTileIndex::new(4).unwrap();
        let w = 8u32;
        let h = 4u32;
        let row_bytes = (w as usize) * 4;
        let stride = row_bytes + 16;
        let mut frame = vec![0x20u8; stride * (h as usize)];

        let first = idx
            .index_strided_bgra(w, h, stride, &frame, None)
            .unwrap();
        assert_eq!(first.total_tiles, 2);
        assert_eq!(first.dirty_tiles.len(), 2);
        assert_eq!(first.skipped_tiles, 0);
        assert_eq!(first.generation, 1);

        // Mutate only row padding bytes outside width * 4.
        for row in 0..(h as usize) {
            for p in row_bytes..stride {
                frame[row * stride + p] = 0xee;
            }
        }

        let second = idx
            .index_strided_bgra(w, h, stride, &frame, None)
            .unwrap();
        assert_eq!(second.total_tiles, 2);
        assert!(second.dirty_tiles.is_empty());
        assert_eq!(second.skipped_tiles, 2);
        assert_eq!(second.generation, 2);
    }

    #[test]
    fn index_strided_bgra_hint_dirty_rects_skips_untouched_tiles() {
        let mut idx = DirtyTileIndex::new(4).unwrap();
        let w = 8u32;
        let h = 4u32;
        let stride = (w as usize) * 4 + 12;
        let mut frame = vec![0x42u8; stride * (h as usize)];

        let _ = idx.index_strided_bgra(w, h, stride, &frame, None).unwrap();

        // Empty hint skips every tile without hashing.
        let empty = idx
            .index_strided_bgra(w, h, stride, &frame, Some(&[]))
            .unwrap();
        assert_eq!(empty.total_tiles, 2);
        assert!(empty.dirty_tiles.is_empty());
        assert_eq!(empty.skipped_tiles, 2);

        // Mutate pixel (0, 0) in tile (0, 0) AND pixel (5, 0) in tile (1, 0).
        // Pass a hint covering ONLY tile (0, 0).
        frame[0] = 0x99;
        frame[5 * 4] = 0x99;
        let hinted = idx
            .index_strided_bgra(
                w,
                h,
                stride,
                &frame,
                Some(&[Rect {
                    x: 0,
                    y: 0,
                    width: 2,
                    height: 2,
                }]),
            )
            .unwrap();
        // Only tile (0, 0) is reported dirty; tile (1, 0) was skipped without hashing.
        assert_eq!(hinted.dirty_tiles, vec![TileCoord { col: 0, row: 0 }]);
        assert_eq!(hinted.skipped_tiles, 1);

        // Now a full scan picks up the previously skipped mutation in tile (1, 0).
        let full = idx.index_strided_bgra(w, h, stride, &frame, None).unwrap();
        assert_eq!(full.dirty_tiles, vec![TileCoord { col: 1, row: 0 }]);
        assert_eq!(full.skipped_tiles, 1);
    }

    #[test]
    fn index_strided_bgra_resize_resets_cache_ignoring_empty_hint() {
        let mut idx = DirtyTileIndex::new(4).unwrap();
        let frame1 = vec![0x10u8; 8 * 4 * 4];
        let _ = idx.index_strided_bgra(8, 4, 8 * 4, &frame1, None).unwrap();

        let frame2 = vec![0x10u8; 12 * 4 * 4];
        let resized = idx
            .index_strided_bgra(12, 4, 12 * 4, &frame2, Some(&[]))
            .unwrap();
        assert_eq!(resized.total_tiles, 3);
        assert_eq!(resized.dirty_tiles.len(), 3);
        assert_eq!(resized.skipped_tiles, 0);
    }

    #[test]
    fn index_strided_bgra_rejects_invalid_inputs() {
        let mut idx = DirtyTileIndex::new(4).unwrap();
        let buf = vec![0u8; 64];

        // Zero dimensions.
        assert_eq!(
            idx.index_strided_bgra(0, 4, 16, &buf, None).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
        assert_eq!(
            idx.index_strided_bgra(4, 0, 16, &buf, None).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
        // Stride smaller than width * 4.
        assert_eq!(
            idx.index_strided_bgra(4, 2, 12, &buf, None).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
        // Buffer shorter than (height - 1) * stride + width * 4.
        assert_eq!(
            idx.index_strided_bgra(4, 4, 32, &buf, None).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
    }
}
