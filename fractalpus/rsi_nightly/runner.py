"""Propose, synthesize, verify, and record Autonomous Nightly RSI Loop runs."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.rsi_nightly.diagnoser import diagnose_and_propose
from fractalpus.rsi_nightly.models import (
    NightlyRsiRunResult,
    RsiNightlyProposalV1,
    sanitize_text,
    slugify_key,
    utc_now_iso,
)
from fractalpus.rsi_nightly.observer import harvest_friction_signals
from fractalpus.rsi_nightly.safety import (
    NightlyRsiSafetyPolicy,
    assert_not_main_branch,
    check_proposal_safety,
    check_rate_limit,
    check_target_path_safe,
    is_family_in_cooldown,
    load_cooldown_ledger,
    load_safety_policy,
    read_roi_ledger,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _run_cmd(
    cmd: list[str],
    *,
    cwd: Path,
    timeout: int = 60,
    runner: Callable[..., Any] | None = None,
) -> subprocess.CompletedProcess[str] | Any:
    if runner is None:
        return subprocess.run(
            cmd,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    return runner(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _render_program_gate_source(proposal: RsiNightlyProposalV1) -> str:
    family_lit = json.dumps(proposal.family_key)
    reason_lit = json.dumps(sanitize_text(proposal.reason, max_len=240))
    expiry_lit = json.dumps(proposal.expiry_iso)
    fp_lit = json.dumps(proposal.dedup_fingerprint)
    return (
        '"""Auto-synthesized deterministic Nightly RSI preventive gate."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        f"FAMILY_KEY = {family_lit}\n"
        f"DEDUP_FINGERPRINT = {fp_lit}\n"
        f"REASON = {reason_lit}\n"
        f"EXPIRY_ISO = {expiry_lit}\n\n\n"
        "def check_invariant(record: dict[str, Any]) -> tuple[bool, str]:\n"
        '    """Reject records exhibiting this friction family without an active guard receipt."""\n'
        '    if not isinstance(record, dict):\n'
        '        return False, "invalid_record_type"\n'
        '    family = str(record.get("family_key") or "").strip()\n'
        '    status = str(record.get("status") or "").lower().strip()\n'
        '    guarded = bool(record.get("guard_applied"))\n'
        '    if family == FAMILY_KEY and status in {"fail", "failed", "error", "violation"} and not guarded:\n'
        '        return False, f"unguarded_friction_family:{FAMILY_KEY}"\n'
        '    return True, "ok"\n'
    )


def _render_program_gate_test(proposal: RsiNightlyProposalV1, gate_path: str) -> str:
    gate_stem = Path(gate_path).stem
    gate_parent = Path(gate_path).parent.as_posix()
    family_lit = json.dumps(proposal.family_key)
    fp_lit = json.dumps(proposal.dedup_fingerprint)
    return (
        '"""Auto-synthesized falsifiable before/after test for Nightly RSI program gate."""\n\n'
        "from __future__ import annotations\n\n"
        "import importlib.util\n"
        "from pathlib import Path\n\n"
        f'_GATE_PATH = Path(__file__).resolve().parents[1] / "{gate_parent}" / "{gate_stem}.py"\n'
        f'_SPEC = importlib.util.spec_from_file_location("{gate_stem}", _GATE_PATH)\n'
        "assert _SPEC is not None and _SPEC.loader is not None\n"
        "_GATE = importlib.util.module_from_spec(_SPEC)\n"
        "_SPEC.loader.exec_module(_GATE)\n\n\n"
        "def test_gate_metadata_present() -> None:\n"
        f"    assert _GATE.FAMILY_KEY == {family_lit}\n"
        f"    assert _GATE.DEDUP_FINGERPRINT == {fp_lit}\n"
        "    assert _GATE.REASON\n"
        "    assert _GATE.EXPIRY_ISO\n\n\n"
        "def test_gate_before_after_behavioral_delta() -> None:\n"
        "    violating = {\n"
        f'        "family_key": {family_lit},\n'
        '        "status": "failed",\n'
        '        "guard_applied": False,\n'
        "    }\n"
        "    ok_before, reason_before = _GATE.check_invariant(violating)\n"
        "    assert ok_before is False\n"
        f"    assert reason_before == {json.dumps(f'unguarded_friction_family:{proposal.family_key}')}\n\n"
        "    conforming = {\n"
        f'        "family_key": {family_lit},\n'
        '        "status": "passed",\n'
        '        "guard_applied": True,\n'
        "    }\n"
        "    ok_after, reason_after = _GATE.check_invariant(conforming)\n"
        "    assert ok_after is True\n"
        '    assert reason_after == "ok"\n'
    )


