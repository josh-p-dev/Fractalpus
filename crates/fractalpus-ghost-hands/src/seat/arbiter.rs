use std::collections::HashMap;

use super::journal::EffectJournal;
use super::types::*;

#[derive(Debug, Clone, PartialEq, Eq)]
struct LeaseOwner {
    agent_id: String,
    key: ObjectKey,
    epoch: u64,
}

struct AcquireSnapshot {
    last_tick_id: u64,
    seat_holder: Option<LeaseOwner>,
    reserved_entry: Option<LeaseOwner>,
    active_drag_owner: Option<LeaseOwner>,
}

pub struct SeatArbiter {
    seat_id: usize,
    state: RuntimeState,
    scope: Option<FixtureScope>,
    seat_generation: u64,
    needs_fresh_observe: bool,
    last_tick_id: u64,
    skipped_ticks: u64,
    next_acquisition_epoch: u64,
    seat_holder: Option<LeaseOwner>,
    reserved_objects: HashMap<ObjectKey, LeaseOwner>,
    active_drag_owner: Option<LeaseOwner>,
    queued_count: usize,
    latest_observations: HashMap<String, Observation>,
    journal: EffectJournal,
}

impl SeatArbiter {
    pub fn new(seat_id: usize) -> Self {
        Self::with_journal(seat_id, EffectJournal::new())
    }

    pub fn with_journal(seat_id: usize, journal: EffectJournal) -> Self {
        Self {
            seat_id,
            state: RuntimeState::Stopped,
            scope: None,
            seat_generation: 0,
            needs_fresh_observe: true,
            last_tick_id: 0,
            skipped_ticks: 0,
            next_acquisition_epoch: 0,
            seat_holder: None,
            reserved_objects: HashMap::new(),
            active_drag_owner: None,
            queued_count: 0,
            latest_observations: HashMap::new(),
            journal,
        }
    }

    pub fn seat_id(&self) -> usize {
        self.seat_id
    }

    pub fn queued_count(&self) -> usize {
        self.queued_count
    }

    pub fn note_queued(&mut self) {
        self.queued_count += 1;
    }

    pub fn note_dequeued(&mut self) {
        self.queued_count = self.queued_count.saturating_sub(1);
    }

    pub fn set_queued_count(&mut self, count: usize) {
        self.queued_count = count;
    }

    pub fn opt_in(&mut self, scope: FixtureScope, now_us: u64) -> Result<(), RejectReason> {
        if !scope.opted_in {
            return Err(RejectReason::OutOfScope);
        }
        if scope.expires_at_us <= now_us {
            return Err(RejectReason::Expired);
        }
        self.scope = Some(scope);
        self.state = RuntimeState::Running;
        self.needs_fresh_observe = true;
        Ok(())
    }

    pub fn state(&self) -> RuntimeState {
        self.state
    }

    pub fn generation(&self) -> u64 {
        self.seat_generation
    }

    pub fn skipped_ticks(&self) -> u64 {
        self.skipped_ticks
    }

    pub fn is_seat_held(&self) -> bool {
        self.seat_holder.is_some()
    }

    pub fn is_object_reserved(&self, key: &ObjectKey) -> bool {
        self.reserved_objects.contains_key(key)
    }

    pub fn active_drag_owner(&self) -> Option<&str> {
        self.active_drag_owner
            .as_ref()
            .map(|o| o.agent_id.as_str())
    }

    pub fn seat_acquisition_epoch(&self) -> Option<u64> {
        self.seat_holder.as_ref().map(|o| o.epoch)
    }

    pub fn object_acquisition_epoch(&self, key: &ObjectKey) -> Option<u64> {
        self.reserved_objects.get(key).map(|o| o.epoch)
    }

    pub fn record_observation(&mut self, obs: &Observation) {
        self.latest_observations
            .insert(obs.surface_id.clone(), obs.clone());
        if obs.seat_generation == self.seat_generation && !obs.obscured {
            self.needs_fresh_observe = false;
        }
    }

