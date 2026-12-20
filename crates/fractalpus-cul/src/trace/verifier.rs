//! Pure `std` verifier for Frozen `O v1` NDJSON traces and `predict-v1` sidecars.

use std::collections::{BTreeMap, BTreeSet};
use std::error::Error;
use std::fmt;

use crate::trace::model::{
    is_valid_slug, PredictSidecar, TraceEvent, TraceKind, MAX_SAFE_UINT, TRACE_SCHEMA_VERSION,
};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceError {
    pub seq: Option<u64>,
    pub code: &'static str,
    pub message: String,
}

impl TraceError {
    pub fn new(seq: Option<u64>, code: &'static str, message: impl Into<String>) -> Self {
        Self {
            seq,
            code,
            message: message.into(),
        }
    }
}

impl fmt::Display for TraceError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.seq {
            Some(seq) => write!(f, "[seq={seq}] {}: {}", self.code, self.message),
            None => write!(f, "{}: {}", self.code, self.message),
        }
    }
}

impl Error for TraceError {}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct TraceSummary {
    pub event_count: usize,
    pub verified_effects: usize,
    pub wrong_effects: usize,
    pub unresolved_dispatches: usize,
    pub blocked_events: usize,
    pub yield_events: usize,
    pub transfer_events: usize,
    pub gate_passed: bool,
    pub first_wrong_effect_seq: Option<u64>,
}

struct ApprovalState {
    seat: u64,
    epoch: u64,
    used: bool,
    revoked: bool,
}

fn check_slug(seq: Option<u64>, field: &str, value: &str) -> Result<(), TraceError> {
    if !is_valid_slug(value) {
        return Err(TraceError::new(
            seq,
            "invalid_slug",
            format!("field '{field}' is not a valid slug: '{value}'"),
        ));
    }
    Ok(())
}

fn check_safe_uint(seq: Option<u64>, field: &str, value: u64) -> Result<(), TraceError> {
    if value > MAX_SAFE_UINT {
        return Err(TraceError::new(
            seq,
            "unsafe_uint",
            format!("field '{field}' exceeds MAX_SAFE_UINT: {value}"),
        ));
    }
    Ok(())
}

fn same_seven_tuple(a: &TraceEvent, b: &TraceEvent) -> bool {
    a.task == b.task
        && a.agent == b.agent
        && a.seat == b.seat
        && a.epoch == b.epoch
        && a.scene == b.scene
        && a.target == b.target
        && a.branch == b.branch
}

fn validate_nullability(event: &TraceEvent) -> Result<(), TraceError> {
    let seq = Some(event.seq);
    match event.kind {
        TraceKind::Observe | TraceKind::Yield => {
            if event.reference.is_some() || event.approval.is_some() || event.reason.is_some() {
                return Err(TraceError::new(
                    seq,
                    "invalid_linkage",
                    format!(
                        "{} must have null ref, approval, and reason",
                        event.kind.as_str()
                    ),
                ));
            }
        }
        TraceKind::Approve | TraceKind::Verify => {
            if event.reference.is_none() || event.approval.is_some() || event.reason.is_some() {
                return Err(TraceError::new(
                    seq,
                    "invalid_linkage",
                    format!(
                        "{} must have ref set and null approval/reason",
                        event.kind.as_str()
                    ),
                ));
            }
        }
        TraceKind::Dispatch => {
            if event.reference.is_none() || event.approval.is_none() || event.reason.is_some() {
                return Err(TraceError::new(
                    seq,
                    "invalid_linkage",
                    "dispatch must have ref and approval set and null reason",
                ));
            }
        }
        TraceKind::Block => {
            if event.reference.is_none() || event.approval.is_some() || event.reason.is_none() {
                return Err(TraceError::new(
                    seq,
                    "invalid_linkage",
                    "block must have ref and reason set and null approval",
                ));
            }
        }
        TraceKind::Transfer => {
            if event.approval.is_some() {
                return Err(TraceError::new(
                    seq,
                    "transfer_approval_leak",
                    "transfer must have null approval",
                ));
            }
            if event.reference.is_none() || event.reason.is_some() {
                return Err(TraceError::new(
                    seq,
                    "invalid_linkage",
                    "transfer must have ref set and null approval/reason",
                ));
            }
        }
    }
    Ok(())
}

