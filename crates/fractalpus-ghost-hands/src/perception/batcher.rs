use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::Arc;

use super::dirty_tiles::hamming_distance;
use super::snapshot::{PerceptionError, Rect, SurfaceSnapshot};

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum QueryKind {
    Box,
    Noul,
    Choice,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum QueryStatus {
    Queued,
    Dispatched,
    Completed,
    Cancelled,
    LateResult,
    Unavailable,
    BudgetExhausted,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct BudgetLimits {
    pub max_requests: u64,
    pub max_units: u64,
    pub max_bytes: u64,
    pub max_in_flight: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub struct BudgetUsage {
    pub requests_reserved: u64,
    pub requests_used: u64,
    pub units_reserved: u64,
    pub units_used: u64,
    pub bytes_reserved: u64,
    pub bytes_used: u64,
    pub in_flight: usize,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub struct SubscriptionKey {
    pub surface_revision: u64,
    pub permitted_scope: String,
    pub crop_rect: Rect,
    pub model: String,
    pub rubric_version: String,
    pub deadline_us: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SubscriptionRequest {
    pub subscription_id: u64,
    pub question_id: u64,
    pub kind: QueryKind,
    pub surface_revision: u64,
    pub permitted_scope: String,
    pub crop_rect: Rect,
    pub model: String,
    pub rubric_version: String,
    pub deadline_us: u64,
    pub estimated_units: u64,
    pub estimated_bytes: u64,
    pub prompt_tag: String,
}

impl SubscriptionRequest {
    pub fn key(&self) -> SubscriptionKey {
        SubscriptionKey {
            surface_revision: self.surface_revision,
            permitted_scope: self.permitted_scope.clone(),
            crop_rect: self.crop_rect,
            model: self.model.clone(),
            rubric_version: self.rubric_version.clone(),
            deadline_us: self.deadline_us,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BatchGroup {
    pub batch_id: u64,
    pub key: SubscriptionKey,
    pub items: Vec<SubscriptionRequest>,
    pub estimated_units: u64,
    pub estimated_bytes: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RemoteHypothesis {
    pub subscription_id: u64,
    pub question_id: u64,
    pub kind: QueryKind,
    pub proposed_binding_id: u64,
    pub proposed_revision: u64,
    pub proposed_rect: Option<Rect>,
    pub label: Option<String>,
    pub confidence_milli: u32,
    pub observed_at_us: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RoutedOutcome {
    pub subscription_id: u64,
    pub question_id: u64,
    pub status: QueryStatus,
    pub hypothesis: Option<RemoteHypothesis>,
    pub unavailable_reason: Option<String>,
    pub degraded_reason: Option<String>,
}

pub struct TileSubscriptionBatcher {
    limits: BudgetLimits,
    usage: BudgetUsage,
    next_batch_id: u64,
    queued: Vec<SubscriptionRequest>,
    cancelled: HashSet<u64>,
    in_flight: BTreeMap<u64, BatchGroup>,
    exhausted: Vec<RoutedOutcome>,
}

impl TileSubscriptionBatcher {
    pub fn new(limits: BudgetLimits) -> Self {
        Self {
            limits,
            usage: BudgetUsage::default(),
            next_batch_id: 1,
            queued: Vec::new(),
            cancelled: HashSet::new(),
            in_flight: BTreeMap::new(),
            exhausted: Vec::new(),
        }
    }

    pub fn enqueue(&mut self, req: SubscriptionRequest) -> Result<(), PerceptionError> {
        if req.crop_rect.width == 0 || req.crop_rect.height == 0 {
            return Err(PerceptionError::EmptyCrop);
        }
        self.queued.push(req);
        Ok(())
    }

    pub fn cancel(&mut self, subscription_id: u64) -> bool {
        let before = self.queued.len();
        self.queued.retain(|r| r.subscription_id != subscription_id);
        let removed_queued = self.queued.len() < before;

        let mut found_in_flight = false;
        for batch in self.in_flight.values() {
            if batch
                .items
                .iter()
                .any(|item| item.subscription_id == subscription_id)
            {
                found_in_flight = true;
                break;
            }
        }

        if found_in_flight {
            self.cancelled.insert(subscription_id);
        }

        removed_queued || found_in_flight
    }

    pub fn flush_batches(&mut self) -> Result<Vec<BatchGroup>, PerceptionError> {
        let queued = std::mem::take(&mut self.queued);
        if queued.is_empty() {
            return Ok(Vec::new());
        }

        let mut order: Vec<SubscriptionKey> = Vec::new();
        let mut groups: HashMap<SubscriptionKey, Vec<SubscriptionRequest>> = HashMap::new();
        for req in queued {
            let key = req.key();
            if let Some(items) = groups.get_mut(&key) {
                items.push(req);
            } else {
                order.push(key.clone());
                groups.insert(key, vec![req]);
            }
        }

        let mut dispatched = Vec::new();
        for key in order {
            let items = match groups.remove(&key) {
                Some(v) => v,
                None => continue,
            };

            let mut est_units: u64 = 0;
            let mut est_bytes: u64 = 0;
            for item in &items {
                est_units = est_units.saturating_add(item.estimated_units);
                est_bytes = est_bytes.saturating_add(item.estimated_bytes);
            }

            let over_in_flight = self.usage.in_flight >= self.limits.max_in_flight;
            let over_requests = self
                .usage
                .requests_used
                .saturating_add(self.usage.requests_reserved)
                .saturating_add(1)
                > self.limits.max_requests;
            let over_units = self
                .usage
                .units_used
                .saturating_add(self.usage.units_reserved)
                .saturating_add(est_units)
                > self.limits.max_units;
            let over_bytes = self
                .usage
                .bytes_used
                .saturating_add(self.usage.bytes_reserved)
                .saturating_add(est_bytes)
                > self.limits.max_bytes;

            if over_in_flight || over_requests || over_units || over_bytes {
                for item in items {
                    self.exhausted.push(RoutedOutcome {
                        subscription_id: item.subscription_id,
                        question_id: item.question_id,
                        status: QueryStatus::BudgetExhausted,
                        hypothesis: None,
                        unavailable_reason: Some("budget_exhausted".into()),
                        degraded_reason: None,
                    });
                }
                continue;
            }

            let batch_id = self.next_batch_id;
            self.next_batch_id = self.next_batch_id.saturating_add(1);

            self.usage.requests_reserved = self.usage.requests_reserved.saturating_add(1);
            self.usage.units_reserved = self.usage.units_reserved.saturating_add(est_units);
            self.usage.bytes_reserved = self.usage.bytes_reserved.saturating_add(est_bytes);
            self.usage.in_flight = self.usage.in_flight.saturating_add(1);

            let group = BatchGroup {
                batch_id,
                key,
                items,
                estimated_units: est_units,
                estimated_bytes: est_bytes,
            };
            self.in_flight.insert(batch_id, group.clone());
            dispatched.push(group);
        }

        Ok(dispatched)
    }

    pub fn drain_exhausted(&mut self) -> Vec<RoutedOutcome> {
        std::mem::take(&mut self.exhausted)
    }

    pub fn complete_batch(
        &mut self,
        batch_id: u64,
        actual_units: u64,
        actual_bytes: u64,
        responses: Vec<RemoteHypothesis>,
        now_us: u64,
    ) -> Vec<RoutedOutcome> {
        let batch = match self.in_flight.remove(&batch_id) {
            Some(b) => b,
            None => return Vec::new(),
        };

        self.usage.requests_reserved = self.usage.requests_reserved.saturating_sub(1);
        self.usage.units_reserved = self
            .usage
            .units_reserved
            .saturating_sub(batch.estimated_units);
        self.usage.bytes_reserved = self
            .usage
            .bytes_reserved
            .saturating_sub(batch.estimated_bytes);
        self.usage.in_flight = self.usage.in_flight.saturating_sub(1);

        self.usage.requests_used = self.usage.requests_used.saturating_add(1);
        self.usage.units_used = self.usage.units_used.saturating_add(actual_units);
        self.usage.bytes_used = self.usage.bytes_used.saturating_add(actual_bytes);

        let mut response_map: HashMap<(u64, u64), RemoteHypothesis> = HashMap::new();
        for resp in responses {
            response_map.insert((resp.subscription_id, resp.question_id), resp);
        }

        let mut outcomes = Vec::with_capacity(batch.items.len());
        for item in batch.items {
            let key = (item.subscription_id, item.question_id);
            let resp = response_map.remove(&key);

            if self.cancelled.contains(&item.subscription_id) {
                outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::Cancelled,
                    hypothesis: None,
                    unavailable_reason: None,
                    degraded_reason: None,
                });
                continue;
            }

            if now_us > item.deadline_us {
                outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::LateResult,
                    hypothesis: resp,
                    unavailable_reason: None,
                    degraded_reason: Some("deadline_exceeded".into()),
                });
                continue;
            }

            match resp {
                Some(hypothesis) => outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::Completed,
                    hypothesis: Some(hypothesis),
                    unavailable_reason: None,
                    degraded_reason: None,
                }),
                None => outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::Unavailable,
                    hypothesis: None,
                    unavailable_reason: Some("missing_response".into()),
                    degraded_reason: None,
                }),
            }
        }

        for outcome in &outcomes {
            if outcome.status == QueryStatus::Cancelled {
                let still_in_flight = self.in_flight.values().any(|b| {
                    b.items
                        .iter()
                        .any(|i| i.subscription_id == outcome.subscription_id)
                });
                if !still_in_flight {
                    self.cancelled.remove(&outcome.subscription_id);
                }
            }
        }

        outcomes
    }

    pub fn mark_batch_unavailable(&mut self, batch_id: u64, reason: &str) -> Vec<RoutedOutcome> {
        let batch = match self.in_flight.remove(&batch_id) {
            Some(b) => b,
            None => return Vec::new(),
        };

        self.usage.requests_reserved = self.usage.requests_reserved.saturating_sub(1);
        self.usage.units_reserved = self
            .usage
            .units_reserved
            .saturating_sub(batch.estimated_units);
        self.usage.bytes_reserved = self
            .usage
            .bytes_reserved
            .saturating_sub(batch.estimated_bytes);
        self.usage.in_flight = self.usage.in_flight.saturating_sub(1);

        let mut outcomes = Vec::with_capacity(batch.items.len());
        for item in batch.items {
            if self.cancelled.contains(&item.subscription_id) {
                outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::Cancelled,
                    hypothesis: None,
                    unavailable_reason: None,
                    degraded_reason: None,
                });
            } else {
                outcomes.push(RoutedOutcome {
                    subscription_id: item.subscription_id,
                    question_id: item.question_id,
                    status: QueryStatus::Unavailable,
                    hypothesis: None,
                    unavailable_reason: Some(reason.to_string()),
                    degraded_reason: None,
                });
            }
        }
        outcomes
    }

    pub fn usage(&self) -> BudgetUsage {
        self.usage
    }
}

