//! High-throughput perception fast-path helpers for `fractalpus-ghost-hands`.
//!
//! Pure `std` (+ `serde` / `serde_json`) implementation providing:
//! - Table-based base64 and hex decoders.
//! - Zero-copy strided tile `dHash` matching [`compute_dhash_rgba8`] bit-for-bit.
//! - [`BatchTileDhashEngine`]: cache-friendly per-surface flat-vector FNV-1a + `dHash`
//!   tile differ with 4-adjacent region coalescing.
//! - [`AxTreeDeltaEngine`]: deterministic canonical-hash accessibility-tree delta engine.

use std::collections::{BTreeMap, HashMap};
use std::time::Instant;

use serde::{Deserialize, Serialize};
use serde_json::Value;

use super::dirty_tiles::{coalesce_dirty_tiles, hamming_distance, TileCoord};
use super::snapshot::PerceptionError;

const FNV_OFFSET_BASIS: u64 = 0xcbf29ce484222325;
const FNV_PRIME: u64 = 0x100000001b3;

const B64_INVALID: u8 = 0xFF;

const fn build_base64_lut() -> [u8; 256] {
    let mut lut = [B64_INVALID; 256];
    let mut i = 0u8;
    while i < 26 {
        lut[(b'A' + i) as usize] = i;
        lut[(b'a' + i) as usize] = 26 + i;
        i += 1;
    }
    let mut d = 0u8;
    while d < 10 {
        lut[(b'0' + d) as usize] = 52 + d;
        d += 1;
    }
    lut[b'+' as usize] = 62;
    lut[b'/' as usize] = 63;
    lut
}

static B64_LUT: [u8; 256] = build_base64_lut();

/// Decodes a standard base64 string using a lookup table.
///
/// Skips ASCII whitespace, handles `=` padding strictly, and rejects invalid
/// characters or truncated/malformed lengths.
pub fn decode_base64(input: &str) -> Result<Vec<u8>, String> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity((bytes.len() / 4) * 3);
    let mut quad = [0u8; 4];
    let mut qlen = 0usize;
    let mut pad_count = 0usize;
    let mut finished = false;

    for (idx, &b) in bytes.iter().enumerate() {
        if b.is_ascii_whitespace() {
            continue;
        }
        if finished {
            return Err(format!("invalid trailing base64 data at byte {idx}"));
        }
        if b == b'=' {
            if qlen < 2 {
                return Err(format!("unexpected base64 padding at byte {idx}"));
            }
            quad[qlen] = 0;
            qlen += 1;
            pad_count += 1;
            if qlen == 4 {
                finished = true;
                out.push((quad[0] << 2) | (quad[1] >> 4));
                if pad_count == 1 {
                    out.push((quad[1] << 4) | (quad[2] >> 2));
                }
                qlen = 0;
            }
            continue;
        }
        if pad_count > 0 {
            return Err(format!("invalid non-padding base64 char after '=' at byte {idx}"));
        }
        let val = B64_LUT[b as usize];
        if val == B64_INVALID {
            return Err(format!("invalid base64 character at byte {idx}"));
        }
        quad[qlen] = val;
        qlen += 1;
        if qlen == 4 {
            out.push((quad[0] << 2) | (quad[1] >> 4));
            out.push((quad[1] << 4) | (quad[2] >> 2));
            out.push((quad[2] << 6) | quad[3]);
            qlen = 0;
        }
    }

    if qlen != 0 {
        return Err("invalid base64 length: incomplete quantum".to_string());
    }

    Ok(out)
}

#[inline]
fn hex_nibble(b: u8, idx: usize) -> Result<u8, String> {
    match b {
        b'0'..=b'9' => Ok(b - b'0'),
        b'a'..=b'f' => Ok(b - b'a' + 10),
        b'A'..=b'F' => Ok(b - b'A' + 10),
        _ => Err(format!("invalid hex character at byte {idx}")),
    }
}

/// Decodes a hexadecimal string into raw bytes.
///
/// Ignores ASCII whitespace and rejects odd lengths or invalid hex characters.
pub fn decode_hex(input: &str) -> Result<Vec<u8>, String> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len() / 2);
    let mut high: Option<u8> = None;

    for (idx, &b) in bytes.iter().enumerate() {
        if b.is_ascii_whitespace() {
            continue;
        }
        let nib = hex_nibble(b, idx)?;
        match high {
            None => high = Some(nib),
            Some(hi) => {
                out.push((hi << 4) | nib);
                high = None;
            }
        }
    }

    if high.is_some() {
        return Err("invalid hex string: odd number of hex digits".to_string());
    }

    Ok(out)
}

