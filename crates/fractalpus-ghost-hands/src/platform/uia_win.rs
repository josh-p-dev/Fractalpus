//! Live Windows UI Automation COM backend (`IUIAutomation`).
//!
//! Provides RAII COM initialization (`ComGuard`), non-activating element lookup
//! helpers (`element_from_hwnd`, `find_by_automation_id`, `find_by_name`,
//! `find_by_runtime_id`), and cursor-free pattern execution (`Invoke`, `Value`,
//! `Toggle`).

#![cfg(all(windows, feature = "windows_live"))]

use std::cell::RefCell;
use std::collections::VecDeque;
use std::ffi::c_void;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{mpsc, Mutex, OnceLock};
use std::time::Duration;

use windows::core::{BSTR, HRESULT, VARIANT};
use windows::Win32::Foundation::{HWND, RPC_E_CHANGED_MODE, S_FALSE, S_OK};
use windows::Win32::System::Com::{
    CoCreateInstance, CoInitializeEx, CoUninitialize, CLSCTX_INPROC_SERVER, COINIT_MULTITHREADED,
    SAFEARRAY,
};
use windows::Win32::UI::Accessibility::{
    CUIAutomation, IUIAutomation, IUIAutomationElement, IUIAutomationInvokePattern,
    IUIAutomationTogglePattern, IUIAutomationValuePattern, TreeScope_Descendants,
    UIA_AutomationIdPropertyId, UIA_InvokePatternId, UIA_NamePropertyId, UIA_TogglePatternId,
    UIA_ValuePatternId,
};

use crate::platform::uia_channel::{EncodedUiaCommand, UiaPatternKind};
use crate::platform::PlatformError;
use crate::world_state::{ActionChannelKind, DispatchError, UiaElementSummary};

#[link(name = "oleaut32")]
extern "system" {
    fn SafeArrayGetLBound(psa: *mut SAFEARRAY, n_dim: u32, pl_lbound: *mut i32) -> i32;
    fn SafeArrayGetUBound(psa: *mut SAFEARRAY, n_dim: u32, pl_ubound: *mut i32) -> i32;
    fn SafeArrayAccessData(psa: *mut SAFEARRAY, ppv_data: *mut *mut c_void) -> i32;
    fn SafeArrayUnaccessData(psa: *mut SAFEARRAY) -> i32;
    fn SafeArrayDestroy(psa: *mut SAFEARRAY) -> i32;
}

pub const UIA_PROBE_TIMEOUT_MS: u64 = 1_500;

type UiaJob = Box<dyn FnOnce() + Send + 'static>;

static UIA_WORKER: OnceLock<Mutex<Option<(u64, mpsc::Sender<UiaJob>)>>> = OnceLock::new();
static UIA_WORKER_GEN: AtomicU64 = AtomicU64::new(1);

thread_local! {
    static PERSISTENT_UIA: RefCell<Option<WinUiaBackend>> = const { RefCell::new(None) };
}

fn spawn_uia_worker() -> (u64, mpsc::Sender<UiaJob>) {
    let gen = UIA_WORKER_GEN.fetch_add(1, Ordering::Relaxed);
    let (tx, rx) = mpsc::channel::<UiaJob>();
    let worker_fn = move || {
        let _com = ComGuard::init().ok();
        while let Ok(job) = rx.recv() {
            job();
        }
        PERSISTENT_UIA.with(|slot| {
            let _ = slot.borrow_mut().take();
        });
    };
    let _ = std::thread::Builder::new()
        .name("ghost-hands-uia-worker".to_string())
        .spawn(worker_fn);
    (gen, tx)
}

fn uia_worker_sender() -> (u64, mpsc::Sender<UiaJob>) {
    let cell = UIA_WORKER.get_or_init(|| Mutex::new(None));
    let mut guard = cell.lock().unwrap_or_else(|p| p.into_inner());
    if let Some((gen, ref tx)) = *guard {
        return (gen, tx.clone());
    }
    let worker = spawn_uia_worker();
    *guard = Some((worker.0, worker.1.clone()));
    worker
}