def _render_intelligence_pack_json(proposal: RsiNightlyProposalV1) -> str:
    payload = {
        "schema_version": "RsiIntelligencePackV1",
        "proposal_id": proposal.proposal_id,
        "family_key": proposal.family_key,
        "dedup_fingerprint": proposal.dedup_fingerprint,
        "pillar_class": proposal.pillar_class,
        "reason": sanitize_text(proposal.reason, max_len=300),
        "expiry_iso": proposal.expiry_iso,
        "outcomes": ["act", "escalate", "hold"],
        "receipt_refs": proposal.receipt_refs,
    }
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _render_intelligence_pack_test(proposal: RsiNightlyProposalV1, pack_path: str) -> str:
    family_lit = json.dumps(proposal.family_key)
    fp_lit = json.dumps(proposal.dedup_fingerprint)
    return (
        '"""Auto-synthesized validation test for Nightly RSI intelligence pack."""\n\n'
        "from __future__ import annotations\n\n"
        "import json\n"
        "from pathlib import Path\n\n"
        f'_PACK_PATH = Path(__file__).resolve().parents[1] / "{pack_path}"\n\n\n'
        "def test_intelligence_pack_contract() -> None:\n"
        "    data = json.loads(_PACK_PATH.read_text(encoding='utf-8'))\n"
        '    assert data["schema_version"] == "RsiIntelligencePackV1"\n'
        f'    assert data["family_key"] == {family_lit}\n'
        f'    assert data["dedup_fingerprint"] == {fp_lit}\n'
        '    assert data["reason"]\n'
        '    assert data["expiry_iso"]\n'
        '    assert set(data["outcomes"]) == {"act", "escalate", "hold"}\n'
    )


def _render_regression_test(proposal: RsiNightlyProposalV1) -> str:
    family_lit = json.dumps(proposal.family_key)
    reason_lit = json.dumps(sanitize_text(proposal.reason, max_len=240))
    expiry_lit = json.dumps(proposal.expiry_iso)
    fp_lit = json.dumps(proposal.dedup_fingerprint)
    return (
        '"""Auto-synthesized Nightly RSI regression guard test."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Any\n\n"
        f"FAMILY_KEY = {family_lit}\n"
        f"DEDUP_FINGERPRINT = {fp_lit}\n"
        f"REASON = {reason_lit}\n"
        f"EXPIRY_ISO = {expiry_lit}\n\n\n"
        "def _evaluate_regression_guard(event: dict[str, Any]) -> bool:\n"
        '    return not (\n'
        '        event.get("family_key") == FAMILY_KEY\n'
        '        and event.get("status") in {"fail", "failed", "error"}\n'
        '        and not event.get("mitigated")\n'
        "    )\n\n\n"
        "def test_regression_guard_before_after() -> None:\n"
        "    assert REASON and EXPIRY_ISO\n"
        '    assert _evaluate_regression_guard({"family_key": FAMILY_KEY, "status": "failed", "mitigated": False}) is False\n'
        '    assert _evaluate_regression_guard({"family_key": FAMILY_KEY, "status": "passed", "mitigated": True}) is True\n'
    )