    pub fn try_acquire(
        &mut self,
        proposal: &Proposal,
        now_us: u64,
        tick_id: u64,
    ) -> Result<(), RejectReason> {
        match self.state {
            RuntimeState::Stopped => return Err(RejectReason::Stopped),
            RuntimeState::PausedInterrupted => return Err(RejectReason::PausedAwaitingResume),
            RuntimeState::Running => {}
        }

        if self.needs_fresh_observe {
            return Err(RejectReason::NeedsFreshObserve);
        }

        let scope = self.scope.as_ref().ok_or(RejectReason::OutOfScope)?;
        if now_us >= scope.expires_at_us {
            return Err(RejectReason::Expired);
        }
        if proposal.window_incarnation != scope.window_incarnation {
            return Err(RejectReason::ForeignWindow);
        }
        if !scope.permitted_operations.contains(&proposal.gesture_kind) {
            return Err(RejectReason::OutOfScope);
        }
        if !scope.permitted_regions.is_empty()
            && !scope
                .permitted_regions
                .iter()
                .any(|(surface_id, _, _, w, h)| surface_id == &proposal.surface_id && *w > 0 && *h > 0)
        {
            return Err(RejectReason::OutOfScope);
        }

        if proposal.deadline_us < now_us {
            return Err(RejectReason::DeadlineExceeded);
        }
        if proposal.seat_generation != self.seat_generation {
            return Err(RejectReason::StaleGeneration);
        }
        if tick_id < self.last_tick_id {
            self.skipped_ticks += 1;
            return Err(RejectReason::SupersededTick);
        }

        if let Some(ref owner) = self.active_drag_owner {
            if owner.agent_id != proposal.agent_id {
                return Err(RejectReason::DragLocked);
            }
        }
        if let Some(ref owner) = self.seat_holder {
            if owner.agent_id != proposal.agent_id {
                return Err(RejectReason::SeatBusy);
            }
        }

        let key = ObjectKey {
            scene_id: proposal.scene_id.clone(),
            record_id: proposal.record_id.clone(),
        };
        if let Some(owner) = self.reserved_objects.get(&key) {
            if owner.agent_id != proposal.agent_id {
                return Err(RejectReason::ObjectReserved);
            }
        }
        if proposal.gesture_kind == GestureKind::DragRelease {
            if let Some(ref d) = self.active_drag_owner {
                if d.agent_id != proposal.agent_id {
                    return Err(RejectReason::DragLocked);
                }
                if d.key != key {
                    return Err(RejectReason::UntrustedBinding);
                }
            }
        }

        if let Some(obs) = self.latest_observations.get(&proposal.surface_id) {
            if obs.scene_id == proposal.scene_id
                && obs.record_id == proposal.record_id
                && obs.revision > proposal.revision
            {
                return Err(RejectReason::StaleRevision);
            }
        }

        let epoch = self.next_acquisition_epoch + 1;
        self.next_acquisition_epoch = epoch;
        let lease = LeaseOwner {
            agent_id: proposal.agent_id.clone(),
            key: key.clone(),
            epoch,
        };

        self.last_tick_id = tick_id;
        self.seat_holder = Some(lease.clone());
        self.reserved_objects.insert(key, lease.clone());
        if matches!(
            proposal.gesture_kind,
            GestureKind::DragStart | GestureKind::DragMove
        ) {
            self.active_drag_owner = Some(lease);
        }
        Ok(())
    }

    pub fn try_acquire_in_region(
        &mut self,
        proposal: &Proposal,
        target_point: (i32, i32),
        now_us: u64,
        tick_id: u64,
    ) -> Result<(), RejectReason> {
        let scope = self.scope.as_ref().ok_or(RejectReason::OutOfScope)?;
        if !scope.permitted_regions.is_empty() {
            let (px, py) = (target_point.0 as i64, target_point.1 as i64);
            let in_bounds = scope
                .permitted_regions
                .iter()
                .any(|(surface_id, rx, ry, rw, rh)| {
                    if surface_id != &proposal.surface_id || *rw == 0 || *rh == 0 {
                        return false;
                    }
                    let x0 = *rx as i64;
                    let y0 = *ry as i64;
                    let x1 = x0 + *rw as i64;
                    let y1 = y0 + *rh as i64;
                    px >= x0 && px < x1 && py >= y0 && py < y1
                });
            if !in_bounds {
                return Err(RejectReason::OutOfScope);
            }
        }
        self.try_acquire(proposal, now_us, tick_id)
    }

    pub fn release_seat_for_wait(&mut self, agent_id: &str, keep_object: &ObjectKey) -> bool {
        let holder_matches = self
            .seat_holder
            .as_ref()
            .is_some_and(|h| h.agent_id == agent_id && h.key == *keep_object);
        if !holder_matches {
            return false;
        }
        if matches!(self.reserved_objects.get(keep_object), Some(o) if o.agent_id != agent_id) {
            return false;
        }
        let holder = self.seat_holder.take().unwrap();
        let epoch = self
            .reserved_objects
            .get(keep_object)
            .filter(|o| o.agent_id == agent_id)
            .map(|o| o.epoch)
            .unwrap_or(holder.epoch);
        self.reserved_objects.insert(
            keep_object.clone(),
            LeaseOwner {
                agent_id: agent_id.to_string(),
                key: keep_object.clone(),
                epoch,
            },
        );
        true
    }

