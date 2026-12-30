//! Exact pure-`std` 2D Euclidean Distance Transform (Felzenszwalb-Huttenlocher),
//! exact L2 Hausdorff distance, L1-resident BGR projection LUTs, full-resolution
//! `i32` connected components labeling, and continuous `f64` 2D integral image.
//!
//! Preserves low-watermark perception invariants:
//! - **G1**: Exact L2 Hausdorff via Felzenszwalb-Huttenlocher EDT (no `p95` shortcut).
//! - **G2**: Full-resolution connected components (no `2x2 max_pool` downsampling).
//! - **G3**: `i32` CCL labels (no `u16` overflow) and `f64` integral image (no `i32` overflow).
//! - **G6**: L1-resident `[f32; 256]` BGR projection LUTs with IEEE-754 half-to-even rounding
//!   (`f32::round_ties_even`), matching OpenCV `cv.transform` with no Q16 fixed-point drift.

use super::snapshot::PerceptionError;

/// L1-resident `[f32; 256]` lookup tables for exact BGR/BGRA linear projection to `u8`.
///
/// Total size is ~3 KiB (`3 * 1024 + 4` bytes), keeping all three channel tables
/// resident in L1 data cache without Q16 fixed-point quantization drift (`G6`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct BgrProjectionLut {
    pub b: [f32; 256],
    pub g: [f32; 256],
    pub r: [f32; 256],
    pub bias: f32,
}

impl BgrProjectionLut {
    /// Precomputes per-channel `f32` LUT entries for weights `(wb, wg, wr)` and `bias`.
    pub fn new(wb: f32, wg: f32, wr: f32, bias: f32) -> Self {
        let mut b = [0.0f32; 256];
        let mut g = [0.0f32; 256];
        let mut r = [0.0f32; 256];
        let mut i = 0usize;
        while i < 256 {
            let v = i as f32;
            b[i] = v * wb;
            g[i] = v * wg;
            r[i] = v * wr;
            i += 1;
        }
        Self { b, g, r, bias }
    }

    /// Standard BT.601 luminance projection weights `(0.114, 0.587, 0.299, 0.0)`.
    pub fn bt601_luma() -> Self {
        Self::new(0.114, 0.587, 0.299, 0.0)
    }

    /// Projects packed 3-byte `BGR` pixels into `u8` using IEEE-754 half-to-even rounding.
    pub fn project_bgr_to_u8(&self, bgr: &[u8], out: &mut [u8]) -> Result<(), PerceptionError> {
        if bgr.len() % 3 != 0 || out.len() != bgr.len() / 3 {
            return Err(PerceptionError::InvalidDimensions);
        }
        for (px, dst) in bgr.chunks_exact(3).zip(out.iter_mut()) {
            let sum = self.b[px[0] as usize]
                + self.g[px[1] as usize]
                + self.r[px[2] as usize]
                + self.bias;
            *dst = sum.clamp(0.0, 255.0).round_ties_even() as u8;
        }
        Ok(())
    }

    /// Projects packed 4-byte `BGRA` pixels (ignoring alpha) into `u8` using
    /// IEEE-754 half-to-even rounding.
    pub fn project_bgra_to_u8(&self, bgra: &[u8], out: &mut [u8]) -> Result<(), PerceptionError> {
        if bgra.len() % 4 != 0 || out.len() != bgra.len() / 4 {
            return Err(PerceptionError::InvalidDimensions);
        }
        for (px, dst) in bgra.chunks_exact(4).zip(out.iter_mut()) {
            let sum = self.b[px[0] as usize]
                + self.g[px[1] as usize]
                + self.r[px[2] as usize]
                + self.bias;
            *dst = sum.clamp(0.0, 255.0).round_ties_even() as u8;
        }
        Ok(())
    }
}

