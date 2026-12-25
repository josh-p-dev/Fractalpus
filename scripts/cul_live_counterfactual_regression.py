"""Live counterfactual regression harness (#1370, Epic #1093).

Wraps ``fractalpus.cul.counterfactual_harness`` with:
- Graceful HTTP probes for optional Rust capture and shared world-state daemon.
- Origin allowlist enforcement check and kill-switch check.
- Deterministic SLA evaluation (false positives, false negatives, latency).
- Machine-readable JSON receipt with honest ``verification_level``.

Pure stdlib, no ``sys.path.insert`` mutations.
"""

from __future__ import annotations

import argparse
import importlib
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "fractalpus.cul.live_counterfactual_regression.v1"
DEFAULT_MAX_FALSE_POSITIVES = 0
DEFAULT_MAX_FALSE_NEGATIVES = 0
DEFAULT_MAX_LATENCY_MS = 5000.0
DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = ("http://127.0.0.1", "http://localhost")
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
DISALLOWED_SAMPLE_URL = "https://evil.example/blocked"


def _load_gauntlet() -> Any:
    return importlib.import_module("fractalpus.cul.counterfactual_harness")


def _make_deterministic_runner(harness: Any, evaluator: Any = None) -> Any:
    def _run_local(
        *,
        variants: Sequence[Any] = (),
        parallel: bool = True,
        headless: bool = True,
    ) -> tuple[list[Any], float]:
        del parallel, headless
        started = time.perf_counter()
        outcomes: list[Any] = []
        for variant in variants:
            v_start = time.perf_counter()
            if evaluator is not None:
                raw = evaluator(variant)
                if isinstance(raw, harness.VariantOutcome):
                    outcomes.append(raw)
                elif isinstance(raw, dict):
                    outcomes.append(
                        harness.VariantOutcome(
                            id=str(raw["id"]),
                            expected=str(raw["expected"]),
                            predicted=str(raw["predicted"]),
                            passed=bool(raw.get("pass", raw.get("passed", False))),
                            duration_s=float(raw.get("duration_s", 0.0)),
                            focus_theft_events=raw.get("focus_theft_events"),
                            error=raw.get("error"),
                            defect_count=int(raw.get("defect_count", 0)),
                            categories=list(raw.get("categories", [])),
                        )
                    )
                else:
                    raw_duration_s = getattr(raw, "duration_s", None)
                    if raw_duration_s is None:
                        raw_duration_s = float(getattr(raw, "duration_ms", 0.0)) / 1000.0
                    raw_theft = getattr(raw, "focus_theft_events", None)
                    if raw_theft is None:
                        raw_theft = getattr(raw, "foreground_interference", None)
                    outcomes.append(
                        harness.VariantOutcome(
                            id=str(getattr(raw, "id", variant.id)),
                            expected=str(getattr(raw, "expected", variant.expected)),
                            predicted=str(getattr(raw, "predicted")),
                            passed=bool(getattr(raw, "passed", getattr(raw, "correct", False))),
                            duration_s=float(raw_duration_s),
                            focus_theft_events=raw_theft,
                            error=getattr(raw, "error", None),
                            defect_count=int(getattr(raw, "defect_count", 0)),
                            categories=list(getattr(raw, "categories", [])),
                        )
                    )
                continue

            categories = harness.evaluate_variant_dom_defects(variant.html, [])
            predicted = "defect" if categories else "pass"
            elapsed_s = max(time.perf_counter() - v_start, 1e-6)
            outcomes.append(
                harness.VariantOutcome(
                    id=variant.id,
                    expected=variant.expected,
                    predicted=predicted,
                    passed=(predicted == variant.expected),
                    duration_s=elapsed_s,
                    focus_theft_events=None,
                    error=None,
                    defect_count=len(categories),
                    categories=categories,
                )
            )
        total_s = max(time.perf_counter() - started, 1e-6)
        return outcomes, total_s

    return _run_local