    pub fn release_seat_for_wait_for_epoch(
        &mut self,
        agent_id: &str,
        keep_object: &ObjectKey,
        acquisition_epoch: u64,
    ) -> bool {
        let holder_matches = self.seat_holder.as_ref().is_some_and(|h| {
            h.agent_id == agent_id && h.key == *keep_object && h.epoch == acquisition_epoch
        });
        if !holder_matches {
            return false;
        }
        if matches!(
            self.reserved_objects.get(keep_object),
            Some(o) if o.agent_id != agent_id || o.epoch != acquisition_epoch
        ) {
            return false;
        }
        let _holder = self.seat_holder.take().unwrap();
        self.reserved_objects.insert(
            keep_object.clone(),
            LeaseOwner {
                agent_id: agent_id.to_string(),
                key: keep_object.clone(),
                epoch: acquisition_epoch,
            },
        );
        true
    }

    pub fn release_all(&mut self, agent_id: &str, key: &ObjectKey) {
        if self
            .seat_holder
            .as_ref()
            .is_some_and(|h| h.agent_id == agent_id && h.key == *key)
        {
            self.seat_holder = None;
        }
        if self
            .reserved_objects
            .get(key)
            .is_some_and(|o| o.agent_id == agent_id)
        {
            self.reserved_objects.remove(key);
        }
        if self
            .active_drag_owner
            .as_ref()
            .is_some_and(|d| d.agent_id == agent_id && d.key == *key)
        {
            self.active_drag_owner = None;
        }
    }

    pub fn release_all_for_epoch(
        &mut self,
        agent_id: &str,
        key: &ObjectKey,
        acquisition_epoch: u64,
    ) {
        if self.seat_holder.as_ref().is_some_and(|h| {
            h.agent_id == agent_id && h.key == *key && h.epoch == acquisition_epoch
        }) {
            self.seat_holder = None;
        }
        if self
            .reserved_objects
            .get(key)
            .is_some_and(|o| o.agent_id == agent_id && o.epoch == acquisition_epoch)
        {
            self.reserved_objects.remove(key);
        }
        if self.active_drag_owner.as_ref().is_some_and(|d| {
            d.agent_id == agent_id && d.key == *key && d.epoch == acquisition_epoch
        }) {
            self.active_drag_owner = None;
        }
    }

    fn rollback_acquire(&mut self, key: &ObjectKey, snapshot: AcquireSnapshot) {
        self.last_tick_id = snapshot.last_tick_id;
        self.seat_holder = snapshot.seat_holder;
        match snapshot.reserved_entry {
            Some(entry) => {
                self.reserved_objects.insert(key.clone(), entry);
            }
            None => {
                self.reserved_objects.remove(key);
            }
        }
        self.active_drag_owner = snapshot.active_drag_owner;
    }

    pub fn interrupt(&mut self, event: InterruptEvent) -> InterruptReceipt {
        let previous_generation = self.seat_generation;
        self.seat_generation += 1;
        let cleared_held_drag = self.active_drag_owner.is_some();
        self.active_drag_owner = None;
        self.seat_holder = None;
        self.reserved_objects.clear();
        let suppressed_queued = self.queued_count;
        self.queued_count = 0;
        self.state = RuntimeState::PausedInterrupted;
        self.needs_fresh_observe = true;
        InterruptReceipt {
            previous_generation,
            new_generation: self.seat_generation,
            suppressed_queued,
            cleared_held_drag,
            state: self.state,
            event,
        }
    }

    pub fn resume(&mut self, now_us: u64) -> Result<(), RejectReason> {
        let scope = self.scope.as_ref().ok_or(RejectReason::OutOfScope)?;
        if !scope.opted_in {
            return Err(RejectReason::OutOfScope);
        }
        if now_us >= scope.expires_at_us {
            return Err(RejectReason::Expired);
        }
        self.state = RuntimeState::Running;
        self.needs_fresh_observe = true;
        Ok(())
    }

    pub fn journal_mut(&mut self) -> &mut EffectJournal {
        &mut self.journal
    }

    pub fn journal(&self) -> &EffectJournal {
        &self.journal
    }

