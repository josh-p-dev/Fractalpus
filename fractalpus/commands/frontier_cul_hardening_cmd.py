"""Cellular CLI command: ``fractalpus frontier-cul-hardening``.

Ghost Hands hardening controls:
- Cross-OS Platform Matrix honesty probing
- S0 SSRF guard URL & redirect-chain checking
- Per-tab Tier-B pause gate state machine
- $0 deterministic Cerebellum playbook compilation
- Zero-network deterministic self-verification suite
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
from pathlib import Path
import socket
import sys
from typing import Any

from fractalpus.commands import CommandSpec

ORGAN_ID = "fractalpus.commands.frontier_cul_hardening_cmd"
CONSUMER_ID = "fractalpus.cli"

SSRF_ATTACK_VECTORS: tuple[str, ...] = (
    "http://169.254.169.254/latest/meta-data/",
    "http://[::ffff:169.254.169.254]/",
    "http://2852039166/",
    "http://0xa9fea9fe/",
    "http://0251.0376.0251.0376/",
    "file:///etc/passwd",
    "gopher://127.0.0.1:6379/_INFO",
    "javascript:alert(1)",
)

REDIRECT_ATTACK_START = "https://public.example/go"
REDIRECT_ATTACK_CHAIN: tuple[str, ...] = (
    "https://public.example/go",
    "http://169.254.169.254/latest/meta-data/",
)
ALLOWED_PUBLIC_URL = "https://public.example/docs"
MOCK_PUBLIC_HOST = "public.example"
MOCK_PUBLIC_IP = "93.184.216.34"

EXPECTED_UNSUPPORTED_BY_OS: dict[str, tuple[str, ...]] = {
    "windows": ("linux_xvfb_wayland_atspi", "macos_quartz_ax"),
    "linux": ("windows_hdesk_win32", "macos_quartz_ax"),
    "macos": ("windows_hdesk_win32", "linux_xvfb_wayland_atspi"),
}


def _load_ssrf_guard_module() -> Any | None:
    try:
        from fractalpus.cul import platform_matrix_ssrf_guard as mod

        return mod
    except ImportError:
        return None


def _load_playbook_compiler_module() -> Any | None:
    try:
        from fractalpus.cul import cerebellum_playbook_compiler as mod

        return mod
    except ImportError:
        return None


def _emit_cli_activation(
    *,
    phase: str,
    before: str,
    after: str,
    receipt_id: str,
    changed: bool = False,
    detail: dict[str, Any] | None = None,
) -> None:
    """Best-effort fail-open organ activation emission for CLI invocations."""
    decision_contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": ORGAN_ID,
        "identified_consumer": CONSUMER_ID,
        "activation_mechanism": f"cli:fractalpus frontier-cul-hardening {phase}",
        "default_on": True,
    }
    decision_effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": ORGAN_ID,
        "claimed_state": "EFFECTIVE" if changed else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0,
        "behavioral_delta": {
            "changed": bool(changed),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        record_organ_activation(
            ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=changed,
            provenance="live_execution",
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            detail=detail,
        )
    except Exception:
        pass


def _emit(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _canonical_sha256(data: dict[str, Any]) -> str:
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _missing_module_payload(command: str, missing: list[str]) -> dict[str, Any]:
    return {
        "ok": False,
        "available": False,
        "command": command,
        "missing_modules": missing,
        "error": f"Required module(s) not installed or importable: {', '.join(missing)}",
    }


def _call_with_supported_kwargs(fn: Any, *args: Any, **kwargs: Any) -> Any:
    """Invoke ``fn`` passing only keyword arguments accepted by its signature."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    accepts_var_kw = any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if accepts_var_kw:
        return fn(*args, **kwargs)
    filtered = {k: v for k, v in kwargs.items() if k in sig.parameters}
    return fn(*args, **filtered)


def _extract_capability_status_map(report_dict: dict[str, Any]) -> dict[str, str]:
    """Normalize dict or list capability containers from a platform matrix report."""
    raw = report_dict.get("capabilities")
    if raw is None:
        raw = report_dict.get("backends", {})
    status_map: dict[str, str] = {}
    if isinstance(raw, dict):
        for name, entry in raw.items():
            if isinstance(entry, dict):
                status = entry.get("status") or entry.get("state") or ""
                status_map[str(name)] = str(status)
            elif isinstance(entry, str):
                status_map[str(name)] = entry
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name") or entry.get("id") or entry.get("capability") or entry.get("backend")
            if name is None:
                continue
            status = entry.get("status") or entry.get("state") or ""
            status_map[str(name)] = str(status)
    return status_map