/// Computes a deterministic 64-bit horizontal gradient difference hash (`dHash`)
/// over a tile directly inside a strided RGBA8 frame buffer without allocating or copying.
///
/// Matches [`super::dirty_tiles::compute_dhash_rgba8`] bit-for-bit on the equivalent
/// tightly packed tile buffer.
pub fn compute_strided_tile_dhash_rgba8(
    pixels_rgba: &[u8],
    frame_width: u32,
    frame_height: u32,
    tile_x: u32,
    tile_y: u32,
    tile_w: u32,
    tile_h: u32,
) -> Result<u64, PerceptionError> {
    if frame_width == 0 || frame_height == 0 || tile_w == 0 || tile_h == 0 {
        return Err(PerceptionError::InvalidDimensions);
    }
    let expected_len = (frame_width as usize)
        .checked_mul(frame_height as usize)
        .and_then(|px| px.checked_mul(4))
        .ok_or(PerceptionError::InvalidDimensions)?;
    if pixels_rgba.len() != expected_len {
        return Err(PerceptionError::InvalidDimensions);
    }
    let end_x = tile_x.checked_add(tile_w).ok_or(PerceptionError::OutOfBounds)?;
    let end_y = tile_y.checked_add(tile_h).ok_or(PerceptionError::OutOfBounds)?;
    if end_x > frame_width || end_y > frame_height {
        return Err(PerceptionError::OutOfBounds);
    }

    let w = tile_w as usize;
    let h = tile_h as usize;
    let tx = tile_x as usize;
    let ty = tile_y as usize;
    let stride = (frame_width as usize) * 4;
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
                let row_off = (ty + y) * stride;
                let start_off = row_off + (tx + x0) * 4;
                let end_off = row_off + (tx + x1) * 4;
                for px in pixels_rgba[start_off..end_off].chunks_exact(4) {
                    let r = u64::from(px[0]);
                    let g = u64::from(px[1]);
                    let b = u64::from(px[2]);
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

#[inline]
fn fnv1a_strided_tile_rgba(
    pixels_rgba: &[u8],
    stride: usize,
    tile_x: u32,
    tile_y: u32,
    tile_w: u32,
    tile_h: u32,
) -> u64 {
    let mut hash = FNV_OFFSET_BASIS;
    let x_start = (tile_x as usize) * 4;
    let row_bytes = (tile_w as usize) * 4;
    let y_start = tile_y as usize;
    let y_end = y_start + (tile_h as usize);

    for y in y_start..y_end {
        let offset = y * stride + x_start;
        for &byte in &pixels_rgba[offset..offset + row_bytes] {
            hash ^= u64::from(byte);
            hash = hash.wrapping_mul(FNV_PRIME);
        }
    }
    hash
}

/// Entry describing a single dirty tile detected by [`BatchTileDhashEngine`].
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct DirtyTileEntry {
    pub col: u32,
    pub row: u32,
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
    pub hamming: u32,
}

/// Serializable DTO for a coalesced connected dirty region.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct CoalescedRegionDto {
    pub x: u32,
    pub y: u32,
    pub width: u32,
    pub height: u32,
    pub tile_count: usize,
}

/// Result returned by [`BatchTileDhashEngine::diff_frame`].
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct BatchTileDiffResult {
    pub surface_id: u64,
    pub generation: u64,
    pub total_tiles: usize,
    pub dirty_count: usize,
    pub exact_matches: usize,
    pub perceptually_unchanged: usize,
    pub dirty_tiles: Vec<DirtyTileEntry>,
    pub coalesced_regions: Vec<CoalescedRegionDto>,
    pub elapsed_us: u64,
    pub elapsed_ms: f64,
    pub under_15ms_sla: bool,
}

#[derive(Debug, Clone)]
struct SurfaceTileState {
    frame_size: Option<(u32, u32)>,
    tile_size: u32,
    generation: u64,
    /// Dense flat buffer indexed by `row * cols + col` holding `(fnv_hash, dhash)`.
    tiles: Vec<(u64, u64)>,
}

impl SurfaceTileState {
    fn new(tile_size: u32) -> Self {
        Self {
            frame_size: None,
            tile_size,
            generation: 0,
            tiles: Vec::new(),
        }
    }
}

/// High-speed batch tile differ combining exact FNV-1a short-circuiting with
/// zero-copy strided `dHash` perceptual gating per `surface_id`.
#[derive(Debug, Default)]
pub struct BatchTileDhashEngine {
    surfaces: HashMap<u64, SurfaceTileState>,
}

impl BatchTileDhashEngine {
    /// Creates a new empty [`BatchTileDhashEngine`].
    pub fn new() -> Self {
        Self {
            surfaces: HashMap::new(),
        }
    }

    /// Evaluates a full RGBA8 frame for `surface_id` against cached per-tile
    /// `(fnv_hash, dhash)` baselines, coalescing 4-adjacent dirty tiles.
    pub fn diff_frame(
        &mut self,
        surface_id: u64,
        width: u32,
        height: u32,
        pixels_rgba: &[u8],
        tile_size: u32,
        max_hamming: u32,
    ) -> Result<BatchTileDiffResult, String> {
        if width == 0 || height == 0 || tile_size == 0 {
            return Err("width, height, and tile_size must be greater than 0".to_string());
        }
        let expected_len = (width as usize)
            .checked_mul(height as usize)
            .and_then(|px| px.checked_mul(4))
            .ok_or_else(|| "frame dimensions overflow buffer size".to_string())?;
        if pixels_rgba.len() != expected_len {
            return Err(format!(
                "invalid RGBA8 buffer length: expected {expected_len}, got {}",
                pixels_rgba.len()
            ));
        }

        let started = Instant::now();
        let cols = width.div_ceil(tile_size);
        let rows = height.div_ceil(tile_size);
        let total_tiles = (cols as usize)
            .checked_mul(rows as usize)
            .ok_or_else(|| "tile grid dimensions overflow".to_string())?;
        let stride = (width as usize) * 4;

        let state = self
            .surfaces
            .entry(surface_id)
            .or_insert_with(|| SurfaceTileState::new(tile_size));

        let reset = state.frame_size != Some((width, height))
            || state.tile_size != tile_size
            || state.tiles.len() != total_tiles;

        if reset {
            state.frame_size = Some((width, height));
            state.tile_size = tile_size;
            state.tiles.clear();
            state.tiles.reserve(total_tiles);
        }

        let mut exact_matches = 0usize;
        let mut perceptually_unchanged = 0usize;
        let mut dirty_tiles = Vec::new();
        let mut dirty_coords = Vec::new();

        for row in 0..rows {
            let y = row * tile_size;
            let tile_h = (height - y).min(tile_size);
            for col in 0..cols {
                let x = col * tile_size;
                let tile_w = (width - x).min(tile_size);
                let fnv = fnv1a_strided_tile_rgba(pixels_rgba, stride, x, y, tile_w, tile_h);

                if reset {
                    let curr_dhash = compute_strided_tile_dhash_rgba8(
                        pixels_rgba,
                        width,
                        height,
                        x,
                        y,
                        tile_w,
                        tile_h,
                    )
                    .map_err(|e| e.to_string())?;
                    state.tiles.push((fnv, curr_dhash));
                    dirty_tiles.push(DirtyTileEntry {
                        col,
                        row,
                        x,
                        y,
                        width: tile_w,
                        height: tile_h,
                        hamming: 64,
                    });
                    dirty_coords.push(TileCoord { col, row });
                    continue;
                }

                let idx = (row as usize) * (cols as usize) + (col as usize);
                let (cached_fnv, prev_dhash) = state.tiles[idx];

                if fnv == cached_fnv {
                    exact_matches += 1;
                    continue;
                }

                let curr_dhash = compute_strided_tile_dhash_rgba8(
                    pixels_rgba,
                    width,
                    height,
                    x,
                    y,
                    tile_w,
                    tile_h,
                )
                .map_err(|e| e.to_string())?;
                let dist = hamming_distance(prev_dhash, curr_dhash);

                if dist <= max_hamming {
                    perceptually_unchanged += 1;
                    // Update cached FNV while preserving baseline dHash to prevent drift.
                    state.tiles[idx].0 = fnv;
                } else {
                    state.tiles[idx] = (fnv, curr_dhash);
                    dirty_tiles.push(DirtyTileEntry {
                        col,
                        row,
                        x,
                        y,
                        width: tile_w,
                        height: tile_h,
                        hamming: dist,
                    });
                    dirty_coords.push(TileCoord { col, row });
                }
            }
        }

        let coalesced_regions = coalesce_dirty_tiles(&dirty_coords, tile_size, width, height)
            .map_err(|e| e.to_string())?
            .into_iter()
            .map(|r| CoalescedRegionDto {
                x: r.bbox_px.x,
                y: r.bbox_px.y,
                width: r.bbox_px.width,
                height: r.bbox_px.height,
                tile_count: r.tile_count,
            })
            .collect();

        let elapsed_us = started.elapsed().as_micros() as u64;
        let elapsed_ms = elapsed_us as f64 / 1000.0;
        let under_15ms_sla = elapsed_ms < 15.0;

        state.generation = state.generation.saturating_add(1);
        let dirty_count = dirty_tiles.len();

        Ok(BatchTileDiffResult {
            surface_id,
            generation: state.generation,
            total_tiles,
            dirty_count,
            exact_matches,
            perceptually_unchanged,
            dirty_tiles,
            coalesced_regions,
            elapsed_us,
            elapsed_ms,
            under_15ms_sla,
        })
    }
}

/// Canonical accessibility tree node used by [`AxTreeDeltaEngine`].
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AxNode {
    pub node_id: String,
    pub role: String,
    pub name: String,
    pub automation_id: Option<String>,
    pub value: Option<String>,
    pub bbox: Option<[i32; 4]>,
    pub enabled: Option<bool>,
    pub focused: Option<bool>,
}

fn value_to_i32(v: &Value, field: &str) -> Result<i32, String> {
    v.as_i64()
        .and_then(|n| i32::try_from(n).ok())
        .ok_or_else(|| format!("invalid integer for bbox field '{field}'"))
}

fn parse_optional_string(obj: &serde_json::Map<String, Value>, field: &str) -> Result<Option<String>, String> {
    match obj.get(field) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::String(s)) => Ok(Some(s.clone())),
        Some(_) => Err(format!("field '{field}' must be a string or null")),
    }
}