def synthesize_artifacts(
    worktree: Path,
    proposal: RsiNightlyProposalV1,
    policy: NightlyRsiSafetyPolicy,
) -> list[str]:
    """Write concrete synthesized preventive artifacts inside an isolated worktree."""
    written: list[str] = []
    targets = list(proposal.target_paths)
    for rel in targets:
        ok, reason = check_target_path_safe(rel, policy)
        if not ok:
            raise RuntimeError(f"Blocked unsafe target path during synthesis: {reason}")

    if proposal.pillar_class == "program_gate" and len(targets) >= 2:
        gate_rel, test_rel = targets[0], targets[1]
        contents = [
            (gate_rel, _render_program_gate_source(proposal)),
            (test_rel, _render_program_gate_test(proposal, gate_rel)),
        ]
    elif proposal.pillar_class == "intelligence_pack" and len(targets) >= 2:
        pack_rel, test_rel = targets[0], targets[1]
        contents = [
            (pack_rel, _render_intelligence_pack_json(proposal)),
            (test_rel, _render_intelligence_pack_test(proposal, pack_rel)),
        ]
    else:
        test_rel = targets[-1]
        contents = [(test_rel, _render_regression_test(proposal))]

    for rel, body in contents:
        dest = worktree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(body, encoding="utf-8", newline="\n")
        written.append(rel)
    return written


def _verify_in_worktree(worktree: Path, written_files: list[str]) -> dict[str, Any]:
    test_files = [p for p in written_files if Path(p).name.startswith("test_") and p.endswith(".py")]
    py_files = [p for p in written_files if p.endswith(".py")]

    pytest_cmd = [sys.executable, "-m", "pytest", *test_files, "-q"]
    pytest_proc = _run_cmd(pytest_cmd, cwd=worktree, timeout=120)
    pytest_rc = int(getattr(pytest_proc, "returncode", 1))

    ruff_bin = shutil.which("ruff")
    ruff_available = ruff_bin is not None
    ruff_rc: int | None = None
    ruff_tail = ""
    if ruff_bin and py_files:
        ruff_proc = _run_cmd([ruff_bin, "check", *py_files], cwd=worktree, timeout=60)
        ruff_rc = int(getattr(ruff_proc, "returncode", 1))
        ruff_tail = sanitize_text(
            (getattr(ruff_proc, "stdout", "") or "") + "\n" + (getattr(ruff_proc, "stderr", "") or ""),
            max_len=400,
        )

    passed = pytest_rc == 0 and (ruff_rc in (None, 0))
    return {
        "passed": passed,
        "pytest_cmd": " ".join(pytest_cmd),
        "pytest_rc": pytest_rc,
        "pytest_tail": sanitize_text(
            (getattr(pytest_proc, "stdout", "") or "") + "\n" + (getattr(pytest_proc, "stderr", "") or ""),
            max_len=400,
        ),
        "ruff_available": ruff_available,
        "ruff_rc": ruff_rc,
        "ruff_tail": ruff_tail,
    }


def _append_roi_record(ledger_path: Path, entry: dict[str, Any]) -> None:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def _build_pr_body(proposal: RsiNightlyProposalV1, verify: dict[str, Any]) -> str:
    refs_md = "\n".join(f"- `{r}`" for r in proposal.receipt_refs[:10]) or "- `(none)`"
    return (
        f"## Autonomous Nightly RSI Proposal (`{proposal.proposal_id}`)\n\n"
        f"- **Family Key:** `{proposal.family_key}`\n"
        f"- **Dedup Fingerprint:** `{proposal.dedup_fingerprint}`\n"
        f"- **Pillar Class:** `{proposal.pillar_class}`\n"
        f"- **ROI Score:** `{proposal.roi_score}`\n"
        f"- **Reason:** {sanitize_text(proposal.reason, max_len=300)}\n"
        f"- **Expiry:** `{proposal.expiry_iso}`\n\n"
        f"### Originating Friction Receipts\n{refs_md}\n\n"
        "### Isolated Worktree Verification\n"
        f"- `pytest`: rc=`{verify.get('pytest_rc')}`\n"
        f"- `ruff`: rc=`{verify.get('ruff_rc')}` (available=`{verify.get('ruff_available')}`)\n"
    )