pub fn verify_hypothesis_for_action(
    snapshot: &Arc<SurfaceSnapshot>,
    hypothesis: &RemoteHypothesis,
    expected_binding_id: u64,
    has_private_grant: bool,
    now_us: u64,
) -> Result<(), PerceptionError> {
    if !has_private_grant {
        return Err(PerceptionError::ScopeDenied);
    }
    if snapshot.is_expired(now_us) {
        return Err(PerceptionError::Expired);
    }
    for cause in &snapshot.invalidation_causes {
        if cause.is_non_pixel() {
            return Err(PerceptionError::Invalidated(*cause));
        }
    }
    if hypothesis.proposed_binding_id != expected_binding_id {
        return Err(PerceptionError::BindingMismatch("binding_id"));
    }
    if hypothesis.proposed_revision != snapshot.surface_revision {
        return Err(PerceptionError::BindingMismatch("surface_revision"));
    }
    if let Some(rect) = hypothesis.proposed_rect {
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
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// UFO2-style speculative multi-action batcher
// ---------------------------------------------------------------------------

/// A single step within a speculative multi-action batch (1..=5 steps).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpeculativeStep {
    pub step_index: usize,
    pub action: String,
    pub expected_seat_epoch: u64,
    pub expected_dhash: Option<u64>,
    pub max_hamming: u32,
    pub expected_uia_hash: Option<u64>,
}

/// Observation returned by the caller-supplied executor after running one step.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpeculativeStepObservation {
    pub actual_seat_epoch: u64,
    pub actual_dhash: u64,
    pub actual_uia_hash: Option<u64>,
    pub detail: String,
}

