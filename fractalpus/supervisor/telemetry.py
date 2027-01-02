"""Supervisor cell: telemetry."""
from __future__ import annotations

from typing import Any
import argparse
import pathlib
import tempfile

from fractalpus.supervisor.common import (
    _TELEMETRY_BOOL_KEYS,
    _TELEMETRY_INT_KEYS,
    _default_brain_roots,
    _emit_supervisor_decision_effect,
    _is_finite_num,
    _parse_optional_bool,
    _read_json_dict_quiet,
    _safe_cid,
)

def _add_telemetry_cli_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--artifact-dir", default="", help="Optional artifact directory for locating scratch/.pcp_state.json")
    parser.add_argument("--steps", type=int, default=None, help="Explicit total steps telemetry override")
    parser.add_argument("--ops-steps", type=int, default=None, help="Explicit ops steps telemetry override")
    parser.add_argument("--strategy-steps", type=int, default=None, help="Explicit strategy steps telemetry override")
    parser.add_argument("--compactions", type=int, default=None, help="Explicit compactions telemetry override")
    parser.add_argument("--ci-caught", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_caught telemetry override")
    parser.add_argument("--ci-failed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_failed telemetry override")
    parser.add_argument("--ci-passed", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Explicit ci_passed telemetry override")


def _extract_telemetry_overrides(args: argparse.Namespace) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        val = getattr(args, key, None)
        if _is_finite_num(val):
            out[key] = int(val)
    for key in _TELEMETRY_BOOL_KEYS:
        val = getattr(args, key, None)
        if isinstance(val, bool):
            out[key] = val
    return out


def _extract_valid_telemetry(data: dict[str, Any]) -> dict[str, Any]:
    """Extract only real observed telemetry fields (strict anti-fabrication)."""
    out: dict[str, Any] = {}
    for key in ("compactions", "steps"):
        val = data.get(key)
        if _is_finite_num(val):
            out[key] = int(val)
    ops_val = data.get("ops_steps")
    strat_val = data.get("strategy_steps")
    if _is_finite_num(ops_val) and _is_finite_num(strat_val):
        ops_int = int(ops_val)
        strat_int = int(strat_val)
        if ops_int + strat_int > 0:
            out["ops_steps"] = ops_int
            out["strategy_steps"] = strat_int
    for key in _TELEMETRY_BOOL_KEYS:
        val = data.get(key)
        if isinstance(val, bool):
            out[key] = val
    return out


def load_pcp_telemetry(
    conversation_id: str,
    *,
    search_dirs: list[pathlib.Path] | None = None,
    artifact_dir: str = "",
    emit_telemetry: bool = True,
) -> dict[str, Any]:
    """Load real observed PCP recovery telemetry for `conversation_id` (first matching JSON wins)."""
    cid = str(conversation_id or "").strip()
    if not cid:
        if emit_telemetry:
            _emit_supervisor_decision_effect(
                module_name="telemetry",
                action="load_pcp_telemetry",
                consumer_id="supervisor.pcp_telemetry_consumer",
                activation_mechanism="fractalpus.supervisor.telemetry:load_pcp_telemetry",
                effective=False,
                before={"conversation_id": ""},
                after={"found": False, "reason": "empty_cid"},
            )
        return {}
    safe_cid = _safe_cid(cid)
    candidates: list[pathlib.Path] = []
    if str(artifact_dir or "").strip():
        candidates.append(pathlib.Path(artifact_dir) / "scratch" / ".pcp_state.json")
    for root in _default_brain_roots():
        p = root / "brain" / safe_cid / "scratch" / ".pcp_state.json"
        if p.is_file():
            candidates.append(p)
    candidates.append(pathlib.Path(tempfile.gettempdir()) / f"fractalpus_pcp_state_{safe_cid}.json")

    for path in candidates:
        if not path.is_file():
            continue
        data = _read_json_dict_quiet(path)
        if data is None:
            continue
        file_cid = str(data.get("conversation_id") or "").strip()
        if file_cid != cid:
            continue
        result = _extract_valid_telemetry(data)
        if emit_telemetry:
            _emit_supervisor_decision_effect(
                module_name="telemetry",
                action="load_pcp_telemetry",
                consumer_id="supervisor.pcp_telemetry_consumer",
                activation_mechanism="fractalpus.supervisor.telemetry:load_pcp_telemetry",
                effective=True,
                before={"conversation_id": cid, "candidates_checked": len(candidates)},
                after={"found": True, "source": str(path), "keys": sorted(result.keys())},
                receipt_id=str(path),
            )
        return result

    for d in (search_dirs or []):
        if d is None:
            continue
        sidecar = pathlib.Path(d) / f"manifest_telemetry_{safe_cid}.json"
        if not sidecar.is_file():
            continue
        data = _read_json_dict_quiet(sidecar)
        if data is None:
            continue
        convs = data.get("conversations")
        if not isinstance(convs, list):
            continue
        for entry in convs:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("conversation_id") or "").strip() == cid:
                result = _extract_valid_telemetry(entry)
                if emit_telemetry:
                    _emit_supervisor_decision_effect(
                        module_name="telemetry",
                        action="load_pcp_telemetry",
                        consumer_id="supervisor.pcp_telemetry_consumer",
                        activation_mechanism="fractalpus.supervisor.telemetry:load_pcp_telemetry",
                        effective=True,
                        before={"conversation_id": cid, "search_dirs_count": len(search_dirs or [])},
                        after={"found": True, "source": str(sidecar), "keys": sorted(result.keys())},
                        receipt_id=str(sidecar),
                    )
                return result
    if emit_telemetry:
        _emit_supervisor_decision_effect(
            module_name="telemetry",
            action="load_pcp_telemetry",
            consumer_id="supervisor.pcp_telemetry_consumer",
            activation_mechanism="fractalpus.supervisor.telemetry:load_pcp_telemetry",
            effective=False,
            before={"conversation_id": cid, "candidates_checked": len(candidates)},
            after={"found": False, "reason": "not_found"},
        )
    return {}


def _merge_telemetry(
    target: dict[str, Any],
    source: dict[str, Any],
    overrides: dict[str, Any] | None = None,
) -> list[str]:
    """Fill missing keys from `source` without clobbering, then apply explicit `overrides`."""
    changed: list[str] = []
    for key, val in source.items():
        if val is None:
            continue
        if key not in target or target[key] is None:
            target[key] = val
            if key not in changed:
                changed.append(key)
    for key, val in (overrides or {}).items():
        if val is None:
            continue
        if key not in target or target[key] != val or type(target[key]) is not type(val):
            target[key] = val
            if key not in changed:
                changed.append(key)
    return changed


def _aggregate_child_telemetry(
    children: list[dict[str, Any]],
    *,
    artifact_dir: str = "",
) -> tuple[dict[str, Any], int]:
    """Aggregate child telemetry across DONE.json + PCP state without fabricating missing metrics."""
    num_buckets: dict[str, list[int]] = {k: [] for k in _TELEMETRY_INT_KEYS}
    bool_buckets: dict[str, list[bool]] = {k: [] for k in _TELEMETRY_BOOL_KEYS}
    children_reported = 0

    for child in children:
        cid = str(child.get("conversation_id") or "").strip()
        raw_dp = str(child.get("done_sentinel") or "").strip()
        done_path = pathlib.Path(raw_dp) if raw_dp else None
        child_tel: dict[str, Any] = {}
        if done_path is not None and done_path.is_file():
            done_data = _read_json_dict_quiet(done_path)
            if done_data is not None:
                done_cid = str(done_data.get("conversation_id") or "").strip()
                if not cid or done_cid == cid:
                    child_tel = _extract_valid_telemetry(done_data)
        search_dirs = [done_path.parent] if done_path is not None else []
        if cid:
            pcp_tel = load_pcp_telemetry(cid, search_dirs=search_dirs, artifact_dir=artifact_dir)
            _merge_telemetry(child_tel, pcp_tel)
        if not child_tel:
            continue
        children_reported += 1
        for key in _TELEMETRY_INT_KEYS:
            if key in child_tel and _is_finite_num(child_tel[key]):
                num_buckets[key].append(int(child_tel[key]))
        for key in _TELEMETRY_BOOL_KEYS:
            if key in child_tel and isinstance(child_tel[key], bool):
                bool_buckets[key].append(child_tel[key])

    agg: dict[str, Any] = {}
    for key in _TELEMETRY_INT_KEYS:
        if num_buckets[key]:
            agg[key] = sum(num_buckets[key])
    if bool_buckets["ci_failed"]:
        agg["ci_failed"] = any(bool_buckets["ci_failed"])
    if bool_buckets["ci_caught"]:
        agg["ci_caught"] = any(bool_buckets["ci_caught"])
    if bool_buckets["ci_passed"]:
        agg["ci_passed"] = all(bool_buckets["ci_passed"])
    _emit_supervisor_decision_effect(
        module_name="telemetry",
        action="aggregate_child_telemetry",
        consumer_id="supervisor.child_telemetry_consumer",
        activation_mechanism="fractalpus.supervisor.telemetry:_aggregate_child_telemetry",
        effective=children_reported > 0,
        before={"children_count": len(children)},
        after={"children_reported": children_reported, "keys": sorted(agg.keys())},
    )
    return agg, children_reported
