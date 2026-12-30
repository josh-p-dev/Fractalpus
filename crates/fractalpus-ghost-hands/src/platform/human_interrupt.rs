use std::collections::VecDeque;

/// Magic `dwExtraInfo` tag stamped onto Ghost Hands `SendInput` events so
/// low-level input hooks can deterministically distinguish agent-injected input
/// from physical human hardware input with zero false triggers.
pub const GHOST_HANDS_AGENT_EXTRA_INFO: usize = 0x4748_0001;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum TakeoverCertainty {
    Confirmed,
    Uncertain,
    Missed,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct RawInterruptSample {
    pub device_tag_present: bool,
    pub verified_hardware_path: bool,
    pub takeover_detected: bool,
    pub certainty: TakeoverCertainty,
    pub timestamp_us: u64,
}

pub trait HumanInterruptSource {
    fn poll_interrupt(&mut self) -> Option<RawInterruptSample>;
    fn should_revoke_generation(&self, sample: &RawInterruptSample) -> bool;
}

#[derive(Clone, Debug, Default)]
pub struct MockInterruptSource {
    queue: VecDeque<RawInterruptSample>,
    missed_count: u64,
    uncertain_count: u64,
}

impl MockInterruptSource {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn push_sample(&mut self, sample: RawInterruptSample) {
        match sample.certainty {
            TakeoverCertainty::Missed => self.missed_count += 1,
            TakeoverCertainty::Uncertain => self.uncertain_count += 1,
            TakeoverCertainty::Confirmed => {}
        }
        self.queue.push_back(sample);
    }

    pub fn classify_provenance(
        device_tag_present: bool,
        verified_hardware_path: bool,
        takeover_detected: bool,
    ) -> TakeoverCertainty {
        if verified_hardware_path && takeover_detected {
            TakeoverCertainty::Confirmed
        } else if device_tag_present && !verified_hardware_path {
            TakeoverCertainty::Uncertain
        } else {
            TakeoverCertainty::Missed
        }
    }

    pub fn missed_count(&self) -> u64 {
        self.missed_count
    }

    pub fn uncertain_count(&self) -> u64 {
        self.uncertain_count
    }
}

impl HumanInterruptSource for MockInterruptSource {
    fn poll_interrupt(&mut self) -> Option<RawInterruptSample> {
        self.queue.pop_front()
    }

    fn should_revoke_generation(&self, sample: &RawInterruptSample) -> bool {
        matches!(
            sample.certainty,
            TakeoverCertainty::Confirmed
                | TakeoverCertainty::Uncertain
                | TakeoverCertainty::Missed
        )
    }
}