/// Verification status of a single speculative step.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpeculativeStepStatus {
    Verified,
    EpochDriftBeforeStep,
    PostConditionFailed,
}

/// Per-step outcome recorded in [`SpeculativeBatchReport`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpeculativeStepOutcome {
    pub step_index: usize,
    pub action: String,
    pub status: SpeculativeStepStatus,
    pub detail: String,
    pub hamming: Option<u32>,
    pub reason: Option<String>,
}

/// Report returned by [`SpeculativeActionBatcher::execute_batch`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SpeculativeBatchReport {
    pub completed_steps: usize,
    pub aborted_at_step: Option<usize>,
    pub abort_reason: Option<String>,
    pub steps: Vec<SpeculativeStepOutcome>,
    pub escalated_to_tier3: bool,
}

/// UFO2-style speculative multi-action batcher supporting 1..=5 steps per batch.
///
/// Verifies seat epoch before each step and post-conditions (`seat_epoch`, `dHash`
/// Hamming threshold, and/or UIA tree hash) after each step. Immediately aborts
/// remaining actions on the first failure or epoch drift and flags Tier-3 escalation.
#[derive(Debug, Clone)]
pub struct SpeculativeActionBatcher {
    max_batch_len: usize,
}

impl Default for SpeculativeActionBatcher {
    fn default() -> Self {
        Self { max_batch_len: 5 }
    }
}