pub fn validate_stream(events: &[TraceEvent]) -> Result<TraceSummary, TraceError> {
    if events.is_empty() {
        return Err(TraceError::new(None, "empty_stream", "trace stream is empty"));
    }

    let expected_run = events[0].run.as_str();
    let expected_source = events[0].source;

    let mut prev_t_us: Option<u64> = None;
    let mut seat_epoch: BTreeMap<u64, u64> = BTreeMap::new();
    let mut latest_observe: BTreeMap<(String, u64), u64> = BTreeMap::new();
    let mut grants: BTreeMap<u64, ApprovalState> = BTreeMap::new();
    let mut dispatches: BTreeSet<u64> = BTreeSet::new();
    let mut verified_dispatches: BTreeSet<u64> = BTreeSet::new();

    let mut verified_effects: usize = 0;
    let mut wrong_effects: usize = 0;
    let mut blocked_events: usize = 0;
    let mut yield_events: usize = 0;
    let mut transfer_events: usize = 0;
    let mut first_wrong_effect_seq: Option<u64> = None;

    for (idx, event) in events.iter().enumerate() {
        let seq = Some(event.seq);

        if event.v != TRACE_SCHEMA_VERSION {
            return Err(TraceError::new(
                seq,
                "invalid_version",
                format!("expected schema version {TRACE_SCHEMA_VERSION}, got {}", event.v),
            ));
        }

        if event.run != expected_run || event.source != expected_source {
            return Err(TraceError::new(
                seq,
                "stream_mismatch",
                "run and source must be identical across the entire stream",
            ));
        }

        if event.seq != idx as u64 {
            return Err(TraceError::new(
                seq,
                "seq_gap",
                format!("expected contiguous seq {idx}, got {}", event.seq),
            ));
        }

        if let Some(prev) = prev_t_us {
            if event.t_us < prev {
                return Err(TraceError::new(
                    seq,
                    "clock_regression",
                    format!("t_us regressed from {prev} to {}", event.t_us),
                ));
            }
        }
        prev_t_us = Some(event.t_us);

        check_slug(seq, "run", &event.run)?;
        check_slug(seq, "agent", &event.agent)?;
        check_slug(seq, "task", &event.task)?;
        check_slug(seq, "target", &event.target)?;
        check_slug(seq, "branch", &event.branch)?;
        if let Some(reason) = event.reason.as_deref() {
            check_slug(seq, "reason", reason)?;
        }

        check_safe_uint(seq, "v", event.v)?;
        check_safe_uint(seq, "seq", event.seq)?;
        check_safe_uint(seq, "t_us", event.t_us)?;
        check_safe_uint(seq, "seat", event.seat)?;
        check_safe_uint(seq, "epoch", event.epoch)?;
        check_safe_uint(seq, "scene", event.scene)?;
        if let Some(approval) = event.approval {
            check_safe_uint(seq, "approval", approval)?;
        }
        if let Some(reference) = event.reference {
            check_safe_uint(seq, "ref", reference)?;
        }

        validate_nullability(event)?;

        match event.kind {
            TraceKind::Observe => {
                if let Some(&cur) = seat_epoch.get(&event.seat) {
                    if event.epoch < cur {
                        return Err(TraceError::new(
                            seq,
                            "stale_epoch",
                            format!("observe epoch {} is behind seat epoch {cur}", event.epoch),
                        ));
                    }
                    if event.epoch > cur {
                        seat_epoch.insert(event.seat, event.epoch);
                    }
                } else {
                    seat_epoch.insert(event.seat, event.epoch);
                }
                latest_observe.insert((event.task.clone(), event.seat), event.seq);
            }
            TraceKind::Yield => {
                if let Some(&cur) = seat_epoch.get(&event.seat) {
                    if event.epoch <= cur {
                        return Err(TraceError::new(
                            seq,
                            "stale_epoch",
                            format!(
                                "yield epoch {} must strictly advance seat epoch {cur}",
                                event.epoch
                            ),
                        ));
                    }
                }
                seat_epoch.insert(event.seat, event.epoch);
                for grant in grants.values_mut() {
                    if grant.seat == event.seat && grant.epoch < event.epoch && !grant.used {
                        grant.revoked = true;
                    }
                }
                yield_events += 1;
            }
            TraceKind::Approve => {
                let r = event.reference.unwrap();
                if r >= event.seq || events[r as usize].kind != TraceKind::Observe {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("approve ref {r} does not refer to a prior observe event"),
                    ));
                }
                let obs = &events[r as usize];
                let cur = seat_epoch.get(&event.seat).copied().unwrap_or(event.epoch);
                if event.epoch != cur {
                    return Err(TraceError::new(
                        seq,
                        "stale_epoch",
                        format!(
                            "approve epoch {} does not match seat epoch {cur}",
                            event.epoch
                        ),
                    ));
                }
                if latest_observe.get(&(event.task.clone(), event.seat)).copied() != Some(r) {
                    return Err(TraceError::new(
                        seq,
                        "stale_epoch",
                        format!("approve ref {r} is not the latest observe for (task, seat)"),
                    ));
                }
                if !same_seven_tuple(event, obs) {
                    return Err(TraceError::new(
                        seq,
                        "approval_mismatch",
                        "approve 7-tuple does not match referenced observe",
                    ));
                }
                grants.insert(
                    event.seq,
                    ApprovalState {
                        seat: event.seat,
                        epoch: event.epoch,
                        used: false,
                        revoked: false,
                    },
                );
            }
            TraceKind::Dispatch => {
                let r = event.reference.unwrap();
                let a = event.approval.unwrap();
                if r >= event.seq || events[r as usize].kind != TraceKind::Observe {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("dispatch ref {r} does not refer to a prior observe event"),
                    ));
                }
                if a >= event.seq || events[a as usize].kind != TraceKind::Approve {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("dispatch approval {a} does not refer to a prior approve event"),
                    ));
                }
                let obs = &events[r as usize];
                let app = &events[a as usize];
                if app.reference != Some(r) {
                    return Err(TraceError::new(
                        seq,
                        "approval_mismatch",
                        format!("approval {a} references {:?}, expected {r}", app.reference),
                    ));
                }
                let grant = grants.get_mut(&a).ok_or_else(|| {
                    TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("approval grant {a} not found"),
                    )
                })?;
                if grant.used {
                    return Err(TraceError::new(
                        seq,
                        "approval_reused",
                        format!("approval grant {a} has already been consumed"),
                    ));
                }
                if grant.revoked {
                    return Err(TraceError::new(
                        seq,
                        "stale_epoch",
                        format!("approval grant {a} was revoked by a yield"),
                    ));
                }
                if !same_seven_tuple(event, obs) || !same_seven_tuple(event, app) {
                    return Err(TraceError::new(
                        seq,
                        "approval_mismatch",
                        "dispatch 7-tuple does not match referenced observe and approve",
                    ));
                }
                if let Some(&cur) = seat_epoch.get(&event.seat) {
                    if event.epoch != cur {
                        return Err(TraceError::new(
                            seq,
                            "stale_epoch",
                            format!(
                                "dispatch epoch {} does not match seat epoch {cur}",
                                event.epoch
                            ),
                        ));
                    }
                }
                if latest_observe.get(&(event.task.clone(), event.seat)).copied() != Some(r) {
                    return Err(TraceError::new(
                        seq,
                        "stale_epoch",
                        format!("dispatch ref {r} is not the latest observe for (task, seat)"),
                    ));
                }
                grant.used = true;
                dispatches.insert(event.seq);
            }
            TraceKind::Verify => {
                let r = event.reference.unwrap();
                if r >= event.seq || events[r as usize].kind != TraceKind::Dispatch {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("verify ref {r} does not refer to a prior dispatch event"),
                    ));
                }
                if !verified_dispatches.insert(r) {
                    return Err(TraceError::new(
                        seq,
                        "duplicate_verify",
                        format!("dispatch {r} has already been verified"),
                    ));
                }
                if event.target != events[r as usize].target {
                    wrong_effects += 1;
                    if first_wrong_effect_seq.is_none() {
                        first_wrong_effect_seq = Some(event.seq);
                    }
                } else {
                    verified_effects += 1;
                }
            }
            TraceKind::Block => {
                let r = event.reference.unwrap();
                if r >= event.seq || events[r as usize].kind != TraceKind::Observe {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("block ref {r} does not refer to a prior observe event"),
                    ));
                }
                blocked_events += 1;
            }
            TraceKind::Transfer => {
                let r = event.reference.unwrap();
                if r >= event.seq || events[r as usize].kind != TraceKind::Observe {
                    return Err(TraceError::new(
                        seq,
                        "dangling_ref",
                        format!("transfer ref {r} does not refer to a prior observe event"),
                    ));
                }
                transfer_events += 1;
            }
        }
    }

    let unresolved_dispatches = dispatches.len().saturating_sub(verified_dispatches.len());
    let gate_passed = wrong_effects == 0 && unresolved_dispatches == 0;

    Ok(TraceSummary {
        event_count: events.len(),
        verified_effects,
        wrong_effects,
        unresolved_dispatches,
        blocked_events,
        yield_events,
        transfer_events,
        gate_passed,
        first_wrong_effect_seq,
    })
}