fn replace_uia_worker(failed_gen: u64) {
    let cell = UIA_WORKER.get_or_init(|| Mutex::new(None));
    let mut guard = cell.lock().unwrap_or_else(|p| p.into_inner());
    let should_replace = match *guard {
        Some((gen, _)) => gen == failed_gen,
        None => true,
    };
    if should_replace {
        *guard = Some(spawn_uia_worker());
    }
}

/// Run a closure against a thread-local persistent [`WinUiaBackend`] instance,
/// initializing COM and `IUIAutomation` at most once per worker thread.
pub fn with_persistent_uia<T, F>(f: F) -> Result<T, PlatformError>
where
    F: FnOnce(&WinUiaBackend) -> Result<T, PlatformError>,
{
    PERSISTENT_UIA.with(|slot| {
        let mut borrow = slot.borrow_mut();
        if borrow.is_none() {
            *borrow = Some(WinUiaBackend::new()?);
        }
        let backend = borrow
            .as_ref()
            .ok_or(PlatformError::BackendUnavailable("uia_com_unavailable"))?;
        f(backend)
    })
}

/// Run a UIA operation on a persistent COM/UIA worker thread with a bounded
/// timeout so a hung COM call never blocks the caller indefinitely. On timeout
/// or worker disconnect, the worker is replaced so subsequent calls never wedge.
pub fn run_uia_op_bounded<T, F>(timeout_ms: u64, op: F) -> Result<T, PlatformError>
where
    T: Send + 'static,
    F: FnOnce() -> Result<T, PlatformError> + Send + 'static,
{
    let (res_tx, res_rx) = mpsc::channel();
    let job: UiaJob = Box::new(move || {
        let _ = res_tx.send(op());
    });
    let (gen, tx) = uia_worker_sender();
    if let Err(mpsc::SendError(job)) = tx.send(job) {
        replace_uia_worker(gen);
        let (retry_gen, retry_tx) = uia_worker_sender();
        if retry_tx.send(job).is_err() {
            replace_uia_worker(retry_gen);
            return Err(PlatformError::BackendUnavailable("uia_worker_disconnected"));
        }
    }
    match res_rx.recv_timeout(Duration::from_millis(timeout_ms.max(1))) {
        Ok(res) => res,
        Err(mpsc::RecvTimeoutError::Timeout) => {
            replace_uia_worker(gen);
            Err(PlatformError::BackendUnavailable("uia_timeout"))
        }
        Err(mpsc::RecvTimeoutError::Disconnected) => {
            replace_uia_worker(gen);
            Err(PlatformError::BackendUnavailable("uia_worker_disconnected"))
        }
    }
}

/// RAII guard for COM apartment initialization on the current thread.
///
/// Calls `CoUninitialize` on drop only if `CoInitializeEx` returned `S_OK` or
/// `S_FALSE`. Properly handles `RPC_E_CHANGED_MODE` (already initialized on a
/// different apartment) without double-uninitializing.
pub struct ComGuard {
    should_uninitialize: bool,
}

impl ComGuard {
    pub fn init() -> Result<Self, PlatformError> {
        let hr: HRESULT = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
        if hr == S_OK || hr == S_FALSE {
            Ok(Self {
                should_uninitialize: true,
            })
        } else if hr == RPC_E_CHANGED_MODE {
            Ok(Self {
                should_uninitialize: false,
            })
        } else {
            Err(PlatformError::BackendUnavailable("com_init_failed"))
        }
    }
}

impl Drop for ComGuard {
    fn drop(&mut self) {
        if self.should_uninitialize {
            unsafe {
                CoUninitialize();
            }
        }
    }
}

/// Read-only, non-activating probe checking whether COM UI Automation is
/// instantiable on the current thread.
pub fn is_com_uia_available() -> bool {
    let Ok(_com) = ComGuard::init() else {
        return false;
    };
    let automation: windows::core::Result<IUIAutomation> =
        unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) };
    automation.is_ok()
}