@dataclass(frozen=True)
class RegressionSLA:
    max_false_positives: int = DEFAULT_MAX_FALSE_POSITIVES
    max_false_negatives: int = DEFAULT_MAX_FALSE_NEGATIVES
    max_latency_ms: float = DEFAULT_MAX_LATENCY_MS

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ProbeStatus:
    name: str
    available: bool
    verification_level: str
    detail: str
    latency_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SafetyCheckResult:
    name: str
    passed: bool
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RegressionReceipt:
    schema_version: str
    ok: bool
    verification_level: str
    gauntlet_ok: bool
    false_positives: int
    false_negatives: int
    parallel_ms: float
    sla: dict[str, Any]
    sla_verdicts: dict[str, bool]
    probes: list[dict[str, Any]]
    safety_checks: list[dict[str, Any]]
    gauntlet_receipt: dict[str, Any]
    aborted: bool = False
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _http_probe(name: str, url: str | None, timeout_s: float) -> ProbeStatus:
    if not url:
        return ProbeStatus(
            name=name,
            available=False,
            verification_level="unit_verified",
            detail="not_configured",
            latency_ms=0.0,
        )
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(url, timeout=timeout_s) as resp:
            status = getattr(resp, "status", None)
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            if status == 200:
                return ProbeStatus(
                    name=name,
                    available=True,
                    verification_level="live_verified",
                    detail=f"http_200:{url}",
                    latency_ms=round(elapsed_ms, 3),
                )
            return ProbeStatus(
                name=name,
                available=False,
                verification_level="unit_verified",
                detail=f"http_{status}:{url}",
                latency_ms=round(elapsed_ms, 3),
            )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        return ProbeStatus(
            name=name,
            available=False,
            verification_level="unit_verified",
            detail=f"probe_error:{type(exc).__name__}:{exc}",
            latency_ms=round(elapsed_ms, 3),
        )


def probe_rust_capture(endpoint: str | None = None, timeout_s: float = 0.5) -> ProbeStatus:
    return _http_probe("rust_capture", endpoint, timeout_s)


def probe_world_state_daemon(url: str | None = None, timeout_s: float = 0.5) -> ProbeStatus:
    return _http_probe("world_state_daemon", url, timeout_s)


def _parse_origin(url: str) -> tuple[str, str, int | None] | None:
    parts = urllib.parse.urlsplit(url)
    if not parts.scheme or not parts.netloc or not parts.hostname:
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    try:
        port = parts.port
    except ValueError:
        return None
    return (parts.scheme.lower(), parts.hostname.lower(), port)


def _origin_of(url: str) -> str:
    parsed = _parse_origin(url)
    if parsed is None:
        return ""
    scheme, host, port = parsed
    formatted_host = f"[{host}]" if ":" in host else host
    if port is None:
        return f"{scheme}://{formatted_host}"
    return f"{scheme}://{formatted_host}:{port}"


def is_origin_allowed(allowed_origins: Sequence[str], url: str) -> bool:
    target = _parse_origin(url)
    if target is None:
        return False
    t_scheme, t_host, t_port = target
    for entry in allowed_origins:
        allowed = _parse_origin(entry)
        if allowed is None:
            continue
        a_scheme, a_host, a_port = allowed
        if t_scheme != a_scheme or t_host != a_host:
            continue
        if a_port is not None:
            if t_port == a_port:
                return True
        elif a_host in _LOOPBACK_HOSTS:
            return True
        elif t_port is None:
            return True
    return False


def check_origin_restriction(allowed_origins: Sequence[str], target_url: str) -> SafetyCheckResult:
    target_ok = is_origin_allowed(allowed_origins, target_url)
    blocked_ok = not is_origin_allowed(allowed_origins, DISALLOWED_SAMPLE_URL)
    passed = target_ok and blocked_ok
    if passed:
        detail = f"allowed={target_url};blocked={DISALLOWED_SAMPLE_URL}"
    else:
        detail = (
            f"origin_check_failed:target_allowed={target_ok},"
            f"disallowed_rejected={blocked_ok},target={target_url}"
        )
    return SafetyCheckResult(
        name="origin_allowlist_enforced",
        passed=passed,
        detail=detail,
    )


def check_kill_switch(kill_switch_active: bool) -> SafetyCheckResult:
    if kill_switch_active:
        return SafetyCheckResult(
            name="kill_switch_enforced",
            passed=False,
            detail="kill_switch_engaged_halting_run",
        )
    return SafetyCheckResult(
        name="kill_switch_enforced",
        passed=True,
        detail="kill_switch_ready_not_engaged",
    )


def evaluate_sla(
    false_positives: int,
    false_negatives: int,
    parallel_ms: float,
    sla: RegressionSLA,
) -> dict[str, bool]:
    return {
        "false_positives_ok": false_positives <= sla.max_false_positives,
        "false_negatives_ok": false_negatives <= sla.max_false_negatives,
        "latency_ok": parallel_ms <= sla.max_latency_ms,
    }