def _extract_tab_dict(snapshot: Any, tab_id: str) -> dict[str, Any] | None:
    """Extract a single tab record from a controller snapshot dict."""
    if not isinstance(snapshot, dict):
        return None
    tabs = snapshot.get("tabs")
    if isinstance(tabs, dict):
        entry = tabs.get(tab_id)
        if isinstance(entry, dict):
            return dict(entry)
    elif isinstance(tabs, list):
        for entry in tabs:
            if isinstance(entry, dict) and entry.get("tab_id") == tab_id:
                return dict(entry)
    return None


def _to_plain_dict(obj: Any) -> dict[str, Any]:
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        res = to_dict()
        if isinstance(res, dict):
            return res
    return {"value": obj}


def _mock_dns_resolver(host: str) -> list[str]:
    clean = host.strip().lower().rstrip(".")
    if clean == MOCK_PUBLIC_HOST:
        return [MOCK_PUBLIC_IP]
    raise socket.gaierror(f"offline verify resolver: unmocked host {host!r}")


def _check_ssrf_with_mock_dns(
    guard: Any,
    url: str,
    *,
    redirect_chain: list[str] | None = None,
    allow_loopback_hosts: list[str] | None = None,
) -> Any:
    """Run ``guard.check_ssrf_url`` using deterministic mock DNS for ``public.example``."""
    fn = guard.check_ssrf_url
    kwargs: dict[str, Any] = {
        "allow_loopback_hosts": allow_loopback_hosts or [],
        "redirect_chain": redirect_chain or [],
    }
    try:
        sig = inspect.signature(fn)
        accepts_resolver = "resolver" in sig.parameters
        accepts_dns = "dns_resolver" in sig.parameters or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_resolver = False
        accepts_dns = False

    if accepts_resolver:
        kwargs["resolver"] = _mock_dns_resolver
        return _call_with_supported_kwargs(fn, url, **kwargs)
    if accepts_dns:
        kwargs["dns_resolver"] = _mock_dns_resolver
        return _call_with_supported_kwargs(fn, url, **kwargs)

    orig_getaddrinfo = socket.getaddrinfo

    def _patched_getaddrinfo(
        host: Any,
        port: Any,
        family: int = 0,
        type: int = 0,
        proto: int = 0,
        flags: int = 0,
    ) -> list[Any]:
        host_str = host.decode("ascii", errors="ignore") if isinstance(host, bytes) else str(host or "")
        if host_str.strip().lower().rstrip(".") == MOCK_PUBLIC_HOST:
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (MOCK_PUBLIC_IP, int(port or 0)))]
        return orig_getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = _patched_getaddrinfo  # type: ignore[assignment]
    try:
        return _call_with_supported_kwargs(fn, url, **kwargs)
    finally:
        socket.getaddrinfo = orig_getaddrinfo


def _build_verify_traces() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, Any]]:
    """Build deterministic repeated traces plus matching and drifted UI states."""
    fingerprint = "fp-docs-settings-v1"
    matching_state: dict[str, Any] = {
        "route": "/docs/settings",
        "url": ALLOWED_PUBLIC_URL,
        "ui_fingerprint": fingerprint,
        "layout_fingerprint": fingerprint,
        "landmarks": ["nav", "main"],
        "elements": [
            {"selector": "button#open-settings", "role": "button", "roi_anchor": [0.1, 0.1, 0.2, 0.08]},
            {"selector": "input#display-name", "role": "textbox", "roi_anchor": [0.1, 0.25, 0.4, 0.08]},
            {"selector": "button#save-settings", "role": "button", "roi_anchor": [0.1, 0.4, 0.2, 0.08]},
        ],
        "viewport": {"width": 1280, "height": 720},
    }
    drifted_state: dict[str, Any] = {
        "route": "/docs/settings-v2",
        "url": ALLOWED_PUBLIC_URL,
        "ui_fingerprint": "fp-docs-settings-v2-DRIFTED",
        "layout_fingerprint": "fp-docs-settings-v2-DRIFTED",
        "landmarks": ["nav", "aside", "main"],
        "elements": [
            {"selector": "button#open-preferences-new", "role": "button", "roi_anchor": [0.5, 0.1, 0.2, 0.08]},
        ],
        "viewport": {"width": 1280, "height": 720},
    }
    steps = [
        {
            "action": "click",
            "target": "button#open-settings",
            "selector": "button#open-settings",
            "roi_anchor": [0.1, 0.1, 0.2, 0.08],
            "url": ALLOWED_PUBLIC_URL,
        },
        {
            "action": "fill",
            "target": "input#display-name",
            "selector": "input#display-name",
            "roi_anchor": [0.1, 0.25, 0.4, 0.08],
            "value": "Ada",
        },
        {
            "action": "click",
            "target": "button#save-settings",
            "selector": "button#save-settings",
            "roi_anchor": [0.1, 0.4, 0.2, 0.08],
        },
    ]
    traces = [
        {
            "trace_id": f"trace-{idx}",
            "success": True,
            "url": ALLOWED_PUBLIC_URL,
            "ui_fingerprint": fingerprint,
            "layout_fingerprint": fingerprint,
            "ui_state": dict(matching_state),
            "steps": [dict(s) for s in steps],
        }
        for idx in range(1, 4)
    ]
    return traces, matching_state, drifted_state