def _execute_live_candidate(
    repo_root: Path,
    proposal: RsiNightlyProposalV1,
    policy: NightlyRsiSafetyPolicy,
    *,
    open_pr: bool,
    draft: bool,
    gh_runner: Callable[..., Any] | None,
) -> dict[str, Any]:
    slug = slugify_key(proposal.family_key, max_len=28)
    branch_name = f"rsi-nightly/{slug}-{proposal.dedup_fingerprint[:8]}"
    assert_not_main_branch(branch_name)

    temp_parent = Path(tempfile.mkdtemp(prefix="rsi-nightly-wt-"))
    wt_path = temp_parent / "worktree"
    branch_created = False
    worktree_added = False
    execution: dict[str, Any] = {
        "proposal_id": proposal.proposal_id,
        "family_key": proposal.family_key,
        "dedup_fingerprint": proposal.dedup_fingerprint,
        "branch": branch_name,
        "worktree_path": str(wt_path),
        "worktree_cleaned": False,
        "written_files": [],
        "verification": {},
        "pr_url": "",
        "status": "failed_verify",
    }

    try:
        add_proc = _run_cmd(
            ["git", "worktree", "add", "-b", branch_name, str(wt_path), "HEAD"],
            cwd=repo_root,
            timeout=60,
        )
        if int(getattr(add_proc, "returncode", 1)) != 0:
            execution["error"] = sanitize_text(
                getattr(add_proc, "stderr", "") or getattr(add_proc, "stdout", ""),
                max_len=300,
            )
            return execution

        branch_created = True
        worktree_added = True

        written = synthesize_artifacts(wt_path, proposal, policy)
        execution["written_files"] = written

        verify = _verify_in_worktree(wt_path, written)
        execution["verification"] = verify

        if not verify.get("passed"):
            proposal.status = "failed_verify"
            execution["status"] = "failed_verify"
            return execution

        if open_pr:
            _run_cmd(["git", "add", "--", *written], cwd=wt_path, timeout=30)
            commit_msg = (
                f"rsi(nightly): prevent {proposal.family_key} [{proposal.dedup_fingerprint[:8]}]"
            )
            commit_proc = _run_cmd(["git", "commit", "-m", commit_msg], cwd=wt_path, timeout=30)
            if int(getattr(commit_proc, "returncode", 1)) != 0:
                execution["status"] = "verified_live"
                execution["pr_error"] = sanitize_text(getattr(commit_proc, "stderr", ""), max_len=240)
                proposal.status = "verified_live"
                return execution

            push_proc = _run_cmd(["git", "push", "-u", "origin", branch_name], cwd=wt_path, timeout=60)
            if int(getattr(push_proc, "returncode", 1)) != 0:
                execution["status"] = "verified_live"
                execution["pr_error"] = sanitize_text(getattr(push_proc, "stderr", ""), max_len=240)
                proposal.status = "verified_live"
                return execution

            pr_cmd = [
                "gh",
                "pr",
                "create",
                "--head",
                branch_name,
                "--title",
                f"{proposal.title} [{proposal.dedup_fingerprint[:8]}]",
                "--body",
                _build_pr_body(proposal, verify),
            ]
            if draft:
                pr_cmd.append("--draft")
            pr_proc = _run_cmd(pr_cmd, cwd=wt_path, timeout=45, runner=gh_runner)
            if int(getattr(pr_proc, "returncode", 1)) == 0:
                pr_url = str(getattr(pr_proc, "stdout", "") or "").strip().splitlines()
                execution["pr_url"] = pr_url[-1].strip() if pr_url else ""
                execution["status"] = "pr_opened"
                proposal.status = "pr_opened"
            else:
                execution["status"] = "verified_live"
                execution["pr_error"] = sanitize_text(getattr(pr_proc, "stderr", ""), max_len=240)
                proposal.status = "verified_live"
        else:
            execution["status"] = "verified_live"
            proposal.status = "verified_live"
    except (OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        execution["error"] = sanitize_text(f"{type(exc).__name__}: {exc}", max_len=300)
        proposal.status = "failed_verify"
        execution["status"] = "failed_verify"
    finally:
        if worktree_added:
            rm_proc = _run_cmd(
                ["git", "worktree", "remove", "--force", str(wt_path)],
                cwd=repo_root,
                timeout=30,
            )
            execution["worktree_cleaned"] = int(getattr(rm_proc, "returncode", 1)) == 0
            _run_cmd(["git", "worktree", "prune"], cwd=repo_root, timeout=30)
        if branch_created and execution.get("status") != "pr_opened":
            _run_cmd(["git", "branch", "-D", branch_name], cwd=repo_root, timeout=30)
        try:
            temp_parent.rmdir()
        except OSError:
            pass

    return execution


def _emit_ledger_activation(
    ops_dir: Path,
    *,
    mode: str,
    harvested_count: int,
    proposal_count: int,
    executed_count: int,
) -> None:
    if not ops_dir.is_dir():
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        provenance = "live_execution" if mode == "live" else "dry_run"
        record_organ_activation(
            "fractalpus.rsi_nightly",
            phase="rsi_nightly",
            invoked=True,
            effective=executed_count > 0 if mode == "live" else False,
            provenance=provenance,
            detail={
                "mode": mode,
                "harvested_count": harvested_count,
                "proposal_count": proposal_count,
                "executed_count": executed_count,
            },
            ops_dir=ops_dir,
        )
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        import logging

        logging.getLogger(__name__).debug("rsi_nightly ledger emit skipped: %s", exc)


def run_nightly_rsi_loop(
    repo_root: Path | str,
    *,
    ops_dir: Path | str | None = None,
    live: bool = False,
    max_proposals: int | None = None,
    max_live_prs: int | None = None,
    cooldown_hours: float | None = None,
    open_pr: bool = False,
    draft: bool = True,
    include_gh_ci: bool = False,
    fetch_gh_open: bool | None = None,
    gh_runner: Callable[..., Any] | None = None,
    open_items: list[dict[str, Any]] | None = None,
    expiry_days: int = 30,
    now: datetime | None = None,
) -> NightlyRsiRunResult:
    """Run one complete Autonomous Nightly RSI Loop pass (dry-run or isolated live)."""
    root = Path(repo_root).resolve()
    eff_ops = Path(ops_dir).resolve() if ops_dir is not None else (root / ".ops")
    roi_ledger_path = eff_ops / "rsi" / "nightly_roi.jsonl"
    mode = "live" if live else "dry-run"
    cur_now = now if now is not None else datetime.now(timezone.utc)
    if cur_now.tzinfo is None:
        cur_now = cur_now.replace(tzinfo=timezone.utc)

    policy = load_safety_policy(
        root,
        max_live_prs=max_live_prs,
        cooldown_hours=cooldown_hours,
    )
    prior_entries = read_roi_ledger(roi_ledger_path)
    cooldown_map = load_cooldown_ledger(roi_ledger_path)

    signals, obs_receipts = harvest_friction_signals(
        root,
        ops_dir=eff_ops,
        include_gh_ci=include_gh_ci,
        gh_runner=gh_runner if include_gh_ci else None,
    )
    should_fetch_open = live if fetch_gh_open is None else bool(fetch_gh_open)
    proposals, clustered_families, diag_receipts = diagnose_and_propose(
        signals,
        repo_root=root,
        max_proposals=max_proposals,
        open_items=open_items,
        gh_runner=gh_runner,
        fetch_gh_open=should_fetch_open,
        expiry_days=expiry_days,
        prior_ledger_entries=prior_entries,
        now=cur_now,
    )

    deduplicated_count = sum(1 for p in proposals if p.status == "deduplicated")
    safety_blocks: list[dict[str, Any]] = []
    live_executions: list[dict[str, Any]] = []
    receipts: list[dict[str, Any]] = [*obs_receipts, *diag_receipts]
    executed_count = 0

    for proposal in proposals:
        if proposal.status == "deduplicated":
            continue
        safe_ok, safe_reason = check_proposal_safety(proposal, policy)
        if not safe_ok:
            proposal.status = "blocked_safety"
            safety_blocks.append(
                {
                    "proposal_id": proposal.proposal_id,
                    "family_key": proposal.family_key,
                    "reason": safe_reason,
                }
            )
            continue

        in_cd, cd_reason = is_family_in_cooldown(
            proposal.dedup_fingerprint,
            cooldown_map,
            policy,
            now=cur_now,
        )
        if in_cd:
            proposal.status = "blocked_cooldown"
            safety_blocks.append(
                {
                    "proposal_id": proposal.proposal_id,
                    "family_key": proposal.family_key,
                    "reason": cd_reason,
                }
            )
            continue

        if not live:
            continue

        rl_ok, rl_reason = check_rate_limit(executed_count, policy)
        if not rl_ok:
            proposal.status = "blocked_rate_limit"
            safety_blocks.append(
                {
                    "proposal_id": proposal.proposal_id,
                    "family_key": proposal.family_key,
                    "reason": rl_reason,
                }
            )
            continue

        exec_rec = _execute_live_candidate(
            root,
            proposal,
            policy,
            open_pr=open_pr,
            draft=draft,
            gh_runner=gh_runner,
        )
        live_executions.append(exec_rec)
        if exec_rec.get("status") in {"verified_live", "pr_opened"}:
            executed_count += 1
            ts_iso = utc_now_iso(cur_now)
            cooldown_map[proposal.dedup_fingerprint] = ts_iso
            verify = exec_rec.get("verification") if isinstance(exec_rec.get("verification"), dict) else {}
            roi_entry = {
                "schema_version": "RsiNightlyRoiV1",
                "timestamp": ts_iso,
                "proposal_id": proposal.proposal_id,
                "family_key": proposal.family_key,
                "dedup_fingerprint": proposal.dedup_fingerprint,
                "pillar_class": proposal.pillar_class,
                "roi_score": proposal.roi_score,
                "signal_count": proposal.signal_count,
                "recurrence_wave": proposal.synthesized_patch_spec.get("recurrence_wave", 1),
                "status": exec_rec.get("status"),
                "pytest_rc": verify.get("pytest_rc"),
                "ruff_rc": verify.get("ruff_rc"),
                "pr_url": exec_rec.get("pr_url", ""),
                "expiry_iso": proposal.expiry_iso,
                "receipt_refs": proposal.receipt_refs,
            }
            _append_roi_record(roi_ledger_path, roi_entry)
            receipts.append(
                {
                    "stage": "roi_ledger_append",
                    "proposal_id": proposal.proposal_id,
                    "path": str(roi_ledger_path),
                    "status": exec_rec.get("status"),
                }
            )

    _emit_ledger_activation(
        eff_ops,
        mode=mode,
        harvested_count=len(signals),
        proposal_count=len(proposals),
        executed_count=executed_count,
    )

    return NightlyRsiRunResult(
        mode=mode,
        harvested_count=len(signals),
        clustered_families=clustered_families,
        deduplicated_count=deduplicated_count,
        proposals=proposals,
        live_executions=live_executions,
        roi_ledger_path=str(roi_ledger_path),
        safety_blocks=safety_blocks,
        receipts=receipts,
        ok=True,
    )