impl SpeculativeActionBatcher {
    /// Creates a new speculative batcher with `max_batch_len` in `1..=5`.
    pub fn new(max_batch_len: usize) -> Result<Self, PerceptionError> {
        if !(1..=5).contains(&max_batch_len) {
            return Err(PerceptionError::BindingMismatch("max_batch_len_out_of_range"));
        }
        Ok(Self { max_batch_len })
    }

    pub fn max_batch_len(&self) -> usize {
        self.max_batch_len
    }

    /// Executes `steps` sequentially, aborting immediately on seat-epoch drift
    /// or the first failed post-condition.
    pub fn execute_batch<F>(
        &self,
        current_seat_epoch: u64,
        steps: &[SpeculativeStep],
        mut exec: F,
    ) -> Result<SpeculativeBatchReport, PerceptionError>
    where
        F: FnMut(usize, &SpeculativeStep) -> SpeculativeStepObservation,
    {
        if steps.len() > self.max_batch_len {
            return Err(PerceptionError::BindingMismatch("batch_len_exceeds_max"));
        }

        let mut seat_epoch = current_seat_epoch;
        let mut completed_steps = 0usize;
        let mut aborted_at_step = None;
        let mut abort_reason = None;
        let mut escalated_to_tier3 = false;
        let mut outcomes = Vec::with_capacity(steps.len());

        for (idx, step) in steps.iter().enumerate() {
            if step.expected_seat_epoch != seat_epoch {
                let reason = format!(
                    "seat_epoch_drift_before_step: expected {}, actual {}",
                    step.expected_seat_epoch, seat_epoch
                );
                outcomes.push(SpeculativeStepOutcome {
                    step_index: step.step_index,
                    action: step.action.clone(),
                    status: SpeculativeStepStatus::EpochDriftBeforeStep,
                    detail: String::new(),
                    hamming: None,
                    reason: Some(reason.clone()),
                });
                aborted_at_step = Some(idx);
                abort_reason = Some(reason);
                escalated_to_tier3 = true;
                break;
            }

            let obs = exec(idx, step);

            if obs.actual_seat_epoch != step.expected_seat_epoch {
                let reason = format!(
                    "seat_epoch_drift_after_step: expected {}, actual {}",
                    step.expected_seat_epoch, obs.actual_seat_epoch
                );
                outcomes.push(SpeculativeStepOutcome {
                    step_index: step.step_index,
                    action: step.action.clone(),
                    status: SpeculativeStepStatus::PostConditionFailed,
                    detail: obs.detail,
                    hamming: None,
                    reason: Some(reason.clone()),
                });
                aborted_at_step = Some(idx);
                abort_reason = Some(reason);
                escalated_to_tier3 = true;
                break;
            }

            let mut computed_hamming = None;
            if let Some(expected_dhash) = step.expected_dhash {
                let h = hamming_distance(expected_dhash, obs.actual_dhash);
                computed_hamming = Some(h);
                if h > step.max_hamming {
                    let reason = format!(
                        "dhash_mismatch: hamming {h} > {}",
                        step.max_hamming
                    );
                    outcomes.push(SpeculativeStepOutcome {
                        step_index: step.step_index,
                        action: step.action.clone(),
                        status: SpeculativeStepStatus::PostConditionFailed,
                        detail: obs.detail,
                        hamming: Some(h),
                        reason: Some(reason.clone()),
                    });
                    aborted_at_step = Some(idx);
                    abort_reason = Some(reason);
                    escalated_to_tier3 = true;
                    break;
                }
            }

            if let Some(expected_uia_hash) = step.expected_uia_hash {
                if obs.actual_uia_hash != Some(expected_uia_hash) {
                    let reason = format!(
                        "uia_hash_mismatch: expected {expected_uia_hash}, actual {:?}",
                        obs.actual_uia_hash
                    );
                    outcomes.push(SpeculativeStepOutcome {
                        step_index: step.step_index,
                        action: step.action.clone(),
                        status: SpeculativeStepStatus::PostConditionFailed,
                        detail: obs.detail,
                        hamming: computed_hamming,
                        reason: Some(reason.clone()),
                    });
                    aborted_at_step = Some(idx);
                    abort_reason = Some(reason);
                    escalated_to_tier3 = true;
                    break;
                }
            }

            outcomes.push(SpeculativeStepOutcome {
                step_index: step.step_index,
                action: step.action.clone(),
                status: SpeculativeStepStatus::Verified,
                detail: obs.detail,
                hamming: computed_hamming,
                reason: None,
            });
            completed_steps += 1;
            seat_epoch = obs.actual_seat_epoch;
        }

        Ok(SpeculativeBatchReport {
            completed_steps,
            aborted_at_step,
            abort_reason,
            steps: outcomes,
            escalated_to_tier3,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::perception::snapshot::{InvalidationCause, Transform2D};

    fn make_req(
        subscription_id: u64,
        question_id: u64,
        surface_revision: u64,
        scope: &str,
        deadline_us: u64,
        units: u64,
        bytes: u64,
    ) -> SubscriptionRequest {
        SubscriptionRequest {
            subscription_id,
            question_id,
            kind: QueryKind::Box,
            surface_revision,
            permitted_scope: scope.into(),
            crop_rect: Rect {
                x: 0,
                y: 0,
                width: 10,
                height: 10,
            },
            model: "v1".into(),
            rubric_version: "r1".into(),
            deadline_us,
            estimated_units: units,
            estimated_bytes: bytes,
            prompt_tag: "find_btn".into(),
        }
    }

    fn make_snapshot(revision: u64, binding_id: u64, causes: Vec<InvalidationCause>) -> Arc<SurfaceSnapshot> {
        Arc::new(SurfaceSnapshot {
            session_id: 1,
            permitted_scope: "app".into(),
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
            captured_at_us: 100,
            freshness_ttl_us: 1000,
            move_rects: Vec::new(),
            dirty_rects: Vec::new(),
            width: 100,
            height: 100,
            pixels_rgba: vec![0u8; 100 * 100 * 4],
            invalidation_causes: causes,
        })
    }

    fn make_hypothesis(sub_id: u64, q_id: u64, binding_id: u64, rev: u64, rect: Option<Rect>) -> RemoteHypothesis {
        RemoteHypothesis {
            subscription_id: sub_id,
            question_id: q_id,
            kind: QueryKind::Box,
            proposed_binding_id: binding_id,
            proposed_revision: rev,
            proposed_rect: rect,
            label: Some("ok".into()),
            confidence_milli: 950,
            observed_at_us: 200,
        }
    }

    #[test]
    fn handles_zero_subscription_and_question_ids() {
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 10,
            max_units: 100,
            max_bytes: 1000,
            max_in_flight: 4,
        });
        batcher.enqueue(make_req(0, 0, 1, "app", 500, 10, 100)).unwrap();
        let batches = batcher.flush_batches().unwrap();
        assert_eq!(batches.len(), 1);
        assert_eq!(batches[0].items[0].subscription_id, 0);
        assert_eq!(batches[0].items[0].question_id, 0);

        let outcomes = batcher.complete_batch(
            batches[0].batch_id,
            8,
            90,
            vec![make_hypothesis(0, 0, 42, 1, None)],
            300,
        );
        assert_eq!(outcomes.len(), 1);
        assert_eq!(outcomes[0].subscription_id, 0);
        assert_eq!(outcomes[0].question_id, 0);
        assert_eq!(outcomes[0].status, QueryStatus::Completed);
        assert_eq!(batcher.usage().units_used, 8);
        assert_eq!(batcher.usage().units_reserved, 0);
    }

    #[test]
    fn batches_compatible_and_separates_incompatible_keys() {
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 10,
            max_units: 1000,
            max_bytes: 10000,
            max_in_flight: 10,
        });
        batcher.enqueue(make_req(1, 1, 1, "app", 500, 5, 50)).unwrap();
        batcher.enqueue(make_req(2, 2, 1, "app", 500, 5, 50)).unwrap();
        batcher.enqueue(make_req(3, 3, 2, "app", 500, 5, 50)).unwrap();

