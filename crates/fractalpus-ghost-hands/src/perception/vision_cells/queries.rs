//! Tile extraction, the vision client contract, confidence gating, and batch dispatch.

use std::collections::HashMap;

use crate::perception::batcher::{
    QueryKind, QueryStatus, RemoteHypothesis, SubscriptionRequest, TileSubscriptionBatcher,
};
#[cfg(test)]
use crate::perception::snapshot::Transform2D;
use crate::perception::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

/// Bounded RGBA sub-rectangle extracted from a [`SurfaceSnapshot`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TileCrop {
    pub rect: Rect,
    pub width: u32,
    pub height: u32,
    pub pixels_rgba: Vec<u8>,
}

impl TileCrop {
    /// Extracts a bounded RGBA sub-rectangle from `snapshot`.
    pub fn from_snapshot(snapshot: &SurfaceSnapshot, rect: Rect) -> Result<Self, PerceptionError> {
        if rect.width == 0 || rect.height == 0 {
            return Err(PerceptionError::EmptyCrop);
        }
        let end_x = rect
            .x
            .checked_add(rect.width)
            .ok_or(PerceptionError::OutOfBounds)?;
        let end_y = rect
            .y
            .checked_add(rect.height)
            .ok_or(PerceptionError::OutOfBounds)?;
        if end_x > snapshot.width || end_y > snapshot.height {
            return Err(PerceptionError::OutOfBounds);
        }

        let snap_stride = (snapshot.width as usize)
            .checked_mul(4)
            .ok_or(PerceptionError::OutOfBounds)?;
        let row_bytes = (rect.width as usize)
            .checked_mul(4)
            .ok_or(PerceptionError::OutOfBounds)?;
        let total_bytes = row_bytes
            .checked_mul(rect.height as usize)
            .ok_or(PerceptionError::OutOfBounds)?;

        let mut pixels_rgba = Vec::with_capacity(total_bytes);
        for row in rect.y..end_y {
            let start = (row as usize)
                .checked_mul(snap_stride)
                .and_then(|base| {
                    (rect.x as usize)
                        .checked_mul(4)
                        .and_then(|ox| base.checked_add(ox))
                })
                .ok_or(PerceptionError::OutOfBounds)?;
            let end = start
                .checked_add(row_bytes)
                .ok_or(PerceptionError::OutOfBounds)?;
            let slice = snapshot
                .pixels_rgba
                .get(start..end)
                .ok_or(PerceptionError::OutOfBounds)?;
            pixels_rgba.extend_from_slice(slice);
        }

        Ok(Self {
            rect,
            width: rect.width,
            height: rect.height,
            pixels_rgba,
        })
    }
}

/// Kind of vision task requested for a dirty tile crop.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum VisionTaskKind {
    Search,
    Localize,
    Classify,
}

/// Vision query targeting a single tile crop and snapshot revision.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionQuery {
    pub query_id: u64,
    pub task: VisionTaskKind,
    pub prompt: String,
    pub crop: TileCrop,
    pub confidence_threshold_milli: u32,
    pub snapshot_revision: u64,
    pub binding_id: u64,
}

/// Resolution status of a [`VisionResult`].
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum VisionQueryStatus {
    Resolved,
    Abstained,
    Unavailable,
}

/// Verifiable execution receipt for a vision evaluation.
///
/// Hosted Jev calls always set `hosted = true, simulated = false` and carry
/// transport metadata (`model_id`, `endpoint_url`, `http_status`, `latency_ms`,
/// `attempts`, and token usage when returned). Offline/mock test hooks must set
/// `hosted = false, simulated = true` and never masquerade as hosted Jev.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionReceipt {
    pub hosted: bool,
    pub simulated: bool,
    pub model_id: Option<String>,
    pub endpoint_url: Option<String>,
    pub http_status: Option<u16>,
    pub latency_ms: u64,
    pub attempts: u32,
    pub input_tokens: Option<u64>,
    pub output_tokens: Option<u64>,
}

/// Result returned by a [`VisionClient`] evaluation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VisionResult {
    pub query_id: u64,
    pub status: VisionQueryStatus,
    pub label: Option<String>,
    pub localized_rect: Option<Rect>,
    pub confidence_milli: u32,
    pub abstention_reason: Option<String>,
}

impl VisionResult {
    /// Converts a resolved result into a [`RemoteHypothesis`].
    /// Returns `None` for [`VisionQueryStatus::Abstained`] or [`VisionQueryStatus::Unavailable`].
    pub fn into_remote_hypothesis(
        &self,
        subscription_id: u64,
        kind: QueryKind,
        binding_id: u64,
        revision: u64,
        observed_at_us: u64,
    ) -> Option<RemoteHypothesis> {
        if self.status != VisionQueryStatus::Resolved {
            return None;
        }
        Some(RemoteHypothesis {
            subscription_id,
            question_id: self.query_id,
            kind,
            proposed_binding_id: binding_id,
            proposed_revision: revision,
            proposed_rect: self.localized_rect,
            label: self.label.clone(),
            confidence_milli: self.confidence_milli,
            observed_at_us,
        })
    }
}

