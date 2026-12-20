use std::collections::HashMap;

use super::journal::EffectJournal;
use super::types::*;

pub struct SeatArbiter {
    #[allow(dead_code)]
    seat_id: usize,
    state: RuntimeState,
    scope: Option<FixtureScope>,
    seat_generation: u64,
    needs_fresh_observe: bool,
    last_tick_id: u64,
    skipped_ticks: u64,
    seat_holder: Option<String>,
    reserved_objects: HashMap<ObjectKey, String>,
    active_drag_owner: Option<String>,
    queued_count: usize,
    latest_observations: HashMap<String, Observation>,
    journal: EffectJournal,
}

impl SeatArbiter {
    pub fn new(seat_id: usize) -> Self {
        Self {
            seat_id,
            state: RuntimeState::Stopped,
            scope: None,
            seat_generation: 0,
            needs_fresh_observe: true,
            last_tick_id: 0,
            skipped_ticks: 0,
            seat_holder: None,
            reserved_objects: HashMap::new(),
            active_drag_owner: None,
            queued_count: 0,
            latest_observations: HashMap::new(),
            journal: EffectJournal::new(),
        }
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
        self.active_drag_owner.as_deref()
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
                .any(|(surface_id, _, _, _, _)| surface_id == &proposal.surface_id)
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
            if owner != &proposal.agent_id {
                return Err(RejectReason::DragLocked);
            }
        }
        if let Some(ref owner) = self.seat_holder {
            if owner != &proposal.agent_id {
                return Err(RejectReason::SeatBusy);
            }
        }

        let key = ObjectKey {
            scene_id: proposal.scene_id.clone(),
            record_id: proposal.record_id.clone(),
        };
        if let Some(owner) = self.reserved_objects.get(&key) {
            if owner != &proposal.agent_id {
                return Err(RejectReason::ObjectReserved);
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

        self.last_tick_id = tick_id;
        self.seat_holder = Some(proposal.agent_id.clone());
        self.reserved_objects.insert(key, proposal.agent_id.clone());
        if matches!(
            proposal.gesture_kind,
            GestureKind::DragStart | GestureKind::DragMove
        ) {
            self.active_drag_owner = Some(proposal.agent_id.clone());
        }
        Ok(())
    }

    pub fn release_seat_for_wait(&mut self, agent_id: &str, keep_object: &ObjectKey) -> bool {
        if self.seat_holder.as_deref() == Some(agent_id) {
            self.seat_holder = None;
            self.reserved_objects
                .insert(keep_object.clone(), agent_id.to_string());
            true
        } else {
            false
        }
    }

    pub fn release_all(&mut self, agent_id: &str, key: &ObjectKey) {
        if self.seat_holder.as_deref() == Some(agent_id) {
            self.seat_holder = None;
        }
        if self.reserved_objects.get(key).map(|s| s.as_str()) == Some(agent_id) {
            self.reserved_objects.remove(key);
        }
        if self.active_drag_owner.as_deref() == Some(agent_id) {
            self.active_drag_owner = None;
        }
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

        self.try_acquire(proposal, now_us, tick_id)?;

        let is_drag_hold = matches!(
            proposal.gesture_kind,
            GestureKind::DragStart | GestureKind::DragMove
        );

        if let Err(reason) = self.journal.prepare(&req) {
            if !is_drag_hold {
                self.release_all(&proposal.agent_id, &key);
            }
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
                } else {
                    self.journal.mark_rejected(
                        &req.effect_id,
                        receipt.reject_reason.unwrap_or(RejectReason::StaleRevision),
                    );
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
                if !is_drag_hold {
                    self.release_all(&proposal.agent_id, &key);
                }
                Err(err.code)
            }
        }
    }
}
