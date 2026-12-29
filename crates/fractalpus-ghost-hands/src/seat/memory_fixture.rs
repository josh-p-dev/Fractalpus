use std::collections::HashMap;

use super::types::*;

#[derive(Clone, Debug)]
struct SurfaceState {
    width: u32,
    height: u32,
    scene_id: String,
    record_id: String,
    revision: u64,
    obscured: bool,
}

pub struct InMemoryFixture {
    #[allow(dead_code)]
    run_id: String,
    window_incarnation: u64,
    seat_generation: u64,
    surfaces: HashMap<String, SurfaceState>,
    effects: HashMap<String, EffectRecord>,
    effect_counts: HashMap<String, usize>,
    lost_ack_next: bool,
    held_drag: bool,
    observed_at_us: u64,
}

impl InMemoryFixture {
    pub fn new(run_id: &str, window_incarnation: u64) -> Self {
        Self {
            run_id: run_id.to_string(),
            window_incarnation,
            seat_generation: 0,
            surfaces: HashMap::new(),
            effects: HashMap::new(),
            effect_counts: HashMap::new(),
            lost_ack_next: false,
            held_drag: false,
            observed_at_us: 0,
        }
    }

    pub fn with_four_4k_views(run_id: &str, window_incarnation: u64) -> Self {
        let mut fixture = Self::new(run_id, window_incarnation);
        for i in 0..4 {
            fixture.register_surface(
                &format!("view-{}", i),
                3840,
                2160,
                &format!("scene-{}", i),
                &format!("record-{}", i),
                1,
            );
        }
        fixture
    }

    pub fn register_surface(
        &mut self,
        surface_id: &str,
        width: u32,
        height: u32,
        scene_id: &str,
        record_id: &str,
        revision: u64,
    ) {
        self.surfaces.insert(
            surface_id.to_string(),
            SurfaceState {
                width,
                height,
                scene_id: scene_id.to_string(),
                record_id: record_id.to_string(),
                revision,
                obscured: false,
            },
        );
    }

    pub fn set_obscured(&mut self, surface_id: &str, obscured: bool) {
        if let Some(surface) = self.surfaces.get_mut(surface_id) {
            surface.obscured = obscured;
        }
    }

    pub fn rebind_record(&mut self, surface_id: &str, new_record_id: &str, new_revision: u64) {
        if let Some(surface) = self.surfaces.get_mut(surface_id) {
            surface.record_id = new_record_id.to_string();
            surface.revision = new_revision;
        }
    }

    pub fn set_window_incarnation(&mut self, incarnation: u64) {
        self.window_incarnation = incarnation;
    }

    pub fn inject_lost_ack_next(&mut self) {
        self.lost_ack_next = true;
    }

    pub fn inject_unknown_effect(
        &mut self,
        effect_id: &str,
        scene_id: &str,
        record_id: &str,
        revision: u64,
        seat_generation: u64,
    ) {
        self.effects.insert(
            effect_id.to_string(),
            EffectRecord {
                effect_id: effect_id.to_string(),
                state: EffectState::Unknown,
                seat_generation,
                scene_id: scene_id.to_string(),
                record_id: record_id.to_string(),
                revision,
                grant_id: String::new(),
                agent_id: String::new(),
                reject_reason: None,
            },
        );
    }

    pub fn current_generation(&self) -> u64 {
        self.seat_generation
    }

    pub fn effect_count(&self, effect_id: &str) -> usize {
        self.effect_counts.get(effect_id).copied().unwrap_or(0)
    }
}

impl OwnedFixture for InMemoryFixture {
    fn observe(&self, surface_id: &str) -> Result<Observation, FixtureError> {
        let surface = self.surfaces.get(surface_id).ok_or_else(|| FixtureError {
            code: RejectReason::OutOfScope,
            message: format!("unknown surface: {}", surface_id),
        })?;
        Ok(Observation {
            surface_id: surface_id.to_string(),
            scene_id: surface.scene_id.clone(),
            record_id: surface.record_id.clone(),
            revision: surface.revision,
            window_incarnation: self.window_incarnation,
            observed_at_us: self.observed_at_us,
            seat_generation: self.seat_generation,
            view_size: (surface.width, surface.height),
            obscured: surface.obscured,
        })
    }