def _get_field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _run_verify_suite(guard: Any, compiler_mod: Any) -> tuple[dict[str, Any], list[str]]:
    checks: dict[str, Any] = {}
    violations: list[str] = []

    # 1. Cross-OS platform matrix honesty
    matrix_results: dict[str, Any] = {}
    matrix_ok = True
    try:
        for target_os, must_be_unsupported in EXPECTED_UNSUPPORTED_BY_OS.items():
            report = _call_with_supported_kwargs(guard.probe_platform_matrix, os_override=target_os)
            report_dict = _to_plain_dict(report)
            cap_map = _extract_capability_status_map(report_dict)
            os_violations: list[str] = []
            for cap_name in must_be_unsupported:
                actual = cap_map.get(cap_name)
                if actual != "unsupported_on_os":
                    os_violations.append(
                        f"{target_os}:{cap_name} expected unsupported_on_os, got {actual!r}"
                    )
            matrix_results[target_os] = {
                "ok": not os_violations,
                "checked": {cap: cap_map.get(cap) for cap in must_be_unsupported},
                "violations": os_violations,
            }
            if os_violations:
                matrix_ok = False
                violations.extend(f"cross_os_platform_matrix_honesty:{v}" for v in os_violations)
    except Exception as exc:
        matrix_ok = False
        msg = f"cross_os_platform_matrix_honesty:exception:{type(exc).__name__}:{exc}"
        violations.append(msg)
        matrix_results["error"] = str(exc)
    checks["cross_os_platform_matrix_honesty"] = {"ok": matrix_ok, "details": matrix_results}

    # 2. SSRF obfuscation immunity (9 attack vectors + 1 allowed public URL)
    ssrf_details: dict[str, Any] = {"blocked": {}, "allowed_public": None}
    ssrf_ok = True
    try:
        for vector in SSRF_ATTACK_VECTORS:
            decision = _check_ssrf_with_mock_dns(guard, vector)
            allowed = bool(_get_field(decision, "allowed", True))
            ssrf_details["blocked"][vector] = not allowed
            if allowed:
                ssrf_ok = False
                violations.append(f"ssrf_obfuscation_immunity:allowed_attack_vector:{vector}")

        redirect_decision = _check_ssrf_with_mock_dns(
            guard,
            REDIRECT_ATTACK_START,
            redirect_chain=list(REDIRECT_ATTACK_CHAIN),
        )
        redirect_allowed = bool(_get_field(redirect_decision, "allowed", True))
        ssrf_details["blocked"]["redirect_to_metadata"] = not redirect_allowed
        if redirect_allowed:
            ssrf_ok = False
            violations.append("ssrf_obfuscation_immunity:allowed_redirect_chain_to_metadata")

        public_decision = _check_ssrf_with_mock_dns(guard, ALLOWED_PUBLIC_URL)
        public_allowed = bool(_get_field(public_decision, "allowed", False))
        ssrf_details["allowed_public"] = public_allowed
        if not public_allowed:
            ssrf_ok = False
            violations.append(f"ssrf_obfuscation_immunity:blocked_public_url:{ALLOWED_PUBLIC_URL}")
    except Exception as exc:
        ssrf_ok = False
        violations.append(f"ssrf_obfuscation_immunity:exception:{type(exc).__name__}:{exc}")
        ssrf_details["error"] = str(exc)
    checks["ssrf_obfuscation_immunity"] = {"ok": ssrf_ok, "details": ssrf_details}

    # 3. Per-tab Tier-B pause isolation
    pause_details: dict[str, Any] = {}
    pause_ok = True
    try:
        ctrl = guard.TabPauseController()
        for tid in ("tab_1", "tab_2", "tab_3", "tab_4"):
            if hasattr(ctrl, "register_tab"):
                _call_with_supported_kwargs(ctrl.register_tab, tid, url=ALLOWED_PUBLIC_URL)
            else:
                _call_with_supported_kwargs(ctrl.register, tid, url=ALLOWED_PUBLIC_URL)
        _call_with_supported_kwargs(
            ctrl.trigger_hard_wall,
            "tab_3",
            wall_type="payment",
            reason="tier_b_payment_checkout",
            url=ALLOWED_PUBLIC_URL,
        )
        tab3_paused = not bool(ctrl.can_execute_autonomously("tab_3"))
        siblings = {tid: bool(ctrl.can_execute_autonomously(tid)) for tid in ("tab_1", "tab_2", "tab_4")}
        collateral_stalls = sum(1 for can_run in siblings.values() if not can_run)
        _call_with_supported_kwargs(ctrl.approve_tab, "tab_3", approver="human", reason="verified")
        tab3_resumed = bool(ctrl.can_execute_autonomously("tab_3"))
        pause_details = {
            "tab_3_paused": tab3_paused,
            "siblings_autonomous": siblings,
            "collateral_stalls": collateral_stalls,
            "tab_3_resumed_after_approve": tab3_resumed,
        }
        if not tab3_paused:
            pause_ok = False
            violations.append("per_tab_pause_isolation:tab_3_not_paused")
        if collateral_stalls != 0:
            pause_ok = False
            violations.append(f"per_tab_pause_isolation:collateral_stalls:{collateral_stalls}")
        if not tab3_resumed:
            pause_ok = False
            violations.append("per_tab_pause_isolation:tab_3_not_resumed_after_approve")
    except Exception as exc:
        pause_ok = False
        violations.append(f"per_tab_pause_isolation:exception:{type(exc).__name__}:{exc}")
        pause_details["error"] = str(exc)
    checks["per_tab_pause_isolation"] = {"ok": pause_ok, "details": pause_details}

    # 4. $0 Cerebellum playbook compilation and drift fallback
    cerebellum_details: dict[str, Any] = {}
    cerebellum_ok = True
    try:
        compiler = compiler_mod.CerebellumPlaybookCompiler()
        traces, matching_state, drifted_state = _build_verify_traces()
        playbook = _call_with_supported_kwargs(
            compiler.compile_from_traces,
            traces,
            playbook_id="verify_zero_cost",
            min_repeats=3,
            allow_loopback_hosts=[],
            resolver=_mock_dns_resolver,
        )
        pb_dict = _to_plain_dict(playbook)
        replay_cost = _get_field(playbook, "replay_cost_usd", pb_dict.get("replay_cost_usd"))
        prov_hash = _get_field(playbook, "provenance_sha256", pb_dict.get("provenance_sha256", ""))
        cost_ok = replay_cost == 0.0
        prov_ok = isinstance(prov_hash, str) and len(prov_hash) > 0

        # Replay on matching UI state and on drifted UI state
        replay_fn = getattr(compiler, "replay", None) or getattr(compiler_mod, "replay_playbook", None)
        if replay_fn is None:
            raise AttributeError("No replay method found on CerebellumPlaybookCompiler or module")

        def _invoke_replay(state: dict[str, Any]) -> Any:
            try:
                sig = inspect.signature(replay_fn)
                params = list(sig.parameters.keys())
            except (TypeError, ValueError):
                params = []
            if "current_ui_state" in params:
                return _call_with_supported_kwargs(
                    replay_fn,
                    playbook,
                    current_ui_state=state,
                    resolver=_mock_dns_resolver,
                )
            if "ui_state" in params:
                return _call_with_supported_kwargs(
                    replay_fn,
                    playbook,
                    ui_state=state,
                    resolver=_mock_dns_resolver,
                )
            if "current_state" in params:
                return _call_with_supported_kwargs(
                    replay_fn,
                    playbook,
                    current_state=state,
                    resolver=_mock_dns_resolver,
                )
            if "state" in params:
                return _call_with_supported_kwargs(
                    replay_fn,
                    playbook,
                    state=state,
                    resolver=_mock_dns_resolver,
                )
            return replay_fn(playbook, state)

        match_res = _invoke_replay(matching_state)
        match_status = str(_get_field(match_res, "status", ""))
        match_fallback = bool(_get_field(match_res, "fallback_to_vision", False))

        drift_res = _invoke_replay(drifted_state)
        drift_status = str(_get_field(drift_res, "status", ""))
        drift_fallback = bool(_get_field(drift_res, "fallback_to_vision", False))
        drift_steps = _get_field(drift_res, "steps_executed", -1)

        clean_match_ok = not match_fallback and match_status != "fallback_to_vision"
        drift_ok = (
            drift_status == "fallback_to_vision"
            and drift_fallback is True
            and drift_steps == 0
        )

        cerebellum_details = {
            "replay_cost_usd": replay_cost,
            "provenance_sha256_present": prov_ok,
            "match_status": match_status,
            "match_fallback_to_vision": match_fallback,
            "drift_status": drift_status,
            "drift_fallback_to_vision": drift_fallback,
            "drift_steps_executed": drift_steps,
        }
        if not cost_ok:
            cerebellum_ok = False
            violations.append(f"cerebellum_zero_cost_and_drift_fallback:nonzero_cost:{replay_cost!r}")
        if not prov_ok:
            cerebellum_ok = False
            violations.append("cerebellum_zero_cost_and_drift_fallback:missing_provenance_sha256")
        if not clean_match_ok:
            cerebellum_ok = False
            violations.append(
                f"cerebellum_zero_cost_and_drift_fallback:matching_state_failed:{match_status!r}"
            )
        if not drift_ok:
            cerebellum_ok = False
            violations.append(
                "cerebellum_zero_cost_and_drift_fallback:drift_abort_failed:"
                f"status={drift_status!r},fallback={drift_fallback!r},steps={drift_steps!r}"
            )
    except Exception as exc:
        cerebellum_ok = False
        violations.append(f"cerebellum_zero_cost_and_drift_fallback:exception:{type(exc).__name__}:{exc}")
        cerebellum_details["error"] = str(exc)
    checks["cerebellum_zero_cost_and_drift_fallback"] = {
        "ok": cerebellum_ok,
        "details": cerebellum_details,
    }

    return checks, violations