fn parse_optional_bool(obj: &serde_json::Map<String, Value>, field: &str) -> Result<Option<bool>, String> {
    match obj.get(field) {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Bool(b)) => Ok(Some(*b)),
        Some(_) => Err(format!("field '{field}' must be a boolean or null")),
    }
}

fn parse_optional_bbox(val: Option<&Value>) -> Result<Option<[i32; 4]>, String> {
    match val {
        None | Some(Value::Null) => Ok(None),
        Some(Value::Array(arr)) => {
            if arr.len() != 4 {
                return Err("bbox array must have exactly 4 integers [x, y, width, height]".to_string());
            }
            Ok(Some([
                value_to_i32(&arr[0], "0")?,
                value_to_i32(&arr[1], "1")?,
                value_to_i32(&arr[2], "2")?,
                value_to_i32(&arr[3], "3")?,
            ]))
        }
        Some(Value::Object(map)) => {
            let x = map
                .get("x")
                .ok_or_else(|| "bbox object missing 'x'".to_string())
                .and_then(|v| value_to_i32(v, "x"))?;
            let y = map
                .get("y")
                .ok_or_else(|| "bbox object missing 'y'".to_string())
                .and_then(|v| value_to_i32(v, "y"))?;
            let width = map
                .get("width")
                .ok_or_else(|| "bbox object missing 'width'".to_string())
                .and_then(|v| value_to_i32(v, "width"))?;
            let height = map
                .get("height")
                .ok_or_else(|| "bbox object missing 'height'".to_string())
                .and_then(|v| value_to_i32(v, "height"))?;
            Ok(Some([x, y, width, height]))
        }
        Some(_) => Err("bbox must be an array [x, y, w, h], an object {x, y, width, height}, or null".to_string()),
    }
}

