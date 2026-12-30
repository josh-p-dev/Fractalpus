#![cfg(all(windows, feature = "windows_live"))]

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{mpsc, Arc, Mutex, OnceLock};
use std::thread::{self, JoinHandle};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use windows::Win32::Foundation::{HINSTANCE, LPARAM, LRESULT, WPARAM};
use windows::Win32::System::LibraryLoader::GetModuleHandleW;
use windows::Win32::System::Threading::GetCurrentThreadId;
use windows::Win32::UI::Input::KeyboardAndMouse::{GetLastInputInfo, LASTINPUTINFO};
use windows::Win32::UI::WindowsAndMessaging::{
    CallNextHookEx, GetMessageW, PeekMessageW, PostThreadMessageW, SetWindowsHookExW,
    UnhookWindowsHookEx, HHOOK, KBDLLHOOKSTRUCT, MSG, MSLLHOOKSTRUCT, PM_NOREMOVE, WH_KEYBOARD_LL,
    WH_MOUSE_LL, WM_QUIT,
};

use crate::platform::human_interrupt::{
    HumanInterruptSource, RawInterruptSample, TakeoverCertainty, GHOST_HANDS_AGENT_EXTRA_INFO,
};

const LLMHF_INJECTED: u32 = 0x0000_0001;
const LLMHF_LOWER_IL_INJECTED: u32 = 0x0000_0002;
const LLKHF_INJECTED: u32 = 0x0000_0010;
const LLKHF_LOWER_IL_INJECTED: u32 = 0x0000_0002;

static MONOTONIC_ORIGIN: OnceLock<Instant> = OnceLock::new();
static GLOBAL_HW_EVENT_COUNT: AtomicU64 = AtomicU64::new(0);
static GLOBAL_LAST_PREEMPT_NS: AtomicU64 = AtomicU64::new(0);
static GLOBAL_PREEMPT_EPOCH: AtomicU64 = AtomicU64::new(0);

#[inline]
fn monotonic_now_ns() -> u64 {
    MONOTONIC_ORIGIN
        .get_or_init(Instant::now)
        .elapsed()
        .as_nanos() as u64
}

#[inline]
fn record_hardware_preemption_hot_path() {
    let now_ns = monotonic_now_ns();
    GLOBAL_LAST_PREEMPT_NS.store(now_ns, Ordering::Release);
    GLOBAL_HW_EVENT_COUNT.fetch_add(1, Ordering::Release);
    GLOBAL_PREEMPT_EPOCH.fetch_add(1, Ordering::Release);
}

unsafe extern "system" fn mouse_ll_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code >= 0 && lparam.0 != 0 {
        let info = &*(lparam.0 as *const MSLLHOOKSTRUCT);
        if WinHumanInterruptSource::filter_decision_mouse(info.flags, info.dwExtraInfo) {
            record_hardware_preemption_hot_path();
        }
    }
    CallNextHookEx(HHOOK::default(), code, wparam, lparam)
}

unsafe extern "system" fn keyboard_ll_proc(code: i32, wparam: WPARAM, lparam: LPARAM) -> LRESULT {
    if code >= 0 && lparam.0 != 0 {
        let info = &*(lparam.0 as *const KBDLLHOOKSTRUCT);
        if WinHumanInterruptSource::filter_decision_keyboard(info.flags.0, info.dwExtraInfo) {
            record_hardware_preemption_hot_path();
        }
    }
    CallNextHookEx(HHOOK::default(), code, wparam, lparam)
}

#[derive(Debug)]
struct HookHandle {
    active: Arc<AtomicBool>,
    thread_id: Arc<AtomicU32>,
    join: Mutex<Option<JoinHandle<()>>>,
}