def _cmd_platform_matrix(args: argparse.Namespace, *, as_json: bool) -> int:
    guard = _load_ssrf_guard_module()
    if guard is None:
        _emit(_missing_module_payload("platform-matrix", ["platform_matrix_ssrf_guard"]), as_json=as_json)
        return 2
    os_override = getattr(args, "os", None)
    report = _call_with_supported_kwargs(guard.probe_platform_matrix, os_override=os_override)
    payload = _to_plain_dict(report)
    _emit_cli_activation(
        phase="platform-matrix",
        before=f"os_override={os_override}",
        after=f"os={payload.get('os', os_override or 'host')}",
        receipt_id=f"frontier-cul-platform-matrix:{os_override or 'host'}",
        changed=False,
        detail={"os_override": os_override},
    )
    _emit(payload, as_json=as_json)
    return 0


def _cmd_ssrf_check(args: argparse.Namespace, *, as_json: bool) -> int:
    guard = _load_ssrf_guard_module()
    if guard is None:
        _emit(_missing_module_payload("ssrf-check", ["platform_matrix_ssrf_guard"]), as_json=as_json)
        return 2
    url = args.url
    redirect_chain = list(getattr(args, "redirect", None) or [])
    allow_loopback = list(getattr(args, "allow_loopback", None) or [])
    decision = _call_with_supported_kwargs(
        guard.check_ssrf_url,
        url,
        allow_loopback_hosts=allow_loopback,
        redirect_chain=redirect_chain,
    )
    payload = _to_plain_dict(decision)
    allowed = bool(getattr(decision, "allowed", payload.get("allowed", False)))
    _emit_cli_activation(
        phase="ssrf-check",
        before=f"url={url}",
        after=f"allowed={allowed}",
        receipt_id=f"frontier-cul-ssrf-check:{allowed}",
        changed=not allowed,
        detail={"allowed": allowed, "redirects": len(redirect_chain)},
    )
    _emit(payload, as_json=as_json)
    return 0 if allowed else 1