/// Parses a JSON array value into a `Vec<AxNode>`.
///
/// Accepts `bbox` as either `[x, y, w, h]` array or `{"x":..,"y":..,"width":..,"height":..}`
/// object (or null/omitted). Rejects non-array inputs and missing/empty `node_id` values.
pub fn parse_ax_nodes(val: &Value) -> Result<Vec<AxNode>, String> {
    let arr = val
        .as_array()
        .ok_or_else(|| "nodes must be a JSON array".to_string())?;
    let mut out = Vec::with_capacity(arr.len());

    for (idx, item) in arr.iter().enumerate() {
        let obj = item
            .as_object()
            .ok_or_else(|| format!("node at index {idx} must be a JSON object"))?;
        let node_id = match obj.get("node_id") {
            Some(Value::String(s)) if !s.is_empty() => s.clone(),
            _ => return Err(format!("node at index {idx} missing non-empty 'node_id'")),
        };
        let role = match obj.get("role") {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(s)) => s.clone(),
            Some(_) => return Err(format!("node '{node_id}' field 'role' must be a string")),
        };
        let name = match obj.get("name") {
            None | Some(Value::Null) => String::new(),
            Some(Value::String(s)) => s.clone(),
            Some(_) => return Err(format!("node '{node_id}' field 'name' must be a string")),
        };
        let automation_id = parse_optional_string(obj, "automation_id")?;
        let value = parse_optional_string(obj, "value")?;
        let bbox = parse_optional_bbox(obj.get("bbox"))?;
        let enabled = parse_optional_bool(obj, "enabled")?;
        let focused = parse_optional_bool(obj, "focused")?;

        out.push(AxNode {
            node_id,
            role,
            name,
            automation_id,
            value,
            bbox,
            enabled,
            focused,
        });
    }

    Ok(out)
}

/// Description of a modified node returned by [`AxTreeDeltaEngine::diff_nodes`].
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct AxNodeModification {
    pub node_id: String,
    pub changed_fields: Vec<String>,
    pub prev_hash: String,
    pub curr_hash: String,
    pub node: AxNode,
}

/// Result returned by [`AxTreeDeltaEngine::diff_nodes`].
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct AxTreeDeltaResult {
    pub surface_id: u64,
    pub generation: u64,
    pub tree_hash: String,
    pub prev_tree_hash: Option<String>,
    pub changed: bool,
    pub added: Vec<AxNode>,
    pub removed: Vec<String>,
    pub modified: Vec<AxNodeModification>,
    pub unchanged_count: usize,
    pub elapsed_us: u64,
    pub elapsed_ms: f64,
}

#[inline]
fn fnv1a_update(mut hash: u64, bytes: &[u8]) -> u64 {
    for &b in bytes {
        hash ^= u64::from(b);
        hash = hash.wrapping_mul(FNV_PRIME);
    }
    hash
}

#[inline]
fn fnv1a_field_str(hash: u64, s: &str) -> u64 {
    let h = fnv1a_update(hash, &(s.len() as u64).to_le_bytes());
    fnv1a_update(h, s.as_bytes())
}

#[inline]
fn fnv1a_field_opt_str(hash: u64, opt: &Option<String>) -> u64 {
    match opt {
        None => fnv1a_update(hash, &[0u8]),
        Some(s) => {
            let h = fnv1a_update(hash, &[1u8]);
            fnv1a_field_str(h, s)
        }
    }
}

#[inline]
fn fnv1a_field_opt_bool(hash: u64, opt: Option<bool>) -> u64 {
    match opt {
        None => fnv1a_update(hash, &[0u8]),
        Some(false) => fnv1a_update(hash, &[1u8]),
        Some(true) => fnv1a_update(hash, &[2u8]),
    }
}

#[inline]
fn fnv1a_field_opt_bbox(hash: u64, opt: Option<[i32; 4]>) -> u64 {
    match opt {
        None => fnv1a_update(hash, &[0u8]),
        Some(b) => {
            let mut h = fnv1a_update(hash, &[1u8]);
            for v in b {
                h = fnv1a_update(h, &v.to_le_bytes());
            }
            h
        }
    }
}