/// Interface for evaluating single or batched [`VisionQuery`] items.
pub trait VisionClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult;

    fn evaluate_batch(&self, queries: &[VisionQuery]) -> Vec<VisionResult> {
        queries.iter().map(|q| self.evaluate(q)).collect()
    }
}

/// Applies confidence-gated abstention to a raw vision prediction.
///
/// If `confidence_milli < query.confidence_threshold_milli`, always returns
/// [`VisionQueryStatus::Abstained`] with a non-empty `abstention_reason`,
/// `label: None`, and `localized_rect: None`.
pub fn apply_confidence_gate(
    query: &VisionQuery,
    raw_label: Option<String>,
    raw_rect: Option<Rect>,
    confidence_milli: u32,
) -> VisionResult {
    if confidence_milli < query.confidence_threshold_milli {
        return VisionResult {
            query_id: query.query_id,
            status: VisionQueryStatus::Abstained,
            label: None,
            localized_rect: None,
            confidence_milli,
            abstention_reason: Some(format!(
                "confidence {} below threshold {}",
                confidence_milli, query.confidence_threshold_milli
            )),
        };
    }

    VisionResult {
        query_id: query.query_id,
        status: VisionQueryStatus::Resolved,
        label: raw_label,
        localized_rect: raw_rect,
        confidence_milli,
        abstention_reason: None,
    }
}

/// Deterministic local/simulated [`VisionClient`] for offline testing and verification.
///
/// Always emits an explicit `simulated: true, hosted: false` [`VisionReceipt`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LocalMockVisionClient {
    default_label: String,
    default_confidence_milli: u32,
    unavailable: bool,
}

impl LocalMockVisionClient {
    pub fn new(default_label: impl Into<String>, default_confidence_milli: u32) -> Self {
        Self {
            default_label: default_label.into(),
            default_confidence_milli,
            unavailable: false,
        }
    }

    pub fn unavailable() -> Self {
        Self {
            default_label: String::new(),
            default_confidence_milli: 0,
            unavailable: true,
        }
    }

    /// Evaluates `query` and returns an explicit `simulated: true, hosted: false` receipt.
    pub fn evaluate_with_receipt(&self, query: &VisionQuery) -> (VisionResult, VisionReceipt) {
        let receipt = VisionReceipt {
            hosted: false,
            simulated: true,
            model_id: Some("local_mock".into()),
            endpoint_url: None,
            http_status: None,
            latency_ms: 0,
            attempts: 1,
            input_tokens: None,
            output_tokens: None,
        };
        (self.evaluate(query), receipt)
    }
}

impl VisionClient for LocalMockVisionClient {
    fn evaluate(&self, query: &VisionQuery) -> VisionResult {
        if self.unavailable {
            return VisionResult {
                query_id: query.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("vision_client_unavailable".into()),
            };
        }

        let raw_rect = match query.task {
            VisionTaskKind::Localize | VisionTaskKind::Search => Some(query.crop.rect),
            VisionTaskKind::Classify => None,
        };
        apply_confidence_gate(
            query,
            Some(self.default_label.clone()),
            raw_rect,
            self.default_confidence_milli,
        )
    }
}

fn task_to_query_kind(task: VisionTaskKind) -> QueryKind {
    match task {
        VisionTaskKind::Search | VisionTaskKind::Localize => QueryKind::Box,
        VisionTaskKind::Classify => QueryKind::Choice,
    }
}