impl HookHandle {
    fn spawn() -> Self {
        let active = Arc::new(AtomicBool::new(false));
        let thread_id = Arc::new(AtomicU32::new(0));
        let active_bg = Arc::clone(&active);
        let thread_id_bg = Arc::clone(&thread_id);
        let (ready_tx, ready_rx) = mpsc::sync_channel::<bool>(1);

        let join = thread::Builder::new()
            .name("ghost-hands-ll-hook".to_string())
            .spawn(move || unsafe {
                let tid = GetCurrentThreadId();
                thread_id_bg.store(tid, Ordering::Release);

                let hinstance = GetModuleHandleW(None)
                    .map(|m| HINSTANCE(m.0))
                    .unwrap_or_default();

                let mouse_hook = SetWindowsHookExW(WH_MOUSE_LL, Some(mouse_ll_proc), hinstance, 0);
                let kbd_hook =
                    SetWindowsHookExW(WH_KEYBOARD_LL, Some(keyboard_ll_proc), hinstance, 0);

                match (mouse_hook, kbd_hook) {
                    (Ok(mh), Ok(kh)) => {
                        let mut msg = MSG::default();
                        // Force Win32 message queue creation before signaling ready so
                        // PostThreadMessageW(tid, WM_QUIT, ...) in Drop can never be lost.
                        let _ = PeekMessageW(&mut msg, None, 0, 0, PM_NOREMOVE);
                        active_bg.store(true, Ordering::Release);
                        let _ = ready_tx.send(true);

                        while GetMessageW(&mut msg, None, 0, 0).as_bool() {
                            // Low-level hooks execute directly inside GetMessageW dispatch.
                        }

                        active_bg.store(false, Ordering::Release);
                        let _ = UnhookWindowsHookEx(kh);
                        let _ = UnhookWindowsHookEx(mh);
                    }
                    (mouse_res, kbd_res) => {
                        if let Ok(mh) = mouse_res {
                            let _ = UnhookWindowsHookEx(mh);
                        }
                        if let Ok(kh) = kbd_res {
                            let _ = UnhookWindowsHookEx(kh);
                        }
                        active_bg.store(false, Ordering::Release);
                        let _ = ready_tx.send(false);
                    }
                }
            })
            .ok();

        if join.is_some() {
            let _ = ready_rx.recv();
        }

        Self {
            active,
            thread_id,
            join: Mutex::new(join),
        }
    }

    fn is_active(&self) -> bool {
        self.active.load(Ordering::Acquire)
    }
}

impl Drop for HookHandle {
    fn drop(&mut self) {
        let tid = self.thread_id.load(Ordering::Acquire);
        if tid != 0 {
            unsafe {
                let _ = PostThreadMessageW(tid, WM_QUIT, WPARAM(0), LPARAM(0));
            }
        }
        if let Ok(mut guard) = self.join.lock() {
            if let Some(handle) = guard.take() {
                let _ = handle.join();
            }
        }
    }
}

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
    last_preempt_ns: Arc<AtomicU64>,
    baseline_epoch: Arc<AtomicU64>,
    baseline_hw_count: Arc<AtomicU64>,
    last_known_tick: Option<u32>,
    hook_handle: Option<Arc<HookHandle>>,
}

impl WinHumanInterruptSource {
    pub fn new(config: WinInterruptConfig) -> Self {
        let _ = MONOTONIC_ORIGIN.get_or_init(Instant::now);
        let hook_handle = if config.monitor_last_input {
            Some(Arc::new(HookHandle::spawn()))
        } else {
            None
        };
        let last_known_tick = if config.monitor_last_input {
            Self::current_last_input_tick()
        } else {
            None
        };
        let baseline_epoch = GLOBAL_PREEMPT_EPOCH.load(Ordering::Acquire);
        let baseline_hw_count = GLOBAL_HW_EVENT_COUNT.load(Ordering::Acquire);
        Self {
            config,
            kill_switch: Arc::new(AtomicBool::new(false)),
            human_preempted: Arc::new(AtomicBool::new(false)),
            last_preempt_ns: Arc::new(AtomicU64::new(0)),
            baseline_epoch: Arc::new(AtomicU64::new(baseline_epoch)),
            baseline_hw_count: Arc::new(AtomicU64::new(baseline_hw_count)),
            last_known_tick,
            hook_handle,
        }
    }

    pub fn is_hook_active(&self) -> bool {
        self.hook_handle
            .as_ref()
            .map(|h| h.is_active())
            .unwrap_or(false)
    }

    pub fn filter_decision_mouse(flags: u32, extra_info: usize) -> bool {
        if (flags & (LLMHF_INJECTED | LLMHF_LOWER_IL_INJECTED)) != 0 {
            return false;
        }
        if extra_info == GHOST_HANDS_AGENT_EXTRA_INFO {
            return false;
        }
        true
    }

    pub fn filter_decision_keyboard(flags: u32, extra_info: usize) -> bool {
        if (flags & (LLKHF_INJECTED | LLKHF_LOWER_IL_INJECTED)) != 0 {
            return false;
        }
        if extra_info == GHOST_HANDS_AGENT_EXTRA_INFO {
            return false;
        }
        true
    }

    pub fn hardware_event_count(&self) -> u64 {
        GLOBAL_HW_EVENT_COUNT
            .load(Ordering::Acquire)
            .saturating_sub(self.baseline_hw_count.load(Ordering::Acquire))
    }