    pub fn execute_proposal(
        &mut self,
        proposal: &Proposal,
        fixture: &mut dyn OwnedFixture,
        now_us: u64,
        tick_id: u64,
    ) -> Result<ApplyReceipt, RejectReason> {
        let key = ObjectKey {
            scene_id: proposal.scene_id.clone(),
            record_id: proposal.record_id.clone(),
        };
        if proposal.gesture_kind == GestureKind::DragRelease {
            if let Some(ref d) = self.active_drag_owner {
                if d.agent_id != proposal.agent_id {
                    return Err(RejectReason::DragLocked);
                }
                if d.key != key {
                    return Err(RejectReason::UntrustedBinding);
                }
            }
        }
        let req = ApplyRequest {
            effect_id: proposal.effect_id.clone(),
            grant_id: proposal.grant_id.clone(),
            seat_generation: proposal.seat_generation,
            scene_id: proposal.scene_id.clone(),
            record_id: proposal.record_id.clone(),
            expected_revision: proposal.revision,
            window_incarnation: proposal.window_incarnation,
            surface_id: proposal.surface_id.clone(),
            agent_id: proposal.agent_id.clone(),
            gesture_kind: proposal.gesture_kind,
        };

        let snapshot = AcquireSnapshot {
            last_tick_id: self.last_tick_id,
            seat_holder: self.seat_holder.clone(),
            reserved_entry: self.reserved_objects.get(&key).cloned(),
            active_drag_owner: self.active_drag_owner.clone(),
        };

        self.try_acquire(proposal, now_us, tick_id)?;

        let is_drag_hold = matches!(
            proposal.gesture_kind,
            GestureKind::DragStart | GestureKind::DragMove
        );

        if let Err(reason) = self.journal.prepare(&req) {
            self.rollback_acquire(&key, snapshot);
            return Err(reason);
        }

        self.journal.mark_dispatched(&req.effect_id);

        match fixture.apply_if_current(&req) {
            Ok(receipt) => {
                if receipt.ack_lost {
                    self.journal.mark_unknown(&req.effect_id);
                    let _ = self
                        .journal
                        .reconcile_with_fixture(&req.effect_id, fixture);
                } else if receipt.applied {
                    self.journal
                        .mark_confirmed(&req.effect_id, receipt.new_revision);
                    if proposal.gesture_kind == GestureKind::DragRelease
                        && self
                            .active_drag_owner
                            .as_ref()
                            .is_some_and(|d| d.agent_id == proposal.agent_id && d.key == key)
                    {
                        self.active_drag_owner = None;
                    }
                } else {
                    self.journal.mark_rejected(
                        &req.effect_id,
                        receipt.reject_reason.unwrap_or(RejectReason::StaleRevision),
                    );
                    self.rollback_acquire(&key, snapshot);
                    return Ok(receipt);
                }

                if proposal.release_during_wait {
                    self.release_seat_for_wait(&proposal.agent_id, &key);
                } else if !is_drag_hold {
                    self.release_all(&proposal.agent_id, &key);
                }

                Ok(receipt)
            }
            Err(err) => {
                self.journal.mark_rejected(&req.effect_id, err.code);
                self.rollback_acquire(&key, snapshot);
                Err(err.code)
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    struct StubFixture {
        mode: StubMode,
    }

    enum StubMode {
        Accept(u64),
        RejectReceipt(RejectReason),
        RejectErr(RejectReason),
    }

    impl OwnedFixture for StubFixture {
        fn observe(&self, surface_id: &str) -> Result<Observation, FixtureError> {
            Ok(Observation {
                surface_id: surface_id.to_string(),
                scene_id: "scene-1".to_string(),
                record_id: "rec-a".to_string(),
                revision: 1,
                window_incarnation: 1,
                observed_at_us: 100,
                seat_generation: 0,
                view_size: (800, 600),
                obscured: false,
            })
        }

        fn probe(&self, surface_id: &str, x: i32, y: i32) -> Result<ProbeHit, FixtureError> {
            Ok(ProbeHit {
                surface_id: surface_id.to_string(),
                x,
                y,
                scene_id: Some("scene-1".to_string()),
                record_id: Some("rec-a".to_string()),
                revision: 1,
                window_incarnation: 1,
                obscured: false,
            })
        }

        fn apply_if_current(&mut self, req: &ApplyRequest) -> Result<ApplyReceipt, FixtureError> {
            match self.mode {
                StubMode::Accept(new_rev) => Ok(ApplyReceipt {
                    effect_id: req.effect_id.clone(),
                    applied: true,
                    ack_lost: false,
                    new_revision: new_rev,
                    affected_record_id: req.record_id.clone(),
                    reject_reason: None,
                }),
                StubMode::RejectReceipt(code) => Ok(ApplyReceipt {
                    effect_id: req.effect_id.clone(),
                    applied: false,
                    ack_lost: false,
                    new_revision: req.expected_revision,
                    affected_record_id: req.record_id.clone(),
                    reject_reason: Some(code),
                }),
                StubMode::RejectErr(code) => Err(FixtureError {
                    code,
                    message: "stub rejected".to_string(),
                }),
            }
        }

        fn read_effect(&self, effect_id: &str) -> Result<EffectRecord, FixtureError> {
            Err(FixtureError {
                code: RejectReason::BlockedUnknownEffect,
                message: format!("effect not found: {effect_id}"),
            })
        }

        fn interrupt(&mut self, event: InterruptEvent) -> Result<InterruptReceipt, FixtureError> {
            Ok(InterruptReceipt {
                previous_generation: 0,
                new_generation: 1,
                suppressed_queued: 0,
                cleared_held_drag: false,
                state: RuntimeState::PausedInterrupted,
                event,
            })
        }
    }

    fn setup_arbiter() -> SeatArbiter {
        let mut arb = SeatArbiter::new(0);
        arb.opt_in(
            FixtureScope {
                run_id: "run-1".to_string(),
                process_id: 1234,
                opted_in: true,
                window_incarnation: 1,
                expires_at_us: 10_000_000,
                permitted_operations: vec![
                    GestureKind::Click,
                    GestureKind::DragStart,
                    GestureKind::DragMove,
                    GestureKind::DragRelease,
                ],
                permitted_regions: vec![],
            },
            100,
        )
        .unwrap();
        arb.record_observation(&Observation {
            surface_id: "surf-1".to_string(),
            scene_id: "scene-1".to_string(),
            record_id: "rec-a".to_string(),
            revision: 1,
            window_incarnation: 1,
            observed_at_us: 100,
            seat_generation: 0,
            view_size: (800, 600),
            obscured: false,
        });
        arb
    }

    fn make_proposal(
        effect_id: &str,
        agent_id: &str,
        record_id: &str,
        gesture_kind: GestureKind,
    ) -> Proposal {
        Proposal {
            effect_id: effect_id.to_string(),
            grant_id: "grant-1".to_string(),
            agent_id: agent_id.to_string(),
            task_id: "task-1".to_string(),
            surface_id: "surf-1".to_string(),
            scene_id: "scene-1".to_string(),
            record_id: record_id.to_string(),
            revision: 1,
            window_incarnation: 1,
            seat_generation: 0,
            gesture_kind,
            deadline_us: 5_000_000,
            release_during_wait: false,
        }
    }

    fn obj_key(record_id: &str) -> ObjectKey {
        ObjectKey {
            scene_id: "scene-1".to_string(),
            record_id: record_id.to_string(),
        }
    }

    #[test]
    fn cul1_rejected_drag_start_releases_ownership_and_unblocks_other_agent() {
        let key_a = obj_key("rec-a");

        // Case 1: fixture returns Err(...)
        let mut arb = setup_arbiter();
        let mut err_fixture = StubFixture {
            mode: StubMode::RejectErr(RejectReason::StaleRevision),
        };
        let res = arb.execute_proposal(
            &make_proposal("eff-1", "agent-a", "rec-a", GestureKind::DragStart),
            &mut err_fixture,
            200,
            1,
        );
        assert_eq!(res.unwrap_err(), RejectReason::StaleRevision);
        assert!(!arb.is_seat_held());
        assert!(!arb.is_object_reserved(&key_a));
        assert!(arb.active_drag_owner().is_none());

        // Case 2: fixture returns Ok(receipt { applied: false, ack_lost: false })
        let mut rej_fixture = StubFixture {
            mode: StubMode::RejectReceipt(RejectReason::StaleRevision),
        };
        let receipt = arb
            .execute_proposal(
                &make_proposal("eff-2", "agent-a", "rec-a", GestureKind::DragStart),
                &mut rej_fixture,
                210,
                2,
            )
            .unwrap();
        assert!(!receipt.applied);
        assert!(!arb.is_seat_held());
        assert!(!arb.is_object_reserved(&key_a));
        assert!(arb.active_drag_owner().is_none());

        // Case 3: journal.prepare returns Err (duplicate confirmed effect_id)
        arb.journal_mut().mark_confirmed("eff-1", 1);
        let mut ok_fixture = StubFixture {
            mode: StubMode::Accept(2),
        };
        let dup = arb.execute_proposal(
            &make_proposal("eff-1", "agent-a", "rec-a", GestureKind::DragStart),
            &mut ok_fixture,
            220,
            3,
        );
        assert_eq!(dup.unwrap_err(), RejectReason::DuplicateConfirmedEffect);
        assert!(!arb.is_seat_held());
        assert!(!arb.is_object_reserved(&key_a));
        assert!(arb.active_drag_owner().is_none());

        // Unrelated agent/object proposal now succeeds.
        let other = arb.execute_proposal(
            &make_proposal("eff-3", "agent-b", "rec-b", GestureKind::Click),
            &mut ok_fixture,
            230,
            4,
        );
        assert!(other.unwrap().applied);
    }

    #[test]
    fn cul1_rejected_followup_drag_preserves_established_drag() {
        let key_a = obj_key("rec-a");
        let mut arb = setup_arbiter();
        let mut ok_fixture = StubFixture {
            mode: StubMode::Accept(2),
        };
        let start = arb
            .execute_proposal(
                &make_proposal("eff-start", "agent-a", "rec-a", GestureKind::DragStart),
                &mut ok_fixture,
                200,
                1,
            )
            .unwrap();
        assert!(start.applied);
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_a));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));
        let epoch_before = arb.seat_acquisition_epoch();

