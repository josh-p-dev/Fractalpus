"""Cellular CLI command for Wave-4A #5: ``fractalpus frontier-specialize``.

Exposes subcommands:
  - ``unhollow-scan``: AST-driven hollow-stub, zero-caller, and duplicate scan
  - ``forge``: chained ``unhollow -> specialize -> shatter`` portal
  - ``synergies``: wave-boundary self-perception + cross-organ synergy synthesizer
  - ``ingest-scars``: structured Astra scar normalizer & deduplicator
  - ``verify``: end-to-end self-verification gate (``--json --fail-on-violation``)
"""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.eval.self_perception import (
    OrganPerceptionNode,
    snapshot_self_perception,
)
from fractalpus.eval.synergy_wave_injector import synthesize_synergies
from fractalpus.pilots.specialize.specialist_forge import (
    OverlapViolationError,
    SpecialistSpec,
    run_unhollow_specialize_shatter,
    validate_disjoint_globs,
)
from fractalpus.pilots.unhollow.unhollow_engine import scan_unhollow
from fractalpus.quality.astra_scar_ingestor import (
    ScarValidationError,
    ingest_astra_scars,
)


def _load_json_arg(raw: str) -> Any:
    """Cross-OS safe JSON loader: checks inline JSON before Path.is_file()."""
    stripped = raw.lstrip()
    if stripped.startswith(("{", "[")):
        return json.loads(raw)
    try:
        candidate = Path(raw)
        if candidate.is_file():
            return json.loads(candidate.read_text(encoding="utf-8"))
    except OSError:
        pass
    return json.loads(raw)


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(json.dumps(payload, sort_keys=True))


def _cmd_unhollow_scan(args: argparse.Namespace) -> int:
    report = scan_unhollow(args.root)
    _emit(report.to_dict(), getattr(args, "json", True))
    return 0


def _cmd_forge(args: argparse.Namespace) -> int:
    plan = run_unhollow_specialize_shatter(args.root)
    _emit(plan.to_dict(), getattr(args, "json", True))
    return 0


def _cmd_synergies(args: argparse.Namespace) -> int:
    if getattr(args, "input_json", None):
        raw_data = _load_json_arg(args.input_json)
        items = raw_data.get("organs", raw_data) if isinstance(raw_data, dict) else raw_data
        nodes = [
            OrganPerceptionNode(
                organ_name=str(item["organ_name"]),
                file_path=str(item.get("file_path", f"{item['organ_name']}.py")),
                domain=str(item.get("domain", "core")),
                caller_count=int(item.get("caller_count", 0)),
                hollow_stub_count=int(item.get("hollow_stub_count", 0)),
                status=str(item.get("status", "UNREALIZED_POTENTIAL")),
                capabilities=tuple(item.get("capabilities", ("general",))),
            )
            for item in items
        ]
        proposals = synthesize_synergies(nodes)
        payload: dict[str, Any] = {
            "organ_count": len(nodes),
            "proposals": [p.to_dict() for p in proposals],
        }
    else:
        snap = snapshot_self_perception(args.root)
        proposals = synthesize_synergies(snap)
        payload = {
            "snapshot": snap.to_dict(),
            "proposals": [p.to_dict() for p in proposals],
        }
    _emit(payload, getattr(args, "json", True))
    return 0