        let batches = batcher.flush_batches().unwrap();
        assert_eq!(batches.len(), 2);
        assert_eq!(batches[0].items.len(), 2);
        assert_eq!(batches[0].estimated_units, 10);
        assert_eq!(batches[1].items.len(), 1);
        assert_eq!(batches[1].key.surface_revision, 2);
    }

    #[test]
    fn budget_exhaustion_is_recorded_explicitly() {
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 1,
            max_units: 10,
            max_bytes: 100,
            max_in_flight: 1,
        });
        batcher.enqueue(make_req(1, 1, 1, "app", 500, 6, 50)).unwrap();
        batcher.enqueue(make_req(2, 2, 2, "app", 500, 6, 50)).unwrap();

        let batches = batcher.flush_batches().unwrap();
        assert_eq!(batches.len(), 1);
        assert_eq!(batcher.usage().in_flight, 1);

        let exhausted = batcher.drain_exhausted();
        assert_eq!(exhausted.len(), 1);
        assert_eq!(exhausted[0].subscription_id, 2);
        assert_eq!(exhausted[0].status, QueryStatus::BudgetExhausted);
        assert_eq!(exhausted[0].unavailable_reason.as_deref(), Some("budget_exhausted"));
    }

    #[test]
    fn cancelling_one_sibling_preserves_other_in_flight() {
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 5,
            max_units: 100,
            max_bytes: 1000,
            max_in_flight: 5,
        });
        batcher.enqueue(make_req(0, 10, 1, "app", 500, 5, 50)).unwrap();
        batcher.enqueue(make_req(1, 11, 1, "app", 500, 5, 50)).unwrap();
        let batches = batcher.flush_batches().unwrap();
        assert_eq!(batches.len(), 1);

        assert!(batcher.cancel(0));
        let outcomes = batcher.complete_batch(
            batches[0].batch_id,
            10,
            100,
            vec![
                make_hypothesis(0, 10, 1, 1, None),
                make_hypothesis(1, 11, 1, 1, None),
            ],
            300,
        );
        assert_eq!(outcomes.len(), 2);
        assert_eq!(outcomes[0].status, QueryStatus::Cancelled);
        assert_eq!(outcomes[1].status, QueryStatus::Completed);
        assert!(outcomes[1].hypothesis.is_some());
    }

    #[test]
    fn detects_late_result_and_releases_unavailable_slot() {
        let mut batcher = TileSubscriptionBatcher::new(BudgetLimits {
            max_requests: 5,
            max_units: 100,
            max_bytes: 1000,
            max_in_flight: 1,
        });
        batcher.enqueue(make_req(1, 1, 1, "app", 200, 10, 100)).unwrap();
        let batches = batcher.flush_batches().unwrap();
        let outcomes = batcher.complete_batch(
            batches[0].batch_id,
            10,
            100,
            vec![make_hypothesis(1, 1, 1, 1, None)],
            250,
        );
        assert_eq!(outcomes[0].status, QueryStatus::LateResult);
        assert_eq!(batcher.usage().in_flight, 0);

        batcher.enqueue(make_req(2, 2, 1, "app", 900, 10, 100)).unwrap();
        let batches2 = batcher.flush_batches().unwrap();
        assert_eq!(batches2.len(), 1);
        let unavail = batcher.mark_batch_unavailable(batches2[0].batch_id, "upstream_down");
        assert_eq!(unavail[0].status, QueryStatus::Unavailable);
        assert_eq!(unavail[0].unavailable_reason.as_deref(), Some("upstream_down"));
        assert_eq!(batcher.usage().in_flight, 0);
        assert_eq!(batcher.usage().units_reserved, 0);
    }

    #[test]
    fn verify_hypothesis_checks_grant_freshness_invalidation_binding_and_bounds() {
        let snap = make_snapshot(5, 77, Vec::new());
        let ok_hyp = make_hypothesis(1, 1, 77, 5, Some(Rect { x: 10, y: 10, width: 20, height: 20 }));
        assert!(verify_hypothesis_for_action(&snap, &ok_hyp, 77, true, 500).is_ok());

        assert_eq!(
            verify_hypothesis_for_action(&snap, &ok_hyp, 77, false, 500),
            Err(PerceptionError::ScopeDenied)
        );
        assert_eq!(
            verify_hypothesis_for_action(&snap, &ok_hyp, 77, true, 1200),
            Err(PerceptionError::Expired)
        );
        assert_eq!(
            verify_hypothesis_for_action(&snap, &ok_hyp, 78, true, 500),
            Err(PerceptionError::BindingMismatch("binding_id"))
        );

        let inv_snap = make_snapshot(5, 77, vec![InvalidationCause::FocusChanged]);
        assert_eq!(
            verify_hypothesis_for_action(&inv_snap, &ok_hyp, 77, true, 500),
            Err(PerceptionError::Invalidated(InvalidationCause::FocusChanged))
        );

        let bad_rev = make_hypothesis(1, 1, 77, 4, None);
        assert_eq!(
            verify_hypothesis_for_action(&snap, &bad_rev, 77, true, 500),
            Err(PerceptionError::BindingMismatch("surface_revision"))
        );

        let oob_hyp = make_hypothesis(1, 1, 77, 5, Some(Rect { x: 90, y: 0, width: 20, height: 10 }));
        assert_eq!(
            verify_hypothesis_for_action(&snap, &oob_hyp, 77, true, 500),
            Err(PerceptionError::OutOfBounds)
        );
    }
}