def _cmd_compile_playbook(args: argparse.Namespace, *, as_json: bool) -> int:
    compiler_mod = _load_playbook_compiler_module()
    if compiler_mod is None:
        _emit(
            _missing_module_payload("compile-playbook", ["cerebellum_playbook_compiler"]),
            as_json=as_json,
        )
        return 2

    traces_path = Path(args.traces_file)
    try:
        raw_text = traces_path.read_text(encoding="utf-8")
        traces = json.loads(raw_text)
    except OSError as exc:
        _emit(
            {
                "ok": False,
                "command": "compile-playbook",
                "error_type": type(exc).__name__,
                "error": f"Failed to read traces file {traces_path}: {exc}",
            },
            as_json=as_json,
        )
        return 1
    except json.JSONDecodeError as exc:
        _emit(
            {
                "ok": False,
                "command": "compile-playbook",
                "error_type": type(exc).__name__,
                "error": f"Invalid JSON in traces file {traces_path}: {exc}",
            },
            as_json=as_json,
        )
        return 1

    if not isinstance(traces, list):
        _emit(
            {
                "ok": False,
                "command": "compile-playbook",
                "error_type": "ValueError",
                "error": f"Traces file {traces_path} must contain a JSON array.",
            },
            as_json=as_json,
        )
        return 1

    compile_error_cls = getattr(compiler_mod, "PlaybookCompilationError", ValueError)
    try:
        compiler = compiler_mod.CerebellumPlaybookCompiler()
        playbook = _call_with_supported_kwargs(
            compiler.compile_from_traces,
            traces,
            playbook_id=args.playbook_id,
            min_repeats=args.min_repeats,
            allow_loopback_hosts=list(getattr(args, "allow_loopback", None) or []),
        )
    except (compile_error_cls, ValueError) as exc:
        _emit(
            {
                "ok": False,
                "command": "compile-playbook",
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1

    out_path_raw = getattr(args, "out", None)
    if out_path_raw:
        out_path = Path(out_path_raw)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(compiler.to_json(playbook), encoding="utf-8")

    payload = _to_plain_dict(playbook)
    _emit_cli_activation(
        phase="compile-playbook",
        before=f"traces={len(traces)}",
        after=f"playbook_id={args.playbook_id}",
        receipt_id=str(payload.get("provenance_sha256") or f"frontier-cul-compile:{args.playbook_id}"),
        changed=True,
        detail={"playbook_id": args.playbook_id, "trace_count": len(traces)},
    )
    _emit(payload, as_json=as_json)
    return 0


def _cmd_tab_gate(args: argparse.Namespace, *, as_json: bool) -> int:
    guard = _load_ssrf_guard_module()
    if guard is None:
        _emit(_missing_module_payload("tab-gate", ["platform_matrix_ssrf_guard"]), as_json=as_json)
        return 2

    state_file_raw = getattr(args, "state_file", None)
    state_path = Path(state_file_raw) if state_file_raw else None
    controller_cls = guard.TabPauseController

    try:
        if state_path is not None and state_path.exists():
            raw_state = json.loads(state_path.read_text(encoding="utf-8"))
            controller = controller_cls.from_dict(raw_state)
        else:
            controller = controller_cls()

        action = args.action
        tab_id = args.tab_id
        url = getattr(args, "url", "") or ""
        wall_type = getattr(args, "wall_type", "payment") or "payment"
        reason = getattr(args, "reason", "") or ""
        approver = getattr(args, "approver", "human") or "human"

        if action == "register":
            if hasattr(controller, "register_tab"):
                _call_with_supported_kwargs(controller.register_tab, tab_id, url=url)
            else:
                _call_with_supported_kwargs(controller.register, tab_id, url=url)
        elif action == "pause":
            _call_with_supported_kwargs(
                controller.trigger_hard_wall,
                tab_id,
                wall_type=wall_type,
                reason=reason,
                url=url,
            )
        elif action == "approve":
            _call_with_supported_kwargs(
                controller.approve_tab,
                tab_id,
                approver=approver,
                reason=reason,
            )
        elif action == "resume":
            _call_with_supported_kwargs(
                controller.resume_autonomous,
                tab_id,
                reason=reason,
            )
        elif action == "abort":
            _call_with_supported_kwargs(
                controller.abort_tab,
                tab_id,
                reason=reason,
            )
        elif action == "status":
            pass
        else:
            raise ValueError(f"Unknown tab-gate action: {action!r}")

        if state_path is not None:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(
                json.dumps(controller.to_dict(), indent=2, sort_keys=True),
                encoding="utf-8",
            )

        snapshot = controller.snapshot()
        tab_entry = _extract_tab_dict(snapshot, tab_id)
    except (ValueError, KeyError, OSError, json.JSONDecodeError) as exc:
        _emit(
            {
                "ok": False,
                "command": "tab-gate",
                "action": getattr(args, "action", None),
                "tab_id": getattr(args, "tab_id", None),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
            as_json=as_json,
        )
        return 1

    changed = args.action != "status"
    _emit_cli_activation(
        phase=f"tab-gate:{args.action}",
        before=f"tab={args.tab_id}",
        after=f"action={args.action}",
        receipt_id=f"frontier-cul-tab-gate:{args.tab_id}:{args.action}",
        changed=changed,
        detail={"tab_id": args.tab_id, "action": args.action},
    )
    payload: dict[str, Any] = {
        "ok": True,
        "command": "tab-gate",
        "action": args.action,
        "tab_id": args.tab_id,
        "snapshot": snapshot,
        "tab": tab_entry,
    }
    _emit(payload, as_json=as_json)
    return 0


def _cmd_verify(args: argparse.Namespace, *, as_json: bool) -> int:
    fail_on_violation = bool(getattr(args, "fail_on_violation", False))
    guard = _load_ssrf_guard_module()
    compiler_mod = _load_playbook_compiler_module()

    missing: list[str] = []
    if guard is None:
        missing.append("platform_matrix_ssrf_guard")
    if compiler_mod is None:
        missing.append("cerebellum_playbook_compiler")

    if missing:
        checks: dict[str, Any] = {}
        violations = [f"missing_module:{name}" for name in missing]
        receipt_sha256 = _canonical_sha256({"checks": checks, "violations": violations})
        report = {
            "ok": False,
            "available": False,
            "missing_modules": missing,
            "checks": checks,
            "violations": violations,
            "receipt_sha256": receipt_sha256,
        }
        _emit_cli_activation(
            phase="verify",
            before="modules=missing",
            after=f"missing={','.join(missing)}",
            receipt_id=receipt_sha256,
            changed=False,
            detail={"missing_modules": missing},
        )
        _emit(report, as_json=as_json)
        return 1 if fail_on_violation else 2

    checks, violations = _run_verify_suite(guard, compiler_mod)
    ok = not violations
    receipt_sha256 = _canonical_sha256({"checks": checks, "violations": violations})
    report = {
        "ok": ok,
        "available": True,
        "checks": checks,
        "violations": violations,
        "receipt_sha256": receipt_sha256,
    }
    _emit_cli_activation(
        phase="verify",
        before="invariants=4",
        after=f"ok={ok},violations={len(violations)}",
        receipt_id=receipt_sha256,
        changed=ok,
        detail={"ok": ok, "violation_count": len(violations)},
    )
    _emit(report, as_json=as_json)
    if ok:
        return 0
    return 1 if fail_on_violation else 0


def _cmd_status(args: argparse.Namespace, *, as_json: bool) -> int:
    guard = _load_ssrf_guard_module()
    compiler_mod = _load_playbook_compiler_module()
    ready = bool(guard is not None and compiler_mod is not None)
    platform_matrix = (
        _to_plain_dict(guard.probe_platform_matrix()) if guard is not None else None
    )
    payload: dict[str, Any] = {
        "command": "frontier-cul-hardening",
        "modules": {
            "platform_matrix_ssrf_guard": guard is not None,
            "cerebellum_playbook_compiler": compiler_mod is not None,
        },
        "platform_matrix": platform_matrix,
        "playbook_schema_version": "CerebellumPlaybookV1" if compiler_mod is not None else None,
        "ready": ready,
    }
    _emit_cli_activation(
        phase="status",
        before="ready=unknown",
        after=f"ready={ready}",
        receipt_id=f"frontier-cul-status:{ready}",
        changed=False,
        detail={"ready": ready},
    )
    _emit(payload, as_json=as_json)
    return 0


def cmd_frontier_cul_hardening(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "frontier_cul_hardening_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))

    if subcmd == "platform-matrix":
        return _cmd_platform_matrix(args, as_json=as_json)
    if subcmd == "ssrf-check":
        return _cmd_ssrf_check(args, as_json=as_json)
    if subcmd == "compile-playbook":
        return _cmd_compile_playbook(args, as_json=as_json)
    if subcmd == "tab-gate":
        return _cmd_tab_gate(args, as_json=as_json)
    if subcmd == "verify":
        return _cmd_verify(args, as_json=as_json)
    if subcmd == "status":
        return _cmd_status(args, as_json=as_json)

    print(f"frontier-cul-hardening error: unknown subcommand {subcmd!r}", file=sys.stderr)
    return 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_root = subparsers.add_parser(
        "frontier-cul-hardening",
        help="Ghost Hands hardening: Cross-OS Platform Matrix, S0 SSRF Guard, Per-Tab Tier-B Pause & $0 Cerebellum Playbooks",
    )
    p_root.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_root.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="status")
    sub = p_root.add_subparsers(dest="frontier_cul_hardening_cmd")

    p_matrix = sub.add_parser(
        "platform-matrix",
        help="Probe cross-OS Ghost Hands capability matrix honesty.",
    )
    p_matrix.add_argument(
        "--os",
        choices=("windows", "linux", "macos"),
        default=None,
        help="Optional OS override to probe.",
    )
    p_matrix.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_matrix.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="platform-matrix")

    p_ssrf = sub.add_parser(
        "ssrf-check",
        help="Evaluate a URL and optional redirect chain against the S0 SSRF guard.",
    )
    p_ssrf.add_argument("url", help="Target URL to check.")
    p_ssrf.add_argument(
        "--redirect",
        action="append",
        default=[],
        help="Redirect hop URL (repeatable).",
    )
    p_ssrf.add_argument(
        "--allow-loopback",
        action="append",
        default=[],
        help="Loopback host explicitly allowed (repeatable).",
    )
    p_ssrf.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_ssrf.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="ssrf-check")

    p_compile = sub.add_parser(
        "compile-playbook",
        help="Compile repeated UI traces into a $0 deterministic Cerebellum playbook.",
    )
    p_compile.add_argument(
        "--traces-file",
        required=True,
        help="Path to JSON file containing an array of trace objects.",
    )
    p_compile.add_argument(
        "--playbook-id",
        default="compiled_playbook",
        help="Identifier for the compiled playbook (default: compiled_playbook).",
    )
    p_compile.add_argument(
        "--min-repeats",
        type=int,
        default=3,
        help="Minimum repeated traces required for compilation (default: 3).",
    )
    p_compile.add_argument(
        "--allow-loopback",
        action="append",
        default=[],
        help="Loopback host explicitly allowed (repeatable).",
    )
    p_compile.add_argument(
        "--out",
        default=None,
        help="Optional output path to write compiled playbook JSON.",
    )
    p_compile.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_compile.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="compile-playbook")

    p_tab = sub.add_parser(
        "tab-gate",
        help="Manage per-tab Tier-B pause gate state.",
    )
    p_tab.add_argument("--tab-id", required=True, help="Target tab identifier.")
    p_tab.add_argument(
        "--action",
        required=True,
        choices=("register", "pause", "approve", "resume", "abort", "status"),
        help="Tab gate transition action.",
    )
    p_tab.add_argument("--url", default="", help="Optional tab URL.")
    p_tab.add_argument("--wall-type", default="payment", help="Hard wall type (default: payment).")
    p_tab.add_argument("--reason", default="", help="Optional reason for action.")
    p_tab.add_argument("--approver", default="human", help="Approver identity (default: human).")
    p_tab.add_argument(
        "--state-file",
        default=None,
        help="Optional JSON persistence file for TabPauseController state.",
    )
    p_tab.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_tab.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="tab-gate")

    p_verify = sub.add_parser(
        "verify",
        help="Run deterministic zero-network self-verification suite for all 4 invariants.",
    )
    p_verify.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_verify.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit 1 when any invariant fails or required modules are missing.",
    )
    p_verify.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="verify")

    p_status = sub.add_parser(
        "status",
        help="Report module availability and current platform matrix status.",
    )
    p_status.add_argument("--json", action="store_true", help="Pretty-print JSON output.")
    p_status.set_defaults(func=cmd_frontier_cul_hardening, frontier_cul_hardening_cmd="status")

    return p_root


COMMAND_SPEC = CommandSpec(
    name="frontier-cul-hardening",
    help="Ghost Hands hardening: Cross-OS Platform Matrix, S0 SSRF Guard, Per-Tab Tier-B Pause & $0 Cerebellum Playbooks",
    register_parser=register_parser,
    handler=cmd_frontier_cul_hardening,
    group="frontier",
)
