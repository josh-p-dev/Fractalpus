#[cfg(test)]
mod tests {
    use crate::platform::{
        active_platform_backend, all_os_capability_descriptors, backend_for_os, AccessibilityNode,
        ActuationAction, ActuationReceipt, CapabilityProbe, CapabilityStatus, CapturedFrame,
        OsBackendDescriptor, OsKind, PermissionDiagnostic, PermissionState, PixelFormat,
        PointerButton, WindowBounds, WindowInfo,
    };

    fn is_word_char(b: u8) -> bool {
        b.is_ascii_alphanumeric() || b == b'_'
    }

    fn contains_word_bounded(haystack: &str, needle: &str, require_trailing_boundary: bool) -> bool {
        if needle.is_empty() {
            return false;
        }
        let h_bytes = haystack.as_bytes();
        let n_len = needle.len();
        let mut search_from = 0;
        while let Some(rel_idx) = haystack[search_from..].find(needle) {
            let start = search_from + rel_idx;
            let end = start + n_len;
            let left_ok = start == 0 || !is_word_char(h_bytes[start - 1]);
            let right_ok = !require_trailing_boundary || end == h_bytes.len() || !is_word_char(h_bytes[end]);
            if left_ok && right_ok {
                return true;
            }
            search_from = start + 1;
        }
        false
    }

    fn make_capability(available: bool, backend_name: &str, reason: Option<&str>) -> CapabilityStatus {
        CapabilityStatus {
            available,
            backend_name: backend_name.to_string(),
            reason: reason.map(|r| r.to_string()),
        }
    }

    fn make_valid_native_probe(os: OsKind) -> CapabilityProbe {
        CapabilityProbe {
            os,
            host_os: os,
            is_native_host: true,
            ok: true,
            display_server: "test-display".to_string(),
            window_enumeration: make_capability(true, "test-win", None),
            accessibility_tree: make_capability(true, "test-ax", None),
            frame_capture: make_capability(true, "test-cap", None),
            pointer_actuation: make_capability(true, "test-ptr", None),
            keyboard_actuation: make_capability(true, "test-kbd", None),
            permissions: vec![PermissionDiagnostic {
                permission: "accessibility".to_string(),
                state: PermissionState::Granted,
                required_for: vec!["accessibility_tree".to_string()],
                remediation: "granted in test".to_string(),
            }],
            diagnostics: vec![],
            verification_note: "synthetic test probe".to_string(),
        }
    }

    #[test]
    fn os_kind_all_has_three_variants() {
        let all = OsKind::all();
        assert_eq!(all.len(), 3);
        let names: Vec<&str> = all.iter().map(|os| os.as_str()).collect();
        assert_eq!(names, vec!["windows", "macos", "linux"]);
    }

    #[test]
    fn all_os_capability_descriptors_contract_and_honesty() {
        let descriptors = all_os_capability_descriptors();
        assert_eq!(descriptors.len(), 3);

        let os_list: Vec<OsKind> = descriptors.iter().map(|d| d.os).collect();
        assert_eq!(os_list, vec![OsKind::Windows, OsKind::MacOs, OsKind::Linux]);

        let legacy_token = ["C", "U", "L"].concat();
        let legacy_prefix = ["cu", "l_"].concat();
        let not_impl_marker = ["NOT_IMPLEMENTED", "_ON_OS"].concat();

        for desc in &descriptors {
            assert_eq!(desc.schema_version, "1.0");
            assert!(desc.fail_closed, "{} must fail closed", desc.os.as_str());
            assert!(!desc.display_name.trim().is_empty());
            assert!(!desc.actuation_stack.is_empty());
            assert!(!desc.accessibility_stack.is_empty());
            assert!(!desc.capture_stack.is_empty());
            assert!(!desc.isolation_stack.is_empty());
            assert!(!desc.required_permissions.is_empty());

            assert!(
                desc.implemented,
                "{} must report implemented == true",
                desc.os.as_str()
            );

            if !desc.probe.is_native_host
                || (desc.os == OsKind::Windows && !cfg!(feature = "windows_live"))
            {
                assert!(!desc.probe.ok);
                assert!(!desc.probe.window_enumeration.available);
                assert!(!desc.probe.accessibility_tree.available);
                assert!(!desc.probe.frame_capture.available);
                assert!(!desc.probe.pointer_actuation.available);
                assert!(!desc.probe.keyboard_actuation.available);
            }

            assert!(
                desc.probe.is_honest(),
                "probe for {} must be honest",
                desc.os.as_str()
            );

            let json = serde_json::to_string(desc).expect("serialize descriptor");
            assert!(
                !json.contains(&not_impl_marker),
                "descriptor {} contains disallowed marker",
                desc.os.as_str()
            );
            assert!(
                !contains_word_bounded(&json, &legacy_token, true),
                "descriptor {} contains disallowed legacy token",
                desc.os.as_str()
            );
            assert!(
                !contains_word_bounded(&json, &legacy_prefix, false),
                "descriptor {} contains disallowed legacy prefix",
                desc.os.as_str()
            );
        }
    }