    fn probe(&self, surface_id: &str, x: i32, y: i32) -> Result<ProbeHit, FixtureError> {
        let surface = self.surfaces.get(surface_id).ok_or_else(|| FixtureError {
            code: RejectReason::OutOfScope,
            message: format!("unknown surface: {}", surface_id),
        })?;
        let in_bounds = x >= 0
            && y >= 0
            && (x as u32) < surface.width
            && (y as u32) < surface.height;
        Ok(ProbeHit {
            surface_id: surface_id.to_string(),
            x,
            y,
            scene_id: if in_bounds {
                Some(surface.scene_id.clone())
            } else {
                None
            },
            record_id: if in_bounds {
                Some(surface.record_id.clone())
            } else {
                None
            },
            revision: surface.revision,
            window_incarnation: self.window_incarnation,
            obscured: surface.obscured,
        })
    }

    fn apply_if_current(&mut self, req: &ApplyRequest) -> Result<ApplyReceipt, FixtureError> {
        if req.window_incarnation != self.window_incarnation {
            return Err(FixtureError {
                code: RejectReason::ForeignWindow,
                message: "window incarnation mismatch".to_string(),
            });
        }
        if req.seat_generation != self.seat_generation {
            return Err(FixtureError {
                code: RejectReason::StaleGeneration,
                message: "seat generation mismatch".to_string(),
            });
        }

        if let Some(existing) = self.effects.get(&req.effect_id) {
            match existing.state {
                EffectState::Confirmed => {
                    return Err(FixtureError {
                        code: RejectReason::DuplicateConfirmedEffect,
                        message: "effect already confirmed".to_string(),
                    });
                }
                EffectState::Unknown => {
                    return Err(FixtureError {
                        code: RejectReason::BlockedUnknownEffect,
                        message: "effect state unknown".to_string(),
                    });
                }
                EffectState::Prepared | EffectState::Dispatched | EffectState::Rejected => {}
            }
        }

        let surface = self
            .surfaces
            .get_mut(&req.surface_id)
            .ok_or_else(|| FixtureError {
                code: RejectReason::OutOfScope,
                message: format!("unknown surface: {}", req.surface_id),
            })?;

        if surface.scene_id != req.scene_id || surface.record_id != req.record_id {
            return Err(FixtureError {
                code: RejectReason::UntrustedBinding,
                message: "scene or record binding mismatch".to_string(),
            });
        }
        if surface.revision != req.expected_revision {
            return Err(FixtureError {
                code: RejectReason::StaleRevision,
                message: "expected revision mismatch".to_string(),
            });
        }

        surface.revision += 1;
        let new_revision = surface.revision;
        let affected_record_id = surface.record_id.clone();

        self.held_drag = matches!(
            req.gesture_kind,
            GestureKind::DragStart | GestureKind::DragMove
        );

        let record = EffectRecord {
            effect_id: req.effect_id.clone(),
            state: EffectState::Confirmed,
            seat_generation: req.seat_generation,
            scene_id: req.scene_id.clone(),
            record_id: req.record_id.clone(),
            revision: new_revision,
            grant_id: req.grant_id.clone(),
            agent_id: req.agent_id.clone(),
            reject_reason: None,
        };
        self.effects.insert(req.effect_id.clone(), record);
        *self.effect_counts.entry(req.effect_id.clone()).or_insert(0) += 1;

        let ack_lost = self.lost_ack_next;
        self.lost_ack_next = false;

        Ok(ApplyReceipt {
            effect_id: req.effect_id.clone(),
            applied: true,
            new_revision,
            affected_record_id,
            ack_lost,
            reject_reason: None,
        })
    }

    fn read_effect(&self, effect_id: &str) -> Result<EffectRecord, FixtureError> {
        self.effects
            .get(effect_id)
            .cloned()
            .ok_or_else(|| FixtureError {
                code: RejectReason::OutOfScope,
                message: format!("unknown effect: {}", effect_id),
            })
    }

    fn interrupt(&mut self, event: InterruptEvent) -> Result<InterruptReceipt, FixtureError> {
        let previous_generation = self.seat_generation;
        self.seat_generation += 1;
        let cleared_held_drag = self.held_drag;
        self.held_drag = false;
        Ok(InterruptReceipt {
            previous_generation,
            new_generation: self.seat_generation,
            suppressed_queued: 0,
            cleared_held_drag,
            state: RuntimeState::PausedInterrupted,
            event,
        })
    }
}