fn hash_ax_node(node: &AxNode) -> u64 {
    let mut h = FNV_OFFSET_BASIS;
    h = fnv1a_field_str(h, &node.node_id);
    h = fnv1a_field_str(h, &node.role);
    h = fnv1a_field_str(h, &node.name);
    h = fnv1a_field_opt_str(h, &node.automation_id);
    h = fnv1a_field_opt_str(h, &node.value);
    h = fnv1a_field_opt_bbox(h, node.bbox);
    h = fnv1a_field_opt_bool(h, node.enabled);
    h = fnv1a_field_opt_bool(h, node.focused);
    h
}

fn hash_ax_tree(nodes: &BTreeMap<String, (u64, AxNode)>) -> u64 {
    let mut h = FNV_OFFSET_BASIS;
    h = fnv1a_update(h, &(nodes.len() as u64).to_le_bytes());
    for (node_id, (node_hash, _)) in nodes {
        h = fnv1a_field_str(h, node_id);
        h = fnv1a_update(h, &node_hash.to_le_bytes());
    }
    h
}

fn diff_changed_fields(prev: &AxNode, curr: &AxNode) -> Vec<String> {
    let mut fields = Vec::new();
    if prev.role != curr.role {
        fields.push("role".to_string());
    }
    if prev.name != curr.name {
        fields.push("name".to_string());
    }
    if prev.automation_id != curr.automation_id {
        fields.push("automation_id".to_string());
    }
    if prev.value != curr.value {
        fields.push("value".to_string());
    }
    if prev.bbox != curr.bbox {
        fields.push("bbox".to_string());
    }
    if prev.enabled != curr.enabled {
        fields.push("enabled".to_string());
    }
    if prev.focused != curr.focused {
        fields.push("focused".to_string());
    }
    fields
}

#[derive(Debug, Clone, Default)]
struct SurfaceAxState {
    generation: u64,
    prev_tree_hash: Option<String>,
    nodes: BTreeMap<String, (u64, AxNode)>,
}

/// Deterministic accessibility-tree delta engine computing added, removed,
/// and field-level modified nodes per `surface_id`.
#[derive(Debug, Default)]
pub struct AxTreeDeltaEngine {
    surfaces: HashMap<u64, SurfaceAxState>,
}

impl AxTreeDeltaEngine {
    /// Creates a new empty [`AxTreeDeltaEngine`].
    pub fn new() -> Self {
        Self {
            surfaces: HashMap::new(),
        }
    }

    /// Diffs `nodes` against the previous accessibility tree snapshot stored
    /// for `surface_id` and records the new snapshot.
    pub fn diff_nodes(&mut self, surface_id: u64, nodes: Vec<AxNode>) -> AxTreeDeltaResult {
        let started = Instant::now();

        let mut curr_map: BTreeMap<String, (u64, AxNode)> = BTreeMap::new();
        for node in nodes {
            let node_hash = hash_ax_node(&node);
            curr_map.insert(node.node_id.clone(), (node_hash, node));
        }

        let tree_hash = format!("{:016x}", hash_ax_tree(&curr_map));

        let state = self.surfaces.entry(surface_id).or_default();
        let prev_tree_hash = state.prev_tree_hash.clone();

        let mut added = Vec::new();
        let mut removed = Vec::new();
        let mut modified = Vec::new();
        let mut unchanged_count = 0usize;

        for (node_id, (curr_hash, curr_node)) in &curr_map {
            match state.nodes.get(node_id) {
                None => added.push(curr_node.clone()),
                Some((prev_hash, prev_node)) => {
                    if prev_hash == curr_hash && prev_node == curr_node {
                        unchanged_count += 1;
                    } else {
                        modified.push(AxNodeModification {
                            node_id: node_id.clone(),
                            changed_fields: diff_changed_fields(prev_node, curr_node),
                            prev_hash: format!("{prev_hash:016x}"),
                            curr_hash: format!("{curr_hash:016x}"),
                            node: curr_node.clone(),
                        });
                    }
                }
            }
        }

        for node_id in state.nodes.keys() {
            if !curr_map.contains_key(node_id) {
                removed.push(node_id.clone());
            }
        }

        let changed = !added.is_empty() || !removed.is_empty() || !modified.is_empty();
        state.generation = state.generation.saturating_add(1);
        state.prev_tree_hash = Some(tree_hash.clone());
        state.nodes = curr_map;

        let elapsed_us = started.elapsed().as_micros() as u64;
        let elapsed_ms = elapsed_us as f64 / 1000.0;

        AxTreeDeltaResult {
            surface_id,
            generation: state.generation,
            tree_hash,
            prev_tree_hash,
            changed,
            added,
            removed,
            modified,
            unchanged_count,
            elapsed_us,
            elapsed_ms,
        }
    }
}

/// Outcome returned by event-driven visual readiness waits.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct VisualReadinessOutcome {
    pub satisfied: bool,
    pub frames_observed: u64,
    pub elapsed_ms: f64,
    pub last_dirty_tiles: usize,
    pub timed_out: bool,
}

