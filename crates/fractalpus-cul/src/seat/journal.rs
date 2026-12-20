use std::collections::HashMap;

use super::types::*;

#[derive(Clone, Debug, Default)]
pub struct EffectJournal {
    records: HashMap<String, EffectRecord>,
}

impl EffectJournal {
    pub fn new() -> Self {
        Self {
            records: HashMap::new(),
        }
    }

    pub fn prepare(&mut self, req: &ApplyRequest) -> Result<(), RejectReason> {
        if let Some(existing) = self.records.get(&req.effect_id) {
            match existing.state {
                EffectState::Confirmed => return Err(RejectReason::DuplicateConfirmedEffect),
                EffectState::Unknown => return Err(RejectReason::BlockedUnknownEffect),
                EffectState::Prepared | EffectState::Dispatched | EffectState::Rejected => {}
            }
        }

        let record = EffectRecord {
            effect_id: req.effect_id.clone(),
            state: EffectState::Prepared,
            seat_generation: req.seat_generation,
            scene_id: req.scene_id.clone(),
            record_id: req.record_id.clone(),
            revision: req.expected_revision,
            grant_id: req.grant_id.clone(),
            agent_id: req.agent_id.clone(),
            reject_reason: None,
        };
        self.records.insert(req.effect_id.clone(), record);
        Ok(())
    }

    pub fn mark_dispatched(&mut self, effect_id: &str) {
        if let Some(rec) = self.records.get_mut(effect_id) {
            rec.state = EffectState::Dispatched;
        }
    }

    pub fn mark_confirmed(&mut self, effect_id: &str, new_revision: u64) {
        if let Some(rec) = self.records.get_mut(effect_id) {
            rec.state = EffectState::Confirmed;
            rec.revision = new_revision;
            rec.reject_reason = None;
        }
    }

    pub fn mark_rejected(&mut self, effect_id: &str, reason: RejectReason) {
        if let Some(rec) = self.records.get_mut(effect_id) {
            rec.state = EffectState::Rejected;
            rec.reject_reason = Some(reason);
        }
    }

    pub fn mark_unknown(&mut self, effect_id: &str) {
        if let Some(rec) = self.records.get_mut(effect_id) {
            rec.state = EffectState::Unknown;
        }
    }

    pub fn get(&self, effect_id: &str) -> Option<&EffectRecord> {
        self.records.get(effect_id)
    }

    pub fn reconcile_with_fixture(
        &mut self,
        effect_id: &str,
        fixture: &dyn OwnedFixture,
    ) -> ReconcileOutcome {
        match fixture.read_effect(effect_id) {
            Ok(rec) => {
                let outcome = match rec.state {
                    EffectState::Confirmed => ReconcileOutcome::AlreadyConfirmed,
                    EffectState::Unknown | EffectState::Dispatched | EffectState::Prepared => {
                        ReconcileOutcome::BlockedUnknown
                    }
                    EffectState::Rejected => ReconcileOutcome::PreviouslyRejected,
                };
                self.records.insert(effect_id.to_string(), rec);
                outcome
            }
            Err(_) => match self.records.get(effect_id).map(|r| r.state) {
                Some(EffectState::Confirmed) => ReconcileOutcome::AlreadyConfirmed,
                Some(EffectState::Rejected) => ReconcileOutcome::PreviouslyRejected,
                Some(EffectState::Unknown) => ReconcileOutcome::BlockedUnknown,
                _ => ReconcileOutcome::SafeToDispatch,
            },
        }
    }
}