/// Exact `O(N)` 1D squared Euclidean distance transform via Felzenszwalb-Huttenlocher
/// lower-envelope of parabolas.
///
/// Handles all-`f64::INFINITY` inputs cleanly without producing `NaN`.
///
/// # Panics
/// Panics if `out.len() < f.len()`, `v.len() < f.len()`, or `z.len() < f.len() + 1`.
pub fn fh_edt_1d(f: &[f64], out: &mut [f64], v: &mut [usize], z: &mut [f64]) {
    let n = f.len();
    if n == 0 {
        return;
    }
    assert!(out.len() >= n, "fh_edt_1d: out buffer too small");
    assert!(v.len() >= n, "fh_edt_1d: v buffer too small");
    assert!(z.len() >= n + 1, "fh_edt_1d: z buffer too small");

    // Locate the first finite entry so `v[k]` only ever stores finite parabolas.
    let Some(first) = f.iter().position(|val| val.is_finite()) else {
        out[..n].fill(f64::INFINITY);
        return;
    };

    let mut k = 0usize;
    v[0] = first;
    z[0] = f64::NEG_INFINITY;
    z[1] = f64::INFINITY;

    for q in (first + 1)..n {
        let fq = f[q];
        if !fq.is_finite() {
            continue;
        }
        let q_f = q as f64;
        let fq_plus_q2 = fq + q_f * q_f;
        let s = loop {
            let r = v[k];
            let r_f = r as f64;
            let inter = (fq_plus_q2 - (f[r] + r_f * r_f)) / (2.0 * (q_f - r_f));
            if k > 0 && inter <= z[k] {
                k -= 1;
            } else {
                break inter;
            }
        };
        k += 1;
        v[k] = q;
        z[k] = s;
        z[k + 1] = f64::INFINITY;
    }

    let mut j = 0usize;
    for (q, dst) in out[..n].iter_mut().enumerate() {
        let q_f = q as f64;
        while z[j + 1] < q_f {
            j += 1;
        }
        let r = v[j];
        let d = q_f - (r as f64);
        *dst = d * d + f[r];
    }
}

fn validate_dims(len: usize, width: usize, height: usize) -> Result<usize, PerceptionError> {
    if width == 0 || height == 0 {
        return Err(PerceptionError::InvalidDimensions);
    }
    let expected = width
        .checked_mul(height)
        .ok_or(PerceptionError::InvalidDimensions)?;
    if len != expected {
        return Err(PerceptionError::InvalidDimensions);
    }
    Ok(expected)
}

/// Exact sparse-column Felzenszwalb-Huttenlocher 2D squared L2 Euclidean distance transform.
///
/// Foreground pixels (`true`) have distance `0.0`. If the entire mask is empty (`all false`),
/// returns `vec![f64::INFINITY; width * height]`.
pub fn fh_edt_2d_sq(
    mask: &[bool],
    width: usize,
    height: usize,
) -> Result<Vec<f64>, PerceptionError> {
    let total = validate_dims(mask.len(), width, height)?;
    let mut dist = vec![f64::INFINITY; total];

    let max_dim = width.max(height);
    let mut f_buf = vec![0.0f64; max_dim];
    let mut out_buf = vec![0.0f64; max_dim];
    let mut v_buf = vec![0usize; max_dim];
    let mut z_buf = vec![0.0f64; max_dim + 1];

    // Pass 1 (sparse columns): skip columns containing no foreground pixels.
    let mut any_fg = false;
    for x in 0..width {
        let mut col_has_fg = false;
        for y in 0..height {
            if mask[y * width + x] {
                col_has_fg = true;
                break;
            }
        }
        if !col_has_fg {
            continue;
        }
        any_fg = true;
        for y in 0..height {
            f_buf[y] = if mask[y * width + x] {
                0.0
            } else {
                f64::INFINITY
            };
        }
        fh_edt_1d(&f_buf[..height], &mut out_buf[..height], &mut v_buf, &mut z_buf);
        for y in 0..height {
            dist[y * width + x] = out_buf[y];
        }
    }

    if !any_fg {
        return Ok(dist);
    }

    // Pass 2 (rows): transform each row that contains at least one finite value.
    for y in 0..height {
        let row_start = y * width;
        let row = &mut dist[row_start..row_start + width];
        if !row.iter().any(|val| val.is_finite()) {
            continue;
        }
        fh_edt_1d(row, &mut out_buf[..width], &mut v_buf, &mut z_buf);
        row.copy_from_slice(&out_buf[..width]);
    }

    Ok(dist)
}