def _cmd_ingest_scars(args: argparse.Namespace) -> int:
    data = _load_json_arg(args.input_json)
    findings = data.get("findings", data) if isinstance(data, dict) else data
    try:
        report = ingest_astra_scars(findings, strict=not getattr(args, "lenient", False))
    except ScarValidationError as exc:
        _emit({"ok": False, "error": str(exc)}, getattr(args, "json", True))
        return 1
    _emit({"ok": True, **report.to_dict()}, getattr(args, "json", True))
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    """Run end-to-end self-verification of all Wave-4A #5 organs."""
    checks: dict[str, bool] = {}
    violations: list[str] = []

    with tempfile.TemporaryDirectory(prefix="fp_w4_verify_") as tmp:
        tmp_root = Path(tmp)
        (tmp_root / "pkg").mkdir(parents=True, exist_ok=True)
        (tmp_root / "pkg" / "__init__.py").write_text("", encoding="utf-8")
        (tmp_root / "pkg" / "wired.py").write_text(
            "def compute_score(x: int) -> int:\n"
            "    total = x * 2\n"
            "    if total > 10:\n"
            "        return total - 1\n"
            "    return total + 1\n",
            encoding="utf-8",
        )
        (tmp_root / "pkg" / "caller.py").write_text(
            "from pkg.wired import compute_score\n"
            "def run_main(val: int) -> int:\n"
            "    return compute_score(val)\n"
            "if __name__ == '__main__':\n"
            "    run_main(3)\n",
            encoding="utf-8",
        )
        (tmp_root / "pkg" / "hollow.py").write_text(
            "def stub_op() -> None:\n"
            "    raise NotImplementedError('pending')\n",
            encoding="utf-8",
        )

        # 1. Unhollow scan check
        plan = run_unhollow_specialize_shatter(tmp_root)
        stub_symbols = {s.symbol for s in plan.unhollow_report.hollow_stubs}
        zero_mods = {m.module_name for m in plan.unhollow_report.zero_caller_modules}
        unhollow_ok = (
            "stub_op" in stub_symbols
            and "compute_score" not in stub_symbols
            and "pkg.hollow" in zero_mods
            and "pkg.wired" not in zero_mods
            and plan.disjoint_verified
        )
        checks["unhollow_and_chained_portal"] = unhollow_ok
        if not unhollow_ok:
            violations.append("unhollow_and_chained_portal check failed")

        # 2. Fail-closed overlapping glob rejection
        overlap_rejected = False
        try:
            validate_disjoint_globs(
                [
                    SpecialistSpec("s1", "builder", "pkg", "obj", ("pkg/*.py",)),
                    SpecialistSpec("s2", "builder", "pkg", "obj", ("pkg/hollow.py",)),
                ]
            )
        except OverlapViolationError:
            overlap_rejected = True
        checks["disjoint_glob_fail_closed"] = overlap_rejected
        if not overlap_rejected:
            violations.append("disjoint_glob_fail_closed did not reject overlap")

        # 3. Synergy synthesis check
        syn_nodes = [
            OrganPerceptionNode("reopen_radar", "a.py", "eval", 0, 0, "UNREALIZED_POTENTIAL", ("perception",)),
            OrganPerceptionNode("belief_dag", "b.py", "eval", 1, 0, "UNDERUTILIZED", ("reasoning",)),
            OrganPerceptionNode("voi_planner", "c.py", "eval", 0, 0, "UNREALIZED_POTENTIAL", ("actuation",)),
        ]
        proposals = synthesize_synergies(syn_nodes)
        synergy_ok = bool(proposals) and proposals[0].archetype == "epistemic_reopen_triage_triad"
        checks["synergy_wave_injector"] = synergy_ok
        if not synergy_ok:
            violations.append("synergy_wave_injector failed to synthesize expected triad")

        # 4. Astra scar ingestion & fail-closed rejection
        scar_report = ingest_astra_scars(
            [
                {
                    "title": "Avoid hollow pass stubs",
                    "category": "hollow_stub",
                    "reason": "Hollow stubs mask incomplete organs",
                    "expiry": "2027-06-01",
                    "source": "astra-1",
                },
                {
                    "title": "Avoid hollow pass stubs",
                    "category": "hollow_stub",
                    "reason": "Hollow stubs mask incomplete organs",
                    "expiry": "2027-06-01",
                    "source": "astra-2",
                },
            ]
        )
        missing_rejected = False
        try:
            ingest_astra_scars([{"title": "No expiry", "reason": "r"}])
        except ScarValidationError:
            missing_rejected = True
        scars_ok = (
            len(scar_report.accepted) == 1
            and scar_report.deduplicated_count == 1
            and missing_rejected
        )
        checks["astra_scar_ingestor"] = scars_ok
        if not scars_ok:
            violations.append("astra_scar_ingestor deduplication/validation failed")

        # 5. Optional >300-char inline --input-json check
        if getattr(args, "input_json", None):
            parsed = _load_json_arg(args.input_json)
            checks["inline_input_json"] = parsed is not None

    ok = len(violations) == 0
    payload = {
        "ok": ok,
        "checks": checks,
        "violations": violations,
    }
    _emit(payload, getattr(args, "json", True))
    if not ok and getattr(args, "fail_on_violation", False):
        return 1
    return 0


def register_parser(subparsers: Any) -> Any:
    parser = subparsers.add_parser(
        "frontier-specialize",
        help="Autonomic /unhollow, /specialize forge, synergy wave injector, and Astra scar ingestor",
    )
    sub = parser.add_subparsers(dest="frontier_specialize_action", required=True)

    p_scan = sub.add_parser("unhollow-scan", help="Scan a Python tree for hollow stubs and shelfware")
    p_scan.add_argument("--root", default=".", help="Root directory to scan")
    p_scan.add_argument("--json", action="store_true", default=True, help="Emit JSON output")
    p_scan.set_defaults(func=_cmd_unhollow_scan)

    p_forge = sub.add_parser("forge", help="Run chained unhollow -> specialize -> shatter portal")
    p_forge.add_argument("--root", default=".", help="Root directory to scan and forge")
    p_forge.add_argument("--json", action="store_true", default=True, help="Emit JSON output")
    p_forge.set_defaults(func=_cmd_forge)

    p_syn = sub.add_parser("synergies", help="Compute self-perception snapshot and synergy proposals")
    p_syn.add_argument("--root", default=".", help="Root directory to inspect")
    p_syn.add_argument("--input-json", default=None, help="Inline JSON or file path of organ nodes")
    p_syn.add_argument("--json", action="store_true", default=True, help="Emit JSON output")
    p_syn.set_defaults(func=_cmd_synergies)

    p_scar = sub.add_parser("ingest-scars", help="Normalize and deduplicate Astra peer-review findings")
    p_scar.add_argument("--input-json", required=True, help="Inline JSON or file path of findings")
    p_scar.add_argument("--lenient", action="store_true", help="Collect rejections instead of failing")
    p_scar.add_argument("--json", action="store_true", default=True, help="Emit JSON output")
    p_scar.set_defaults(func=_cmd_ingest_scars)

    p_ver = sub.add_parser("verify", help="Run end-to-end self-verification gate")
    p_ver.add_argument("--json", action="store_true", default=False, help="Emit JSON output")
    p_ver.add_argument("--fail-on-violation", action="store_true", help="Exit 1 on any violation")
    p_ver.add_argument("--input-json", default=None, help="Optional inline JSON payload to validate")
    p_ver.set_defaults(func=_cmd_verify)

    return parser


def cmd_frontier_specialize(args: argparse.Namespace) -> int:
    handler = getattr(args, "func", None)
    if callable(handler):
        return int(handler(args))
    return 0


COMMAND_SPEC = CommandSpec(
    name="frontier-specialize",
    help="Autonomic /unhollow, /specialize forge, synergy wave injector, and Astra scar ingestor",
    register_parser=register_parser,
    handler=cmd_frontier_specialize,
    group="frontier",
)