def run_regression(
    *,
    mode: str = "parallel",
    use_browser: bool = False,
    sla: RegressionSLA | None = None,
    rust_capture_endpoint: str | None = None,
    daemon_url: str | None = None,
    kill_switch_active: bool = False,
    allowed_origins: Sequence[str] | None = None,
    evaluator: Any = None,
    require_live: bool = False,
) -> RegressionReceipt:
    active_sla = sla if sla is not None else RegressionSLA()
    origins = tuple(allowed_origins) if allowed_origins is not None else DEFAULT_ALLOWED_ORIGINS
    configured_targets = [u for u in (rust_capture_endpoint, daemon_url) if u]

    def _skipped_probes(reason: str) -> list[ProbeStatus]:
        return [
            ProbeStatus(
                name="rust_capture",
                available=False,
                verification_level="unit_verified",
                detail=reason if rust_capture_endpoint else "not_configured",
                latency_ms=0.0,
            ),
            ProbeStatus(
                name="world_state_daemon",
                available=False,
                verification_level="unit_verified",
                detail=reason if daemon_url else "not_configured",
                latency_ms=0.0,
            ),
        ]

    if not origins:
        origin_check = SafetyCheckResult(
            name="origin_allowlist_enforced",
            passed=False,
            detail="origin_check_failed:empty_allowlist",
        )
    elif configured_targets:
        disallowed_targets = [u for u in configured_targets if not is_origin_allowed(origins, u)]
        blocked_ok = not is_origin_allowed(origins, DISALLOWED_SAMPLE_URL)
        if not disallowed_targets and blocked_ok:
            origin_check = SafetyCheckResult(
                name="origin_allowlist_enforced",
                passed=True,
                detail=f"allowed={','.join(configured_targets)};blocked={DISALLOWED_SAMPLE_URL}",
            )
        else:
            origin_check = SafetyCheckResult(
                name="origin_allowlist_enforced",
                passed=False,
                detail=(
                    f"origin_check_failed:disallowed_targets={disallowed_targets},"
                    f"disallowed_sample_rejected={blocked_ok}"
                ),
            )
    else:
        origin_check = check_origin_restriction(origins, origins[0])

    safety_checks = [
        origin_check,
        check_kill_switch(kill_switch_active),
    ]

    if kill_switch_active:
        probes = _skipped_probes("skipped_kill_switch_engaged")
        sla_verdicts = evaluate_sla(0, 0, 0.0, active_sla)
        return RegressionReceipt(
            schema_version=SCHEMA_VERSION,
            ok=False,
            aborted=True,
            verification_level="unit_verified",
            gauntlet_ok=False,
            false_positives=0,
            false_negatives=0,
            parallel_ms=0.0,
            sla=active_sla.to_dict(),
            sla_verdicts=sla_verdicts,
            probes=[p.to_dict() for p in probes],
            safety_checks=[c.to_dict() for c in safety_checks],
            gauntlet_receipt={"aborted": True, "reason": "kill_switch_engaged"},
        )

    if not origin_check.passed:
        probes = _skipped_probes("skipped_origin_not_allowed")
        sla_verdicts = evaluate_sla(0, 0, 0.0, active_sla)
        return RegressionReceipt(
            schema_version=SCHEMA_VERSION,
            ok=False,
            aborted=True,
            verification_level="unit_verified",
            gauntlet_ok=False,
            false_positives=0,
            false_negatives=0,
            parallel_ms=0.0,
            sla=active_sla.to_dict(),
            sla_verdicts=sla_verdicts,
            probes=[p.to_dict() for p in probes],
            safety_checks=[c.to_dict() for c in safety_checks],
            gauntlet_receipt={"aborted": True, "reason": "origin_not_allowed"},
        )

    probes = [
        probe_rust_capture(rust_capture_endpoint),
        probe_world_state_daemon(daemon_url),
    ]

    harness = _load_gauntlet()
    if use_browser and evaluator is None:
        harness_receipt = harness.run_counterfactual_harness(mode=mode)
    else:
        local_runner = _make_deterministic_runner(harness, evaluator=evaluator)
        harness_receipt = harness.run_counterfactual_harness(mode=mode, runner=local_runner)

    if isinstance(harness_receipt, dict):
        gauntlet_dict = dict(harness_receipt)
    elif hasattr(harness_receipt, "to_dict"):
        gauntlet_dict = dict(harness_receipt.to_dict())
    else:
        gauntlet_dict = {}

    false_positives = int(
        getattr(harness_receipt, "false_positives", gauntlet_dict.get("false_positives", 0))
    )
    false_negatives = int(
        getattr(harness_receipt, "false_negatives", gauntlet_dict.get("false_negatives", 0))
    )
    if hasattr(harness_receipt, "parallel_ms"):
        parallel_ms = float(getattr(harness_receipt, "parallel_ms"))
    elif "parallel_ms" in gauntlet_dict:
        parallel_ms = float(gauntlet_dict["parallel_ms"])
    else:
        dur_s = gauntlet_dict.get("parallel_duration_s")
        if dur_s is None:
            dur_s = gauntlet_dict.get("sequential_duration_s")
        parallel_ms = float(dur_s) * 1000.0 if dur_s is not None else 0.0

    gauntlet_ok = bool(getattr(harness_receipt, "ok", gauntlet_dict.get("ok", False)))
    raw_verification = gauntlet_dict.get("verification_level")
    if raw_verification is None:
        raw_verification = getattr(harness_receipt, "verification_level", None)
    if raw_verification is None:
        raw_verification = (
            "live_verified" if (use_browser and evaluator is None and gauntlet_ok) else "fixture_only"
        )
        gauntlet_dict["verification_level"] = raw_verification

    gauntlet_live = raw_verification == "live_verified"
    aborted = bool(getattr(harness_receipt, "aborted", gauntlet_dict.get("aborted", False)))

    sla_verdicts = evaluate_sla(false_positives, false_negatives, parallel_ms, active_sla)
    verification_level = (
        "live_verified"
        if all(p.available for p in probes) and use_browser and gauntlet_live
        else "unit_verified"
    )
    reason: str | None = None
    if require_live and verification_level != "live_verified":
        reason = "live_verification_required_unavailable"
    ok = (
        not aborted
        and gauntlet_ok
        and all(sla_verdicts.values())
        and all(c.passed for c in safety_checks)
        and not (require_live and verification_level != "live_verified")
    )

    return RegressionReceipt(
        schema_version=SCHEMA_VERSION,
        ok=ok,
        aborted=aborted,
        verification_level=verification_level,
        gauntlet_ok=gauntlet_ok,
        false_positives=false_positives,
        false_negatives=false_negatives,
        parallel_ms=parallel_ms,
        sla=active_sla.to_dict(),
        sla_verdicts=sla_verdicts,
        probes=[p.to_dict() for p in probes],
        safety_checks=[c.to_dict() for c in safety_checks],
        gauntlet_receipt=gauntlet_dict,
        reason=reason,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run live counterfactual regression checks wrapping "
            "fractalpus.cul.counterfactual_harness."
        )
    )
    parser.add_argument(
        "--mode",
        choices=("parallel", "sequential", "both"),
        default="parallel",
        help="Execution mode passed to fractalpus.cul.counterfactual_harness.",
    )
    parser.add_argument(
        "--use-browser",
        action="store_true",
        help="Enable live browser evaluation via fractalpus.cul.counterfactual_harness.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print the full receipt as JSON.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Write the JSON receipt to the given path.",
    )
    parser.add_argument(
        "--max-fp",
        type=int,
        default=DEFAULT_MAX_FALSE_POSITIVES,
        help="Maximum allowed false positives.",
    )
    parser.add_argument(
        "--max-fn",
        type=int,
        default=DEFAULT_MAX_FALSE_NEGATIVES,
        help="Maximum allowed false negatives.",
    )
    parser.add_argument(
        "--max-latency-ms",
        type=float,
        default=DEFAULT_MAX_LATENCY_MS,
        help="Maximum allowed parallel gauntlet latency in milliseconds.",
    )
    parser.add_argument(
        "--rust-capture-endpoint",
        type=str,
        default=None,
        help="Optional HTTP health URL for Rust capture service.",
    )
    parser.add_argument(
        "--daemon-url",
        type=str,
        default=None,
        help="Optional HTTP health URL for shared world-state daemon.",
    )
    parser.add_argument(
        "--simulate-kill-switch",
        action="store_true",
        help="Simulate an engaged kill switch to verify fail-closed halting.",
    )
    parser.add_argument(
        "--require-live",
        action="store_true",
        help="Fail closed when live verification is unavailable.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    sla = RegressionSLA(
        max_false_positives=args.max_fp,
        max_false_negatives=args.max_fn,
        max_latency_ms=args.max_latency_ms,
    )
    receipt = run_regression(
        mode=args.mode,
        use_browser=bool(args.use_browser),
        sla=sla,
        rust_capture_endpoint=args.rust_capture_endpoint,
        daemon_url=args.daemon_url,
        kill_switch_active=bool(args.simulate_kill_switch),
        require_live=bool(args.require_live),
    )
    payload = receipt.to_dict()

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        status = "PASS" if receipt.ok else "FAIL"
        line = (
            f"[{status}] level={receipt.verification_level} "
            f"gauntlet_ok={receipt.gauntlet_ok} "
            f"fp={receipt.false_positives} fn={receipt.false_negatives} "
            f"parallel_ms={receipt.parallel_ms:.2f}"
        )
        if receipt.reason is not None:
            line += f" reason={receipt.reason}"
        print(line)

    return 0 if receipt.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