/// Enqueues `queries` into `batcher`, flushes batches, evaluates them via `client`,
/// enforces confidence gating for all clients, and preserves late/budget-exhausted
/// outcomes as explicit non-resolved [`VisionResult`] entries.
pub fn dispatch_dirty_tile_batch(
    client: &dyn VisionClient,
    batcher: &mut TileSubscriptionBatcher,
    queries: &[VisionQuery],
    snapshot_revision: u64,
    scope: &str,
    deadline_us: u64,
    now_us: u64,
) -> Result<Vec<VisionResult>, PerceptionError> {
    let mut query_map: HashMap<u64, &VisionQuery> = HashMap::with_capacity(queries.len());
    for q in queries {
        if q.snapshot_revision != snapshot_revision {
            return Err(PerceptionError::BindingMismatch("snapshot_revision"));
        }
        if query_map.insert(q.query_id, q).is_some() {
            return Err(PerceptionError::BindingMismatch("duplicate_query_id"));
        }
    }

    for q in queries {
        let estimated_bytes = q.crop.pixels_rgba.len() as u64;
        batcher.enqueue(SubscriptionRequest {
            subscription_id: q.query_id,
            question_id: q.query_id,
            kind: task_to_query_kind(q.task),
            surface_revision: snapshot_revision,
            permitted_scope: scope.to_string(),
            crop_rect: q.crop.rect,
            model: "vision_adapter".into(),
            rubric_version: "v1".into(),
            deadline_us,
            estimated_units: 1,
            estimated_bytes,
            prompt_tag: q.prompt.clone(),
        })?;
    }

    let batches = batcher.flush_batches()?;
    let mut results = Vec::with_capacity(queries.len());

    // Preserve budget-exhausted outcomes for queries owned by this dispatch.
    for outcome in batcher.drain_exhausted() {
        if query_map.contains_key(&outcome.question_id) {
            results.push(VisionResult {
                query_id: outcome.question_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: outcome
                    .unavailable_reason
                    .or_else(|| Some("budget_exhausted".into())),
            });
        }
    }

    for batch in batches {
        let is_our_batch = batch.key.surface_revision == snapshot_revision
            && batch.key.permitted_scope == scope
            && batch.key.model == "vision_adapter"
            && batch.key.rubric_version == "v1";

        let batch_queries: Vec<VisionQuery> = if is_our_batch {
            batch
                .items
                .iter()
                .filter_map(|item| query_map.get(&item.question_id).map(|q| (*q).clone()))
                .collect()
        } else {
            Vec::new()
        };

        if batch_queries.is_empty() {
            continue;
        }

        let raw_results = client.evaluate_batch(&batch_queries);
        let mut response_by_id: HashMap<u64, VisionResult> =
            HashMap::with_capacity(raw_results.len());
        for res in raw_results {
            response_by_id.insert(res.query_id, res);
        }

        let mut gated_by_id: HashMap<u64, VisionResult> =
            HashMap::with_capacity(batch_queries.len());
        let mut hypotheses = Vec::with_capacity(batch_queries.len());
        let mut actual_bytes: u64 = 0;

        for q in &batch_queries {
            actual_bytes = actual_bytes.saturating_add(q.crop.pixels_rgba.len() as u64);
            let raw = response_by_id.remove(&q.query_id).unwrap_or(VisionResult {
                query_id: q.query_id,
                status: VisionQueryStatus::Unavailable,
                label: None,
                localized_rect: None,
                confidence_milli: 0,
                abstention_reason: Some("missing_client_response".into()),
            });

            let gated = if raw.status == VisionQueryStatus::Resolved {
                apply_confidence_gate(q, raw.label, raw.localized_rect, raw.confidence_milli)
            } else {
                raw
            };

            if let Some(hyp) = gated.into_remote_hypothesis(
                q.query_id,
                task_to_query_kind(q.task),
                q.binding_id,
                snapshot_revision,
                now_us,
            ) {
                hypotheses.push(hyp);
            }
            gated_by_id.insert(q.query_id, gated);
        }

        let outcomes = batcher.complete_batch(
            batch.batch_id,
            batch_queries.len() as u64,
            actual_bytes,
            hypotheses,
            now_us,
        );

        for outcome in outcomes {
            let Some(gated) = gated_by_id.remove(&outcome.question_id) else {
                continue;
            };
            let final_result = match outcome.status {
                QueryStatus::LateResult => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Abstained,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: outcome
                        .degraded_reason
                        .or_else(|| Some("deadline_exceeded".into())),
                },
                QueryStatus::BudgetExhausted => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Unavailable,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: outcome
                        .unavailable_reason
                        .or_else(|| Some("budget_exhausted".into())),
                },
                QueryStatus::Cancelled => VisionResult {
                    query_id: outcome.question_id,
                    status: VisionQueryStatus::Abstained,
                    label: None,
                    localized_rect: None,
                    confidence_milli: 0,
                    abstention_reason: Some("cancelled".into()),
                },
                _ => gated,
            };
            results.push(final_result);
        }
    }

    Ok(results)
}

#[cfg(test)]
pub(super) fn make_snapshot(width: u32, height: u32) -> SurfaceSnapshot {
    let mut pixels = vec![0u8; (width * height * 4) as usize];
    for y in 0..height {
        for x in 0..width {
            let idx = ((y * width + x) * 4) as usize;
            pixels[idx] = x as u8;
            pixels[idx + 1] = y as u8;
            pixels[idx + 2] = 0xAA;
            pixels[idx + 3] = 0xFF;
        }
    }
    SurfaceSnapshot {
        session_id: 1,
        permitted_scope: "app".into(),
        display_topology_gen: 1,
        window_lifetime_id: 1,
        surface_revision: 3,
        transform: Transform2D {
            origin_x: 0,
            origin_y: 0,
            scale_dpi: 1000,
            rotation_quarter_turns: 0,
        },
        binding_id: 42,
        record_revision: 1,
        captured_at_us: 100,
        freshness_ttl_us: 1000,
        move_rects: Vec::new(),
        dirty_rects: Vec::new(),
        width,
        height,
        pixels_rgba: pixels,
        invalidation_causes: Vec::new(),
    }
}

#[cfg(test)]
pub(super) fn make_sample_query(query_id: u64, task: VisionTaskKind) -> VisionQuery {
    VisionQuery {
        query_id,
        task,
        prompt: "find submit button".into(),
        crop: TileCrop {
            rect: Rect {
                x: 10,
                y: 20,
                width: 100,
                height: 50,
            },
            width: 2,
            height: 2,
            pixels_rgba: vec![255; 16],
        },
        confidence_threshold_milli: 700,
        snapshot_revision: 3,
        binding_id: 42,
    }
}
