use std::collections::{HashMap, HashSet};
use std::sync::Arc;
use std::time::Instant;

use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

/// Fixed-point feature descriptor for a single crop of a `SurfaceSnapshot`.
///
/// All metrics use deterministic integer arithmetic (`0..=25500` for luminance
/// and chroma averages) with no floating-point operations.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FeatureDescriptor {
    pub crop: Rect,
    pub surface_revision: u64,
    /// Average luminance (`0..=25500`) in TL, TR, BL, BR quadrant order.
    pub quadrant_luma: [u32; 4],
    /// Average chroma magnitude (`0..=25500`) in TL, TR, BL, BR quadrant order.
    pub quadrant_chroma: [u32; 4],
    /// Signed horizontal luminance gradient summed across adjacent pixel pairs.
    pub grad_x_signed: i64,
    /// Signed vertical luminance gradient summed across adjacent pixel pairs.
    pub grad_y_signed: i64,
    /// Mean absolute luminance deviation from crop mean plus mean chroma energy.
    pub enabled_contrast: u32,
}

impl FeatureDescriptor {
    /// Deterministic L1 distance incorporating quadrant luma, quadrant chroma,
    /// signed directional gradients, and enabled contrast.
    pub fn l1_distance(&self, other: &FeatureDescriptor) -> u64 {
        let mut dist = 0u64;
        for i in 0..4 {
            dist = dist.saturating_add(self.quadrant_luma[i].abs_diff(other.quadrant_luma[i]) as u64);
            dist =
                dist.saturating_add(self.quadrant_chroma[i].abs_diff(other.quadrant_chroma[i]) as u64);
        }
        dist = dist.saturating_add(self.grad_x_signed.abs_diff(other.grad_x_signed));
        dist = dist.saturating_add(self.grad_y_signed.abs_diff(other.grad_y_signed));
        dist = dist.saturating_add(self.enabled_contrast.abs_diff(other.enabled_contrast) as u64);
        dist
    }

    /// Returns `true` when the descriptor's contrast meets `min_contrast`.
    pub fn is_probably_enabled(&self, min_contrast: u32) -> bool {
        self.enabled_contrast >= min_contrast
    }

    /// Computes a deterministic FNV-1a 64-bit fingerprint from quadrant luma,
    /// quadrant chroma, signed gradients, and enabled contrast.
    pub fn visual_fingerprint(&self) -> u64 {
        const FNV_OFFSET_BASIS_64: u64 = 0xcbf29ce484222325;
        const FNV_PRIME_64: u64 = 0x100000001b3;

        let mut hash = FNV_OFFSET_BASIS_64;
        let mut feed = |bytes: &[u8]| {
            for &b in bytes {
                hash ^= b as u64;
                hash = hash.wrapping_mul(FNV_PRIME_64);
            }
        };

        for v in self.quadrant_luma {
            feed(&v.to_le_bytes());
        }
        for v in self.quadrant_chroma {
            feed(&v.to_le_bytes());
        }
        feed(&self.grad_x_signed.to_le_bytes());
        feed(&self.grad_y_signed.to_le_bytes());
        feed(&self.enabled_contrast.to_le_bytes());
        hash
    }
}

/// Shared, immutable bank of `FeatureDescriptor` entries built from one snapshot.
#[derive(Debug, Clone)]
pub struct FeatureBank {
    surface_revision: u64,
    entries: HashMap<Rect, FeatureDescriptor>,
}

impl FeatureBank {
    /// Build a feature bank for all `crops` within `snapshot`.
    ///
    /// Validates snapshot dimensions, pixel buffer length, non-empty crops, and
    /// crop bounds before computing descriptors.
    pub fn build(snapshot: &Arc<SurfaceSnapshot>, crops: &[Rect]) -> Result<Self, PerceptionError> {
        if snapshot.width == 0 || snapshot.height == 0 || !snapshot.pixel_len_valid() {
            return Err(PerceptionError::InvalidDimensions);
        }

        let mut entries = HashMap::with_capacity(crops.len());
        for &crop in crops {
            if crop.width == 0 || crop.height == 0 {
                return Err(PerceptionError::EmptyCrop);
            }
            let right = crop
                .x
                .checked_add(crop.width)
                .ok_or(PerceptionError::OutOfBounds)?;
            let bottom = crop
                .y
                .checked_add(crop.height)
                .ok_or(PerceptionError::OutOfBounds)?;
            if right > snapshot.width || bottom > snapshot.height {
                return Err(PerceptionError::OutOfBounds);
            }

            let desc = compute_descriptor(snapshot, crop);
            entries.insert(crop, desc);
        }

        Ok(Self {
            surface_revision: snapshot.surface_revision,
            entries,
        })
    }

