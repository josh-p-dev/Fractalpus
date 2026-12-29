#[cfg(test)]
mod tests {
    use crate::platform::backend::{
        AccessibilityNode, ActuationAction, ActuationReceipt, CapturedFrame, OsKind,
        PermissionState, PixelFormat, PointerButton, WindowBounds, WindowInfo,
    };

    #[test]
    fn os_kind_all_has_three_variants() {
        let all = OsKind::all();
        assert_eq!(all.len(), 3);
        assert_eq!(all[0].as_str(), "windows");
        assert_eq!(all[1].as_str(), "macos");
        assert_eq!(all[2].as_str(), "linux");
    }

    #[test]
    fn backend_types_serialize_cleanly() {
        let bounds = WindowBounds {
            x: 10,
            y: 20,
            width: 800,
            height: 600,
        };
        let window = WindowInfo {
            window_id: 1,
            title: "Test".to_string(),
            app_name: "app".to_string(),
            pid: 42,
            bounds,
            is_visible: true,
            is_focused: false,
            backing_scale: 1.0,
        };
        let node = AccessibilityNode {
            node_id: "root".to_string(),
            role: "window".to_string(),
            name: "Test".to_string(),
            value: None,
            bounds: Some(bounds),
            enabled: true,
            focused: false,
            children: vec![],
        };
        let frame = CapturedFrame {
            width: 2,
            height: 2,
            backing_scale: 1.0,
            format: PixelFormat::Rgba8,
            bytes: vec![0; 16],
            backend: "test".to_string(),
        };
        let action = ActuationAction::Click {
            x: 10,
            y: 20,
            button: PointerButton::Left,
            double_click: false,
        };
        let receipt = ActuationReceipt {
            os: OsKind::current(),
            backend: "test".to_string(),
            action_kind: "click".to_string(),
            dispatched: false,
            detail: "anchor".to_string(),
        };

        assert!(serde_json::to_string(&window).is_ok());
        assert!(serde_json::to_string(&node).is_ok());
        assert!(serde_json::to_string(&frame).is_ok());
        assert!(serde_json::to_string(&action).is_ok());
        assert!(serde_json::to_string(&receipt).is_ok());
        assert!(serde_json::to_string(&PermissionState::UnavailableOnHost).is_ok());
    }
}
