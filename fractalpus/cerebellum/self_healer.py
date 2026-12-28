"""Autonomous Self-Healer for SmartScript packs (pure Python 3.10+ stdlib + existing organs)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from graphlib import CycleError, TopologicalSorter
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import time
from typing import Any

from fractalpus.intel.openrouter_client import OpenRouterClient
from fractalpus.smartscripts.constitution_kernel import (
    AirlockViolationError,
    check_airlock,
    detect_prompt_injection,
    fence_untrusted_content,
)

SECURITY_PROMOTION_DENIED = "SECURITY_PROMOTION_DENIED"
DEFAULT_HEALER_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"

_DESTRUCTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm_rf", re.compile(r"\brm\s+-(?:[a-zA-Z]*r[a-zA-Z]*f|[a-zA-Z]*f[a-zA-Z]*r)\b", re.I)),
    ("rm_recursive_root", re.compile(r"\brm\s+--recursive\b", re.I)),
    ("mkfs", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.I)),
    ("dd_if", re.compile(r"\bdd\s+if=", re.I)),
    ("curl_pipe_sh", re.compile(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sh|bash|zsh|pwsh|powershell)\b", re.I)),
    ("forbidden_etc_shadow", re.compile(r"/etc/(?:shadow|passwd|sudoers)", re.I)),
    ("forbidden_dotenv", re.compile(r"(?:^|[\s/\\'\"])\.env(?:\.[a-zA-Z0-9_-]+)?(?=$|[\s/\\'\"])", re.I)),
    ("forbidden_secrets_json", re.compile(r"\bsecrets\.json\b", re.I)),
    ("forbidden_id_rsa", re.compile(r"\bid_rsa\b", re.I)),
    ("windows_format", re.compile(r"\bformat\s+[a-z]:", re.I)),
    ("powershell_remove_recurse_force", re.compile(r"\bRemove-Item\b[^\n]*-Recurse[^\n]*-Force\b", re.I)),
    ("powershell_remove_force_recurse", re.compile(r"\bRemove-Item\b[^\n]*-Force[^\n]*-Recurse\b", re.I)),
)

_TEMPLATE_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_.-]+)\s*\}\}")


@dataclass(frozen=True, slots=True)
class HealCase:
    """Deterministic verification case executed inside an isolated temp sandbox."""

    name: str = "case"
    inputs: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] | None = None
    expected_exit_code: int = 0
    expected_stdout: str | None = None
    expected_stdout_contains: str | None = None


@dataclass(frozen=True, slots=True)
class HealReceipt:
    """Structured receipt describing a SelfHealer attempt."""

    pack_id: str
    status: str
    reason: str = ""
    diagnosis: str = ""
    request_id: str = ""
    model: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    old_sha256: str = ""
    new_sha256: str = ""
    pin_path: str = ""
    meta_path: str = ""
    version: str = ""
    violations: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "status": self.status,
            "reason": self.reason,
            "diagnosis": self.diagnosis,
            "request_id": self.request_id,
            "model": self.model,
            "usage": dict(self.usage),
            "old_sha256": self.old_sha256,
            "new_sha256": self.new_sha256,
            "pin_path": self.pin_path,
            "meta_path": self.meta_path,
            "version": self.version,
            "violations": list(self.violations),
            "details": dict(self.details),
        }


@dataclass(frozen=True, slots=True)
class RollbackReceipt:
    """Structured receipt describing an N-1 rollback operation."""

    pack_id: str
    status: str
    reason: str = ""
    restored_path: str = ""
    pin_path: str = ""
    sha256: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "status": self.status,
            "reason": self.reason,
            "restored_path": self.restored_path,
            "pin_path": self.pin_path,
            "sha256": self.sha256,
        }


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    _atomic_write_bytes(path, encoded)


def _pin_paths(pack_path: Path) -> tuple[Path, Path]:
    pin_path = pack_path.parent / f"{pack_path.stem}.n_minus_1.json"
    meta_path = pack_path.parent / f"{pack_path.stem}.n_minus_1.meta.json"
    return pin_path, meta_path


def _resolve_ledger(ledger: Any | None, ledger_path: Path | str | None) -> Any | None:
    if ledger is not None:
        return ledger
    if ledger_path is None:
        return None
    try:
        from fractalpus.cerebellum.evolution_ledger import EvolutionLedger

        return EvolutionLedger(ledger_path)
    except Exception:
        return None


def _parse_json_object(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("S2 synthesis response must be a JSON object")
    return parsed


def _check_text_security(text: str, *, label: str) -> list[str]:
    violations: list[str] = []
    if not text:
        return violations
    try:
        check_airlock(text)
    except AirlockViolationError as exc:
        violations.append(f"{label}:airlock:{exc}")
    injections = detect_prompt_injection(text)
    for hit in injections:
        violations.append(f"{label}:prompt_injection:{hit}")
    return violations


def validate_candidate_pack_s0(candidate_pack: Any) -> tuple[bool, list[str]]:
    """Deterministic S0 safety gate for synthesized SmartScript candidate packs."""
    violations: list[str] = []
    if not isinstance(candidate_pack, dict):
        return False, ["candidate_pack_not_dict"]
    if not candidate_pack:
        return False, ["candidate_pack_empty"]

    # Validate DAG acyclicity when `nodes` is present.
    nodes = candidate_pack.get("nodes")
    if nodes is not None:
        if not isinstance(nodes, list):
            violations.append("nodes_not_list")
        else:
            graph: dict[str, set[str]] = {}
            node_ids: set[str] = set()
            for idx, node in enumerate(nodes):
                if not isinstance(node, dict):
                    violations.append(f"node_{idx}_not_dict")
                    continue
                raw_id = node.get("id")
                node_id = str(raw_id).strip() if raw_id is not None else ""
                if not node_id:
                    violations.append(f"node_{idx}_missing_id")
                    continue
                if node_id in node_ids:
                    violations.append(f"duplicate_node_id:{node_id}")
                    continue
                node_ids.add(node_id)
                deps = node.get("depends_on") or []
                if not isinstance(deps, (list, tuple)):
                    violations.append(f"node_{node_id}_depends_on_not_list")
                    deps = []
                graph[node_id] = {str(d).strip() for d in deps if str(d).strip()}

            for node_id, deps in graph.items():
                missing = sorted(dep for dep in deps if dep not in node_ids)
                for dep in missing:
                    violations.append(f"node_{node_id}_unknown_dependency:{dep}")

            if not violations or not any("unknown_dependency" in v for v in violations):
                try:
                    list(TopologicalSorter(graph).static_order())
                except CycleError as exc:
                    violations.append(f"dag_cycle_detected:{exc}")

    # Validate `steps` shape if present.
    steps = candidate_pack.get("steps")
    if steps is not None and not isinstance(steps, list):
        violations.append("steps_not_list")

    serialized = json.dumps(candidate_pack, sort_keys=True, ensure_ascii=True)
    violations.extend(_check_text_security(serialized, label="candidate_pack"))

    for rule_name, pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(serialized):
            violations.append(f"destructive_or_forbidden:{rule_name}")

    return (len(violations) == 0), violations


def _substitute_templates(value: str, inputs: Mapping[str, Any] | None) -> str:
    if not inputs:
        return value

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in inputs:
            return str(inputs[key])
        return match.group(0)

    return _TEMPLATE_RE.sub(_repl, value)


def _fallback_run_target_in_sandbox(
    target: Any,
    sandbox_dir: Path,
    *,
    timeout_s: float = 30.0,
    env: Mapping[str, str] | None = None,
    inputs: Mapping[str, Any] | None = None,
) -> tuple[int, str, str, float]:
    """Minimal pure-stdlib sandbox runner used when ``shadow_canary`` is unavailable."""
    t0 = time.perf_counter()
    if callable(target):
        out = target(sandbox_dir)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        if isinstance(out, dict):
            return (
                int(out.get("exit_code", 0)),
                str(out.get("stdout", "")),
                str(out.get("stderr", "")),
                elapsed_ms,
            )
        exit_code, stdout, stderr = out
        return int(exit_code), str(stdout), str(stderr), elapsed_ms

    pack: dict[str, Any]
    if isinstance(target, (str, Path)):
        pack = json.loads(Path(target).read_text(encoding="utf-8"))
    elif isinstance(target, dict):
        pack = target
    else:
        raise TypeError(f"Unsupported sandbox target type: {type(target).__name__}")

    steps: list[dict[str, Any]] = []
    if isinstance(pack.get("nodes"), list):
        node_map: dict[str, dict[str, Any]] = {}
        graph: dict[str, set[str]] = {}
        for node in pack["nodes"]:
            if not isinstance(node, dict):
                continue
            nid = str(node.get("id", ""))
            node_map[nid] = node
            deps = node.get("depends_on") or []
            graph[nid] = {str(d) for d in deps}
        for nid in TopologicalSorter(graph).static_order():
            if nid in node_map:
                steps.append(node_map[nid])
    elif isinstance(pack.get("steps"), list):
        steps = [s for s in pack["steps"] if isinstance(s, dict)]

    proc_env = os.environ.copy()
    if env:
        proc_env.update({str(k): str(v) for k, v in env.items()})

    combined_out: list[str] = []
    combined_err: list[str] = []
    last_rc = 0
    for step in steps:
        raw_argv = step.get("argv")
        raw_cmd = step.get("command")
        if isinstance(raw_argv, (list, tuple)) and raw_argv:
            argv = [_substitute_templates(str(tok), inputs) for tok in raw_argv]
        elif isinstance(raw_cmd, (list, tuple)) and raw_cmd:
            argv = [_substitute_templates(str(tok), inputs) for tok in raw_cmd]
        elif isinstance(raw_cmd, str) and raw_cmd.strip():
            argv = shlex.split(_substitute_templates(raw_cmd, inputs), posix=(os.name != "nt"))
        else:
            continue

        if argv and argv[0] in ("python", "python3"):
            argv[0] = sys.executable

        completed = subprocess.run(
            argv,
            cwd=str(sandbox_dir),
            env=proc_env,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        if completed.stdout:
            combined_out.append(completed.stdout)
        if completed.stderr:
            combined_err.append(completed.stderr)
        last_rc = int(completed.returncode)
        if last_rc != 0:
            break

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return last_rc, "".join(combined_out), "".join(combined_err), elapsed_ms


def _check_case_output(case: HealCase, exit_code: int, stdout: str, stderr: str) -> tuple[bool, str]:
    if int(exit_code) != int(case.expected_exit_code):
        return False, f"case:{case.name}:exit_code_mismatch:{exit_code}!={case.expected_exit_code}:stderr={stderr[:200]}"
    if case.expected_stdout is not None and stdout != case.expected_stdout:
        return False, f"case:{case.name}:stdout_mismatch"
    if case.expected_stdout_contains is not None and case.expected_stdout_contains not in stdout:
        return False, f"case:{case.name}:stdout_missing_substring:{case.expected_stdout_contains!r}"
    return True, ""


class SelfHealer:
    """Autonomous SmartScript self-healer with airlock gating, S2 synthesis, S0 validation, sandbox verification, and N-1 atomic promotion."""

    def __init__(
        self,
        state_path: Path | str | None = None,
        *,
        ledger: Any | None = None,
        ledger_path: Path | str | None = None,
        synthesizer: Any | None = None,
        failure_threshold: int = 2,
        timeout_s: float = 30.0,
    ) -> None:
        self.state_path = Path(state_path) if state_path is not None else None
        self.ledger = _resolve_ledger(ledger, ledger_path)
        self.synthesizer = synthesizer
        self.failure_threshold = max(1, int(failure_threshold))
        self.timeout_s = float(timeout_s)
        self._state: dict[str, dict[str, Any]] = self._load_state()
        self._pin_registry: dict[str, dict[str, str]] = {}

    def _load_state(self) -> dict[str, dict[str, Any]]:
        if self.state_path is None or not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_state(self) -> None:
        if self.state_path is None:
            return
        _atomic_write_json(self.state_path, self._state)

    def _record_ledger(
        self,
        *,
        event_type: str,
        pack_id: str,
        version: str,
        details: Mapping[str, Any],
        roi_delta: float = 0.0,
    ) -> None:
        if self.ledger is None:
            return
        try:
            self.ledger.record(
                event_type=event_type,
                pack_id=pack_id,
                version=version,
                details=dict(details),
                roi_delta=float(roi_delta),
            )
        except Exception:
            pass

    def record_outcome(self, pack_id: str, *, success: bool, error: str = "") -> int:
        """Update consecutive failure count for ``pack_id`` and persist atomically."""
        entry = dict(self._state.get(pack_id) or {})
        if success:
            count = 0
            entry["last_error"] = ""
        else:
            count = int(entry.get("consecutive_failures") or 0) + 1
            entry["last_error"] = str(error)[:500]
        entry["consecutive_failures"] = count
        entry["updated_at"] = time.time()
        self._state[pack_id] = entry
        self._save_state()
        return count

    def should_heal(self, pack_id: str) -> bool:
        """Return True when ``pack_id`` has reached the consecutive failure threshold."""
        entry = self._state.get(pack_id) or {}
        return int(entry.get("consecutive_failures") or 0) >= self.failure_threshold

    def _synthesize_candidate(
        self,
        *,
        pack_id: str,
        current_pack: dict[str, Any],
        fenced_trace: str,
        failing_case: HealCase | None,
        golden_cases: Sequence[HealCase],
    ) -> dict[str, Any]:
        if self.synthesizer is not None:
            result = self.synthesizer(
                pack_id=pack_id,
                current_pack=current_pack,
                fenced_trace=fenced_trace,
                failing_case=failing_case,
                golden_cases=golden_cases,
            )
            if not isinstance(result, dict):
                raise ValueError("synthesizer must return a dict")
            return result

        client = OpenRouterClient(fail_open=False, timeout_seconds=self.timeout_s)
        system_prompt = (
            "You are Fractalpus SelfHealer S2. Repair the SmartScript JSON pack so it passes the failing case "
            "and all golden cases without introducing destructive commands, forbidden paths, or cycles. "
            "Respond strictly as a JSON object with keys: diagnosis (string) and candidate_pack (object)."
        )
        user_payload: dict[str, Any] = {
            "pack_id": pack_id,
            "current_pack": current_pack,
            "failing_trace": fenced_trace,
            "failing_case": (
                {
                    "name": failing_case.name,
                    "inputs": failing_case.inputs,
                    "expected_exit_code": failing_case.expected_exit_code,
                    "expected_stdout": failing_case.expected_stdout,
                    "expected_stdout_contains": failing_case.expected_stdout_contains,
                }
                if failing_case is not None
                else None
            ),
            "golden_cases": [
                {
                    "name": c.name,
                    "inputs": c.inputs,
                    "expected_exit_code": c.expected_exit_code,
                    "expected_stdout": c.expected_stdout,
                    "expected_stdout_contains": c.expected_stdout_contains,
                }
                for c in golden_cases
            ],
        }
        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, sort_keys=True)},
        ]
        # ZERO max_tokens parameter by invariant.
        intel_res, raw_resp = client._execute_completion(
            messages,
            model=DEFAULT_HEALER_MODEL,
            temperature=0.0,
            response_format={"type": "json_object"},
            provider={"sort": "price"},
            use_cache=False,
        )
        if not intel_res.ok:
            raise RuntimeError(intel_res.error or "openrouter_synthesis_failed")

        parsed = _parse_json_object(intel_res.text)
        raw_id = str((raw_resp or {}).get("id") or "")
        raw_model = str((raw_resp or {}).get("model") or intel_res.model or DEFAULT_HEALER_MODEL)
        raw_usage = (raw_resp or {}).get("usage") if isinstance((raw_resp or {}).get("usage"), dict) else {
            "prompt_tokens": intel_res.input_tokens,
            "completion_tokens": intel_res.output_tokens,
        }
        return {
            "candidate_pack": parsed.get("candidate_pack"),
            "diagnosis": str(parsed.get("diagnosis") or ""),
            "request_id": raw_id,
            "model": raw_model,
            "usage": dict(raw_usage),
        }

    def heal(
        self,
        pack_id: str,
        pack_path: Path | str,
        *,
        failing_trace: str,
        failing_case: HealCase | None = None,
        golden_cases: Sequence[HealCase] = (),
        baseline: Any | None = None,
        canary_trials: int = 3,
        force: bool = False,
    ) -> HealReceipt:
        """Run the full SelfHealer pipeline with fail-closed security gates and N-1 atomic promotion."""
        target_path = Path(pack_path)
        if not force and not self.should_heal(pack_id):
            return HealReceipt(
                pack_id=pack_id,
                status="skipped",
                reason="below_failure_threshold",
            )

        if not target_path.is_file():
            return HealReceipt(
                pack_id=pack_id,
                status="error",
                reason=f"pack_file_missing:{target_path}",
            )

        active_bytes = target_path.read_bytes()
        active_text = active_bytes.decode("utf-8", errors="replace")
        old_sha256 = _sha256_bytes(active_bytes)

        # Step 2: Sanitize & fence untrusted failure trace and active pack BEFORE any S2 call.
        security_violations = _check_text_security(failing_trace, label="failing_trace")
        security_violations.extend(_check_text_security(active_text, label="active_pack"))
        if security_violations:
            self._record_ledger(
                event_type="security_denied",
                pack_id=pack_id,
                version="unknown",
                details={
                    "reason": SECURITY_PROMOTION_DENIED,
                    "violations": security_violations,
                    "stage": "pre_synthesis_airlock",
                },
                roi_delta=0.0,
            )
            return HealReceipt(
                pack_id=pack_id,
                status="denied",
                reason=SECURITY_PROMOTION_DENIED,
                old_sha256=old_sha256,
                violations=tuple(security_violations),
                details={"stage": "pre_synthesis_airlock"},
            )

        fenced_trace = fence_untrusted_content(failing_trace, label="failing_trace")

        try:
            current_pack = json.loads(active_text)
        except json.JSONDecodeError as exc:
            return HealReceipt(
                pack_id=pack_id,
                status="error",
                reason=f"invalid_active_pack_json:{exc}",
                old_sha256=old_sha256,
            )

        if not isinstance(current_pack, dict):
            return HealReceipt(
                pack_id=pack_id,
                status="error",
                reason="active_pack_not_dict",
                old_sha256=old_sha256,
            )

        current_version = str(current_pack.get("version") or "0")

        # Step 3: S2 diagnosis & shadow candidate synthesis.
        try:
            synth = self._synthesize_candidate(
                pack_id=pack_id,
                current_pack=current_pack,
                fenced_trace=fenced_trace,
                failing_case=failing_case,
                golden_cases=golden_cases,
            )
        except Exception as exc:
            return HealReceipt(
                pack_id=pack_id,
                status="error",
                reason=f"synthesis_failed:{exc}",
                old_sha256=old_sha256,
                version=current_version,
            )

        candidate_pack = synth.get("candidate_pack")
        diagnosis = str(synth.get("diagnosis") or "")
        request_id = str(synth.get("request_id") or "")
        model = str(synth.get("model") or "")
        usage = dict(synth.get("usage") or {}) if isinstance(synth.get("usage"), Mapping) else {}

        # Step 4: Deterministic S0 safety validation.
        s0_ok, s0_violations = validate_candidate_pack_s0(candidate_pack)
        if not s0_ok:
            is_security = any(
                any(tag in v for tag in ("airlock", "prompt_injection", "destructive_or_forbidden"))
                for v in s0_violations
            )
            if is_security:
                self._record_ledger(
                    event_type="security_denied",
                    pack_id=pack_id,
                    version=str(candidate_pack.get("version") or current_version) if isinstance(candidate_pack, dict) else current_version,
                    details={
                        "reason": SECURITY_PROMOTION_DENIED,
                        "violations": s0_violations,
                        "stage": "s0_candidate_validation",
                        "request_id": request_id,
                    },
                    roi_delta=0.0,
                )
            return HealReceipt(
                pack_id=pack_id,
                status="denied" if is_security else "rejected",
                reason=SECURITY_PROMOTION_DENIED if is_security else "s0_validation_failed",
                diagnosis=diagnosis,
                request_id=request_id,
                model=model,
                usage=usage,
                old_sha256=old_sha256,
                version=current_version,
                violations=tuple(s0_violations),
                details={"stage": "s0_candidate_validation"},
            )

        # Step 5: Differential verification in isolated TemporaryDirectory sandbox.
        shadow_canary_cls: Any | None = None
        run_in_sandbox: Any = _fallback_run_target_in_sandbox
        try:
            from fractalpus.cerebellum.shadow_canary import (
                ShadowCanary as _ShadowCanary,
                run_target_in_sandbox as _run_target_in_sandbox,
            )

            shadow_canary_cls = _ShadowCanary
            run_in_sandbox = _run_target_in_sandbox
        except Exception:
            pass

        cases_to_run: list[HealCase] = []
        if failing_case is not None:
            cases_to_run.append(failing_case)
        cases_to_run.extend(golden_cases)

        case_results: list[dict[str, Any]] = []
        for case in cases_to_run:
            with tempfile.TemporaryDirectory(prefix="fractalpus_heal_") as tmp_dir:
                try:
                    rc, out, err, elapsed_ms = run_in_sandbox(
                        candidate_pack,
                        Path(tmp_dir),
                        timeout_s=self.timeout_s,
                        env=case.env,
                        inputs=case.inputs,
                    )
                except Exception as exc:
                    return HealReceipt(
                        pack_id=pack_id,
                        status="rejected",
                        reason=f"sandbox_execution_failed:{case.name}:{exc}",
                        diagnosis=diagnosis,
                        request_id=request_id,
                        model=model,
                        usage=usage,
                        old_sha256=old_sha256,
                        version=current_version,
                    )
            ok, reason = _check_case_output(case, rc, out, err)
            case_results.append(
                {
                    "name": case.name,
                    "ok": ok,
                    "exit_code": rc,
                    "latency_ms": round(elapsed_ms, 3),
                    "reason": reason,
                }
            )
            if not ok:
                return HealReceipt(
                    pack_id=pack_id,
                    status="rejected",
                    reason=reason,
                    diagnosis=diagnosis,
                    request_id=request_id,
                    model=model,
                    usage=usage,
                    old_sha256=old_sha256,
                    version=current_version,
                    details={"case_results": case_results},
                )

        canary_summary: dict[str, Any] | None = None
        if baseline is not None:
            if shadow_canary_cls is None:
                return HealReceipt(
                    pack_id=pack_id,
                    status="rejected",
                    reason="shadow_canary_unavailable",
                    diagnosis=diagnosis,
                    request_id=request_id,
                    model=model,
                    usage=usage,
                    old_sha256=old_sha256,
                    version=current_version,
                )
            canary = shadow_canary_cls(ledger=self.ledger)
            verdict = canary.evaluate(
                pack_id,
                candidate_pack,
                baseline,
                trials=max(1, int(canary_trials)),
                version=str(candidate_pack.get("version") or current_version),
                env=failing_case.env if failing_case is not None else None,
                inputs=failing_case.inputs if failing_case is not None else None,
            )
            canary_summary = {
                "eligible_for_stage1": bool(verdict.eligible_for_stage1),
                "passes": int(verdict.passes),
                "failures": int(verdict.failures),
                "p95_candidate_ms": float(verdict.p95_candidate_ms),
                "p95_baseline_ms": float(verdict.p95_baseline_ms),
                "airlock_violations": int(verdict.airlock_violations),
                "reason": str(verdict.reason),
            }
            if not verdict.eligible_for_stage1:
                return HealReceipt(
                    pack_id=pack_id,
                    status="rejected",
                    reason=f"canary_rejected:{verdict.reason}",
                    diagnosis=diagnosis,
                    request_id=request_id,
                    model=model,
                    usage=usage,
                    old_sha256=old_sha256,
                    version=current_version,
                    details={"case_results": case_results, "canary": canary_summary},
                )

        # Step 6: Atomic promotion with N-1 pin.
        pin_path, meta_path = _pin_paths(target_path)
        _atomic_write_bytes(pin_path, active_bytes)
        meta_payload = {
            "pack_id": pack_id,
            "sha256": old_sha256,
            "active_path": str(target_path),
            "pinned_at": time.time(),
            "previous_version": current_version,
        }
        _atomic_write_json(meta_path, meta_payload)

        new_bytes = (json.dumps(candidate_pack, indent=2, sort_keys=True) + "\n").encode("utf-8")
        new_sha256 = _sha256_bytes(new_bytes)
        _atomic_write_bytes(target_path, new_bytes)

        self._pin_registry[pack_id] = {
            "active_path": str(target_path),
            "pin_path": str(pin_path),
            "meta_path": str(meta_path),
        }

        new_version = str(candidate_pack.get("version") or current_version)
        self.record_outcome(pack_id, success=True)

        details: dict[str, Any] = {
            "diagnosis": diagnosis,
            "request_id": request_id,
            "model": model,
            "usage": usage,
            "old_sha256": old_sha256,
            "new_sha256": new_sha256,
            "pin_path": str(pin_path),
            "case_results": case_results,
        }
        if canary_summary is not None:
            details["canary"] = canary_summary

        self._record_ledger(
            event_type="healed",
            pack_id=pack_id,
            version=new_version,
            details=details,
            roi_delta=0.0,
        )
        self._record_ledger(
            event_type="promoted",
            pack_id=pack_id,
            version=new_version,
            details={
                "old_sha256": old_sha256,
                "new_sha256": new_sha256,
                "pin_path": str(pin_path),
                "request_id": request_id,
            },
            roi_delta=0.0,
        )

        return HealReceipt(
            pack_id=pack_id,
            status="healed",
            reason="promoted_after_verification",
            diagnosis=diagnosis,
            request_id=request_id,
            model=model,
            usage=usage,
            old_sha256=old_sha256,
            new_sha256=new_sha256,
            pin_path=str(pin_path),
            meta_path=str(meta_path),
            version=new_version,
            details=details,
        )

    def rollback(self, pack_id: str, pack_path: Path | str | None = None) -> RollbackReceipt:
        """Verify N-1 pin SHA-256 and atomically restore it over the active pack."""
        resolved_active: Path | None = Path(pack_path) if pack_path is not None else None
        if resolved_active is None:
            reg = self._pin_registry.get(pack_id)
            if reg and reg.get("active_path"):
                resolved_active = Path(reg["active_path"])
        if resolved_active is None:
            return RollbackReceipt(
                pack_id=pack_id,
                status="error",
                reason="missing_pack_path",
            )

        pin_path, meta_path = _pin_paths(resolved_active)
        if not pin_path.is_file() or not meta_path.is_file():
            return RollbackReceipt(
                pack_id=pack_id,
                status="error",
                reason="n_minus_1_pin_missing",
                restored_path=str(resolved_active),
                pin_path=str(pin_path),
            )

        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return RollbackReceipt(
                pack_id=pack_id,
                status="error",
                reason=f"invalid_pin_metadata:{exc}",
                restored_path=str(resolved_active),
                pin_path=str(pin_path),
            )

        expected_sha = str(meta.get("sha256") or "")
        pin_bytes = pin_path.read_bytes()
        actual_sha = _sha256_bytes(pin_bytes)
        if not expected_sha or actual_sha != expected_sha:
            return RollbackReceipt(
                pack_id=pack_id,
                status="denied",
                reason="n_minus_1_sha256_mismatch",
                restored_path=str(resolved_active),
                pin_path=str(pin_path),
                sha256=actual_sha,
            )

        _atomic_write_bytes(resolved_active, pin_bytes)
        self._record_ledger(
            event_type="rolled_back",
            pack_id=pack_id,
            version=str(meta.get("previous_version") or "n_minus_1"),
            details={
                "restored_path": str(resolved_active),
                "pin_path": str(pin_path),
                "sha256": actual_sha,
            },
            roi_delta=0.0,
        )
        return RollbackReceipt(
            pack_id=pack_id,
            status="rolled_back",
            reason="restored_n_minus_1_pin",
            restored_path=str(resolved_active),
            pin_path=str(pin_path),
            sha256=actual_sha,
        )


__all__ = [
    "SECURITY_PROMOTION_DENIED",
    "HealCase",
    "HealReceipt",
    "RollbackReceipt",
    "SelfHealer",
    "validate_candidate_pack_s0",
]