/// Exact Felzenszwalb-Huttenlocher 2D L2 Euclidean distance transform.
pub fn fh_edt_2d(
    mask: &[bool],
    width: usize,
    height: usize,
) -> Result<Vec<f64>, PerceptionError> {
    let mut dist = fh_edt_2d_sq(mask, width, height)?;
    for d in &mut dist {
        *d = d.sqrt();
    }
    Ok(dist)
}

/// Result of an exact symmetric and directed L2 Hausdorff distance calculation (`G1`).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct HausdorffResult {
    pub directed_a_to_b: f64,
    pub directed_b_to_a: f64,
    pub symmetric_l2: f64,
    pub count_a: usize,
    pub count_b: usize,
}

/// Computes the exact L2 Hausdorff distance between two binary masks of identical dimensions.
///
/// Never uses percentile (`p95`) shortcuts (`G1`).
pub fn exact_hausdorff_l2(
    mask_a: &[bool],
    mask_b: &[bool],
    width: usize,
    height: usize,
) -> Result<HausdorffResult, PerceptionError> {
    let total = validate_dims(mask_a.len(), width, height)?;
    if mask_b.len() != total {
        return Err(PerceptionError::InvalidDimensions);
    }

    let count_a = mask_a.iter().filter(|&&b| b).count();
    let count_b = mask_b.iter().filter(|&&b| b).count();

    if count_a == 0 && count_b == 0 {
        return Ok(HausdorffResult {
            directed_a_to_b: 0.0,
            directed_b_to_a: 0.0,
            symmetric_l2: 0.0,
            count_a: 0,
            count_b: 0,
        });
    }

    if count_a == 0 || count_b == 0 {
        let directed_a_to_b = if count_a == 0 { 0.0 } else { f64::INFINITY };
        let directed_b_to_a = if count_b == 0 { 0.0 } else { f64::INFINITY };
        return Ok(HausdorffResult {
            directed_a_to_b,
            directed_b_to_a,
            symmetric_l2: f64::INFINITY,
            count_a,
            count_b,
        });
    }

    let edt_b = fh_edt_2d_sq(mask_b, width, height)?;
    let edt_a = fh_edt_2d_sq(mask_a, width, height)?;

    let mut max_sq_a_to_b = 0.0f64;
    let mut max_sq_b_to_a = 0.0f64;
    for i in 0..total {
        if mask_a[i] && edt_b[i] > max_sq_a_to_b {
            max_sq_a_to_b = edt_b[i];
        }
        if mask_b[i] && edt_a[i] > max_sq_b_to_a {
            max_sq_b_to_a = edt_a[i];
        }
    }

    let directed_a_to_b = max_sq_a_to_b.sqrt();
    let directed_b_to_a = max_sq_b_to_a.sqrt();
    Ok(HausdorffResult {
        directed_a_to_b,
        directed_b_to_a,
        symmetric_l2: directed_a_to_b.max(directed_b_to_a),
        count_a,
        count_b,
    })
}

/// Result of full-resolution `i32` connected components labeling (`G2`, `G3`).
///
/// Background pixels receive label `0`; foreground components receive labels
/// `1..=component_count`. `areas` has length `(component_count + 1) as usize`,
/// where `areas[0]` is the background pixel count and `areas[label as usize]`
/// is the pixel count for foreground component `label` (matching OpenCV `CC_STAT_AREA`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CclResult {
    pub labels: Vec<i32>,
    pub component_count: i32,
    pub areas: Vec<u32>,
}

struct UnionFind {
    parent: Vec<i32>,
    rank: Vec<u8>,
}

