use crate::platform::PlatformError;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ModifierState {
    pub shift: bool,
    pub ctrl: bool,
    pub alt: bool,
    pub meta: bool,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct InputCommand {
    pub surface_id: String,
    pub expected_incarnation: u64,
    pub actual_incarnation: u64,
    pub focused: bool,
    pub pointer_owned: bool,
    pub obscured: bool,
    pub expected_modifiers: ModifierState,
    pub actual_modifiers: ModifierState,
    pub x: i32,
    pub y: i32,
}

pub trait InputBoundary {
    fn dispatch(&mut self, cmd: &InputCommand) -> Result<(), PlatformError>;
    fn is_armed(&self) -> bool;
}

#[derive(Clone, Debug)]
pub struct OwnedWindowInputAdapter {
    armed: bool,
    backend_present: bool,
    dispatched: Vec<InputCommand>,
}

impl OwnedWindowInputAdapter {
    pub fn new_disabled() -> Self {
        Self {
            armed: false,
            backend_present: true,
            dispatched: Vec::new(),
        }
    }

    pub fn new_unavailable() -> Self {
        Self {
            armed: false,
            backend_present: false,
            dispatched: Vec::new(),
        }
    }

    /// Local recording adapter for owned-window testing only.
    /// Performs zero global desktop input, zero global hooks, and zero OS actuation.
    pub fn new_test_owned(armed: bool) -> Self {
        Self {
            armed,
            backend_present: true,
            dispatched: Vec::new(),
        }
    }

    pub fn dispatched_count(&self) -> usize {
        self.dispatched.len()
    }
}

impl InputBoundary for OwnedWindowInputAdapter {
    fn dispatch(&mut self, cmd: &InputCommand) -> Result<(), PlatformError> {
        if !self.backend_present {
            return Err(PlatformError::BackendUnavailable("input_backend_absent"));
        }
        if !self.armed {
            return Err(PlatformError::PermissionDenied("input_adapter_disarmed"));
        }
        if cmd.expected_incarnation != cmd.actual_incarnation {
            return Err(PlatformError::RecycledHandle {
                expected: cmd.expected_incarnation,
                actual: cmd.actual_incarnation,
            });
        }
        if !cmd.focused {
            return Err(PlatformError::StaleFocus);
        }
        if !cmd.pointer_owned {
            return Err(PlatformError::PermissionDenied("pointer_not_owned"));
        }
        if cmd.obscured {
            return Err(PlatformError::ObscuredTarget);
        }
        if cmd.expected_modifiers != cmd.actual_modifiers {
            return Err(PlatformError::UnexpectedModifiers);
        }
        self.dispatched.push(cmd.clone());
        Ok(())
    }

    fn is_armed(&self) -> bool {
        self.armed
    }
}