    pub fn query(&self, crop: Rect) -> Option<&FeatureDescriptor> {
        self.entries.get(&crop)
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }

    pub fn surface_revision(&self) -> u64 {
        self.surface_revision
    }
}

#[inline]
fn pixel_luma_and_chroma(pixels: &[u8], width: u32, x: u32, y: u32) -> (u32, u32) {
    let idx = ((y as usize) * (width as usize) + (x as usize)) * 4;
    let r = pixels[idx] as u32;
    let g = pixels[idx + 1] as u32;
    let b = pixels[idx + 2] as u32;

    // Scaled BT.601 luminance in 0..=25500.
    let luma = (299 * r + 587 * g + 114 * b) / 10;

    let max_c = r.max(g).max(b);
    let min_c = r.min(g).min(b);
    // Scaled chroma magnitude in 0..=25500.
    let chroma = (max_c - min_c) * 100;

    (luma, chroma)
}

fn compute_descriptor(snapshot: &SurfaceSnapshot, crop: Rect) -> FeatureDescriptor {
    let pixels = &snapshot.pixels_rgba;
    let img_w = snapshot.width;

    let mut q_luma_sum = [0u64; 4];
    let mut q_chroma_sum = [0u64; 4];
    let mut q_count = [0u64; 4];

    let total_pixels = (crop.width as u64) * (crop.height as u64);
    let mut total_luma = 0u64;
    let mut total_chroma = 0u64;
    let mut lumas = Vec::with_capacity(total_pixels as usize);

    for dy in 0..crop.height {
        let is_bottom = (dy as u64) * 2 >= (crop.height as u64);
        let y = crop.y + dy;
        for dx in 0..crop.width {
            let is_right = (dx as u64) * 2 >= (crop.width as u64);
            let x = crop.x + dx;
            let (luma, chroma) = pixel_luma_and_chroma(pixels, img_w, x, y);

            let q_idx = match (is_bottom, is_right) {
                (false, false) => 0,
                (false, true) => 1,
                (true, false) => 2,
                (true, true) => 3,
            };
            q_luma_sum[q_idx] += luma as u64;
            q_chroma_sum[q_idx] += chroma as u64;
            q_count[q_idx] += 1;

            total_luma += luma as u64;
            total_chroma += chroma as u64;
            lumas.push(luma);
        }
    }

    let mut quadrant_luma = [0u32; 4];
    let mut quadrant_chroma = [0u32; 4];
    for i in 0..4 {
        if q_count[i] > 0 {
            quadrant_luma[i] = (q_luma_sum[i] / q_count[i]) as u32;
            quadrant_chroma[i] = (q_chroma_sum[i] / q_count[i]) as u32;
        }
    }

    let w = crop.width as usize;
    let h = crop.height as usize;
    let mut grad_x_signed = 0i64;
    let mut grad_y_signed = 0i64;

    for dy in 0..h {
        let row = dy * w;
        for dx in 0..w {
            let cur = lumas[row + dx] as i64;
            if dx + 1 < w {
                let right = lumas[row + dx + 1] as i64;
                grad_x_signed = grad_x_signed.saturating_add(right - cur);
            }
            if dy + 1 < h {
                let down = lumas[row + w + dx] as i64;
                grad_y_signed = grad_y_signed.saturating_add(down - cur);
            }
        }
    }

    let mean_luma = total_luma / total_pixels;
    let mut mad_sum = 0u64;
    for &luma in &lumas {
        mad_sum = mad_sum.saturating_add((luma as u64).abs_diff(mean_luma));
    }
    let mad_luma = mad_sum / total_pixels;
    let mean_chroma = total_chroma / total_pixels;
    let enabled_contrast = mad_luma
        .saturating_add(mean_chroma)
        .min(u32::MAX as u64) as u32;

    FeatureDescriptor {
        crop,
        surface_revision: snapshot.surface_revision,
        quadrant_luma,
        quadrant_chroma,
        grad_x_signed,
        grad_y_signed,
        enabled_contrast,
    }
}