        // Follow-up DragMove rejected by fixture -> established drag preserved.
        let mut err_fixture = StubFixture {
            mode: StubMode::RejectErr(RejectReason::StaleRevision),
        };
        let err = arb.execute_proposal(
            &make_proposal("eff-move-err", "agent-a", "rec-a", GestureKind::DragMove),
            &mut err_fixture,
            210,
            2,
        );
        assert_eq!(err.unwrap_err(), RejectReason::StaleRevision);
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_a));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));
        assert_eq!(arb.seat_acquisition_epoch(), epoch_before);

        // Follow-up DragStart rejected with applied=false -> still preserved.
        let mut rej_fixture = StubFixture {
            mode: StubMode::RejectReceipt(RejectReason::StaleRevision),
        };
        let rej = arb
            .execute_proposal(
                &make_proposal("eff-start-rej", "agent-a", "rec-a", GestureKind::DragStart),
                &mut rej_fixture,
                220,
                3,
            )
            .unwrap();
        assert!(!rej.applied);
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_a));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));
        assert_eq!(arb.seat_acquisition_epoch(), epoch_before);
    }

    #[test]
    fn cul2_delayed_release_all_for_a_does_not_clear_drag_on_b() {
        let key_a = obj_key("rec-a");
        let key_b = obj_key("rec-b");
        let mut arb = setup_arbiter();

        arb.try_acquire(
            &make_proposal("eff-a", "agent-a", "rec-a", GestureKind::Click),
            200,
            1,
        )
        .unwrap();
        assert!(arb.release_seat_for_wait("agent-a", &key_a));
        assert!(!arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_a));

        arb.try_acquire(
            &make_proposal("eff-b", "agent-a", "rec-b", GestureKind::DragStart),
            210,
            2,
        )
        .unwrap();
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_b));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));

        // Delayed release_all for A must not disturb B's seat, reservation, or drag lock.
        arb.release_all("agent-a", &key_a);
        assert!(!arb.is_object_reserved(&key_a));
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_b));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));

        let competing = arb.try_acquire(
            &make_proposal("eff-c", "agent-b", "rec-b", GestureKind::Click),
            220,
            3,
        );
        assert_eq!(competing.unwrap_err(), RejectReason::DragLocked);
    }

    #[test]
    fn cul2_release_all_for_epoch_ignores_stale_same_object_epoch() {
        let key_a = obj_key("rec-a");
        let mut arb = setup_arbiter();

        arb.try_acquire(
            &make_proposal("eff-1", "agent-a", "rec-a", GestureKind::DragStart),
            200,
            1,
        )
        .unwrap();
        let e1 = arb.seat_acquisition_epoch().unwrap();
        arb.release_all("agent-a", &key_a);
        assert!(!arb.is_seat_held());

        arb.try_acquire(
            &make_proposal("eff-2", "agent-a", "rec-a", GestureKind::DragStart),
            210,
            2,
        )
        .unwrap();
        let e2 = arb.seat_acquisition_epoch().unwrap();
        assert!(e2 > e1);

        // Stale epoch e1 must leave e2 ownership intact.
        arb.release_all_for_epoch("agent-a", &key_a, e1);
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_a));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));
        assert_eq!(arb.object_acquisition_epoch(&key_a), Some(e2));

        // Matching epoch e2 clears all three.
        arb.release_all_for_epoch("agent-a", &key_a, e2);
        assert!(!arb.is_seat_held());
        assert!(!arb.is_object_reserved(&key_a));
        assert!(arb.active_drag_owner().is_none());
    }

    struct TrackingDragFixture {
        apply_calls: usize,
        held_drag: Option<ObjectKey>,
        next_rev: u64,
    }

    impl OwnedFixture for TrackingDragFixture {
        fn observe(&self, surface_id: &str) -> Result<Observation, FixtureError> {
            Ok(Observation {
                surface_id: surface_id.to_string(),
                scene_id: "scene-1".to_string(),
                record_id: "rec-x".to_string(),
                revision: 1,
                window_incarnation: 1,
                observed_at_us: 100,
                seat_generation: 0,
                view_size: (800, 600),
                obscured: false,
            })
        }

        fn probe(&self, surface_id: &str, x: i32, y: i32) -> Result<ProbeHit, FixtureError> {
            Ok(ProbeHit {
                surface_id: surface_id.to_string(),
                x,
                y,
                scene_id: Some("scene-1".to_string()),
                record_id: Some("rec-x".to_string()),
                revision: 1,
                window_incarnation: 1,
                obscured: false,
            })
        }

        fn apply_if_current(&mut self, req: &ApplyRequest) -> Result<ApplyReceipt, FixtureError> {
            self.apply_calls += 1;
            let key = ObjectKey {
                scene_id: req.scene_id.clone(),
                record_id: req.record_id.clone(),
            };
            match req.gesture_kind {
                GestureKind::DragStart | GestureKind::DragMove => {
                    self.held_drag = Some(key);
                }
                GestureKind::DragRelease => {
                    if self.held_drag.as_ref() == Some(&key) {
                        self.held_drag = None;
                    }
                }
                _ => {}
            }
            let rev = self.next_rev;
            self.next_rev += 1;
            Ok(ApplyReceipt {
                effect_id: req.effect_id.clone(),
                applied: true,
                ack_lost: false,
                new_revision: rev,
                affected_record_id: req.record_id.clone(),
                reject_reason: None,
            })
        }

        fn read_effect(&self, effect_id: &str) -> Result<EffectRecord, FixtureError> {
            Err(FixtureError {
                code: RejectReason::BlockedUnknownEffect,
                message: format!("effect not found: {effect_id}"),
            })
        }

        fn interrupt(&mut self, event: InterruptEvent) -> Result<InterruptReceipt, FixtureError> {
            let cleared = self.held_drag.take().is_some();
            Ok(InterruptReceipt {
                previous_generation: 0,
                new_generation: 1,
                suppressed_queued: 0,
                cleared_held_drag: cleared,
                state: RuntimeState::PausedInterrupted,
                event,
            })
        }
    }

    #[test]
    fn astra_p1_7_release_seat_for_wait_cannot_overwrite_other_agent_reservation() {
        let key_x = obj_key("rec-x");
        let key_y = obj_key("rec-y");
        let mut arb = setup_arbiter();

        // A acquires X and releases seat for wait (keeping reservation on X with epoch_a).
        arb.try_acquire(
            &make_proposal("eff-a-x", "agent-a", "rec-x", GestureKind::Click),
            200,
            1,
        )
        .unwrap();
        let epoch_a = arb.seat_acquisition_epoch().unwrap();
        assert!(arb.release_seat_for_wait("agent-a", &key_x));
        assert!(!arb.is_seat_held());
        assert_eq!(arb.object_acquisition_epoch(&key_x), Some(epoch_a));

        // B acquires Y.
        arb.try_acquire(
            &make_proposal("eff-b-y", "agent-b", "rec-y", GestureKind::Click),
            210,
            2,
        )
        .unwrap();
        let epoch_b = arb.seat_acquisition_epoch().unwrap();
        assert!(arb.is_seat_held());
        assert_eq!(arb.object_acquisition_epoch(&key_y), Some(epoch_b));

        // B attempts to wait-release claiming X: must fail without mutating either reservation or B's seat.
        assert!(!arb.release_seat_for_wait("agent-b", &key_x));
        assert_eq!(arb.object_acquisition_epoch(&key_x), Some(epoch_a));
        assert!(arb.is_seat_held());
        assert_eq!(arb.seat_acquisition_epoch(), Some(epoch_b));
        assert_eq!(arb.object_acquisition_epoch(&key_y), Some(epoch_b));
        assert_eq!(
            arb.try_acquire(
                &make_proposal("eff-b-x", "agent-b", "rec-x", GestureKind::Click),
                220,
                3,
            )
            .unwrap_err(),
            RejectReason::ObjectReserved
        );
    }

    #[test]
    fn astra_p1_7_release_seat_for_wait_for_epoch_rejects_stale_and_accepts_matching() {
        let key_x = obj_key("rec-x");
        let mut arb = setup_arbiter();

        arb.try_acquire(
            &make_proposal("eff-1", "agent-a", "rec-x", GestureKind::Click),
            200,
            1,
        )
        .unwrap();
        let e1 = arb.seat_acquisition_epoch().unwrap();
        arb.release_all("agent-a", &key_x);

        arb.try_acquire(
            &make_proposal("eff-2", "agent-a", "rec-x", GestureKind::Click),
            210,
            2,
        )
        .unwrap();
        let e2 = arb.seat_acquisition_epoch().unwrap();
        assert!(e2 > e1);

        // Stale epoch rejected without mutating seat or reservation.
        assert!(!arb.release_seat_for_wait_for_epoch("agent-a", &key_x, e1));
        assert!(arb.is_seat_held());
        assert_eq!(arb.seat_acquisition_epoch(), Some(e2));
        assert_eq!(arb.object_acquisition_epoch(&key_x), Some(e2));

        // Matching epoch succeeds and keeps reservation with e2.
        assert!(arb.release_seat_for_wait_for_epoch("agent-a", &key_x, e2));
        assert!(!arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_x));
        assert_eq!(arb.object_acquisition_epoch(&key_x), Some(e2));
    }

    #[test]
    fn astra_p1_8a_mismatched_drag_release_rejected_without_mutating_fixture_or_arbiter() {
        let key_x = obj_key("rec-x");
        let mut arb = setup_arbiter();
        let mut fixture = TrackingDragFixture {
            apply_calls: 0,
            held_drag: None,
            next_rev: 2,
        };

        // agent-a starts drag on X.
        let start = arb
            .execute_proposal(
                &make_proposal("eff-start-x", "agent-a", "rec-x", GestureKind::DragStart),
                &mut fixture,
                200,
                1,
            )
            .unwrap();
        assert!(start.applied);
        assert_eq!(fixture.apply_calls, 1);
        assert_eq!(fixture.held_drag.as_ref(), Some(&key_x));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));

        // agent-a sends DragRelease targeting Y -> UntrustedBinding, fixture NOT called.
        let mismatch = arb.execute_proposal(
            &make_proposal("eff-rel-y", "agent-a", "rec-y", GestureKind::DragRelease),
            &mut fixture,
            210,
            2,
        );
        assert_eq!(mismatch.unwrap_err(), RejectReason::UntrustedBinding);
        assert_eq!(fixture.apply_calls, 1);
        assert_eq!(fixture.held_drag.as_ref(), Some(&key_x));
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));
        assert!(arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_x));

        // Valid DragRelease on X clears both cleanly.
        let rel = arb
            .execute_proposal(
                &make_proposal("eff-rel-x", "agent-a", "rec-x", GestureKind::DragRelease),
                &mut fixture,
                220,
                3,
            )
            .unwrap();
        assert!(rel.applied);
        assert_eq!(fixture.apply_calls, 2);
        assert!(fixture.held_drag.is_none());
        assert!(arb.active_drag_owner().is_none());
        assert!(!arb.is_seat_held());
        assert!(!arb.is_object_reserved(&key_x));

        // agent-b can now acquire.
        let b_click = arb
            .execute_proposal(
                &make_proposal("eff-b-click", "agent-b", "rec-y", GestureKind::Click),
                &mut fixture,
                230,
                4,
            )
            .unwrap();
        assert!(b_click.applied);
    }

    #[test]
    fn astra_p1_8b_drag_release_with_release_during_wait_clears_drag_lock() {
        let key_x = obj_key("rec-x");
        let key_y = obj_key("rec-y");
        let mut arb = setup_arbiter();
        let mut fixture = TrackingDragFixture {
            apply_calls: 0,
            held_drag: None,
            next_rev: 2,
        };

        let start = arb
            .execute_proposal(
                &make_proposal("eff-start-x", "agent-a", "rec-x", GestureKind::DragStart),
                &mut fixture,
                200,
                1,
            )
            .unwrap();
        assert!(start.applied);
        assert_eq!(arb.active_drag_owner(), Some("agent-a"));

        let mut rel_prop = make_proposal("eff-rel-x", "agent-a", "rec-x", GestureKind::DragRelease);
        rel_prop.release_during_wait = true;
        let rel = arb
            .execute_proposal(&rel_prop, &mut fixture, 210, 2)
            .unwrap();
        assert!(rel.applied);
        assert!(arb.active_drag_owner().is_none());
        assert!(!arb.is_seat_held());
        assert!(arb.is_object_reserved(&key_x));

        // agent-b can immediately start a drag on Y.
        let b_drag = arb
            .execute_proposal(
                &make_proposal("eff-b-drag-y", "agent-b", "rec-y", GestureKind::DragStart),
                &mut fixture,
                220,
                3,
            )
            .unwrap();
        assert!(b_drag.applied);
        assert_eq!(arb.active_drag_owner(), Some("agent-b"));
        assert!(arb.is_object_reserved(&key_y));
    }
}
