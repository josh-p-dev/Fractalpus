//! DXGI desktop duplication boundary (fail-closed stub).
//!
//! Window-level capture grants never broaden to full-display capture grants.

use crate::platform::PlatformError;

/// A single captured frame scoped to an allowed surface.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DxgiFrame {
    pub surface_id: String,
    pub width: u32,
    pub height: u32,
    pub seq: u64,
    pub window_incarnation: u64,
}

/// Read-only frame acquisition interface for DXGI duplication backends.
pub trait DxgiDuplicationSource {
    fn acquire_frame(&mut self, surface_id: &str) -> Result<DxgiFrame, PlatformError>;
    fn is_available(&self) -> bool;
}

/// Default fail-closed DXGI duplication source.
#[derive(Clone, Debug, Default)]
pub struct StubDxgiSource {
    available: bool,
    allow_display_grant: bool,
}

impl StubDxgiSource {
    /// Construct an unavailable, fail-closed DXGI source.
    pub fn new_unavailable() -> Self {
        Self {
            available: false,
            allow_display_grant: false,
        }
    }

    /// Reject any attempt to broaden a window grant into a full-display grant.
    pub fn try_grant_display(&self) -> Result<(), PlatformError> {
        let _ = self.allow_display_grant;
        Err(PlatformError::DisplayGrantForbidden)
    }
}

impl DxgiDuplicationSource for StubDxgiSource {
    fn acquire_frame(&mut self, _surface_id: &str) -> Result<DxgiFrame, PlatformError> {
        Err(PlatformError::BackendUnavailable("dxgi_backend_absent"))
    }

    fn is_available(&self) -> bool {
        self.available
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stub_dxgi_source_fails_closed() {
        let mut src = StubDxgiSource::new_unavailable();
        assert!(!src.is_available());
        assert_eq!(
            src.try_grant_display(),
            Err(PlatformError::DisplayGrantForbidden)
        );
        assert_eq!(
            src.acquire_frame("surface-1"),
            Err(PlatformError::BackendUnavailable("dxgi_backend_absent"))
        );
    }
}