/// Strictly non-`Clone` single-use approval token scoped to one subscriber,
/// binding, and surface revision.
#[derive(Debug, PartialEq, Eq)]
pub struct PrivateApproval {
    subscriber_id: u64,
    scope: String,
    binding_id: u64,
    surface_revision: u64,
    single_use_token: u64,
}

/// Scoped reader facade around a shared `SurfaceSnapshot` and `FeatureBank`
/// that enforces exact scope isolation and single-use private approvals.
pub struct AuthorizedVisit {
    snapshot: Arc<SurfaceSnapshot>,
    bank: Arc<FeatureBank>,
    next_token: u64,
    issued_tokens: HashSet<u64>,
}

impl AuthorizedVisit {
    pub fn new(snapshot: Arc<SurfaceSnapshot>, bank: Arc<FeatureBank>) -> Self {
        Self {
            snapshot,
            bank,
            next_token: 1,
            issued_tokens: HashSet::new(),
        }
    }

    /// Read a feature descriptor if `requester_scope` matches the snapshot's
    /// exact `permitted_scope`.
    pub fn read_feature(
        &self,
        requester_scope: &str,
        crop: Rect,
    ) -> Result<&FeatureDescriptor, PerceptionError> {
        if requester_scope != self.snapshot.permitted_scope {
            return Err(PerceptionError::ScopeDenied);
        }
        self.bank.query(crop).ok_or(PerceptionError::OutOfBounds)
    }

    /// Issue a strictly private, non-`Clone` single-use approval token bound to
    /// `(subscriber_id, requester_scope, binding_id, surface_revision)`.
    pub fn issue_private_approval(
        &mut self,
        subscriber_id: u64,
        requester_scope: &str,
        binding_id: u64,
    ) -> Result<PrivateApproval, PerceptionError> {
        if requester_scope != self.snapshot.permitted_scope {
            return Err(PerceptionError::ScopeDenied);
        }
        let token = self.next_token;
        self.next_token = self.next_token.saturating_add(1);
        self.issued_tokens.insert(token);

        Ok(PrivateApproval {
            subscriber_id,
            scope: requester_scope.to_string(),
            binding_id,
            surface_revision: self.snapshot.surface_revision,
            single_use_token: token,
        })
    }

    /// Consume a `PrivateApproval` after verifying subscriber, scope, surface
    /// revision, and single-use token validity.
    pub fn consume_private_approval(
        &mut self,
        subscriber_id: u64,
        requester_scope: &str,
        approval: PrivateApproval,
    ) -> Result<(), PerceptionError> {
        if requester_scope != self.snapshot.permitted_scope || approval.scope != requester_scope {
            return Err(PerceptionError::ScopeDenied);
        }
        if approval.subscriber_id != subscriber_id {
            return Err(PerceptionError::IdentityCheckFailed("subscriber_mismatch"));
        }
        if approval.surface_revision != self.snapshot.surface_revision {
            return Err(PerceptionError::BindingMismatch("surface_revision"));
        }
        if approval.binding_id != self.snapshot.binding_id {
            return Err(PerceptionError::BindingMismatch("binding_id"));
        }
        if !self.issued_tokens.remove(&approval.single_use_token) {
            return Err(PerceptionError::IdentityCheckFailed("token_reused_or_unknown"));
        }
        Ok(())
    }
}

/// Timing and build-count summary comparing a shared `FeatureBank` against
/// repeated private rebuilds.
#[derive(Debug, Clone, PartialEq)]
pub struct FeatureBankBenchmark {
    pub shared_build_ns: u64,
    pub private_rebuilds_ns: u64,
    pub shared_builds: usize,
    pub private_builds: usize,
    pub queries: usize,
    pub reuse_ratio: f64,
}