/// Cooperatively waits until `observe_dirty_count()` reports a frame with
/// `dirty_tiles > 0` or `deadline` expires.
///
/// Uses `std::thread::yield_now()` instead of fixed sleep polling.
/// If `observe_dirty_count()` returns `None`, no new frame was available yet.
pub fn wait_for_visual_change<F>(
    deadline: std::time::Duration,
    mut observe_dirty_count: F,
) -> VisualReadinessOutcome
where
    F: FnMut() -> Option<usize>,
{
    let start = Instant::now();
    let mut frames_observed = 0u64;
    let mut last_dirty_tiles = 0usize;

    loop {
        if let Some(dirty) = observe_dirty_count() {
            frames_observed = frames_observed.saturating_add(1);
            last_dirty_tiles = dirty;
            if dirty > 0 {
                return VisualReadinessOutcome {
                    satisfied: true,
                    frames_observed,
                    elapsed_ms: start.elapsed().as_secs_f64() * 1000.0,
                    last_dirty_tiles,
                    timed_out: false,
                };
            }
        }
        if start.elapsed() >= deadline {
            return VisualReadinessOutcome {
                satisfied: false,
                frames_observed,
                elapsed_ms: start.elapsed().as_secs_f64() * 1000.0,
                last_dirty_tiles,
                timed_out: true,
            };
        }
        std::thread::yield_now();
    }
}

