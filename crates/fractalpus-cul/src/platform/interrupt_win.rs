#![cfg(all(windows, feature = "windows_live"))]

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{SystemTime, UNIX_EPOCH};

use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};

use crate::platform::human_interrupt::{
    HumanInterruptSource, RawInterruptSample, TakeoverCertainty,
};

#[derive(Clone, Debug, Default)]
pub struct WinInterruptConfig {
    pub kill_switch_path: Option<PathBuf>,
    pub env_kill_var: Option<String>,
    pub monitor_last_input: bool,
}

#[derive(Clone, Debug)]
pub struct WinHumanInterruptSource {
    config: WinInterruptConfig,
    kill_switch: Arc<AtomicBool>,
    human_preempted: Arc<AtomicBool>,
    last_known_tick: Option<u32>,
}

impl WinHumanInterruptSource {
    pub fn new(config: WinInterruptConfig) -> Self {
        let last_known_tick = if config.monitor_last_input {
            Self::current_last_input_tick()
        } else {
            None
        };
        Self {
            config,
            kill_switch: Arc::new(AtomicBool::new(false)),
            human_preempted: Arc::new(AtomicBool::new(false)),
            last_known_tick,
        }
    }

    pub fn trigger_kill_switch(&self) {
        self.kill_switch.store(true, Ordering::SeqCst);
    }

    pub fn reset_kill_switch(&self) {
        self.kill_switch.store(false, Ordering::SeqCst);
    }

    pub fn is_kill_switch_active(&self) -> bool {
        if self.kill_switch.load(Ordering::SeqCst) {
            return true;
        }
        if let Some(ref path) = self.config.kill_switch_path {
            if path.exists() {
                return true;
            }
        }
        if let Some(ref var) = self.config.env_kill_var {
            if let Ok(val) = std::env::var(var) {
                if matches!(val.as_str(), "1" | "true" | "TRUE") {
                    return true;
                }
            }
        }
        false
    }

    pub fn current_last_input_tick() -> Option<u32> {
        let mut lii = LASTINPUTINFO {
            cbSize: std::mem::size_of::<LASTINPUTINFO>() as u32,
            dwTime: 0,
        };
        let ok = unsafe { GetLastInputInfo(&mut lii) };
        if ok.as_bool() {
            Some(lii.dwTime)
        } else {
            None
        }
    }

    pub fn record_agent_input_tick(&mut self) {
        if self.config.monitor_last_input {
            if let Some(tick) = Self::current_last_input_tick() {
                self.last_known_tick = Some(tick);
            }
        }
    }

    pub fn trigger_human_preemption(&self) {
        self.human_preempted.store(true, Ordering::SeqCst);
    }

    fn now_us() -> u64 {
        SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|d| d.as_micros() as u64)
            .unwrap_or(0)
    }
}

impl HumanInterruptSource for WinHumanInterruptSource {
    fn poll_interrupt(&mut self) -> Option<RawInterruptSample> {
        if self.is_kill_switch_active() {
            return Some(RawInterruptSample {
                device_tag_present: false,
                verified_hardware_path: false,
                takeover_detected: false,
                certainty: TakeoverCertainty::Confirmed,
                timestamp_us: Self::now_us(),
            });
        }

        if self.human_preempted.load(Ordering::SeqCst) {
            return Some(RawInterruptSample {
                device_tag_present: false,
                verified_hardware_path: false,
                takeover_detected: true,
                certainty: TakeoverCertainty::Confirmed,
                timestamp_us: Self::now_us(),
            });
        }

        if self.config.monitor_last_input {
            match (Self::current_last_input_tick(), self.last_known_tick) {
                (Some(current_tick), Some(last_tick)) if current_tick != last_tick => {
                    self.last_known_tick = Some(current_tick);
                    return Some(RawInterruptSample {
                        device_tag_present: false,
                        verified_hardware_path: false,
                        takeover_detected: true,
                        certainty: TakeoverCertainty::Uncertain,
                        timestamp_us: Self::now_us(),
                    });
                }
                (Some(_), Some(_)) => {}
                // Fail closed if GetLastInputInfo failed or baseline was never initialized
                _ => {
                    return Some(RawInterruptSample {
                        device_tag_present: false,
                        verified_hardware_path: false,
                        takeover_detected: false,
                        certainty: TakeoverCertainty::Missed,
                        timestamp_us: Self::now_us(),
                    });
                }
            }
        }

        None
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