    #[test]
    fn foreign_os_backends_fail_closed_and_report_unavailable() {
        let host = OsKind::current();
        for &os in OsKind::all() {
            if os == host {
                continue;
            }
            let backend = backend_for_os(os);
            let probe = backend.probe_capabilities();

            assert_eq!(probe.host_os, host);
            assert!(!probe.is_native_host);
            assert!(!probe.ok);

            let caps = [
                &probe.window_enumeration,
                &probe.accessibility_tree,
                &probe.frame_capture,
                &probe.pointer_actuation,
                &probe.keyboard_actuation,
            ];
            for cap in caps {
                assert!(!cap.available);
                let reason = cap.reason.as_deref().unwrap_or("");
                assert!(
                    !reason.trim().is_empty(),
                    "unavailable capability {} on {} must include reason",
                    cap.backend_name,
                    os.as_str()
                );
            }

            assert!(!probe.permissions.is_empty());
            for perm in &probe.permissions {
                assert_ne!(perm.state, PermissionState::Granted);
                assert!(!perm.remediation.trim().is_empty());
            }

            assert!(backend.enumerate_windows().is_err());
            assert!(backend.inspect_accessibility_tree(1, 2).is_err());
            assert!(backend.capture_frame(Some(1)).is_err());
            assert!(backend.capture_frame(None).is_err());
            assert!(backend
                .actuate(&ActuationAction::TypeUnicode {
                    text: "test".to_string()
                })
                .is_err());
        }
    }

    #[test]
    fn active_and_selected_backend_os_match() {
        assert_eq!(active_platform_backend().os(), OsKind::current());
        for &os in OsKind::all() {
            assert_eq!(backend_for_os(os).os(), os);
        }
    }

    #[test]
    fn capability_probe_is_honest_rejects_dishonest_probes() {
        let native = OsKind::current();
        let foreign = *OsKind::all().iter().find(|&&o| o != native).unwrap();

        // Valid native ok: true probe
        assert!(make_valid_native_probe(native).is_honest());

        // Valid fail-closed ok: false probe
        let mut fail_closed = make_valid_native_probe(native);
        fail_closed.ok = false;
        fail_closed.window_enumeration.available = false;
        fail_closed.permissions[0].state = PermissionState::Missing;
        assert!(fail_closed.is_honest());

        // is_native_host mismatch: os != host_os with is_native_host: true
        let mut mismatch_foreign = make_valid_native_probe(native);
        mismatch_foreign.os = foreign;
        mismatch_foreign.is_native_host = true;
        assert!(!mismatch_foreign.is_honest());

        // is_native_host mismatch: os == host_os with is_native_host: false
        let mut mismatch_native = make_valid_native_probe(native);
        mismatch_native.is_native_host = false;
        assert!(!mismatch_native.is_honest());

        // Foreign OS claiming ok: true
        let mut foreign_ok = make_valid_native_probe(native);
        foreign_ok.os = foreign;
        foreign_ok.is_native_host = false;
        foreign_ok.ok = true;
        assert!(!foreign_ok.is_honest());

        // Native OS with missing/empty/"unavailable"/"unknown" display server claiming ok: true
        for bad_display in ["", "   ", "unavailable", "unknown", "none", "missing"] {
            let mut p = make_valid_native_probe(native);
            p.display_server = bad_display.to_string();
            assert!(
                !p.is_honest(),
                "display_server={bad_display:?} must fail is_honest()"
            );
        }

        // Native OS with non-Granted permission claiming ok: true
        for bad_state in [
            PermissionState::Denied,
            PermissionState::Missing,
            PermissionState::Unknown,
            PermissionState::UnavailableOnHost,
        ] {
            let mut p = make_valid_native_probe(native);
            p.permissions[0].state = bad_state;
            assert!(!p.is_honest(), "state={bad_state:?} must fail is_honest()");
        }

        // Native OS with unavailable capability claiming ok: true
        for cap_idx in 0..5 {
            let mut p = make_valid_native_probe(native);
            match cap_idx {
                0 => p.window_enumeration.available = false,
                1 => p.accessibility_tree.available = false,
                2 => p.frame_capture.available = false,
                3 => p.pointer_actuation.available = false,
                _ => p.keyboard_actuation.available = false,
            }
            assert!(
                !p.is_honest(),
                "unavailable capability {cap_idx} must fail is_honest()"
            );
        }
    }