/// Cooperatively waits until no dirty tiles are observed continuously for
/// `settle_window`, or `deadline` expires.
///
/// Any observed frame with `dirty_tiles > 0` resets the settle timer.
/// If `observe_dirty_count()` returns `None`, no new frame was available yet.
pub fn wait_for_region_settle<F>(
    settle_window: std::time::Duration,
    deadline: std::time::Duration,
    mut observe_dirty_count: F,
) -> VisualReadinessOutcome
where
    F: FnMut() -> Option<usize>,
{
    let start = Instant::now();
    let mut last_dirty_at = start;
    let mut frames_observed = 0u64;
    let mut last_dirty_tiles = 0usize;

    loop {
        if let Some(dirty) = observe_dirty_count() {
            frames_observed = frames_observed.saturating_add(1);
            last_dirty_tiles = dirty;
            if dirty > 0 {
                last_dirty_at = Instant::now();
            }
        }
        let now = Instant::now();
        if now.duration_since(last_dirty_at) >= settle_window {
            return VisualReadinessOutcome {
                satisfied: true,
                frames_observed,
                elapsed_ms: now.duration_since(start).as_secs_f64() * 1000.0,
                last_dirty_tiles,
                timed_out: false,
            };
        }
        if now.duration_since(start) >= deadline {
            return VisualReadinessOutcome {
                satisfied: false,
                frames_observed,
                elapsed_ms: now.duration_since(start).as_secs_f64() * 1000.0,
                last_dirty_tiles,
                timed_out: true,
            };
        }
        std::thread::yield_now();
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::perception::dirty_tiles::compute_dhash_rgba8;
    use serde_json::json;

    fn extract_tight_tile(
        frame: &[u8],
        frame_w: u32,
        tile_x: u32,
        tile_y: u32,
        tile_w: u32,
        tile_h: u32,
    ) -> Vec<u8> {
        let mut out = Vec::with_capacity((tile_w as usize) * (tile_h as usize) * 4);
        let stride = (frame_w as usize) * 4;
        let row_bytes = (tile_w as usize) * 4;
        for y in tile_y..(tile_y + tile_h) {
            let start = (y as usize) * stride + (tile_x as usize) * 4;
            out.extend_from_slice(&frame[start..start + row_bytes]);
        }
        out
    }

    fn make_patterned_frame(width: u32, height: u32) -> Vec<u8> {
        let mut buf = vec![0u8; (width as usize) * (height as usize) * 4];
        for y in 0..height {
            for x in 0..width {
                let off = ((y * width + x) * 4) as usize;
                buf[off] = ((x.wrapping_mul(37) ^ y.wrapping_mul(13)) & 0xFF) as u8;
                buf[off + 1] = ((x.wrapping_mul(17) + y.wrapping_mul(29)) & 0xFF) as u8;
                buf[off + 2] = ((x ^ y.wrapping_mul(7)) & 0xFF) as u8;
                buf[off + 3] = 255;
            }
        }
        buf
    }

    #[test]
    fn strided_dhash_matches_compute_dhash_rgba8_bit_for_bit() {
        let w = 200u32;
        let h = 150u32;
        let frame = make_patterned_frame(w, h);
        let tile_size = 64u32;

        // Interior, right-edge, bottom-edge, and bottom-right corner tiles.
        let coords = [
            (0, 0),
            (1, 0),
            (3, 0), // right edge: 8x64
            (0, 2), // bottom edge: 64x22
            (3, 2), // corner: 8x22
        ];

        for (col, row) in coords {
            let tx = col * tile_size;
            let ty = row * tile_size;
            let tw = (w - tx).min(tile_size);
            let th = (h - ty).min(tile_size);

            let tight = extract_tight_tile(&frame, w, tx, ty, tw, th);
            let expected = compute_dhash_rgba8(tw, th, &tight).unwrap();
            let actual = compute_strided_tile_dhash_rgba8(&frame, w, h, tx, ty, tw, th).unwrap();
            assert_eq!(actual, expected, "mismatch at tile ({col}, {row}) {tw}x{th}");
        }

        // Invalid dimensions and out-of-bounds checks.
        assert_eq!(
            compute_strided_tile_dhash_rgba8(&frame, w, h, 195, 0, 10, 10).unwrap_err(),
            PerceptionError::OutOfBounds
        );
        assert_eq!(
            compute_strided_tile_dhash_rgba8(&frame, w, h, 0, 0, 0, 10).unwrap_err(),
            PerceptionError::InvalidDimensions
        );
    }

    #[test]
    fn decode_base64_and_hex_roundtrip_and_errors() {
        assert_eq!(decode_base64("").unwrap(), b"");
        assert_eq!(decode_base64("Zg==").unwrap(), b"f");
        assert_eq!(decode_base64("Zm8=").unwrap(), b"fo");
        assert_eq!(decode_base64("Zm9v").unwrap(), b"foo");
        assert_eq!(decode_base64("Zm9v\r\n YmFy\t").unwrap(), b"foobar");
        assert_eq!(decode_base64("AP+/").unwrap(), vec![0x00, 0xFF, 0xBF]);

        assert!(decode_base64("Z").is_err());
        assert!(decode_base64("Zm9").is_err());
        assert!(decode_base64("====").is_err());
        assert!(decode_base64("Z=8=").is_err());
        assert!(decode_base64("Zm9v!").is_err());
        assert!(decode_base64("Zm8=A").is_err());
        assert!(decode_base64("Zm8=Zm8=").is_err());

        assert_eq!(decode_hex("").unwrap(), b"");
        assert_eq!(decode_hex("00 ff aB\n 10\tCd").unwrap(), vec![0x00, 0xFF, 0xAB, 0x10, 0xCD]);
        assert!(decode_hex("abc").is_err());
        assert!(decode_hex("zz").is_err());
    }

    #[test]
    fn batch_tile_dhash_engine_1280x720_diff_and_perceptual_gate() {
        let width = 1280u32;
        let height = 720u32;
        let tile_size = 64u32;
        let expected_tiles = (width.div_ceil(tile_size) * height.div_ceil(tile_size)) as usize;

        let mut engine = BatchTileDhashEngine::new();
        let mut frame = make_patterned_frame(width, height);

        // Frame 1: all tiles dirty.
        let r1 = engine.diff_frame(1, width, height, &frame, tile_size, 2).unwrap();
        assert_eq!(r1.generation, 1);
        assert_eq!(r1.total_tiles, expected_tiles);
        assert_eq!(r1.dirty_count, expected_tiles);
        assert_eq!(r1.exact_matches, 0);
        assert_eq!(r1.perceptually_unchanged, 0);
        assert!(!r1.coalesced_regions.is_empty());

        // Frame 2: identical -> 0 dirty, all exact matches.
        let r2 = engine.diff_frame(1, width, height, &frame, tile_size, 2).unwrap();
        assert_eq!(r2.generation, 2);
        assert_eq!(r2.dirty_count, 0);
        assert_eq!(r2.exact_matches, expected_tiles);
        assert_eq!(r2.perceptually_unchanged, 0);
        assert!(r2.coalesced_regions.is_empty());

        // Frame 3: mutate a high-contrast 40x40 patch starting at (128, 128) => tile (2, 2).
        for y in 128..168u32 {
            for x in 128..168u32 {
                let off = ((y * width + x) * 4) as usize;
                frame[off] = if (x + y) % 2 == 0 { 255 } else { 0 };
                frame[off + 1] = 255u8.saturating_sub(frame[off]);
                frame[off + 2] = 0;
            }
        }
        let r3 = engine.diff_frame(1, width, height, &frame, tile_size, 2).unwrap();
        assert_eq!(r3.generation, 3);
        assert_eq!(r3.dirty_count, 1);
        assert_eq!(r3.exact_matches, expected_tiles - 1);
        assert_eq!(r3.dirty_tiles[0].col, 2);
        assert_eq!(r3.dirty_tiles[0].row, 2);
        assert_eq!(r3.coalesced_regions.len(), 1);
        assert_eq!(
            r3.coalesced_regions[0],
            CoalescedRegionDto {
                x: 128,
                y: 128,
                width: 64,
                height: 64,
                tile_count: 1,
            }
        );

        // Frame 4: subtle 1-LSB noise in tile (0, 0) -> perceptually unchanged via dHash gate.
        let off = 0usize;
        frame[off] = frame[off].wrapping_add(1);
        let r4 = engine.diff_frame(1, width, height, &frame, tile_size, 2).unwrap();
        assert_eq!(r4.generation, 4);
        assert_eq!(r4.dirty_count, 0);
        assert_eq!(r4.perceptually_unchanged, 1);
        assert_eq!(r4.exact_matches, expected_tiles - 1);
    }

    #[test]
    fn ax_tree_delta_engine_and_parse_ax_nodes() {
        let raw_nodes = json!([
            {
                "node_id": "n1",
                "role": "button",
                "name": "Save",
                "automation_id": "btn_save",
                "value": null,
                "bbox": [10, 20, 100, 32],
                "enabled": true,
                "focused": false
            },
            {
                "node_id": "n2",
                "role": "textbox",
                "name": "Search",
                "automation_id": "txt_search",
                "value": "hello",
                "bbox": {"x": 120, "y": 20, "width": 200, "height": 32},
                "enabled": true,
                "focused": true
            }
        ]);

        let nodes = parse_ax_nodes(&raw_nodes).unwrap();
        assert_eq!(nodes.len(), 2);
        assert_eq!(nodes[0].bbox, Some([10, 20, 100, 32]));
        assert_eq!(nodes[1].bbox, Some([120, 20, 200, 32]));

        assert!(parse_ax_nodes(&json!({})).is_err());
        assert!(parse_ax_nodes(&json!([{"node_id": ""}])).is_err());
        assert!(parse_ax_nodes(&json!([{"role": "button"}])).is_err());

        let mut engine = AxTreeDeltaEngine::new();

        // Snapshot 1: all added.
        let d1 = engine.diff_nodes(7, nodes.clone());
        assert_eq!(d1.generation, 1);
        assert!(d1.prev_tree_hash.is_none());
        assert!(d1.changed);
        assert_eq!(d1.added.len(), 2);
        assert!(d1.removed.is_empty());
        assert!(d1.modified.is_empty());
        assert_eq!(d1.unchanged_count, 0);
        assert_eq!(d1.tree_hash.len(), 16);

        // Snapshot 2: identical -> unchanged.
        let d2 = engine.diff_nodes(7, nodes.clone());
        assert_eq!(d2.generation, 2);
        assert_eq!(d2.prev_tree_hash.as_deref(), Some(d1.tree_hash.as_str()));
        assert_eq!(d2.tree_hash, d1.tree_hash);
        assert!(!d2.changed);
        assert_eq!(d2.unchanged_count, 2);

        // Snapshot 3: remove n1, modify n2 (value + focused), add n3.
        let mut modified_n2 = nodes[1].clone();
        modified_n2.value = Some("world".to_string());
        modified_n2.focused = Some(false);
        let n3 = AxNode {
            node_id: "n3".to_string(),
            role: "label".to_string(),
            name: "Status".to_string(),
            automation_id: None,
            value: Some("Ready".to_string()),
            bbox: None,
            enabled: Some(true),
            focused: Some(false),
        };
        let d3 = engine.diff_nodes(7, vec![modified_n2, n3]);
        assert_eq!(d3.generation, 3);
        assert!(d3.changed);
        assert_eq!(d3.added.len(), 1);
        assert_eq!(d3.added[0].node_id, "n3");
        assert_eq!(d3.removed, vec!["n1".to_string()]);
        assert_eq!(d3.modified.len(), 1);
        assert_eq!(d3.modified[0].node_id, "n2");
        assert_eq!(
            d3.modified[0].changed_fields,
            vec!["value".to_string(), "focused".to_string()]
        );
        assert_eq!(d3.unchanged_count, 0);
        assert!(d3.elapsed_ms < 5.0);
    }

    #[test]
    fn wait_for_visual_change_immediate() {
        let outcome = wait_for_visual_change(std::time::Duration::from_millis(50), || Some(3));
        assert!(outcome.satisfied);
        assert!(!outcome.timed_out);
        assert_eq!(outcome.frames_observed, 1);
        assert_eq!(outcome.last_dirty_tiles, 3);
    }

    #[test]
    fn wait_for_visual_change_delayed() {
        let mut sequence = vec![None, Some(0), None, Some(2)].into_iter();
        let outcome =
            wait_for_visual_change(std::time::Duration::from_millis(50), || sequence.next().flatten());
        assert!(outcome.satisfied);
        assert!(!outcome.timed_out);
        assert_eq!(outcome.frames_observed, 2);
        assert_eq!(outcome.last_dirty_tiles, 2);
    }

    #[test]
    fn wait_for_visual_change_timeout() {
        let outcome = wait_for_visual_change(std::time::Duration::from_millis(10), || Some(0));
        assert!(!outcome.satisfied);
        assert!(outcome.timed_out);
        assert!(outcome.frames_observed >= 1);
        assert_eq!(outcome.last_dirty_tiles, 0);
    }

    #[test]
    fn wait_for_region_settle_after_burst() {
        let mut calls = 0usize;
        let outcome = wait_for_region_settle(
            std::time::Duration::from_millis(5),
            std::time::Duration::from_millis(200),
            || {
                calls += 1;
                if calls <= 2 {
                    Some(4)
                } else {
                    Some(0)
                }
            },
        );
        assert!(outcome.satisfied);
        assert!(!outcome.timed_out);
        assert_eq!(outcome.last_dirty_tiles, 0);
        assert!(outcome.frames_observed >= 3);
    }

    #[test]
    fn wait_for_region_settle_times_out_on_churn() {
        let outcome = wait_for_region_settle(
            std::time::Duration::from_millis(15),
            std::time::Duration::from_millis(30),
            || Some(1),
        );
        assert!(!outcome.satisfied);
        assert!(outcome.timed_out);
        assert_eq!(outcome.last_dirty_tiles, 1);
    }
}
