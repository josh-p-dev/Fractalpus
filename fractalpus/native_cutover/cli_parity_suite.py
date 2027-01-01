"""Cross-OS Pure-Blood Native CLI Subcommand Parity & Regression Suite.

Runs paired native and Python CLI invocations across structured subcommand
contracts (valid args, invalid args with non-zero expected exit codes, and
expected JSON output keys), enforces fail-closed exit-code, schema, type, and
recursive value parity without short-circuiting, and emits BOM-less UTF-8 JSON
receipts with UTC ISO-8601 timestamps (Python 3.10+ compatible).
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
_MISSING_SENTINEL = "<missing>"
_PRESENT_SENTINEL = "<present>"


def _utc_now_iso() -> str:
    """Return an ISO-8601 UTC timestamp compatible with Python 3.10+."""
    return datetime.now(timezone.utc).isoformat()


def _json_safe_value(value: Any) -> Any:
    """Convert arbitrary values into JSON-serializable representations."""
    try:
        json.dumps(value)
    except TypeError:
        return repr(value)
    return value


@dataclass(frozen=True)
class CliParityCase:
    """Contract case defining a single paired native-vs-Python CLI check."""

    case_id: str
    subcommand: str
    args: tuple[str, ...]
    expected_exit_code: int = 0
    expected_json_keys: tuple[str, ...] = ()
    expect_json: bool = True
    description: str = ""


@dataclass(frozen=True)
class CliExecutionResult:
    """Captured stdout, stderr, exit code, and timing of one CLI invocation."""

    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_ms: float = 0.0


@dataclass(frozen=True)
class CliParityDiff:
    """Structured record of a single parity divergence for a subcommand case."""

    subcommand: str
    case_id: str
    field: str
    expected: Any
    actual: Any
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "subcommand": self.subcommand,
            "case_id": self.case_id,
            "field": self.field,
            "expected": _json_safe_value(self.expected),
            "actual": _json_safe_value(self.actual),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CliParityCaseReceipt:
    """Parity evaluation receipt for a single CLI subcommand case."""

    case_id: str
    subcommand: str
    args: tuple[str, ...]
    parity_ok: bool
    native_exit_code: int
    python_exit_code: int
    expected_exit_code: int
    missing_json_keys: tuple[str, ...]
    extra_json_keys: tuple[str, ...]
    divergent_fields: tuple[CliParityDiff, ...]
    native_duration_ms: float
    python_duration_ms: float
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "subcommand": self.subcommand,
            "args": list(self.args),
            "parity_ok": self.parity_ok,
            "native_exit_code": self.native_exit_code,
            "python_exit_code": self.python_exit_code,
            "expected_exit_code": self.expected_exit_code,
            "missing_json_keys": list(self.missing_json_keys),
            "extra_json_keys": list(self.extra_json_keys),
            "divergent_fields": [d.to_dict() for d in self.divergent_fields],
            "native_duration_ms": self.native_duration_ms,
            "python_duration_ms": self.python_duration_ms,
            "error": self.error,
        }


@dataclass(frozen=True)
class CliParitySuiteReceipt:
    """Aggregate receipt produced by ``run_cli_parity_suite``."""

    schema_version: str
    platform: str
    total_cases: int
    passed_cases: int
    failed_cases: int
    all_parity_ok: bool
    case_receipts: tuple[CliParityCaseReceipt, ...]
    timestamp_utc: str

    def summary_dict(self) -> dict[str, Any]:
        """Return a compact summary suitable for embedding in benchmark receipts."""
        return {
            "schema_version": self.schema_version,
            "platform": self.platform,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "all_parity_ok": self.all_parity_ok,
            "failed_subcommands": [r.subcommand for r in self.case_receipts if not r.parity_ok],
            "timestamp_utc": self.timestamp_utc,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "platform": self.platform,
            "total_cases": self.total_cases,
            "passed_cases": self.passed_cases,
            "failed_cases": self.failed_cases,
            "all_parity_ok": self.all_parity_ok,
            "case_receipts": [r.to_dict() for r in self.case_receipts],
            "timestamp_utc": self.timestamp_utc,
        }

    def to_json(self, *, indent: int = 2) -> str:
        """Serialize the receipt to a BOM-less UTF-8 JSON string with trailing newline."""
        return json.dumps(self.to_dict(), indent=indent, sort_keys=True) + "\n"

    def write_json(self, path: Path, *, indent: int = 2) -> Path:
        """Write a BOM-less UTF-8 JSON receipt to ``path``."""
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.to_json(indent=indent), encoding="utf-8")
        return target


def default_cli_parity_cases() -> tuple[CliParityCase, ...]:
    """Return default CLI subcommand parity contract cases.

    Covers valid invocations, invalid-argument invocations expecting non-zero
    exit codes, and required JSON output keys across core subcommands.
    """
    return (
        CliParityCase(
            case_id="status_json_ok",
            subcommand="status",
            args=("status", "--json"),
            expected_exit_code=0,
            expected_json_keys=("status", "version"),
            expect_json=True,
            description="Valid status subcommand returning JSON health summary.",
        ),
        CliParityCase(
            case_id="doctor_json_ok",
            subcommand="doctor",
            args=("doctor", "--json"),
            expected_exit_code=0,
            expected_json_keys=("ok", "checks"),
            expect_json=True,
            description="Valid doctor subcommand returning JSON diagnostics.",
        ),
        CliParityCase(
            case_id="version_json_ok",
            subcommand="version",
            args=("version", "--json"),
            expected_exit_code=0,
            expected_json_keys=("version",),
            expect_json=True,
            description="Valid version subcommand returning JSON version payload.",
        ),
        CliParityCase(
            case_id="board_invalid_arg",
            subcommand="board",
            args=("board", "--unknown-flag-parity-check"),
            expected_exit_code=2,
            expected_json_keys=(),
            expect_json=False,
            description="Invalid flag on board subcommand must exit non-zero identically.",
        ),
    )


def _compare_values(
    subcommand: str,
    case_id: str,
    field_path: str,
    py_val: Any,
    nat_val: Any,
    missing_keys: list[str],
    extra_keys: list[str],
    diffs: list[CliParityDiff],
) -> None:
    """Recursively compare Python and native JSON values with strict type checks."""
    if type(py_val) is not type(nat_val):
        diffs.append(
            CliParityDiff(
                subcommand=subcommand,
                case_id=case_id,
                field=field_path,
                expected=py_val,
                actual=nat_val,
                reason=(
                    f"type mismatch: expected {type(py_val).__name__}, "
                    f"got {type(nat_val).__name__}"
                ),
            )
        )
        return

    if isinstance(py_val, dict):
        py_keys = set(py_val.keys())
        nat_keys = set(nat_val.keys())
        for key in sorted(py_keys | nat_keys):
            child_path = f"{field_path}.{key}" if field_path else str(key)
            if key not in nat_val:
                missing_keys.append(child_path)
                diffs.append(
                    CliParityDiff(
                        subcommand=subcommand,
                        case_id=case_id,
                        field=child_path,
                        expected=py_val[key],
                        actual=_MISSING_SENTINEL,
                        reason=f"key '{child_path}' missing from native payload",
                    )
                )
            elif key not in py_val:
                extra_keys.append(child_path)
                diffs.append(
                    CliParityDiff(
                        subcommand=subcommand,
                        case_id=case_id,
                        field=child_path,
                        expected=_MISSING_SENTINEL,
                        actual=nat_val[key],
                        reason=f"unexpected extra key '{child_path}' in native payload",
                    )
                )
            else:
                _compare_values(
                    subcommand,
                    case_id,
                    child_path,
                    py_val[key],
                    nat_val[key],
                    missing_keys,
                    extra_keys,
                    diffs,
                )
        return

    if isinstance(py_val, list):
        if len(py_val) != len(nat_val):
            diffs.append(
                CliParityDiff(
                    subcommand=subcommand,
                    case_id=case_id,
                    field=field_path,
                    expected=len(py_val),
                    actual=len(nat_val),
                    reason=f"list length mismatch: expected {len(py_val)}, got {len(nat_val)}",
                )
            )
        for idx in range(min(len(py_val), len(nat_val))):
            _compare_values(
                subcommand,
                case_id,
                f"{field_path}[{idx}]",
                py_val[idx],
                nat_val[idx],
                missing_keys,
                extra_keys,
                diffs,
            )
        return

    if py_val != nat_val:
        diffs.append(
            CliParityDiff(
                subcommand=subcommand,
                case_id=case_id,
                field=field_path,
                expected=py_val,
                actual=nat_val,
                reason="value mismatch",
            )
        )


def compare_cli_json_payloads(
    subcommand: str,
    case_id: str,
    python_payload: dict[str, Any],
    native_payload: dict[str, Any],
    expected_keys: tuple[str, ...] = (),
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[CliParityDiff, ...]]:
    """Fail-closed schema, type, and recursive value comparison of CLI JSON payloads.

    Returns ``(missing_keys, extra_keys, divergent_fields)``.
    Checks ``expected_keys`` on both payloads so even a key omitted by both
    runners fails closed.
    """
    missing_keys: list[str] = []
    extra_keys: list[str] = []
    diffs: list[CliParityDiff] = []

    py_keys = set(python_payload.keys())
    nat_keys = set(native_payload.keys())
    exp_keys = set(expected_keys)

    for key in sorted(exp_keys | py_keys | nat_keys):
        in_py = key in py_keys
        in_nat = key in nat_keys
        in_exp = key in exp_keys

        if in_exp and not in_py and not in_nat:
            missing_keys.append(key)
            diffs.append(
                CliParityDiff(
                    subcommand=subcommand,
                    case_id=case_id,
                    field=key,
                    expected=_PRESENT_SENTINEL,
                    actual=_MISSING_SENTINEL,
                    reason=(
                        f"required expected key '{key}' missing from both "
                        "python and native payloads"
                    ),
                )
            )
        elif not in_nat and in_py:
            missing_keys.append(key)
            reason = (
                f"required expected key '{key}' missing from native payload"
                if in_exp
                else f"key '{key}' missing from native payload"
            )
            diffs.append(
                CliParityDiff(
                    subcommand=subcommand,
                    case_id=case_id,
                    field=key,
                    expected=python_payload[key],
                    actual=_MISSING_SENTINEL,
                    reason=reason,
                )
            )
        elif not in_py and in_nat:
            if in_exp:
                missing_keys.append(key)
                diffs.append(
                    CliParityDiff(
                        subcommand=subcommand,
                        case_id=case_id,
                        field=key,
                        expected=_PRESENT_SENTINEL,
                        actual=_MISSING_SENTINEL,
                        reason=f"required expected key '{key}' missing from python payload",
                    )
                )
            extra_keys.append(key)
            diffs.append(
                CliParityDiff(
                    subcommand=subcommand,
                    case_id=case_id,
                    field=key,
                    expected=_MISSING_SENTINEL,
                    actual=native_payload[key],
                    reason=f"unexpected extra key '{key}' in native payload",
                )
            )
        else:
            _compare_values(
                subcommand,
                case_id,
                key,
                python_payload[key],
                native_payload[key],
                missing_keys,
                extra_keys,
                diffs,
            )

    return tuple(missing_keys), tuple(extra_keys), tuple(diffs)


def _parse_json_object(
    raw_stdout: str,
    side: str,
    subcommand: str,
    case_id: str,
) -> tuple[dict[str, Any] | None, CliParityDiff | None, str | None]:
    """Parse stdout as a JSON object (dict), failing closed on invalid or non-dict JSON."""
    try:
        parsed = json.loads(raw_stdout)
    except json.JSONDecodeError as exc:
        msg = f"{subcommand}: invalid {side} JSON stdout: {exc.msg}"
        diff = CliParityDiff(
            subcommand=subcommand,
            case_id=case_id,
            field="stdout",
            expected="valid JSON object",
            actual=raw_stdout,
            reason=msg,
        )
        return None, diff, msg

    if not isinstance(parsed, dict):
        msg = (
            f"{subcommand}: expected JSON object root from {side}, "
            f"got {type(parsed).__name__}"
        )
        diff = CliParityDiff(
            subcommand=subcommand,
            case_id=case_id,
            field="stdout",
            expected="dict",
            actual=type(parsed).__name__,
            reason=msg,
        )
        return None, diff, msg

    return parsed, None, None


def _evaluate_case(
    case: CliParityCase,
    native_runner: Callable[[CliParityCase], CliExecutionResult],
    python_runner: Callable[[CliParityCase], CliExecutionResult],
) -> CliParityCaseReceipt:
    """Execute and evaluate a single parity case, failing closed on any error."""
    missing_keys: tuple[str, ...] = ()
    extra_keys: tuple[str, ...] = ()
    diffs: list[CliParityDiff] = []
    errors: list[str] = []

    try:
        py_result = python_runner(case)
    except Exception as exc:  # noqa: BLE001 - fail-closed per-case capture
        msg = f"{case.subcommand}: python runner raised {type(exc).__name__}: {exc}"
        return CliParityCaseReceipt(
            case_id=case.case_id,
            subcommand=case.subcommand,
            args=case.args,
            parity_ok=False,
            native_exit_code=-1,
            python_exit_code=-1,
            expected_exit_code=case.expected_exit_code,
            missing_json_keys=(),
            extra_json_keys=(),
            divergent_fields=(
                CliParityDiff(
                    subcommand=case.subcommand,
                    case_id=case.case_id,
                    field="runner",
                    expected="python CliExecutionResult",
                    actual=type(exc).__name__,
                    reason=msg,
                ),
            ),
            native_duration_ms=0.0,
            python_duration_ms=0.0,
            error=msg,
        )

    try:
        nat_result = native_runner(case)
    except Exception as exc:  # noqa: BLE001 - fail-closed per-case capture
        msg = f"{case.subcommand}: native runner raised {type(exc).__name__}: {exc}"
        return CliParityCaseReceipt(
            case_id=case.case_id,
            subcommand=case.subcommand,
            args=case.args,
            parity_ok=False,
            native_exit_code=-1,
            python_exit_code=py_result.exit_code,
            expected_exit_code=case.expected_exit_code,
            missing_json_keys=(),
            extra_json_keys=(),
            divergent_fields=(
                CliParityDiff(
                    subcommand=case.subcommand,
                    case_id=case.case_id,
                    field="runner",
                    expected="native CliExecutionResult",
                    actual=type(exc).__name__,
                    reason=msg,
                ),
            ),
            native_duration_ms=0.0,
            python_duration_ms=py_result.duration_ms,
            error=msg,
        )

    if py_result.exit_code != case.expected_exit_code:
        diffs.append(
            CliParityDiff(
                subcommand=case.subcommand,
                case_id=case.case_id,
                field="python_exit_code",
                expected=case.expected_exit_code,
                actual=py_result.exit_code,
                reason=(
                    f"{case.subcommand}: python exit code {py_result.exit_code} "
                    f"!= expected {case.expected_exit_code}"
                ),
            )
        )

    if nat_result.exit_code != case.expected_exit_code:
        diffs.append(
            CliParityDiff(
                subcommand=case.subcommand,
                case_id=case.case_id,
                field="native_exit_code",
                expected=case.expected_exit_code,
                actual=nat_result.exit_code,
                reason=(
                    f"{case.subcommand}: native exit code {nat_result.exit_code} "
                    f"!= expected {case.expected_exit_code}"
                ),
            )
        )

    if nat_result.exit_code != py_result.exit_code:
        diffs.append(
            CliParityDiff(
                subcommand=case.subcommand,
                case_id=case.case_id,
                field="exit_code",
                expected=py_result.exit_code,
                actual=nat_result.exit_code,
                reason=(
                    f"{case.subcommand}: native exit code {nat_result.exit_code} "
                    f"!= python exit code {py_result.exit_code}"
                ),
            )
        )

    if case.expect_json:
        py_payload, py_json_diff, py_err = _parse_json_object(
            py_result.stdout, "python", case.subcommand, case.case_id
        )
        nat_payload, nat_json_diff, nat_err = _parse_json_object(
            nat_result.stdout, "native", case.subcommand, case.case_id
        )
        if py_json_diff is not None:
            diffs.append(py_json_diff)
        if py_err is not None:
            errors.append(py_err)
        if nat_json_diff is not None:
            diffs.append(nat_json_diff)
        if nat_err is not None:
            errors.append(nat_err)

        if py_payload is not None and nat_payload is not None:
            missing_keys, extra_keys, payload_diffs = compare_cli_json_payloads(
                case.subcommand,
                case.case_id,
                py_payload,
                nat_payload,
                expected_keys=case.expected_json_keys,
            )
            diffs.extend(payload_diffs)

    parity_ok = not diffs and not missing_keys and not extra_keys and not errors
    return CliParityCaseReceipt(
        case_id=case.case_id,
        subcommand=case.subcommand,
        args=case.args,
        parity_ok=parity_ok,
        native_exit_code=nat_result.exit_code,
        python_exit_code=py_result.exit_code,
        expected_exit_code=case.expected_exit_code,
        missing_json_keys=missing_keys,
        extra_json_keys=extra_keys,
        divergent_fields=tuple(diffs),
        native_duration_ms=nat_result.duration_ms,
        python_duration_ms=py_result.duration_ms,
        error="; ".join(errors) if errors else None,
    )


def run_cli_parity_suite(
    native_runner: Callable[[CliParityCase], CliExecutionResult],
    python_runner: Callable[[CliParityCase], CliExecutionResult],
    *,
    cases: Sequence[CliParityCase] | None = None,
    platform_name: str | None = None,
    output_path: Path | None = None,
) -> CliParitySuiteReceipt:
    """Run all CLI parity cases without short-circuiting and return a receipt."""
    selected_cases = tuple(default_cli_parity_cases() if cases is None else cases)
    resolved_platform = sys.platform if platform_name is None else platform_name

    receipts = tuple(
        _evaluate_case(case, native_runner, python_runner) for case in selected_cases
    )
    total = len(receipts)
    passed = sum(1 for receipt in receipts if receipt.parity_ok)
    failed = total - passed

    suite_receipt = CliParitySuiteReceipt(
        schema_version=SCHEMA_VERSION,
        platform=resolved_platform,
        total_cases=total,
        passed_cases=passed,
        failed_cases=failed,
        all_parity_ok=(failed == 0),
        case_receipts=receipts,
        timestamp_utc=_utc_now_iso(),
    )

    if output_path is not None:
        suite_receipt.write_json(output_path)

    return suite_receipt