impl UnionFind {
    fn new() -> Self {
        // Reserve index 0 as the sentinel background label.
        Self {
            parent: vec![0],
            rank: vec![0],
        }
    }

    fn make_set(&mut self) -> Result<i32, PerceptionError> {
        let next = self.parent.len();
        let label = i32::try_from(next).map_err(|_| PerceptionError::OutOfBounds)?;
        self.parent.push(label);
        self.rank.push(0);
        Ok(label)
    }

    fn find(&mut self, mut x: i32) -> i32 {
        let mut root = x;
        while self.parent[root as usize] != root {
            root = self.parent[root as usize];
        }
        while self.parent[x as usize] != root {
            let next = self.parent[x as usize];
            self.parent[x as usize] = root;
            x = next;
        }
        root
    }

    fn union(&mut self, a: i32, b: i32) {
        let ra = self.find(a);
        let rb = self.find(b);
        if ra == rb {
            return;
        }
        let rank_a = self.rank[ra as usize];
        let rank_b = self.rank[rb as usize];
        if rank_a < rank_b {
            self.parent[ra as usize] = rb;
        } else if rank_a > rank_b {
            self.parent[rb as usize] = ra;
        } else {
            self.parent[rb as usize] = ra;
            self.rank[ra as usize] = rank_a.saturating_add(1);
        }
    }
}

/// Full-resolution 2-pass union-find connected components labeling with `i32` labels.
///
/// Supports both 4-connectivity (`connectivity_8 == false`) and 8-connectivity
/// (`connectivity_8 == true`). Never downsamples the input mask (`G2`) and avoids
/// `u16` label overflow (`G3`).
pub fn connected_components_i32(
    mask: &[bool],
    width: usize,
    height: usize,
    connectivity_8: bool,
) -> Result<CclResult, PerceptionError> {
    let total = validate_dims(mask.len(), width, height)?;
    let mut labels = vec![0i32; total];
    let mut uf = UnionFind::new();

    // Pass 1: provisional labeling and union of adjacent foreground neighbors.
    for y in 0..height {
        let row = y * width;
        for x in 0..width {
            let idx = row + x;
            if !mask[idx] {
                continue;
            }

            let mut min_label = 0i32;
            let mut consider = |neighbor: i32, uf: &mut UnionFind| {
                if neighbor == 0 {
                    return;
                }
                if min_label == 0 {
                    min_label = neighbor;
                } else {
                    uf.union(min_label, neighbor);
                    if neighbor < min_label {
                        min_label = neighbor;
                    }
                }
            };

            if x > 0 {
                consider(labels[idx - 1], &mut uf);
            }
            if y > 0 {
                let up = idx - width;
                consider(labels[up], &mut uf);
                if connectivity_8 {
                    if x > 0 {
                        consider(labels[up - 1], &mut uf);
                    }
                    if x + 1 < width {
                        consider(labels[up + 1], &mut uf);
                    }
                }
            }

            if min_label == 0 {
                labels[idx] = uf.make_set()?;
            } else {
                labels[idx] = min_label;
            }
        }
    }

    // Pass 2: flatten union-find roots and compact labels into `1..=component_count`.
    let num_provisional = uf.parent.len();
    let mut remap = vec![0i32; num_provisional];
    let mut component_count = 0i32;
    for provisional in 1..num_provisional {
        let root = uf.find(provisional as i32) as usize;
        if remap[root] == 0 {
            component_count = component_count
                .checked_add(1)
                .ok_or(PerceptionError::OutOfBounds)?;
            remap[root] = component_count;
        }
        remap[provisional] = remap[root];
    }

    let areas_len = usize::try_from(component_count)
        .ok()
        .and_then(|c| c.checked_add(1))
        .ok_or(PerceptionError::OutOfBounds)?;
    let mut areas = vec![0u32; areas_len];

    for label in &mut labels {
        if *label != 0 {
            *label = remap[*label as usize];
        }
        areas[*label as usize] = areas[*label as usize].saturating_add(1);
    }

    Ok(CclResult {
        labels,
        component_count,
        areas,
    })
}

