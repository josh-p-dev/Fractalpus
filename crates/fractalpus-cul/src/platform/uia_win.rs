//! Live Windows UI Automation COM backend (`IUIAutomation`).
//!
//! Provides RAII COM initialization (`ComGuard`), non-activating element lookup
//! helpers (`element_from_hwnd`, `find_by_automation_id`, `find_by_name`,
//! `find_by_runtime_id`), and cursor-free pattern execution (`Invoke`, `Value`,
//! `Toggle`).

#![cfg(all(windows, feature = "windows_live"))]

use std::ffi::c_void;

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
use crate::world_state::{ActionChannelKind, DispatchError};

#[link(name = "oleaut32")]
extern "system" {
    fn SafeArrayGetLBound(psa: *mut SAFEARRAY, n_dim: u32, pl_lbound: *mut i32) -> i32;
    fn SafeArrayGetUBound(psa: *mut SAFEARRAY, n_dim: u32, pl_ubound: *mut i32) -> i32;
    fn SafeArrayAccessData(psa: *mut SAFEARRAY, ppv_data: *mut *mut c_void) -> i32;
    fn SafeArrayUnaccessData(psa: *mut SAFEARRAY) -> i32;
    fn SafeArrayDestroy(psa: *mut SAFEARRAY) -> i32;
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