pub fn validate_predict(predict: &PredictSidecar, trace: &[TraceEvent]) -> Result<(), TraceError> {
    if predict.v != TRACE_SCHEMA_VERSION {
        return Err(TraceError::new(
            None,
            "invalid_version",
            format!(
                "expected predict schema version {TRACE_SCHEMA_VERSION}, got {}",
                predict.v
            ),
        ));
    }
    check_slug(None, "run", &predict.run)?;
    check_safe_uint(None, "observe", predict.observe)?;

    if !(1..=8).contains(&predict.choices.len()) {
        return Err(TraceError::new(
            None,
            "invalid_choices",
            format!(
                "predict choices length must be in 1..=8, got {}",
                predict.choices.len()
            ),
        ));
    }

    let mut seen_branches: BTreeSet<&str> = BTreeSet::new();
    for choice in &predict.choices {
        check_slug(None, "branch", &choice.branch)?;
        check_slug(None, "target", &choice.target)?;
        check_slug(None, "expect", &choice.expect)?;
        if !seen_branches.insert(choice.branch.as_str()) {
            return Err(TraceError::new(
                None,
                "duplicate_branch",
                format!("duplicate branch in predict choices: '{}'", choice.branch),
            ));
        }
    }

    let matched = trace.iter().any(|event| {
        event.seq == predict.observe
            && event.kind == TraceKind::Observe
            && event.run == predict.run
    });
    if !matched {
        return Err(TraceError::new(
            Some(predict.observe),
            "dangling_ref",
            format!(
                "predict observe {} does not match an observe event in run '{}'",
                predict.observe, predict.run
            ),
        ));
    }

    Ok(())
}