    pub fn last_preempt_latency_us(&self) -> Option<u64> {
        let local_ns = self.last_preempt_ns.load(Ordering::Acquire);
        let global_ns = if self.has_hook_preemption() {
            GLOBAL_LAST_PREEMPT_NS.load(Ordering::Acquire)
        } else {
            0
        };
        let last_ns = local_ns.max(global_ns);
        if last_ns == 0 {
            None
        } else {
            Some(monotonic_now_ns().saturating_sub(last_ns) / 1_000)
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
        self.last_preempt_ns
            .store(monotonic_now_ns(), Ordering::Release);
        self.human_preempted.store(true, Ordering::Release);
    }

    pub fn reset_human_preemption(&self) {
        self.human_preempted.store(false, Ordering::Release);
        self.last_preempt_ns.store(0, Ordering::Release);
        self.baseline_epoch
            .store(GLOBAL_PREEMPT_EPOCH.load(Ordering::Acquire), Ordering::Release);
        self.baseline_hw_count
            .store(GLOBAL_HW_EVENT_COUNT.load(Ordering::Acquire), Ordering::Release);
    }

    fn has_hook_preemption(&self) -> bool {
        self.hook_handle.is_some()
            && GLOBAL_PREEMPT_EPOCH.load(Ordering::Acquire)
                != self.baseline_epoch.load(Ordering::Acquire)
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

        if self.has_hook_preemption() {
            return Some(RawInterruptSample {
                device_tag_present: true,
                verified_hardware_path: true,
                takeover_detected: true,
                certainty: TakeoverCertainty::Confirmed,
                timestamp_us: Self::now_us(),
            });
        }

        if self.human_preempted.load(Ordering::Acquire) {
            return Some(RawInterruptSample {
                device_tag_present: false,
                verified_hardware_path: false,
                takeover_detected: true,
                certainty: TakeoverCertainty::Confirmed,
                timestamp_us: Self::now_us(),
            });
        }

        if self.config.monitor_last_input && !self.is_hook_active() {
            return Some(RawInterruptSample {
                device_tag_present: false,
                verified_hardware_path: false,
                takeover_detected: false,
                certainty: TakeoverCertainty::Missed,
                timestamp_us: Self::now_us(),
            });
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

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn filters_out_injected_and_agent_tagged_mouse_events() {
        assert!(!WinHumanInterruptSource::filter_decision_mouse(
            LLMHF_INJECTED,
            0
        ));
        assert!(!WinHumanInterruptSource::filter_decision_mouse(
            LLMHF_LOWER_IL_INJECTED,
            0
        ));
        assert!(!WinHumanInterruptSource::filter_decision_mouse(
            0,
            GHOST_HANDS_AGENT_EXTRA_INFO
        ));
        assert!(!WinHumanInterruptSource::filter_decision_mouse(
            LLMHF_INJECTED,
            GHOST_HANDS_AGENT_EXTRA_INFO
        ));
    }

    #[test]
    fn filters_out_injected_and_agent_tagged_keyboard_events() {
        assert!(!WinHumanInterruptSource::filter_decision_keyboard(
            LLKHF_INJECTED,
            0
        ));
        assert!(!WinHumanInterruptSource::filter_decision_keyboard(
            LLKHF_LOWER_IL_INJECTED,
            0
        ));
        assert!(!WinHumanInterruptSource::filter_decision_keyboard(
            0,
            GHOST_HANDS_AGENT_EXTRA_INFO
        ));
        assert!(!WinHumanInterruptSource::filter_decision_keyboard(
            LLKHF_INJECTED,
            GHOST_HANDS_AGENT_EXTRA_INFO
        ));
    }

    #[test]
    fn accepts_genuine_physical_hardware_events() {
        assert!(WinHumanInterruptSource::filter_decision_mouse(0, 0));
        assert!(WinHumanInterruptSource::filter_decision_keyboard(0, 0));
    }

    #[test]
    fn live_hook_installs_tears_down_and_propagates_sub_500us() {
        let mut source = WinHumanInterruptSource::new(WinInterruptConfig {
            monitor_last_input: true,
            ..Default::default()
        });
        assert!(
            source.is_hook_active(),
            "WH_MOUSE_LL and WH_KEYBOARD_LL hooks must be active"
        );
        source.reset_human_preemption();
        assert_eq!(source.last_preempt_latency_us(), None);
        assert!(source.poll_interrupt().is_none());

        source.trigger_human_preemption();
        let sample = source
            .poll_interrupt()
            .expect("preemption signal must fire immediately");
        assert!(sample.takeover_detected);
        assert_eq!(sample.certainty, TakeoverCertainty::Confirmed);
        let latency_us = source
            .last_preempt_latency_us()
            .expect("latency must be recorded");
        assert!(
            latency_us < 500,
            "expected preemption propagation < 500us, got {latency_us}us"
        );

        source.reset_human_preemption();
        assert!(source.poll_interrupt().is_none());
        drop(source);
    }
}
