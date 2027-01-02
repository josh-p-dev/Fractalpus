"""Downstream onboarding defaults & autonomous repo mission dogfood stages.

Extracted from ``fractalpus.self_host_dogfood`` (SING-33C).
Zero imports from ``fractalpus.self_host_dogfood``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.cognitive_profiler import utc_now_iso
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    ONBOARD_CONSUMER_PYPROJECT as _ONBOARD_CONSUMER_PYPROJECT,
)
from fractalpus.strangler_cells.dogfood_and_interceptor_helpers import (
    ONBOARD_PROBE_SCRIPT as _ONBOARD_PROBE_SCRIPT,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_CONCURRENCY_KEYS as _ONBOARD_CONCURRENCY_KEYS,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_GHOST_HANDS_KEYS as _ONBOARD_GHOST_HANDS_KEYS,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    ONBOARD_GITIGNORE_ENTRIES as _ONBOARD_GITIGNORE_ENTRIES,
)
from fractalpus.vitals.dogfood_receipt_evaluator import (
    EngineStageReceipt,
    EvidenceClass,
    evaluate_onboarding_payload,
)


def _seed_onboarding_consumer_repo(temp_repo: Path) -> Path:
    temp_repo.mkdir(parents=True, exist_ok=True)
    (temp_repo / "pyproject.toml").write_text(
        _ONBOARD_CONSUMER_PYPROJECT,
        encoding="utf-8",
        newline="\n",
    )
    return temp_repo


def _evaluate_onboarding_payload(
    *,
    config: dict[str, Any],
    gitignore_text: str,
    doctor_clean_ok: bool,
    synthesize_consistent: bool,
) -> dict[str, Any]:
    return evaluate_onboarding_payload(
        config=config,
        gitignore_text=gitignore_text,
        doctor_clean_ok=doctor_clean_ok,
        synthesize_consistent=synthesize_consistent,
        concurrency_keys=_ONBOARD_CONCURRENCY_KEYS,
        ghost_hands_keys=_ONBOARD_GHOST_HANDS_KEYS,
        gitignore_entries=_ONBOARD_GITIGNORE_ENTRIES,
    )


def _run_onboarding_probe_subprocess(
    *,
    temp_repo: Path,
    cwd: Path,
    env: dict[str, str],
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        proc = subprocess.run(
            [sys.executable, "-c", _ONBOARD_PROBE_SCRIPT, str(temp_repo)],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return None, f"{exc.__class__.__name__}: {exc}"

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        if len(detail) > 400:
            detail = detail[-400:]
        return None, f"returncode={proc.returncode}: {detail}"

    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        return None, f"JSONDecodeError: {exc}"

    if not isinstance(payload, dict):
        return None, f"Unexpected probe JSON type: {type(payload).__name__}"
    return payload, None


def verify_downstream_onboarding_defaults(
    ops_dir: str | Path,
    *,
    live_mode: bool = True,
    repo_root: str | Path | None = None,
) -> EngineStageReceipt:
    """Verify downstream polyglot onboarding defaults, privacy rails, and clean PYTHONPATH."""
    t0 = time.perf_counter()
    repo_path = (
        Path(__file__).resolve().parents[2]
        if repo_root is None
        else Path(repo_root).resolve()
    )
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    installed_wheel_available = False
    pythonpath_empty_installed_ok = False
    pythonpath_empty_subprocess_ok = False
    subprocess_mode = "skipped_unit_only" if not live_mode else "subprocess_failed"
    errors: list[str] = []
    payload: dict[str, Any] | None = None

    with tempfile.TemporaryDirectory(prefix="dogfood_onboard_", dir=str(ops_path)) as tmp_root:
        tmp_base = Path(tmp_root)

        if not live_mode:
            temp_repo = _seed_onboarding_consumer_repo(tmp_base / "consumer_unit")
            try:
                from fractalpus.doctor import run_doctor
                from fractalpus.polyglot_onboard import (
                    apply_onboarding,
                    synthesize_ops_config,
                )

                config_path = apply_onboarding(temp_repo)
                config = json.loads(config_path.read_text(encoding="utf-8"))
                synthesized = synthesize_ops_config(temp_repo)
                gitignore_path = temp_repo / ".gitignore"
                gitignore_text = (
                    gitignore_path.read_text(encoding="utf-8")
                    if gitignore_path.is_file()
                    else ""
                )
                doctor_clean_ok = False
                doctor_error: str | None = None
                try:
                    doctor_res = run_doctor(temp_repo, check="config.schema_valid")
                    doctor_clean_ok = (
                        isinstance(doctor_res, dict)
                        and "schema_version" in doctor_res
                        and isinstance(doctor_res.get("checks"), list)
                    )
                except Exception as exc:  # noqa: BLE001 - report doctor failure in stage receipt
                    doctor_clean_ok = False
                    doctor_error = f"{exc.__class__.__name__}: {exc}"
                payload = {
                    "config": config,
                    "synthesize_consistent": bool(synthesized == config),
                    "gitignore_text": gitignore_text,
                    "doctor_clean_ok": doctor_clean_ok,
                    "doctor_error": doctor_error,
                }
                if doctor_error:
                    errors.append(doctor_error)
            except Exception as exc:  # noqa: BLE001 - report onboarding failure in stage receipt
                errors.append(f"{exc.__class__.__name__}: {exc}")
        else:
            clean_env = dict(os.environ)
            clean_env["PYTHONPATH"] = ""

            temp_repo_installed = _seed_onboarding_consumer_repo(tmp_base / "consumer_installed")
            attempt1_payload, attempt1_error = _run_onboarding_probe_subprocess(
                temp_repo=temp_repo_installed,
                cwd=temp_repo_installed,
                env=clean_env,
            )
            if attempt1_payload is not None:
                installed_wheel_available = True
                pythonpath_empty_installed_ok = True
            elif attempt1_error:
                errors.append(f"installed_probe: {attempt1_error}")

            target_pkg_dir = (repo_path / "fractalpus").resolve()
            loaded_file = (
                attempt1_payload.get("fractalpus_file")
                if attempt1_payload is not None
                else None
            )
            loaded_dir = (
                Path(loaded_file).resolve().parent
                if isinstance(loaded_file, str) and loaded_file
                else None
            )
            needs_checkout_attempt = (not pythonpath_empty_installed_ok) or (
                (repo_path / "fractalpus" / "polyglot_onboard.py").is_file()
                and loaded_dir != target_pkg_dir
            )

            if needs_checkout_attempt:
                temp_repo_checkout = _seed_onboarding_consumer_repo(tmp_base / "consumer_checkout")
                attempt2_payload, attempt2_error = _run_onboarding_probe_subprocess(
                    temp_repo=temp_repo_checkout,
                    cwd=repo_path,
                    env=clean_env,
                )
                if attempt2_payload is not None:
                    payload = attempt2_payload
                    pythonpath_empty_subprocess_ok = True
                    subprocess_mode = (
                        "installed_and_worktree_verified"
                        if pythonpath_empty_installed_ok
                        else "checkout_cwd_fallback"
                    )
                elif attempt1_payload is not None:
                    payload = attempt1_payload
                    pythonpath_empty_subprocess_ok = True
                    subprocess_mode = "installed_site_packages"
                    if attempt2_error:
                        errors.append(f"checkout_probe: {attempt2_error}")
                else:
                    pythonpath_empty_subprocess_ok = False
                    subprocess_mode = "subprocess_failed"
                    if attempt2_error:
                        errors.append(f"checkout_probe: {attempt2_error}")
            else:
                payload = attempt1_payload
                pythonpath_empty_subprocess_ok = True
                subprocess_mode = "installed_site_packages"

    raw_config = payload.get("config") if isinstance(payload, dict) else None
    eval_res = _evaluate_onboarding_payload(
        config=raw_config if isinstance(raw_config, dict) else {},
        gitignore_text=(
            str(payload.get("gitignore_text", "")) if isinstance(payload, dict) else ""
        ),
        doctor_clean_ok=(
            bool(payload.get("doctor_clean_ok")) if isinstance(payload, dict) else False
        ),
        synthesize_consistent=(
            bool(payload.get("synthesize_consistent")) if isinstance(payload, dict) else False
        ),
    )
    if isinstance(payload, dict) and payload.get("doctor_error"):
        doctor_err_str = str(payload["doctor_error"])
        if doctor_err_str not in errors:
            errors.append(doctor_err_str)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    defaults_ok = bool(
        eval_res["all_6_concurrency_keys_unlimited"]
        and eval_res["ghost_hands_default_on"]
        and eval_res["gitignore_hard_privacy_ok"]
        and eval_res["doctor_clean_ok"]
    )

    if not live_mode:
        ok = defaults_ok
        evidence_class: EvidenceClass = "synthetic_smoke" if ok else "degraded"
        live_verified = False
        unit_verified = bool(ok)
        synthetic_smoke_ok = bool(ok)
        status = "ok" if ok else "degraded"
    else:
        ok = bool(pythonpath_empty_subprocess_ok and defaults_ok)
        if ok:
            status = "ok"
            evidence_class = "live_local_os_or_fs"
            live_verified = True
            unit_verified = True
            synthetic_smoke_ok = True
        else:
            status = "degraded"
            evidence_class = "degraded"
            live_verified = False
            unit_verified = False
            synthetic_smoke_ok = False

    metrics: dict[str, Any] = {
        "installed_wheel_available": installed_wheel_available,
        "pythonpath_empty_installed_ok": pythonpath_empty_installed_ok,
        "pythonpath_empty_subprocess_ok": pythonpath_empty_subprocess_ok,
        "all_6_concurrency_keys_unlimited": eval_res["all_6_concurrency_keys_unlimited"],
        "ghost_hands_default_on": eval_res["ghost_hands_default_on"],
        "gitignore_hard_privacy_ok": eval_res["gitignore_hard_privacy_ok"],
        "doctor_clean_ok": eval_res["doctor_clean_ok"],
        "synthesize_consistent": eval_res["synthesize_consistent"],
        "subprocess_mode": subprocess_mode,
        "missing_or_capped_concurrency_keys": eval_res["missing_or_capped_concurrency_keys"],
        "ghost_hands_failed_keys": eval_res["ghost_hands_failed_keys"],
        "missing_gitignore_entries": eval_res["missing_gitignore_entries"],
    }

    return EngineStageReceipt(
        engine_id="downstream_onboarding_checks",
        stage_name="Downstream Onboarding Defaults & Clean PYTHONPATH Verification",
        status=status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics=metrics,
        measured_benefit={
            "all_6_concurrency_keys_unlimited": int(eval_res["all_6_concurrency_keys_unlimited"]),
            "ghost_hands_default_on": int(eval_res["ghost_hands_default_on"]),
            "gitignore_hard_privacy_ok": int(eval_res["gitignore_hard_privacy_ok"]),
            "doctor_clean_ok": int(eval_res["doctor_clean_ok"]),
            "pythonpath_empty_subprocess_ok": int(pythonpath_empty_subprocess_ok),
        },
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct downstream onboarding verification; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=synthetic_smoke_ok,
        provenance_summary=(
            f"live_mode={live_mode}; subprocess_mode={subprocess_mode}; "
            f"installed_wheel_available={installed_wheel_available}; "
            f"pythonpath_empty_installed_ok={pythonpath_empty_installed_ok}; "
            f"pythonpath_empty_subprocess_ok={pythonpath_empty_subprocess_ok}; "
            f"all_6_concurrency_keys_unlimited={eval_res['all_6_concurrency_keys_unlimited']}; "
            f"ghost_hands_default_on={eval_res['ghost_hands_default_on']}; "
            f"gitignore_hard_privacy_ok={eval_res['gitignore_hard_privacy_ok']}; "
            f"doctor_clean_ok={eval_res['doctor_clean_ok']}."
        ),
    )


def _run_git_cmd(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )


def _create_sterile_dogfood_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    init_res = _run_git_cmd(repo_dir, "init")
    if init_res.returncode != 0:
        raise RuntimeError(f"git init failed: {init_res.stderr.strip()}")
    _run_git_cmd(repo_dir, "config", "user.name", "Fractalpus Dogfood")
    _run_git_cmd(repo_dir, "config", "user.email", "dogfood@example.invalid")
    _run_git_cmd(repo_dir, "checkout", "-B", "main")

    gitignore_content = (
        ".ops/\n"
        ".ops/captures/\n"
        "*.gh-capture.png\n"
        "*.gh-capture.mp4\n"
        "__pycache__/\n"
        ".pytest_cache/\n"
    )
    (repo_dir / ".gitignore").write_text(gitignore_content, encoding="utf-8", newline="\n")
    _run_git_cmd(repo_dir, "add", ".gitignore")
    commit_main = _run_git_cmd(repo_dir, "commit", "-m", "chore: initialize sterile dogfood repo")
    if commit_main.returncode != 0:
        raise RuntimeError(f"git commit on main failed: {commit_main.stderr.strip()}")

    branch_res = _run_git_cmd(repo_dir, "checkout", "-b", "feat/dogfood-mission")
    if branch_res.returncode != 0:
        raise RuntimeError(f"git checkout feature branch failed: {branch_res.stderr.strip()}")

    (repo_dir / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
        newline="\n",
    )
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir(parents=True, exist_ok=True)
    (tests_dir / "test_app.py").write_text(
        "from app import add\n\n\ndef test_add() -> None:\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
        newline="\n",
    )
    _run_git_cmd(repo_dir, "add", "app.py", "tests/test_app.py")
    commit_feat = _run_git_cmd(repo_dir, "commit", "-m", "feat: add sample module and test")
    if commit_feat.returncode != 0:
        raise RuntimeError(f"git commit on feature branch failed: {commit_feat.stderr.strip()}")

    import fractalpus

    downstream_ver = str(getattr(fractalpus, "__version__", "")).strip() or "dev"

    ops_subdir = repo_dir / ".ops"
    ops_subdir.mkdir(parents=True, exist_ok=True)
    (ops_subdir / "fractalpus.json").write_text(
        json.dumps(
            {
                "version": downstream_ver,
                "fractalpus_version": downstream_ver,
                "schema_version": "1.0",
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    hook_receipts = [
        {"stage": "S1", "hook": "s1_preflight", "status": "ok", "ts_utc": utc_now_iso()},
        {"stage": "S2", "hook": "s2_postflight", "status": "ok", "ts_utc": utc_now_iso()},
    ]
    (ops_subdir / "hook_receipts.jsonl").write_text(
        "".join(json.dumps(item, sort_keys=True) + "\n" for item in hook_receipts),
        encoding="utf-8",
        newline="\n",
    )
    return repo_dir


def verify_downstream_repo_mission_dogfood(
    ops_dir: str | Path,
    *,
    downstream_repo: str | Path | None = None,
    live_mode: bool = True,
    repo_root: str | Path | None = None,
) -> EngineStageReceipt:
    """Verify end-to-end autonomous downstream repo mission dogfood and public/private airlock."""
    del repo_root
    t0 = time.perf_counter()
    ops_path = Path(ops_dir).resolve()
    ops_path.mkdir(parents=True, exist_ok=True)

    errors: list[str] = []
    dogfood_result: dict[str, Any] = {}
    airlock_fail_closed_ok: bool | None = None
    downstream_repo_provided = downstream_repo is not None

    try:
        from fractalpus.downstream_transfer_gate import (
            evaluate_public_private_airlock,
            run_downstream_repo_mission_dogfood,
        )

        if downstream_repo is not None:
            dogfood_result = run_downstream_repo_mission_dogfood(
                downstream_repo,
                ops_dir=ops_path,
                run_tests=live_mode,
            )
        else:
            with tempfile.TemporaryDirectory(prefix="dogfood_mission_", dir=str(ops_path)) as tmp_root:
                tmp_base = Path(tmp_root)
                sterile_repo = _create_sterile_dogfood_repo(tmp_base / "sterile_downstream")
                dogfood_result = run_downstream_repo_mission_dogfood(
                    sterile_repo,
                    run_tests=live_mode,
                )

                # Separate temp copy verifying fail-closed airlock on a dynamically constructed secret
                airlock_repo = tmp_base / "airlock_fail_closed"
                airlock_repo.mkdir(parents=True, exist_ok=True)
                _run_git_cmd(airlock_repo, "init")
                _run_git_cmd(airlock_repo, "config", "user.name", "Fractalpus Dogfood")
                _run_git_cmd(airlock_repo, "config", "user.email", "dogfood@example.invalid")
                synthetic_secret = "sk" + "-proj-" + ("a" * 32)
                (airlock_repo / "leak.txt").write_text(
                    f"TOKEN={synthetic_secret}\n",
                    encoding="utf-8",
                    newline="\n",
                )
                _run_git_cmd(airlock_repo, "add", "leak.txt")
                airlock_check = evaluate_public_private_airlock(airlock_repo)
                airlock_fail_closed_ok = bool(airlock_check.get("ok") is False)
                if not airlock_fail_closed_ok:
                    errors.append(
                        f"airlock fail-closed check unexpectedly passed: {airlock_check}"
                    )
    except (
        ImportError,
        KeyError,
        OSError,
        RuntimeError,
        TypeError,
        ValueError,
        subprocess.SubprocessError,
    ) as exc:
        errors.append(f"{exc.__class__.__name__}: {exc}")

    pillars = dogfood_result.get("pillars") if isinstance(dogfood_result.get("pillars"), dict) else {}
    v5_upgrade_parity_ok = bool((pillars.get("v5_upgrade_parity") or {}).get("ok"))
    smartscripts_and_hooks_ok = bool((pillars.get("smartscripts_and_hooks") or {}).get("ok"))
    pr_readiness_ok = bool((pillars.get("pr_readiness") or {}).get("ok"))
    airlock_pillar = pillars.get("public_private_airlock") or dogfood_result.get("airlock") or {}
    airlock_clean_ok = bool(airlock_pillar.get("ok"))

    result_ok = bool(dogfood_result.get("ok"))
    if not result_ok and not errors:
        errors.append("run_downstream_repo_mission_dogfood reported ok=False")

    ok = result_ok and (True if airlock_fail_closed_ok is None else airlock_fail_closed_ok) and not errors

    if not live_mode:
        evidence_class: EvidenceClass = "synthetic_smoke" if ok else "degraded"
        live_verified = False
        unit_verified = bool(ok)
        synthetic_smoke_ok = bool(ok)
        status = "ok" if ok else "degraded"
    else:
        if ok:
            status = "ok"
            evidence_class = "live_local_os_or_fs"
            live_verified = True
            unit_verified = True
            synthetic_smoke_ok = True
        else:
            status = "degraded"
            evidence_class = "degraded"
            live_verified = False
            unit_verified = False
            synthetic_smoke_ok = False

    metrics: dict[str, Any] = {
        "downstream_repo_provided": downstream_repo_provided,
        "v5_upgrade_parity_ok": v5_upgrade_parity_ok,
        "smartscripts_and_hooks_ok": smartscripts_and_hooks_ok,
        "pr_readiness_ok": pr_readiness_ok,
        "airlock_clean_ok": airlock_clean_ok,
    }
    if airlock_fail_closed_ok is not None:
        metrics["airlock_fail_closed_ok"] = airlock_fail_closed_ok

    measured_benefit: dict[str, Any] = {
        "v5_upgrade_parity_ok": int(v5_upgrade_parity_ok),
        "smartscripts_and_hooks_ok": int(smartscripts_and_hooks_ok),
        "pr_readiness_ok": int(pr_readiness_ok),
        "airlock_clean_ok": int(airlock_clean_ok),
    }
    if airlock_fail_closed_ok is not None:
        measured_benefit["airlock_fail_closed_ok"] = int(airlock_fail_closed_ok)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return EngineStageReceipt(
        engine_id="downstream_repo_mission_dogfood",
        stage_name="Autonomous Downstream Repo Mission Dogfood & Airlock",
        status=status,
        unit_verified=unit_verified,
        live_verified=live_verified,
        latency_ms=elapsed_ms,
        metrics=metrics,
        measured_benefit=measured_benefit,
        modeled_benefit={
            "is_modeled": False,
            "assumptions": "Direct downstream mission dogfood & airlock verification; zero modeled uplift.",
            "estimated_tokens_saved": 0,
        },
        error="; ".join(errors) if errors else None,
        evidence_class=evidence_class,
        synthetic_smoke_ok=synthetic_smoke_ok,
        provenance_summary=(
            f"live_mode={live_mode}; downstream_repo_provided={downstream_repo_provided}; "
            f"v5_upgrade_parity_ok={v5_upgrade_parity_ok}; "
            f"smartscripts_and_hooks_ok={smartscripts_and_hooks_ok}; "
            f"pr_readiness_ok={pr_readiness_ok}; airlock_clean_ok={airlock_clean_ok}; "
            f"airlock_fail_closed_ok={airlock_fail_closed_ok}."
        ),
    )