/// Continuous `f64` 2D summed-area table (integral image) stored at `(height + 1) * (width + 1)`.
///
/// Uses IEEE-754 `f64` (53-bit exact integer mantissa) to prevent `i32` overflow on
/// 4K/8K/16K surfaces (`G3`).
#[derive(Debug, Clone, PartialEq)]
pub struct IntegralImageF64 {
    pub width: usize,
    pub height: usize,
    pub data: Vec<f64>,
}

impl IntegralImageF64 {
    /// Builds an `(height + 1) * (width + 1)` `f64` integral image from a grayscale `u8` buffer.
    pub fn from_u8(gray: &[u8], width: usize, height: usize) -> Result<Self, PerceptionError> {
        validate_dims(gray.len(), width, height)?;
        let stride = width
            .checked_add(1)
            .ok_or(PerceptionError::InvalidDimensions)?;
        let rows = height
            .checked_add(1)
            .ok_or(PerceptionError::InvalidDimensions)?;
        let total = rows
            .checked_mul(stride)
            .ok_or(PerceptionError::InvalidDimensions)?;

        let mut data = vec![0.0f64; total];
        for y in 0..height {
            let mut row_sum = 0.0f64;
            let src_row = y * width;
            let dst_row = (y + 1) * stride;
            let prev_row = y * stride;
            for x in 0..width {
                row_sum += f64::from(gray[src_row + x]);
                data[dst_row + x + 1] = data[prev_row + x + 1] + row_sum;
            }
        }

        Ok(Self {
            width,
            height,
            data,
        })
    }

    /// Returns the sum over the half-open rectangle `[x0, x1) x [y0, y1)`.
    ///
    /// Coordinates are clamped safely to `0..=width` and `0..=height`; returns `0.0`
    /// if the clamped rectangle is empty (`x0 >= x1` or `y0 >= y1`).
    pub fn rect_sum(&self, x0: usize, y0: usize, x1: usize, y1: usize) -> f64 {
        let cx0 = x0.min(self.width);
        let cy0 = y0.min(self.height);
        let cx1 = x1.min(self.width);
        let cy1 = y1.min(self.height);
        if cx0 >= cx1 || cy0 >= cy1 {
            return 0.0;
        }
        let stride = self.width + 1;
        self.data[cy1 * stride + cx1]
            - self.data[cy0 * stride + cx1]
            - self.data[cy1 * stride + cx0]
            + self.data[cy0 * stride + cx0]
    }

