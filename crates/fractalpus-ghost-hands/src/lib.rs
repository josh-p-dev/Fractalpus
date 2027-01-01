//! Ghost Hands native Rust S0 scheduling, action-channel routing, fail-closed
//! Tier-A / Tier-B contract enforcement, and OS platform engine.
//! Callers provide a locally observed generation and permission for each target.

extern crate self as fractalpus_ghost_hands;

pub mod seat;
pub mod platform;
pub mod perception;
pub mod privacy_shield;
pub mod router;
pub mod tier_contract;
pub mod trace;
pub mod world_state;

pub use router::{
    ActionChannelBackend, ActionChannelKind, ActionChannelRouter, ForegroundStealPolicy,
    RouteError, RouteOutcome, RouteRequest,
};
pub use world_state::SurfaceRef;

pub const COUNT: usize = 40;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Intent {
    pub id: u8,
    pub epoch: u64,
    pub scene: u64,
    pub object: u64,
    pub ready_us: u64,
    pub deadline_us: u64,
    pub beneficiaries: u8,
    pub priority: u8,
}

#[derive(Clone, Copy, Debug)]
pub struct Observation {
    pub scene: u64,
    pub hit_object: u64,
    pub permitted: bool,
    pub enabled: bool,
    pub unobstructed: bool,
    pub effect_busy: bool,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Seat {
    pub epoch: u64,
    pub paused: bool,
    pub held: Option<u8>,
}

impl Seat {
    /// An in-progress gesture still requires separate owner-specific cleanup.
    pub fn pause(&mut self) {
        self.paused = true;
        self.epoch = self.epoch.checked_add(1).expect("seat epoch exhausted");
    }
    pub fn accepts(&self, i: &Intent, o: &Observation, now_us: u64) -> bool {
        !self.paused
            && self.held.is_none()
            && i.epoch == self.epoch
            && i.scene == o.scene
            && i.object == o.hit_object
            && o.permitted
            && o.enabled
            && o.unobstructed
            && !o.effect_busy
            && i.ready_us <= now_us
            && now_us < i.deadline_us
    }
    /// New gestures only. Once admitted, a held drag owns the entire seat.
    /// State must be reacquired and checked again at actual dispatch.
    #[inline]
    pub fn choose(&self, work: &[(Intent, Observation); COUNT], now_us: u64) -> Option<Intent> {
        let mut best: Option<Intent> = None;
        let rank = |i: &Intent| {
            (
                i.priority,
                i.beneficiaries,
                std::cmp::Reverse(i.deadline_us),
                std::cmp::Reverse(i.id),
            )
        };
        for (i, o) in work {
            if self.accepts(i, o, now_us)
                && best.as_ref().map(|old| rank(i) > rank(old)).unwrap_or(true)
            {
                best = Some(*i)
            }
        }
        best
    }
}

pub fn fixture() -> [(Intent, Observation); COUNT] {
    std::array::from_fn(|n| {
        let id = n as u8;
        let object = 901 + n as u64;
        (
            Intent {
                id,
                epoch: 0,
                scene: 1,
                object,
                ready_us: 0,
                deadline_us: 60_000_000 + (n as u64) * 30,
                beneficiaries: 1 + id % 5,
                priority: id % 3,
            },
            Observation {
                scene: 1,
                hit_object: object,
                permitted: true,
                enabled: true,
                unobstructed: true,
                effect_busy: false,
            },
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn stale_row() {
        let (i, mut o) = fixture()[0];
        let s = Seat::default();
        assert!(s.accepts(&i, &o, 0));
        o.hit_object += 1;
        assert!(!s.accepts(&i, &o, 0));
        o.hit_object = i.object;
        o.scene += 1;
        assert!(!s.accepts(&i, &o, 0));
    }
    #[test]
    fn revoke_on_handoff() {
        let mut s = Seat::default();
        let mut w = fixture();
        assert!(s.choose(&w, 0).is_some());
        s.pause();
        assert!(s.choose(&w, 0).is_none());
        s.paused = false;
        assert!(s.choose(&w, 0).is_none());
        w[0].0.epoch = s.epoch;
        assert_eq!(s.choose(&w, 0), Some(w[0].0));
    }
    #[test]
    fn held_drag_prevents_new_gestures() {
        assert!(Seat {
            held: Some(9),
            ..Seat::default()
        }
        .choose(&fixture(), 10)
        .is_none());
    }
    #[test]
    fn deadline_and_permissions() {
        let s = Seat::default();
        let (i, o) = fixture()[0];
        assert!(!s.accepts(&i, &o, i.deadline_us));
        assert!(!s.accepts(&Intent { ready_us: 50, ..i }, &o, 1));
        for blocked in [
            Observation {
                permitted: false,
                ..o
            },
            Observation {
                effect_busy: true,
                ..o
            },
            Observation {
                enabled: false,
                ..o
            },
            Observation {
                unobstructed: false,
                ..o
            },
        ] {
            assert!(!s.accepts(&i, &blocked, 1));
        }
    }
    #[test]
    fn priority_stable() {
        let mut w = fixture();
        let s = Seat::default();
        let first = s.choose(&w, 1).unwrap();
        w.reverse();
        assert_eq!(s.choose(&w, 1), Some(first));
        for (_, o) in &mut w {
            o.unobstructed = false
        }
        assert_eq!(s.choose(&w, 1), None);
    }
}