    #[test]
    fn backend_types_serde_roundtrip() {
        let descriptors = all_os_capability_descriptors();
        for desc in &descriptors {
            let json = serde_json::to_string(desc).expect("serialize OsBackendDescriptor");
            let decoded: OsBackendDescriptor =
                serde_json::from_str(&json).expect("deserialize OsBackendDescriptor");
            assert_eq!(&decoded, desc);

            let probe_json = serde_json::to_string(&desc.probe).expect("serialize CapabilityProbe");
            let decoded_probe: CapabilityProbe =
                serde_json::from_str(&probe_json).expect("deserialize CapabilityProbe");
            assert_eq!(decoded_probe, desc.probe);
        }

        let win = WindowInfo {
            window_id: 42,
            title: "Test Window".to_string(),
            app_name: "test-app".to_string(),
            pid: 1234,
            bounds: WindowBounds {
                x: 10,
                y: 20,
                width: 800,
                height: 600,
            },
            is_visible: true,
            is_focused: true,
            backing_scale: 2.0,
        };
        let win_rt: WindowInfo =
            serde_json::from_str(&serde_json::to_string(&win).unwrap()).unwrap();
        assert_eq!(win_rt, win);

        let ax = AccessibilityNode {
            node_id: "root".to_string(),
            role: "window".to_string(),
            name: "Main".to_string(),
            value: None,
            bounds: Some(win.bounds),
            enabled: true,
            focused: true,
            children: vec![AccessibilityNode {
                node_id: "btn-1".to_string(),
                role: "button".to_string(),
                name: "OK".to_string(),
                value: Some("submit".to_string()),
                bounds: Some(WindowBounds {
                    x: 100,
                    y: 200,
                    width: 80,
                    height: 30,
                }),
                enabled: true,
                focused: false,
                children: vec![],
            }],
        };
        let ax_rt: AccessibilityNode =
            serde_json::from_str(&serde_json::to_string(&ax).unwrap()).unwrap();
        assert_eq!(ax_rt, ax);

        let frame = CapturedFrame {
            width: 2,
            height: 2,
            backing_scale: 1.5,
            format: PixelFormat::Rgba8,
            bytes: vec![0, 1, 2, 255, 4, 5, 6, 255],
            backend: "test-capture".to_string(),
        };
        let frame_rt: CapturedFrame =
            serde_json::from_str(&serde_json::to_string(&frame).unwrap()).unwrap();
        assert_eq!(frame_rt, frame);

        let actions = vec![
            ActuationAction::MovePointer { x: 100, y: 200 },
            ActuationAction::Click {
                x: 100,
                y: 200,
                button: PointerButton::Left,
                double_click: true,
            },
            ActuationAction::Drag {
                start_x: 10,
                start_y: 20,
                end_x: 110,
                end_y: 220,
                button: PointerButton::Right,
                steps: 5,
            },
            ActuationAction::Scroll {
                x: 50,
                y: 60,
                delta_x: 0,
                delta_y: -120,
            },
            ActuationAction::TypeUnicode {
                text: "hello world".to_string(),
            },
            ActuationAction::Hotkey {
                modifiers: vec!["ctrl".to_string(), "shift".to_string()],
                key: "k".to_string(),
            },
        ];
        for action in &actions {
            let rt: ActuationAction =
                serde_json::from_str(&serde_json::to_string(action).unwrap()).unwrap();
            assert_eq!(&rt, action);
        }

        let receipt = ActuationReceipt {
            os: OsKind::current(),
            backend: "test-actuation".to_string(),
            action_kind: "click".to_string(),
            dispatched: false,
            detail: "dry run".to_string(),
        };
        let receipt_rt: ActuationReceipt =
            serde_json::from_str(&serde_json::to_string(&receipt).unwrap()).unwrap();
        assert_eq!(receipt_rt, receipt);

        let states = [
            (PermissionState::Granted, "\"Granted\""),
            (PermissionState::Denied, "\"Denied\""),
            (PermissionState::Missing, "\"Missing\""),
            (PermissionState::UnavailableOnHost, "\"UnavailableOnHost\""),
            (PermissionState::Unknown, "\"Unknown\""),
        ];
        for (state, expected_json) in states {
            let json = serde_json::to_string(&state).unwrap();
            assert_eq!(json, expected_json);
            let rt: PermissionState = serde_json::from_str(&json).unwrap();
            assert_eq!(rt, state);
        }
    }

    #[test]
    fn print_cross_os_descriptors_json_snapshot() {
        let descriptors = all_os_capability_descriptors();
        let json = serde_json::to_string(&descriptors).expect("serialize descriptors");
        println!("CROSS_OS_DESCRIPTORS_JSON={json}");
        let parsed: Vec<OsBackendDescriptor> =
            serde_json::from_str(&json).expect("parse emitted JSON");
        assert_eq!(parsed.len(), 3);
    }
}