/// Benchmark building one shared `FeatureBank` and querying it `num_queries`
/// times versus rebuilding a private `FeatureBank` on every query.
pub fn benchmark_shared_vs_private(
    snapshot: &Arc<SurfaceSnapshot>,
    crops: &[Rect],
    num_queries: usize,
) -> Result<FeatureBankBenchmark, PerceptionError> {
    let shared_start = Instant::now();
    let shared_bank = FeatureBank::build(snapshot, crops)?;
    if !crops.is_empty() {
        for i in 0..num_queries {
            let crop = crops[i % crops.len()];
            let _ = shared_bank.query(crop);
        }
    }
    let shared_build_ns = shared_start.elapsed().as_nanos().min(u64::MAX as u128) as u64;

    let private_start = Instant::now();
    for i in 0..num_queries {
        let bank = FeatureBank::build(snapshot, crops)?;
        if !crops.is_empty() {
            let crop = crops[i % crops.len()];
            let _ = bank.query(crop);
        }
    }
    let private_rebuilds_ns = private_start.elapsed().as_nanos().min(u64::MAX as u128) as u64;

    let shared_builds = 1usize;
    let private_builds = num_queries;
    let reuse_ratio = if shared_build_ns == 0 {
        private_builds as f64
    } else {
        private_rebuilds_ns as f64 / shared_build_ns as f64
    };

    Ok(FeatureBankBenchmark {
        shared_build_ns,
        private_rebuilds_ns,
        shared_builds,
        private_builds,
        queries: num_queries,
        reuse_ratio,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::perception::snapshot::Transform2D;

    fn make_snapshot(
        scope: &str,
        revision: u64,
        binding_id: u64,
        width: u32,
        height: u32,
        pixels_rgba: Vec<u8>,
    ) -> Arc<SurfaceSnapshot> {
        Arc::new(SurfaceSnapshot {
            session_id: 1,
            permitted_scope: scope.to_string(),
            display_topology_gen: 1,
            window_lifetime_id: 1,
            surface_revision: revision,
            transform: Transform2D {
                origin_x: 0,
                origin_y: 0,
                scale_dpi: 1000,
                rotation_quarter_turns: 0,
            },
            binding_id,
            record_revision: 1,
            captured_at_us: 1000,
            freshness_ttl_us: 5000,
            move_rects: Vec::new(),
            dirty_rects: Vec::new(),
            width,
            height,
            pixels_rgba,
            invalidation_causes: Vec::new(),
        })
    }

    fn set_px(pixels: &mut [u8], w: u32, x: u32, y: u32, r: u8, g: u8, b: u8) {
        let idx = ((y * w + x) * 4) as usize;
        pixels[idx] = r;
        pixels[idx + 1] = g;
        pixels[idx + 2] = b;
        pixels[idx + 3] = 255;
    }

    #[test]
    fn asymmetric_orientation_changes_signed_gradients() {
        let w = 4u32;
        let h = 4u32;
        let crop = Rect {
            x: 0,
            y: 0,
            width: w,
            height: h,
        };

        // Bright on the right side (positive grad_x_signed).
        let mut right_px = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let v = if x >= 2 { 255 } else { 20 };
                set_px(&mut right_px, w, x, y, v, v, v);
            }
        }
        // Bright on the left side (180 deg rotation -> negative grad_x_signed).
        let mut left_px = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let v = if x < 2 { 255 } else { 20 };
                set_px(&mut left_px, w, x, y, v, v, v);
            }
        }
        // Bright on the bottom (90 deg rotation -> positive grad_y_signed).
        let mut bottom_px = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                let v = if y >= 2 { 255 } else { 20 };
                set_px(&mut bottom_px, w, x, y, v, v, v);
            }
        }

        let bank_r = FeatureBank::build(&make_snapshot("app:a", 1, 1, w, h, right_px), &[crop]).unwrap();
        let bank_l = FeatureBank::build(&make_snapshot("app:a", 1, 1, w, h, left_px), &[crop]).unwrap();
        let bank_b = FeatureBank::build(&make_snapshot("app:a", 1, 1, w, h, bottom_px), &[crop]).unwrap();

        let dr = bank_r.query(crop).unwrap();
        let dl = bank_l.query(crop).unwrap();
        let db = bank_b.query(crop).unwrap();

        assert!(dr.grad_x_signed > 0);
        assert!(dl.grad_x_signed < 0);
        assert_eq!(dr.grad_x_signed, -dl.grad_x_signed);
        assert!(db.grad_y_signed > 0);
        assert_eq!(db.grad_x_signed, 0);
        assert!(dr.l1_distance(dl) > 0);
        assert!(dr.l1_distance(db) > 0);
    }

    #[test]
    fn enabled_vs_disabled_contrast() {
        let w = 4u32;
        let h = 4u32;
        let crop = Rect {
            x: 0,
            y: 0,
            width: w,
            height: h,
        };

        // Flat gray (disabled look).
        let mut flat_px = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                set_px(&mut flat_px, w, x, y, 128, 128, 128);
            }
        }
        // High-contrast saturated button (enabled look).
        let mut vivid_px = vec![0u8; (w * h * 4) as usize];
        for y in 0..h {
            for x in 0..w {
                if x < 2 {
                    set_px(&mut vivid_px, w, x, y, 10, 120, 250);
                } else {
                    set_px(&mut vivid_px, w, x, y, 250, 250, 250);
                }
            }
        }

        let flat_bank = FeatureBank::build(&make_snapshot("app:a", 1, 1, w, h, flat_px), &[crop]).unwrap();
        let vivid_bank = FeatureBank::build(&make_snapshot("app:a", 1, 1, w, h, vivid_px), &[crop]).unwrap();

        let d_flat = flat_bank.query(crop).unwrap();
        let d_vivid = vivid_bank.query(crop).unwrap();

        assert_eq!(d_flat.enabled_contrast, 0);
        assert!(!d_flat.is_probably_enabled(1000));
        assert!(d_vivid.is_probably_enabled(1000));
        assert!(d_vivid.enabled_contrast > d_flat.enabled_contrast);
    }

    #[test]
    fn cross_scope_denied_and_private_approval_checks() {
        let w = 2u32;
        let h = 2u32;
        let crop = Rect {
            x: 0,
            y: 0,
            width: w,
            height: h,
        };
        let snap = make_snapshot("app:owner", 7, 42, w, h, vec![200u8; (w * h * 4) as usize]);
        let bank = Arc::new(FeatureBank::build(&snap, &[crop]).unwrap());
        let mut visit = AuthorizedVisit::new(snap, bank);

        // Cross-scope reads and approvals fail.
        assert_eq!(
            visit.read_feature("app:other", crop),
            Err(PerceptionError::ScopeDenied)
        );
        assert_eq!(
            visit.issue_private_approval(100, "app:other", 42),
            Err(PerceptionError::ScopeDenied)
        );

        // Authorized read succeeds.
        assert!(visit.read_feature("app:owner", crop).is_ok());

        // Wrong subscriber rejected.
        let approval_wrong_sub = visit.issue_private_approval(100, "app:owner", 42).unwrap();
        assert_eq!(
            visit.consume_private_approval(999, "app:owner", approval_wrong_sub),
            Err(PerceptionError::IdentityCheckFailed("subscriber_mismatch"))
        );

        // Valid single-use approval consumed once, then forged reuse rejected.
        let approval = visit.issue_private_approval(100, "app:owner", 42).unwrap();
        let forged_copy = PrivateApproval {
            subscriber_id: approval.subscriber_id,
            scope: approval.scope.clone(),
            binding_id: approval.binding_id,
            surface_revision: approval.surface_revision,
            single_use_token: approval.single_use_token,
        };
        assert_eq!(visit.consume_private_approval(100, "app:owner", approval), Ok(()));
        assert_eq!(
            visit.consume_private_approval(100, "app:owner", forged_copy),
            Err(PerceptionError::IdentityCheckFailed("token_reused_or_unknown"))
        );
    }

    #[test]
    fn benchmark_shared_vs_private_reports_counts() {
        let w = 8u32;
        let h = 8u32;
        let crops = [
            Rect {
                x: 0,
                y: 0,
                width: 4,
                height: 4,
            },
            Rect {
                x: 4,
                y: 4,
                width: 4,
                height: 4,
            },
        ];
        let snap = make_snapshot("app:bench", 3, 9, w, h, vec![100u8; (w * h * 4) as usize]);
        let bench = benchmark_shared_vs_private(&snap, &crops, 8).unwrap();

        assert_eq!(bench.shared_builds, 1);
        assert_eq!(bench.private_builds, 8);
        assert_eq!(bench.queries, 8);
        assert!(bench.reuse_ratio >= 0.0);
    }
}
