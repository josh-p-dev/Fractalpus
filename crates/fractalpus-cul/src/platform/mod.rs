pub mod dxgi;
pub mod human_interrupt;
pub mod input_boundary;
pub mod topology;

use std::error::Error;
use std::fmt;

pub use dxgi::*;
pub use human_interrupt::{
    HumanInterruptSource, MockInterruptSource, RawInterruptSample, TakeoverCertainty,
};
pub use input_boundary::{InputBoundary, InputCommand, ModifierState, OwnedWindowInputAdapter};
pub use topology::*;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum PlatformError {
    BackendUnavailable(&'static str),
    PermissionDenied(&'static str),
    OutOfSurfaceBounds { x: i32, y: i32 },
    InterMonitorGap { x: i32, y: i32 },
    MonitorNotActive { monitor_id: String },
    UnknownSurface(String),
    RecycledHandle { expected: u64, actual: u64 },
    StaleFocus,
    UnexpectedModifiers,
    ObscuredTarget,
    InvalidDpi(u32),
    DisplayGrantForbidden,
}

impl fmt::Display for PlatformError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PlatformError::BackendUnavailable(msg) => write!(f, "backend unavailable: {}", msg),
            PlatformError::PermissionDenied(msg) => write!(f, "permission denied: {}", msg),
            PlatformError::OutOfSurfaceBounds { x, y } => {
                write!(f, "out of surface bounds: ({}, {})", x, y)
            }
            PlatformError::InterMonitorGap { x, y } => {
                write!(f, "inter-monitor gap: ({}, {})", x, y)
            }
            PlatformError::MonitorNotActive { monitor_id } => {
                write!(f, "monitor not active: {}", monitor_id)
            }
            PlatformError::UnknownSurface(id) => write!(f, "unknown surface: {}", id),
            PlatformError::RecycledHandle { expected, actual } => {
                write!(
                    f,
                    "recycled handle: expected incarnation {}, got {}",
                    expected, actual
                )
            }
            PlatformError::StaleFocus => write!(f, "stale focus"),
            PlatformError::UnexpectedModifiers => write!(f, "unexpected modifiers"),
            PlatformError::ObscuredTarget => write!(f, "obscured target"),
            PlatformError::InvalidDpi(dpi) => write!(f, "invalid dpi: {}", dpi),
            PlatformError::DisplayGrantForbidden => write!(f, "display grant forbidden"),
        }
    }
}

impl Error for PlatformError {}