    /// Computes an exact area-weighted `8x8` descriptor over continuous sub-pixel cell
    /// boundaries `[col * width / 8.0, (col + 1) * width / 8.0) x
    /// [row * height / 8.0, (row + 1) * height / 8.0)`.
    ///
    /// Works accurately for both exact multiples of 8 and arbitrary non-divisible or
    /// sub-8px dimensions.
    pub fn grid_8x8_descriptor(&self) -> [f64; 64] {
        let mut out = [0.0f64; 64];
        if self.width == 0 || self.height == 0 {
            return out;
        }
        let w_f = self.width as f64;
        let h_f = self.height as f64;

        for row in 0..8usize {
            let fy0 = (row as f64) * h_f / 8.0;
            let fy1 = ((row + 1) as f64) * h_f / 8.0;
            let cell_h = fy1 - fy0;
            let py_start = (fy0.floor() as usize).min(self.height);
            let py_end = (fy1.ceil() as usize).min(self.height);

            for col in 0..8usize {
                let fx0 = (col as f64) * w_f / 8.0;
                let fx1 = ((col + 1) as f64) * w_f / 8.0;
                let cell_w = fx1 - fx0;
                let cell_area = cell_w * cell_h;
                if cell_area <= 0.0 {
                    continue;
                }

                let px_start = (fx0.floor() as usize).min(self.width);
                let px_end = (fx1.ceil() as usize).min(self.width);

                // Interior pixels fully covered by `[fx0, fx1) x [fy0, fy1)`.
                let ix0 = (fx0.ceil() as usize).min(self.width);
                let ix1 = (fx1.floor() as usize).min(self.width);
                let iy0 = (fy0.ceil() as usize).min(self.height);
                let iy1 = (fy1.floor() as usize).min(self.height);

                let mut weighted_sum = 0.0f64;
                let has_interior = ix0 < ix1 && iy0 < iy1;
                if has_interior {
                    weighted_sum += self.rect_sum(ix0, iy0, ix1, iy1);
                }

                for py in py_start..py_end {
                    let y_lo = fy0.max(py as f64);
                    let y_hi = fy1.min((py + 1) as f64);
                    let wy = y_hi - y_lo;
                    if wy <= 0.0 {
                        continue;
                    }
                    let y_interior = has_interior && py >= iy0 && py < iy1;
                    for px in px_start..px_end {
                        if y_interior && px >= ix0 && px < ix1 {
                            continue;
                        }
                        let x_lo = fx0.max(px as f64);
                        let x_hi = fx1.min((px + 1) as f64);
                        let wx = x_hi - x_lo;
                        if wx <= 0.0 {
                            continue;
                        }
                        let val = self.rect_sum(px, py, px + 1, py + 1);
                        weighted_sum += val * wx * wy;
                    }
                }

                out[row * 8 + col] = weighted_sum / cell_area;
            }
        }

        out
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn brute_force_edt_2d_sq(mask: &[bool], width: usize, height: usize) -> Vec<f64> {
        let mut fg = Vec::new();
        for y in 0..height {
            for x in 0..width {
                if mask[y * width + x] {
                    fg.push((x as f64, y as f64));
                }
            }
        }
        let mut out = vec![f64::INFINITY; width * height];
        if fg.is_empty() {
            return out;
        }
        for y in 0..height {
            for x in 0..width {
                let mut best = f64::INFINITY;
                let xf = x as f64;
                let yf = y as f64;
                for &(fx, fy) in &fg {
                    let dx = xf - fx;
                    let dy = yf - fy;
                    let d2 = dx * dx + dy * dy;
                    if d2 < best {
                        best = d2;
                    }
                }
                out[y * width + x] = best;
            }
        }
        out
    }

    #[test]
    fn lut_half_to_even_and_clamping() {
        // Use exact dyadic weights so `sum` hits exact half-integers (2.5, 3.5).
        let lut = BgrProjectionLut::new(1.0, 0.5, -1.0, 0.0);

        let bgr = [
            2, 1, 0, // 2.0 + 0.5 = 2.5 -> 2 (half-to-even)
            3, 1, 0, // 3.0 + 0.5 = 3.5 -> 4 (half-to-even)
            0, 0, 50, // -50.0 -> clamped 0
            255, 200, 0, // 355.0 -> clamped 255
        ];
        let mut out = [0u8; 4];
        lut.project_bgr_to_u8(&bgr, &mut out).unwrap();
        assert_eq!(out, [2, 4, 0, 255]);

        let bgra = [
            2, 1, 0, 123, // 2.5 -> 2, alpha ignored
            3, 1, 0, 255, // 3.5 -> 4, alpha ignored
            0, 0, 50, 0, // clamped 0
            255, 200, 0, 42, // clamped 255
        ];
        let mut out_a = [0u8; 4];
        lut.project_bgra_to_u8(&bgra, &mut out_a).unwrap();
        assert_eq!(out_a, [2, 4, 0, 255]);

        let luma = BgrProjectionLut::bt601_luma();
        let mut luma_out = [0u8; 2];
        luma.project_bgr_to_u8(&[0, 0, 0, 255, 255, 255], &mut luma_out)
            .unwrap();
        assert_eq!(luma_out, [0, 255]);

        // Dimension mismatch checks.
        assert_eq!(
            luma.project_bgr_to_u8(&[0, 0], &mut luma_out),
            Err(PerceptionError::InvalidDimensions)
        );
        assert_eq!(
            luma.project_bgra_to_u8(&[0, 0, 0, 0], &mut luma_out),
            Err(PerceptionError::InvalidDimensions)
        );
    }

    #[test]
    fn fh_edt_1d_all_inf_and_empty() {
        let mut out = [0.0f64; 4];
        let mut v = [0usize; 4];
        let mut z = [0.0f64; 5];
        fh_edt_1d(&[], &mut out[..0], &mut v[..0], &mut z[..1]);

        let infs = [f64::INFINITY; 4];
        fh_edt_1d(&infs, &mut out, &mut v, &mut z);
        assert!(out.iter().all(|x| x.is_infinite() && x.is_sign_positive()));
    }

    #[test]
    fn fh_edt_matches_brute_force_across_shapes() {
        let cases: Vec<(usize, usize, Vec<(usize, usize)>)> = vec![
            (7, 5, vec![]), // empty
            (7, 5, vec![(3, 2)]), // single pixel
            (11, 4, vec![(0, 0), (10, 3)]), // sparse corners, non-square
            (
                9,
                13,
                vec![(1, 1), (2, 1), (5, 7), (8, 0), (0, 12), (4, 6), (7, 10)],
            ),
        ];

        for (w, h, pts) in cases {
            let mut mask = vec![false; w * h];
            for (x, y) in pts {
                mask[y * w + x] = true;
            }
            let got_sq = fh_edt_2d_sq(&mask, w, h).unwrap();
            let got = fh_edt_2d(&mask, w, h).unwrap();
            let exp_sq = brute_force_edt_2d_sq(&mask, w, h);

            for i in 0..(w * h) {
                if exp_sq[i].is_infinite() {
                    assert!(got_sq[i].is_infinite() && got_sq[i].is_sign_positive());
                    assert!(got[i].is_infinite() && got[i].is_sign_positive());
                } else {
                    assert!(
                        (got_sq[i] - exp_sq[i]).abs() <= 1e-12,
                        "sq mismatch at {i} for {w}x{h}: got={}, exp={}",
                        got_sq[i],
                        exp_sq[i]
                    );
                    assert!(
                        (got[i] - exp_sq[i].sqrt()).abs() <= 1e-12,
                        "l2 mismatch at {i} for {w}x{h}: got={}, exp={}",
                        got[i],
                        exp_sq[i].sqrt()
                    );
                }
            }
        }
    }

    #[test]
    fn exact_hausdorff_catches_single_pixel_outlier() {
        // 40 identical foreground pixels plus 1 outlier far away (~97.5% overlap):
        // a p95 shortcut would report 0.0, whereas exact Hausdorff catches the outlier.
        let w = 64usize;
        let h = 32usize;
        let mut a = vec![false; w * h];
        let mut b = vec![false; w * h];
        for x in 0..40 {
            a[x] = true;
            b[x] = true;
        }
        // Single outlier pixel at (60, 30); nearest pixel in `a` is (39, 0).
        b[30 * w + 60] = true;

        let res = exact_hausdorff_l2(&a, &b, w, h).unwrap();
        let expected = ((60.0f64 - 39.0).powi(2) + (30.0f64 - 0.0).powi(2)).sqrt();
        assert_eq!(res.count_a, 40);
        assert_eq!(res.count_b, 41);
        assert!(res.directed_a_to_b.abs() <= 1e-12);
        assert!((res.directed_b_to_a - expected).abs() <= 1e-12);
        assert!((res.symmetric_l2 - expected).abs() <= 1e-12);

        // Both empty & one empty edge cases.
        let empty = vec![false; w * h];
        let both_empty = exact_hausdorff_l2(&empty, &empty, w, h).unwrap();
        assert_eq!(both_empty.symmetric_l2, 0.0);
        let one_empty = exact_hausdorff_l2(&a, &empty, w, h).unwrap();
        assert_eq!(one_empty.directed_a_to_b, f64::INFINITY);
        assert_eq!(one_empty.directed_b_to_a, 0.0);
        assert_eq!(one_empty.symmetric_l2, f64::INFINITY);
    }

    #[test]
    fn ccl_4_vs_8_connectivity_and_edge_cases() {
        // Diagonal touching pair:
        // # . .
        // . # .
        // . . #
        let w = 3usize;
        let h = 3usize;
        let diag = vec![true, false, false, false, true, false, false, false, true];

        let r4 = connected_components_i32(&diag, w, h, false).unwrap();
        assert_eq!(r4.component_count, 3);
        assert_eq!(r4.areas, vec![6, 1, 1, 1]);

        let r8 = connected_components_i32(&diag, w, h, true).unwrap();
        assert_eq!(r8.component_count, 1);
        assert_eq!(r8.areas, vec![6, 3]);
        assert_eq!(r8.labels, vec![1, 0, 0, 0, 1, 0, 0, 0, 1]);

        // Empty mask.
        let empty = vec![false; 6];
        let re = connected_components_i32(&empty, 3, 2, true).unwrap();
        assert_eq!(re.component_count, 0);
        assert_eq!(re.areas, vec![6]);
        assert!(re.labels.iter().all(|&l| l == 0));

        // Full mask.
        let full = vec![true; 6];
        let rf = connected_components_i32(&full, 3, 2, false).unwrap();
        assert_eq!(rf.component_count, 1);
        assert_eq!(rf.areas, vec![0, 6]);
        assert!(rf.labels.iter().all(|&l| l == 1));
    }

    #[test]
    fn integral_image_f64_accuracy_and_no_i32_overflow() {
        // Small exact verification.
        let w = 16usize;
        let h = 16usize;
        let mut gray = vec![0u8; w * h];
        for y in 0..h {
            for x in 0..w {
                gray[y * w + x] = ((y * 10 + x) % 256) as u8;
            }
        }
        let ii = IntegralImageF64::from_u8(&gray, w, h).unwrap();
        assert!((ii.rect_sum(2, 3, 7, 11) - {
            let mut s = 0.0;
            for y in 3..11 {
                for x in 2..7 {
                    s += f64::from(gray[y * w + x]);
                }
            }
            s
        })
        .abs() <= 1e-12);
        // Empty and out-of-bounds clamping.
        assert_eq!(ii.rect_sum(5, 5, 5, 10), 0.0);
        assert_eq!(ii.rect_sum(10, 5, 5, 10), 0.0);
        assert_eq!(ii.rect_sum(0, 0, 999, 999), ii.rect_sum(0, 0, w, h));

        let desc = ii.grid_8x8_descriptor();
        for row in 0..8 {
            for col in 0..8 {
                let expected = ii.rect_sum(col * 2, row * 2, col * 2 + 2, row * 2 + 2) / 4.0;
                assert!((desc[row * 8 + col] - expected).abs() <= 1e-12);
            }
        }

        // Sub-8px continuous descriptor check (constant image -> every cell == 42.0).
        let small = vec![42u8; 3 * 5];
        let ii_small = IntegralImageF64::from_u8(&small, 3, 5).unwrap();
        let desc_small = ii_small.grid_8x8_descriptor();
        for &v in &desc_small {
            assert!((v - 42.0).abs() <= 1e-12);
        }

        // Prove no `i32` overflow: 3000 * 3000 * 255 = 2_295_000_000 > i32::MAX (2_147_483_647).
        let big_w = 3000usize;
        let big_h = 3000usize;
        let big_gray = vec![255u8; big_w * big_h];
        let big_ii = IntegralImageF64::from_u8(&big_gray, big_w, big_h).unwrap();
        let total_sum = big_ii.rect_sum(0, 0, big_w, big_h);
        assert!(total_sum > f64::from(i32::MAX));
        assert_eq!(total_sum, 2_295_000_000.0);
    }
}