/// Live Windows COM `IUIAutomation` backend.
///
/// Field declaration order ensures `automation` is released before `_com`
/// invokes `CoUninitialize` on drop.
pub struct WinUiaBackend {
    automation: IUIAutomation,
    _com: ComGuard,
}

impl WinUiaBackend {
    /// Initialize COM (if needed) and create a `CUIAutomation` instance.
    pub fn new() -> Result<Self, PlatformError> {
        let com = ComGuard::init()?;
        let automation: IUIAutomation =
            unsafe { CoCreateInstance(&CUIAutomation, None, CLSCTX_INPROC_SERVER) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_com_unavailable"))?;
        Ok(Self {
            automation,
            _com: com,
        })
    }

    /// Resolve a UIA element directly from an HWND.
    pub fn element_from_hwnd(&self, hwnd: isize) -> Result<IUIAutomationElement, PlatformError> {
        if hwnd == 0 {
            return Err(PlatformError::UnknownSurface(format!("{hwnd:#x}")));
        }
        unsafe { self.automation.ElementFromHandle(HWND(hwnd as *mut c_void)) }
            .map_err(|_| PlatformError::UnknownSurface(format!("{hwnd:#x}")))
    }

    /// Find the first descendant element under `root_hwnd` matching `automation_id`.
    pub fn find_by_automation_id(
        &self,
        root_hwnd: isize,
        automation_id: &str,
    ) -> Result<IUIAutomationElement, PlatformError> {
        let root = self.element_from_hwnd(root_hwnd)?;
        let value = VARIANT::from(BSTR::from(automation_id));
        let cond = unsafe {
            self.automation
                .CreatePropertyCondition(UIA_AutomationIdPropertyId, &value)
        }
        .map_err(|_| PlatformError::BackendUnavailable("uia_condition_failed"))?;
        unsafe { root.FindFirst(TreeScope_Descendants, &cond) }
            .map_err(|_| PlatformError::UnknownSurface(format!("automation_id:{automation_id}")))
    }

    /// Find the first descendant element under `root_hwnd` matching `name`.
    pub fn find_by_name(
        &self,
        root_hwnd: isize,
        name: &str,
    ) -> Result<IUIAutomationElement, PlatformError> {
        let root = self.element_from_hwnd(root_hwnd)?;
        let value = VARIANT::from(BSTR::from(name));
        let cond = unsafe {
            self.automation
                .CreatePropertyCondition(UIA_NamePropertyId, &value)
        }
        .map_err(|_| PlatformError::BackendUnavailable("uia_condition_failed"))?;
        unsafe { root.FindFirst(TreeScope_Descendants, &cond) }
            .map_err(|_| PlatformError::UnknownSurface(format!("name:{name}")))
    }

    /// Find the first element under `root_hwnd` (including root) matching `runtime_id`.
    pub fn find_by_runtime_id(
        &self,
        root_hwnd: isize,
        runtime_id: &[i32],
    ) -> Result<IUIAutomationElement, PlatformError> {
        if runtime_id.is_empty() {
            return Err(PlatformError::UnknownSurface("runtime_id:empty".to_string()));
        }
        let root = self.element_from_hwnd(root_hwnd)?;
        if read_runtime_id(&root).as_deref() == Some(runtime_id) {
            return Ok(root);
        }
        let cond = unsafe { self.automation.CreateTrueCondition() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_condition_failed"))?;
        let elements = unsafe { root.FindAll(TreeScope_Descendants, &cond) }
            .map_err(|_| PlatformError::BackendUnavailable("uia_find_all_failed"))?;
        let count = unsafe { elements.Length() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_array_length_failed"))?;
        for idx in 0..count {
            let elem = unsafe { elements.GetElement(idx) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_get_element_failed"))?;
            if read_runtime_id(&elem).as_deref() == Some(runtime_id) {
                return Ok(elem);
            }
        }
        Err(PlatformError::UnknownSurface(format!(
            "runtime_id:{runtime_id:?}"
        )))
    }

    /// Execute `IUIAutomationInvokePattern::Invoke` on `hwnd` without moving the cursor.
    pub fn invoke_hwnd(&self, hwnd: isize) -> Result<(), PlatformError> {
        let elem = self.element_from_hwnd(hwnd)?;
        let pattern: IUIAutomationInvokePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_InvokePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_invoke_pattern_unavailable"))?;
        unsafe { pattern.Invoke() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_invoke_failed"))
    }

    /// Execute `IUIAutomationValuePattern::SetValue` on `hwnd` without moving the cursor.
    pub fn set_value_hwnd(&self, hwnd: isize, value: &str) -> Result<(), PlatformError> {
        let elem = self.element_from_hwnd(hwnd)?;
        let pattern: IUIAutomationValuePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_ValuePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_value_pattern_unavailable"))?;
        let bstr = BSTR::from(value);
        unsafe { pattern.SetValue(&bstr) }
            .map_err(|_| PlatformError::BackendUnavailable("uia_set_value_failed"))
    }

    /// Execute `IUIAutomationTogglePattern::Toggle` on `hwnd` without moving the cursor.
    pub fn toggle_hwnd(&self, hwnd: isize) -> Result<(), PlatformError> {
        let elem = self.element_from_hwnd(hwnd)?;
        let pattern: IUIAutomationTogglePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_TogglePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_toggle_pattern_unavailable"))?;
        unsafe { pattern.Toggle() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_toggle_failed"))
    }

    /// Resolve a target element under `hwnd` by `automation_id`, then `name`,
    /// falling back to the root HWND element when neither is provided.
    pub fn resolve_target_element(
        &self,
        hwnd: isize,
        automation_id: Option<&str>,
        name: Option<&str>,
    ) -> Result<IUIAutomationElement, PlatformError> {
        if let Some(id) = automation_id.filter(|s| !s.trim().is_empty()) {
            self.find_by_automation_id(hwnd, id)
        } else if let Some(n) = name.filter(|s| !s.trim().is_empty()) {
            self.find_by_name(hwnd, n)
        } else {
            self.element_from_hwnd(hwnd)
        }
    }

    /// Execute `IUIAutomationInvokePattern::Invoke` on a resolved target element.
    pub fn invoke_target(
        &self,
        hwnd: isize,
        automation_id: Option<&str>,
        name: Option<&str>,
    ) -> Result<(), PlatformError> {
        let elem = self.resolve_target_element(hwnd, automation_id, name)?;
        let pattern: IUIAutomationInvokePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_InvokePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_invoke_pattern_unavailable"))?;
        unsafe { pattern.Invoke() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_invoke_failed"))
    }

    /// Execute `IUIAutomationValuePattern::SetValue` on a resolved target element.
    pub fn set_value_target(
        &self,
        hwnd: isize,
        value: &str,
        automation_id: Option<&str>,
        name: Option<&str>,
    ) -> Result<(), PlatformError> {
        let elem = self.resolve_target_element(hwnd, automation_id, name)?;
        let pattern: IUIAutomationValuePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_ValuePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_value_pattern_unavailable"))?;
        let bstr = BSTR::from(value);
        unsafe { pattern.SetValue(&bstr) }
            .map_err(|_| PlatformError::BackendUnavailable("uia_set_value_failed"))
    }

    /// Execute `IUIAutomationTogglePattern::Toggle` on a resolved target element.
    pub fn toggle_target(
        &self,
        hwnd: isize,
        automation_id: Option<&str>,
        name: Option<&str>,
    ) -> Result<(), PlatformError> {
        let elem = self.resolve_target_element(hwnd, automation_id, name)?;
        let pattern: IUIAutomationTogglePattern =
            unsafe { elem.GetCurrentPatternAs(UIA_TogglePatternId) }
                .map_err(|_| PlatformError::BackendUnavailable("uia_toggle_pattern_unavailable"))?;
        unsafe { pattern.Toggle() }
            .map_err(|_| PlatformError::BackendUnavailable("uia_toggle_failed"))
    }

    /// Summarize the UIA tree rooted at `root_hwnd` up to `max_elements` entries
    /// without activating or focusing any window.
    ///
    /// Traverses descendants in BFS order using `ControlViewWalker`, falling back
    /// to `CreateTrueCondition` + `FindAll(TreeScope_Descendants, ...)` if the
    /// walker yields no children.
    pub fn summarize_window_tree(
        &self,
        root_hwnd: isize,
        max_elements: usize,
    ) -> Result<Vec<UiaElementSummary>, PlatformError> {
        if max_elements == 0 {
            return Ok(Vec::new());
        }
        let root = self.element_from_hwnd(root_hwnd)?;
        let mut results = Vec::with_capacity(max_elements.min(64));
        results.push(summarize_element(&root));
        if results.len() >= max_elements {
            return Ok(results);
        }

        let mut walked_any_child = false;
        if let Ok(walker) = unsafe { self.automation.ControlViewWalker() } {
            let mut queue = VecDeque::new();
            queue.push_back(root.clone());
            while results.len() < max_elements {
                let Some(node) = queue.pop_front() else {
                    break;
                };
                let Ok(mut child) = (unsafe { walker.GetFirstChildElement(&node) }) else {
                    continue;
                };
                loop {
                    if results.len() >= max_elements {
                        break;
                    }
                    walked_any_child = true;
                    results.push(summarize_element(&child));
                    queue.push_back(child.clone());
                    child = match unsafe { walker.GetNextSiblingElement(&child) } {
                        Ok(next) => next,
                        Err(_) => break,
                    };
                }
            }
        }

        if !walked_any_child && results.len() < max_elements {
            if let Ok(cond) = unsafe { self.automation.CreateTrueCondition() } {
                if let Ok(elements) = unsafe { root.FindAll(TreeScope_Descendants, &cond) } {
                    if let Ok(count) = unsafe { elements.Length() } {
                        for idx in 0..count {
                            if results.len() >= max_elements {
                                break;
                            }
                            if let Ok(elem) = unsafe { elements.GetElement(idx) } {
                                results.push(summarize_element(&elem));
                            }
                        }
                    }
                }
            }
        }

        Ok(results)
    }

    /// Dispatch a high-level [`EncodedUiaCommand`], resolving `cmd.element_id` as an HWND.
    pub fn execute_command(&self, cmd: &EncodedUiaCommand) -> Result<(), DispatchError> {
        if cmd.element_id == 0 {
            return Err(DispatchError::ExecutionFailed(
                "uia command has zero element_id/hwnd".to_string(),
            ));
        }
        let hwnd = cmd.element_id as usize as isize;
        let res = match cmd.pattern {
            UiaPatternKind::Invoke => self.invoke_hwnd(hwnd),
            UiaPatternKind::Value => {
                let value = cmd.value.as_deref().ok_or_else(|| {
                    DispatchError::ExecutionFailed(
                        "uia value pattern missing value payload".to_string(),
                    )
                })?;
                self.set_value_hwnd(hwnd, value)
            }
            UiaPatternKind::Toggle => self.toggle_hwnd(hwnd),
        };
        res.map_err(|e| match e {
            PlatformError::BackendUnavailable("com_init_failed")
            | PlatformError::BackendUnavailable("uia_com_unavailable") => {
                DispatchError::ChannelUnavailable(ActionChannelKind::SemanticUia)
            }
            other => DispatchError::ExecutionFailed(other.to_string()),
        })
    }
}

fn summarize_element(elem: &IUIAutomationElement) -> UiaElementSummary {
    let name = unsafe { elem.CurrentName() }
        .map(|s| s.to_string())
        .unwrap_or_default();
    let automation_id = unsafe { elem.CurrentAutomationId() }
        .map(|s| s.to_string())
        .unwrap_or_default();
    let control_type = unsafe { elem.CurrentControlType() }
        .map(|ct| control_type_name(ct.0))
        .unwrap_or_else(|_| "ControlType(unknown)".to_string());
    let hwnd = unsafe { elem.CurrentNativeWindowHandle() }
        .map(|h| h.0 as usize as u64)
        .unwrap_or(0);
    UiaElementSummary {
        name,
        automation_id,
        control_type,
        hwnd,
    }
}

fn control_type_name(id: i32) -> String {
    match id {
        50000 => "Button".to_string(),
        50001 => "Calendar".to_string(),
        50002 => "CheckBox".to_string(),
        50003 => "ComboBox".to_string(),
        50004 => "Edit".to_string(),
        50005 => "Hyperlink".to_string(),
        50006 => "Image".to_string(),
        50007 => "ListItem".to_string(),
        50008 => "List".to_string(),
        50009 => "Menu".to_string(),
        50010 => "MenuBar".to_string(),
        50011 => "MenuItem".to_string(),
        50012 => "ProgressBar".to_string(),
        50013 => "RadioButton".to_string(),
        50014 => "ScrollBar".to_string(),
        50015 => "Slider".to_string(),
        50016 => "Spinner".to_string(),
        50017 => "StatusBar".to_string(),
        50018 => "Tab".to_string(),
        50019 => "TabItem".to_string(),
        50020 => "Text".to_string(),
        50021 => "ToolBar".to_string(),
        50022 => "ToolTip".to_string(),
        50023 => "Tree".to_string(),
        50024 => "TreeItem".to_string(),
        50025 => "Custom".to_string(),
        50026 => "Group".to_string(),
        50027 => "Thumb".to_string(),
        50028 => "DataGrid".to_string(),
        50029 => "DataItem".to_string(),
        50030 => "Document".to_string(),
        50031 => "SplitButton".to_string(),
        50032 => "Window".to_string(),
        50033 => "Pane".to_string(),
        50034 => "Header".to_string(),
        50035 => "HeaderItem".to_string(),
        50036 => "Table".to_string(),
        50037 => "TitleBar".to_string(),
        50038 => "Separator".to_string(),
        other => format!("ControlType({other})"),
    }
}

fn read_runtime_id(elem: &IUIAutomationElement) -> Option<Vec<i32>> {
    let psa = unsafe { elem.GetRuntimeId() }.ok()?;
    if psa.is_null() {
        return None;
    }
    let result = unsafe {
        let mut lbound = 0i32;
        let mut ubound = -1i32;
        let mut out = None;
        if SafeArrayGetLBound(psa, 1, &mut lbound) == 0
            && SafeArrayGetUBound(psa, 1, &mut ubound) == 0
            && ubound >= lbound
        {
            let len = (ubound - lbound + 1) as usize;
            let mut data_ptr: *mut c_void = std::ptr::null_mut();
            if SafeArrayAccessData(psa, &mut data_ptr) == 0 && !data_ptr.is_null() {
                let slice = std::slice::from_raw_parts(data_ptr as *const i32, len);
                out = Some(slice.to_vec());
                let _ = SafeArrayUnaccessData(psa);
            }
        }
        let _ = SafeArrayDestroy(psa);
        out
    };
    result
}

#[cfg(test)]
mod tests {
    use super::run_uia_op_bounded;
    use crate::platform::PlatformError;
    use std::time::Duration;

    #[test]
    fn bounded_op_returns_ok_before_timeout() {
        let res = run_uia_op_bounded(500, || Ok(42usize));
        assert_eq!(res, Ok(42usize));
    }

    #[test]
    fn bounded_op_returns_timeout_when_worker_sleeps_past_deadline() {
        let res: Result<(), PlatformError> = run_uia_op_bounded(20, || {
            let lock = std::sync::Mutex::new(false);
            let cvar = std::sync::Condvar::new();
            let guard = lock.lock().unwrap();
            let _ = cvar.wait_timeout(guard, Duration::from_millis(200));
            Ok(())
        });
        assert_eq!(res, Err(PlatformError::BackendUnavailable("uia_timeout")));
    }
}
