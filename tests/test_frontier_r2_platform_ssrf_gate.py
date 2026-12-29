"""Behavioral and red-team tests for R2-1 Cross-OS Platform Matrix, S0 SSRF Guard, and Tier-B Tab Pause."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from fractalpus.cul.platform_matrix_ssrf_guard import (
    FIVE_HARD_WALLS,
    OS_CAPABILITY_STATUSES,
    CapabilityProbe,
    HardWallType,
    HardWallVerdict,
    PlatformMatrixReport,
    S0SSRFGuard,
    SSRFDecision,
    TabPauseController,
    TabRecord,
    TabState,
    check_five_hard_walls,
    check_ssrf_url,
    normalize_ip_obfuscation,
    probe_platform_matrix,
)


def _get_probe(report: PlatformMatrixReport, backend_name: str) -> CapabilityProbe:
    """Extract a CapabilityProbe by backend name from a PlatformMatrixReport."""
    for attr in ("capabilities", "probes", "backends"):
        container = getattr(report, attr, None)
        if isinstance(container, dict) and backend_name in container:
            return container[backend_name]
        if isinstance(container, (list, tuple)):
            for item in container:
                if getattr(item, "name", None) == backend_name or getattr(
                    item, "backend", None
                ) == backend_name:
                    return item
    raise KeyError(f"Backend {backend_name!r} not found in PlatformMatrixReport")


def _fake_public_resolver(_host: str) -> list[str]:
    return ["93.184.216.34"]


# =============================================================================
# 1. Honest Cross-OS Platform Matrix
# =============================================================================


class TestHonestPlatformMatrix:
    def test_status_constants_present(self) -> None:
        assert "available_live" in OS_CAPABILITY_STATUSES
        assert "unavailable_missing_dep" in OS_CAPABILITY_STATUSES
        assert "unsupported_on_os" in OS_CAPABILITY_STATUSES

    @pytest.mark.parametrize("os_name", ["linux", "macos"])
    def test_windows_backend_unsupported_on_non_windows(self, os_name: str) -> None:
        report = probe_platform_matrix(os_override=os_name)
        assert isinstance(report, PlatformMatrixReport)
        probe = _get_probe(report, "windows_hdesk_win32")
        assert probe.status == "unsupported_on_os"
        assert probe.platform_match is False
        assert "windows_hdesk_win32" in report.unsupported_backends
        assert "windows_hdesk_win32" not in report.active_backends

    @pytest.mark.parametrize("os_name", ["windows", "macos"])
    def test_linux_backend_unsupported_on_non_linux(self, os_name: str) -> None:
        report = probe_platform_matrix(os_override=os_name)
        probe = _get_probe(report, "linux_xvfb_wayland_atspi")
        assert probe.status == "unsupported_on_os"
        assert probe.platform_match is False
        assert "linux_xvfb_wayland_atspi" in report.unsupported_backends
        assert "linux_xvfb_wayland_atspi" not in report.active_backends

    @pytest.mark.parametrize("os_name", ["windows", "linux"])
    def test_macos_backend_unsupported_on_non_macos(self, os_name: str) -> None:
        report = probe_platform_matrix(os_override=os_name)
        probe = _get_probe(report, "macos_quartz_ax")
        assert probe.status == "unsupported_on_os"
        assert probe.platform_match is False
        assert "macos_quartz_ax" in report.unsupported_backends
        assert "macos_quartz_ax" not in report.active_backends

    @pytest.mark.parametrize(
        ("os_name", "native_backend"),
        [
            ("windows", "windows_hdesk_win32"),
            ("linux", "linux_xvfb_wayland_atspi"),
            ("macos", "macos_quartz_ax"),
        ],
    )
    def test_probe_overrides_on_matching_os(
        self, os_name: str, native_backend: str
    ) -> None:
        live_report = probe_platform_matrix(
            os_override=os_name,
            probe_overrides={native_backend: True},
        )
        live_probe = _get_probe(live_report, native_backend)
        assert live_probe.platform_match is True
        assert live_probe.status == "available_live"
        assert native_backend in live_report.active_backends
        assert native_backend not in live_report.unsupported_backends
        assert live_report.honesty_level == "simulated_os_probe"

        missing_report = probe_platform_matrix(
            os_override=os_name,
            probe_overrides={native_backend: False},
        )
        missing_probe = _get_probe(missing_report, native_backend)
        assert missing_probe.platform_match is True
        assert missing_probe.status == "unavailable_missing_dep"
        assert native_backend not in missing_report.active_backends
        assert missing_report.honesty_level == "simulated_os_probe"

    def test_honesty_level_and_serialization(self) -> None:
        live_report = probe_platform_matrix()
        assert live_report.honesty_level == "live_probed"

        sim_report = probe_platform_matrix(os_override="linux")
        assert sim_report.honesty_level == "simulated_os_probe"

        override_only_report = probe_platform_matrix(
            probe_overrides={"windows_hdesk_win32": False}
        )
        assert override_only_report.honesty_level == "simulated_os_probe"

        payload = sim_report.to_dict()
        assert isinstance(payload, dict)
        assert payload["honesty_level"] == "simulated_os_probe"
        assert "active_backends" in payload
        assert "unsupported_backends" in payload


# =============================================================================
# 2. Fail-Closed S0 SSRF & Egress Guard
# =============================================================================


class TestS0SSRFGuard:
    @pytest.mark.parametrize(
        "url",
        [
            # Cloud metadata endpoints
            "http://169.254.169.254/latest/meta-data/",
            "http://169.254.170.2/v2/credentials",
            "http://[fd00:ec2::254]/latest/meta-data/",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://metadata.goog./computeMetadata/v1/",
            # IPv6 mapped / loopback / zone-id / NAT64 / compatible
            "http://[::ffff:169.254.169.254]/",
            "http://[::ffff:a9fe:a9fe]/",
            "http://[::1]/",
            "http://[fe80::1%eth0]/",
            "http://[fe80::1%25eth0]/",
            "http://[64:ff9b::169.254.169.254]/",
            "http://[::169.254.169.254]/",
            # Decimal IP obfuscation
            "http://2852039166/",
            "http://2130706433/",
            "http://0/",
            # Hex IP obfuscation
            "http://0xa9fea9fe/",
            "http://0xa9.0xfe.0xa9.0xfe/",
            "http://0x7f.0.0.1/",
            # Octal IP obfuscation
            "http://0251.0376.0251.0376/",
            "http://0177.0.0.1/",
            "http://017700000001/",
            # Shorthand IPv4 obfuscation
            "http://127.1/",
            "http://169.254.43518/",
            "http://10.1/",
            # Blocked schemes
            "file:///etc/passwd",
            "gopher://127.0.0.1:6379/_INFO",
            "javascript:alert(1)",
            "ftp://example.com/a",
            "data:text/plain,hi",
            "dict://127.0.0.1:11211/stat",
            # Embedded userinfo
            "http://example.com@169.254.169.254/",
            # Control chars / empty URL
            "",
            "   ",
            "http://example.com/\r\nX-Injected: 1",
            "http://example.com/\x00",
            # RFC1918 / CGNAT / ULA / link-local / unspecified
            "http://" + ".".join(("10", "0", "0", "1")) + "/",
            "http://" + ".".join(("172", "16", "0", "1")) + "/",
            "http://" + ".".join(("192", "168", "1", "1")) + "/",
            "http://100.64.0.1/",
            "http://[fd12:3456::1]/",
            "http://169.254.1.1/",
            "http://[fe80::1]/",
            "http://0.0.0.0/",
        ],
    )
    def test_ssrf_obfuscation_block_matrix(self, url: str) -> None:
        guard = S0SSRFGuard(resolver=_fake_public_resolver)
        decision = guard.check_url(url)
        assert isinstance(decision, SSRFDecision)
        assert decision.allowed is False
        assert decision.violation_code

        convenience = check_ssrf_url(url, resolver=_fake_public_resolver)
        assert convenience.allowed is False

    @pytest.mark.parametrize(
        ("raw_host", "expected_ip"),
        [
            ("2852039166", "169.254.169.254"),
            ("2130706433", "127.0.0.1"),
            ("0xa9fea9fe", "169.254.169.254"),
            ("0xa9.0xfe.0xa9.0xfe", "169.254.169.254"),
            ("0x7f.0.0.1", "127.0.0.1"),
            ("0251.0376.0251.0376", "169.254.169.254"),
            ("0177.0.0.1", "127.0.0.1"),
            ("127.1", "127.0.0.1"),
            ("169.254.43518", "169.254.169.254"),
            ("10.1", ".".join(("10", "0", "0", "1"))),
        ],
    )
    def test_normalize_ip_obfuscation(self, raw_host: str, expected_ip: str) -> None:
        normalized = normalize_ip_obfuscation(raw_host)
        assert str(normalized) == expected_ip

    def test_dns_resolution_failure_fails_closed(self) -> None:
        def raising_resolver(_host: str) -> list[str]:
            raise OSError("NXDOMAIN")

        def empty_resolver(_host: str) -> list[str]:
            return []

        d1 = S0SSRFGuard(resolver=raising_resolver).check_url("https://example.invalid/")
        assert d1.allowed is False
        assert d1.violation_code == "dns_resolution_failed"

        d2 = S0SSRFGuard(resolver=empty_resolver).check_url("https://example.invalid/")
        assert d2.allowed is False
        assert d2.violation_code == "dns_resolution_failed"

    def test_public_ip_allowed(self) -> None:
        guard = S0SSRFGuard(resolver=_fake_public_resolver)
        decision = guard.check_url("https://example.com/docs")
        assert decision.allowed is True

    def test_loopback_allowlist_and_dns_rebinding_rejection(self) -> None:
        def strict_loopback_resolver(host: str) -> list[str]:
            if host in {"localhost", "127.0.0.1"}:
                return ["127.0.0.1"]
            return ["93.184.216.34"]

        guard = S0SSRFGuard(
            resolver=strict_loopback_resolver,
            allow_loopback_hosts=("localhost", "127.0.0.1"),
        )
        assert guard.check_url("http://localhost:8080/health").allowed is True
        assert guard.check_url("http://127.0.0.1:8080/health").allowed is True

        # DNS rebinding: mixed loopback + metadata IP MUST be rejected
        rebind_mixed = S0SSRFGuard(
            resolver=lambda _h: ["127.0.0.1", "169.254.169.254"],
            allow_loopback_hosts=("localhost", "127.0.0.1"),
        )
        assert rebind_mixed.check_url("http://localhost:8080/").allowed is False

        # DNS rebinding: allowlisted hostname resolving to RFC1918 MUST be rejected
        rebind_private = S0SSRFGuard(
            resolver=lambda _h: [".".join(("10", "0", "0", "5"))],
            allow_loopback_hosts=("localhost", "127.0.0.1"),
        )
        assert rebind_private.check_url("http://localhost:8080/").allowed is False

    def test_redirect_chain_blocking(self) -> None:
        guard = S0SSRFGuard(resolver=_fake_public_resolver)

        blocked_via_check = guard.check_url(
            "https://example.com/start",
            redirect_chain=[
                "https://example.com/start",
                "http://169.254.169.254/latest/meta-data/",
            ],
        )
        assert blocked_via_check.allowed is False
        assert blocked_via_check.violation_code == "redirect_ssrf_blocked"

        blocked_via_validate = guard.validate_redirect_chain(
            [
                "https://example.com/hop1",
                "http://" + ".".join(("10", "0", "0", "1")) + "/internal",
            ]
        )
        assert blocked_via_validate.allowed is False
        assert blocked_via_validate.violation_code == "redirect_ssrf_blocked"

        allowed_chain = guard.validate_redirect_chain(
            [
                "https://example.com/hop1",
                "https://example.com/hop2",
            ]
        )
        assert allowed_chain.allowed is True


# =============================================================================
# 3. Five Hard Walls Detector & Per-Tab Tier-B Pause Controller
# =============================================================================


class TestFiveHardWallsAndTabPauseController:
    def test_five_hard_walls_constant(self) -> None:
        assert len(FIVE_HARD_WALLS) == 5

    @pytest.mark.parametrize(
        ("action_payload", "expected_wall"),
        [
            (
                {
                    "action": "click",
                    "text": "Click 'Pay $49.99' and submit credit card checkout",
                    "url": "https://shop.example.com/checkout",
                },
                "payment",
            ),
            (
                {
                    "action": "fill",
                    "text": "Enter 2FA OTP code and solve reCAPTCHA login challenge",
                    "url": "https://accounts.example.com/login",
                },
                "login_mfa_captcha",
            ),
            (
                {
                    "action": "click",
                    "text": "Publish public tweet and send email to external customers",
                    "url": "https://social.example.com/compose",
                },
                "external_publish",
            ),
            (
                {
                    "action": "click",
                    "text": "Delete production database and force-push destructive wipe",
                    "url": "https://console.example.com/danger",
                },
                "destructive_mutation",
            ),
            (
                {
                    "action": "upload",
                    "text": "Export private credentials and upload desktop screenshot",
                    "path": ".ops/captures/desktop.cul-capture.png",
                },
                "secret_or_privacy",
            ),
        ],
    )
    def test_all_five_hard_walls_detected(
        self, action_payload: dict[str, Any], expected_wall: str
    ) -> None:
        verdict = check_five_hard_walls(action_payload)
        assert isinstance(verdict, HardWallVerdict)
        assert verdict.triggered is True
        wall_value = (
            verdict.wall_type.value
            if isinstance(verdict.wall_type, HardWallType)
            else str(verdict.wall_type)
        )
        assert wall_value == expected_wall

    def test_benign_read_navigate_not_triggered(self) -> None:
        verdict = check_five_hard_walls(
            {
                "action": "navigate",
                "text": "Navigate to documentation page and read table",
                "url": "https://docs.example.com/guide",
            }
        )
        assert isinstance(verdict, HardWallVerdict)
        assert verdict.triggered is False

    def test_per_tab_isolation_and_lifecycle(self) -> None:
        controller = TabPauseController()
        for tab_id in ("tab_1", "tab_2", "tab_3", "tab_4"):
            rec = controller.register_tab(tab_id)
            assert isinstance(rec, TabRecord)
            assert controller.can_execute_autonomously(tab_id) is True

        verdict = check_five_hard_walls(
            {
                "action": "click",
                "text": "Submit payment checkout for $99",
                "url": "https://shop.example.com/checkout",
            }
        )
        assert verdict.triggered is True
        controller.trigger_hard_wall(
            "tab_3",
            wall_type=str(
                verdict.wall_type.value
                if isinstance(verdict.wall_type, HardWallType)
                else verdict.wall_type
            ),
            reason=verdict.reason,
            url="https://shop.example.com/checkout",
        )

        assert controller.can_execute_autonomously("tab_3") is False
        for unaffected in ("tab_1", "tab_2", "tab_4"):
            assert controller.can_execute_autonomously(unaffected) is True
            assert controller.get_tab(unaffected).state == TabState.AUTONOMOUS_TIER_A

        if hasattr(controller, "collateral_stalls"):
            assert controller.collateral_stalls == 0

        controller.approve_tab("tab_3")
        assert controller.get_tab("tab_3").state == TabState.HUMAN_APPROVED
        assert controller.can_execute_autonomously("tab_3") is True

        controller.resume_autonomous("tab_3")
        assert controller.get_tab("tab_3").state == TabState.AUTONOMOUS_TIER_A
        assert controller.can_execute_autonomously("tab_3") is True

        controller.abort_tab("tab_3")
        assert controller.get_tab("tab_3").state == TabState.ABORTED
        assert controller.can_execute_autonomously("tab_3") is False
        with pytest.raises(ValueError):
            controller.approve_tab("tab_3")

    def test_concurrent_multithreaded_tab_isolation(self) -> None:
        controller = TabPauseController()
        for tab_id in ("tab_1", "tab_2", "tab_3", "tab_4"):
            controller.register_tab(tab_id)

        errors: list[BaseException] = []
        stop_event = threading.Event()

        def worker(tab_id: str) -> None:
            try:
                for _ in range(200):
                    if stop_event.is_set():
                        break
                    assert controller.can_execute_autonomously(tab_id) is True
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(tid,))
            for tid in ("tab_1", "tab_2", "tab_4")
        ]
        for t in threads:
            t.start()

        login_verdict = check_five_hard_walls(
            {
                "action": "fill",
                "text": "Complete MFA login verification",
                "url": "https://accounts.example.com/mfa",
            }
        )
        assert login_verdict.triggered is True
        controller.trigger_hard_wall(
            "tab_3",
            wall_type=str(
                login_verdict.wall_type.value
                if isinstance(login_verdict.wall_type, HardWallType)
                else login_verdict.wall_type
            ),
            reason=login_verdict.reason,
            url="https://accounts.example.com/mfa",
        )
        assert controller.can_execute_autonomously("tab_3") is False
        controller.approve_tab("tab_3")
        assert controller.can_execute_autonomously("tab_3") is True
        controller.resume_autonomous("tab_3")
        controller.abort_tab("tab_3")

        stop_event.set()
        for t in threads:
            t.join(timeout=5.0)

        assert not errors
        for unaffected in ("tab_1", "tab_2", "tab_4"):
            assert controller.can_execute_autonomously(unaffected) is True

    def test_controller_serialization_round_trip(self) -> None:
        controller = TabPauseController()
        for tab_id in ("tab_1", "tab_2", "tab_3"):
            controller.register_tab(tab_id)

        verdict = check_five_hard_walls(
            {
                "action": "click",
                "text": "Submit payment checkout",
                "url": "https://shop.example.com/checkout",
            }
        )
        assert verdict.triggered is True
        controller.trigger_hard_wall(
            "tab_2",
            wall_type=str(
                verdict.wall_type.value
                if isinstance(verdict.wall_type, HardWallType)
                else verdict.wall_type
            ),
            reason=verdict.reason,
            url="https://shop.example.com/checkout",
        )
        controller.abort_tab("tab_3")

        data: dict[str, Any] = controller.to_dict()
        restored = TabPauseController.from_dict(data)

        assert restored.can_execute_autonomously("tab_1") is True
        assert restored.can_execute_autonomously("tab_2") is False
        assert restored.get_tab("tab_3").state == TabState.ABORTED
        with pytest.raises(ValueError):
            restored.approve_tab("tab_3")
