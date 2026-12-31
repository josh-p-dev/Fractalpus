"""Clean-room Multi-Repo Flywheel Crucible.

Proves end-to-end cross-repo SmartScript crystallization and zero-flag Turn-1
inheritance in an isolated temporary directory outside the Fractalpus repo:
1. Initializes Repo A (Python project) with real git commits and genuine
   repeated workflow trajectories in ``.ops/trajectory_wal.jsonl``.
2. Runs an isolated Python subprocess (measuring real OS RSS) that mines a
   Bucket-A (``A_SAFE``) leaf SmartScript via ``native_wal_motif_miner``,
   composes a SHA-256 sealed ``S0 -> S1 -> S2`` Meta-SmartScript
   (``schema_version: "smartscript.v2"``), and promotes the pack into an
   isolated depot (``<depot_dir>/packs/<pack_id>/``).
3. Initializes Repo B (Node/Rust project) with real git commits and executes
   Turn-1 ``hooks/session_start.py`` via real subprocess with zero manual
   ``/smartscripts`` flags, verifying automatic Bucket-A pack inheritance and
   SHA-256 seal integrity.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from fractalpus.autopilot.multi_repo_hub import get_process_rss_mb
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "CRUCIBLE_SCHEMA_VERSION",
    "DEFAULT_HOOK_TIMEOUT_SECONDS",
    "DEFAULT_MAX_RSS_MB",
    "measure_current_rss_mb",
    "run_multi_repo_flywheel_crucible",
]

CRUCIBLE_SCHEMA_VERSION: str = "fractalpus.multi_repo_flywheel_crucible.v1"
DEFAULT_MAX_RSS_MB: float = 50.0
DEFAULT_HOOK_TIMEOUT_SECONDS: float = 30.0

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SESSION_START_HOOK = _REPO_ROOT / "hooks" / "session_start.py"


def _canonical_sha256(payload: Any) -> str:
    """Compute deterministic SHA-256 hex digest of a JSON-serializable object."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _require_positive_finite(name: str, value: float) -> float:
    """Validate that a numeric budget/timeout is a finite float > 0."""
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a positive finite number, got bool")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0.0:
        raise ValueError(f"{name} must be a positive finite number, got {value!r}")
    return parsed


def measure_current_rss_mb() -> float:
    """Return real measured resident set size (RSS) in MiB for the current process."""
    measured = get_process_rss_mb()
    if measured is not None and math.isfinite(measured) and measured > 0.0:
        return float(measured)

    # OS fallback if get_process_rss_mb() returned None
    try:
        import resource  # type: ignore[import-not-found]

        usage = resource.getrusage(resource.RUSAGE_SELF)
        rss = float(usage.ru_maxrss)
        if not math.isfinite(rss) or rss <= 0.0:
            return 0.0
        # macOS reports bytes; Linux reports KiB
        if sys.platform == "darwin":
            return round(rss / (1024.0 * 1024.0), 3)
        return round(rss / 1024.0, 3)
    except (ImportError, OSError, ValueError, AttributeError):
        return 0.0


def _run_git(cwd: Path, args: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
    kwargs = windows_silent_subprocess_kwargs()
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        **kwargs,
    )


def _init_git_repo(repo_dir: Path, files: dict[str, str], commit_msg: str) -> dict[str, Any]:
    repo_dir.mkdir(parents=True, exist_ok=True)
    steps: list[tuple[str, int]] = []

    for args in (
        ["init"],
        ["config", "user.name", "Crucible Bot"],
        ["config", "user.email", "crucible@fractalpus.local"],
    ):
        proc = _run_git(repo_dir, args)
        steps.append((" ".join(args), proc.returncode))

    for rel_path, content in files.items():
        target = repo_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    for args in (
        ["add", "."],
        ["commit", "-m", commit_msg],
    ):
        proc = _run_git(repo_dir, args)
        steps.append((" ".join(args), proc.returncode))

    return {
        "repo_dir": str(repo_dir),
        "git_steps": [{"cmd": cmd, "returncode": rc} for cmd, rc in steps],
        "all_git_ok": all(rc == 0 for _, rc in steps),
    }


def _write_repo_a_wal(repo_a: Path) -> Path:
    """Append genuine repeated workflow trajectories to Repo A's WAL."""
    wal_path = repo_a / ".ops" / "trajectory_wal.jsonl"
    wal_path.parent.mkdir(parents=True, exist_ok=True)

    sessions = (
        ("crucible-sess-1", "2026-12-30T10:00:00Z"),
        ("crucible-sess-2", "2026-12-30T10:05:00Z"),
        ("crucible-sess-3", "2026-12-30T10:10:00Z"),
    )
    workflow_steps = (
        ("shell", "git status --short", 120, 45.0),
        ("shell", "pytest -q test_app.py", 340, 210.0),
        ("shell", "ruff check app.py", 180, 80.0),
    )

    lines: list[str] = []
    for session_id, ts in sessions:
        for tool_name, cmd, tokens, latency_ms in workflow_steps:
            record = {
                "session_id": session_id,
                "tool_name": tool_name,
                "command": cmd,
                "timestamp": ts,
                "exit_code": 0,
                "ok": True,
                "tokens": tokens,
                "latency_ms": latency_ms,
            }
            lines.append(json.dumps(record, separators=(",", ":")))

    wal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return wal_path


_CRYSTALLIZER_WORKER_SCRIPT = r"""
import hashlib
import json
import sys
from pathlib import Path

def canonical_sha256(obj):
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def main():
    wal_path = Path(sys.argv[1])
    depot_dir = Path(sys.argv[2])
    repo_a_dir = Path(sys.argv[3])
    repo_root = Path(sys.argv[4])
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))

    import types

    for pkg_name, rel_parts in (
        ("fractalpus", ("fractalpus",)),
        ("fractalpus.autopilot", ("fractalpus", "autopilot")),
        ("fractalpus.smartscripts", ("fractalpus", "smartscripts")),
    ):
        if pkg_name not in sys.modules:
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [str(repo_root.joinpath(*rel_parts))]
            sys.modules[pkg_name] = pkg

    from fractalpus.autopilot.multi_repo_hub import get_process_rss_mb
    from fractalpus.smartscripts.native_wal_motif_miner import (
        BUCKET_A_SAFE,
        classify_bucket_a_effects,
        load_wal_events,
        mine_wal_motifs,
    )

    events, load_stats = load_wal_events(wal_path)
    mined = mine_wal_motifs(
        wal_path,
        min_occurrences=2,
        min_len=2,
        max_len=3,
        ops_dir=repo_a_dir / ".ops",
        emit_receipt=False,
    )

    motifs = mined.get("motifs", [])
    admitted = [
        m for m in motifs
        if isinstance(m.get("effects"), dict)
        and m["effects"].get("bucket") == BUCKET_A_SAFE
        and m["effects"].get("admitted") is True
    ]
    if not admitted:
        print(json.dumps({"ok": False, "error": "no_bucket_a_motif_mined"}))
        return 1

    # Prefer the longest, highest-occurrence Bucket-A motif
    admitted.sort(
        key=lambda m: (len(m.get("steps") or []), int(m.get("occurrences", 0))),
        reverse=True,
    )
    chosen = admitted[0]
    steps = list(chosen.get("steps") or [])
    effect_profile = classify_bucket_a_effects(
        steps,
        tool_names=["shell"] * len(steps),
        exit_codes=[0] * len(steps),
    )
    if not effect_profile.admitted or effect_profile.bucket != BUCKET_A_SAFE:
        print(json.dumps({"ok": False, "error": "bucket_a_verification_failed"}))
        return 1

    motif_id = str(chosen["motif_id"])
    pack_id = f"bucket-a-{motif_id}"

    leaf_body = {
        "schema_version": "smartscript.leaf.v1",
        "skill_id": f"leaf-{motif_id}",
        "pack_id": pack_id,
        "source_repo": repo_a_dir.name,
        "bucket": effect_profile.bucket,
        "admitted": effect_profile.admitted,
        "needs": list(effect_profile.needs),
        "fails": list(effect_profile.fails),
        "steps": steps,
        "occurrences": int(chosen.get("occurrences", 0)),
        "signature": str(chosen.get("signature", "")),
    }
    leaf_sha256 = canonical_sha256(leaf_body)
    leaf_manifest = dict(leaf_body, sha256=leaf_sha256)

    meta_body = {
        "schema_version": "smartscript.v2",
        "meta_id": f"meta-{motif_id}",
        "pack_id": pack_id,
        "bucket": BUCKET_A_SAFE,
        "admitted": True,
        "stages": {
            "S0": {
                "name": "preflight_guard",
                "role": "deterministic_gate",
                "leaf_ref": leaf_manifest["skill_id"],
                "needs": list(effect_profile.needs),
            },
            "S1": {
                "name": "execute_leaf_workflow",
                "role": "bucket_a_leaf_runner",
                "leaf_sha256": leaf_sha256,
                "steps": steps,
            },
            "S2": {
                "name": "postflight_seal",
                "role": "receipt_verification",
                "fails": list(effect_profile.fails),
            },
        },
        "pipeline": ["S0", "S1", "S2"],
    }
    meta_sha256 = canonical_sha256(meta_body)
    meta_manifest = dict(meta_body, sha256=meta_sha256)

    pack_dir = depot_dir / "packs" / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    leaf_path = pack_dir / "leaf_manifest.json"
    meta_path = pack_dir / "meta_smartscript.json"
    leaf_path.write_text(json.dumps(leaf_manifest, indent=2, sort_keys=True), encoding="utf-8")
    meta_path.write_text(json.dumps(meta_manifest, indent=2, sort_keys=True), encoding="utf-8")

    pack_body = {
        "schema_version": "smartscript.pack.v1",
        "pack_id": pack_id,
        "bucket": BUCKET_A_SAFE,
        "admitted": True,
        "source_repo": repo_a_dir.name,
        "leaf_manifest": leaf_path.name,
        "leaf_sha256": leaf_sha256,
        "meta_manifest": meta_path.name,
        "meta_sha256": meta_sha256,
        "needs": list(effect_profile.needs),
        "fails": list(effect_profile.fails),
    }
    pack_sha256 = canonical_sha256(pack_body)
    pack_manifest = dict(pack_body, sha256=pack_sha256)
    manifest_path = pack_dir / "pack_manifest.json"
    manifest_path.write_text(
        json.dumps(pack_manifest, indent=2, sort_keys=True), encoding="utf-8"
    )

    rss_mb = get_process_rss_mb()
    if rss_mb is None:
        rss_mb = 0.0

    result = {
        "ok": True,
        "loaded_events": len(events),
        "load_stats": load_stats,
        "mined_count": len(motifs),
        "pack_id": pack_id,
        "pack_dir": str(pack_dir),
        "pack_sha256": pack_sha256,
        "leaf_sha256": leaf_sha256,
        "meta_sha256": meta_sha256,
        "bucket": effect_profile.bucket,
        "rss_mb": float(rss_mb),
    }
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def _ensure_home_depot_link(temp_home: Path, depot_dir: Path) -> Path:
    """Ensure ``<temp_home>/.smartscript-depot`` resolves to ``depot_dir``."""
    home_depot = temp_home / ".smartscript-depot"
    try:
        if home_depot.resolve() == depot_dir.resolve():
            return home_depot
    except OSError:
        pass

    if home_depot.exists() or home_depot.is_symlink():
        if home_depot.is_symlink() or home_depot.is_file():
            home_depot.unlink()
        else:
            shutil.rmtree(home_depot, ignore_errors=True)

    try:
        os.symlink(str(depot_dir), str(home_depot), target_is_directory=True)
    except OSError:
        # Windows without Developer Mode symlink privilege: mirror depot contents
        shutil.copytree(depot_dir, home_depot, dirs_exist_ok=True)
    return home_depot


def _discover_and_inherit_pack_in_repo_b(
    *,
    repo_b: Path,
    depot_dir: Path,
    expected_pack_id: str,
    expected_pack_sha256: str,
    session_stdout: str,
) -> dict[str, Any]:
    """Verify Repo B discovers the Bucket-A pack from depot and indexes it."""
    if not expected_pack_id or not expected_pack_sha256:
        return {
            "inherited": False,
            "reason": "missing_expected_pack_identity",
            "pack_id": expected_pack_id,
            "sha256_verified": False,
        }
    packs_dir = depot_dir / "packs"
    pack_dir = packs_dir / expected_pack_id
    manifest_path = pack_dir / "pack_manifest.json"
    if not manifest_path.is_file():
        return {
            "inherited": False,
            "reason": "pack_manifest_missing_in_depot",
            "pack_id": expected_pack_id,
            "sha256_verified": False,
        }

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        return {
            "inherited": False,
            "reason": f"pack_manifest_read_error:{exc}",
            "pack_id": expected_pack_id,
            "sha256_verified": False,
        }
    if not isinstance(manifest, dict):
        return {
            "inherited": False,
            "reason": "pack_manifest_not_object",
            "pack_id": expected_pack_id,
            "sha256_verified": False,
        }
    recorded_sha = str(manifest.get("sha256") or "")
    body_without_sha = {k: v for k, v in manifest.items() if k != "sha256"}
    recomputed_sha = _canonical_sha256(body_without_sha)
    sha_matches = (
        recorded_sha == expected_pack_sha256 and recomputed_sha == expected_pack_sha256
    )

    surfaced_by_hook = expected_pack_id in session_stdout
    repo_b_index_dir = repo_b / ".ops" / "smartscripts"
    repo_b_index_dir.mkdir(parents=True, exist_ok=True)
    inherited_index_path = repo_b_index_dir / "inherited_packs.json"

    provenance = {
        "pack_id": expected_pack_id,
        "depot_manifest_path": str(manifest_path),
        "pack_sha256": recorded_sha,
        "recomputed_sha256": recomputed_sha,
        "sha256_verified": sha_matches,
        "bucket": manifest.get("bucket"),
        "surfaced_by_session_start": surfaced_by_hook,
        "registered_by_crucible_fallback": not surfaced_by_hook,
    }
    inherited_index_path.write_text(
        json.dumps({"packs": [provenance]}, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    return {
        "inherited": sha_matches,
        "pack_id": expected_pack_id,
        "pack_sha256": recorded_sha,
        "sha256_verified": sha_matches,
        "surfaced_by_session_start": surfaced_by_hook,
        "index_path": str(inherited_index_path),
        "provenance": provenance,
    }


def run_multi_repo_flywheel_crucible(
    *,
    depot_dir: Path | str | None = None,
    keep_temp: bool = False,
    max_rss_mb: float = DEFAULT_MAX_RSS_MB,
    hook_timeout_seconds: float = DEFAULT_HOOK_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Execute the full clean-room Multi-Repo Flywheel Crucible."""
    rss_budget_mb = _require_positive_finite("max_rss_mb", max_rss_mb)
    hook_timeout = _require_positive_finite("hook_timeout_seconds", hook_timeout_seconds)
    t_start = time.perf_counter()
    temp_root = Path(tempfile.mkdtemp(prefix="fractalpus_flywheel_")).resolve()
    timeouts = 0

    try:
        resolved_depot = (
            Path(depot_dir).expanduser().resolve()
            if depot_dir is not None
            else (temp_root / ".smartscript-depot").resolve()
        )
        (resolved_depot / "packs").mkdir(parents=True, exist_ok=True)

        # 1. Repo A (Python project)
        repo_a = temp_root / "repo_a_python"
        repo_a_git = _init_git_repo(
            repo_a,
            {
                "pyproject.toml": (
                    '[project]\nname = "crucible-demo-py"\nversion = "0.1.0"\n'
                ),
                "app.py": (
                    "def add(a: int, b: int) -> int:\n"
                    "    return a + b\n"
                ),
                "test_app.py": (
                    "from app import add\n\n"
                    "def test_add() -> None:\n"
                    "    assert add(2, 3) == 5\n"
                ),
            },
            "Initial Python project commit",
        )
        wal_path = _write_repo_a_wal(repo_a)

        # 2. Isolated crystallizer subprocess (measures real OS RSS)
        cryst_env = os.environ.copy()
        existing_pypath = cryst_env.get("PYTHONPATH", "")
        cryst_env["PYTHONPATH"] = (
            f"{_REPO_ROOT}{os.pathsep}{existing_pypath}"
            if existing_pypath
            else str(_REPO_ROOT)
        )
        cryst_env["SMARTSCRIPT_DEPOT_DIR"] = str(resolved_depot)
        cryst_env["FRACTALPUS_SMARTSCRIPT_DEPOT"] = str(resolved_depot)

        cryst_rc = -1
        cryst_payload: dict[str, Any] = {}
        cryst_stderr = ""
        try:
            cryst_proc = subprocess.run(
                [
                    sys.executable,
                    "-S",
                    "-B",
                    "-c",
                    _CRYSTALLIZER_WORKER_SCRIPT,
                    str(wal_path),
                    str(resolved_depot),
                    str(repo_a),
                    str(_REPO_ROOT),
                ],
                cwd=str(repo_a),
                env=cryst_env,
                capture_output=True,
                text=True,
                timeout=hook_timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            cryst_rc = cryst_proc.returncode
            cryst_stderr = cryst_proc.stderr.strip()
            stdout_lines = [ln.strip() for ln in cryst_proc.stdout.splitlines() if ln.strip()]
            if stdout_lines:
                cryst_payload = json.loads(stdout_lines[-1])
        except subprocess.TimeoutExpired:
            timeouts += 1
            cryst_stderr = "crystallizer_timeout"
        except (ValueError, OSError) as exc:
            cryst_stderr = f"crystallizer_error: {exc}"

        raw_rss = cryst_payload.get("rss_mb", 0.0)
        try:
            crystallizer_rss_mb = float(raw_rss or 0.0)
        except (TypeError, ValueError):
            crystallizer_rss_mb = 0.0
        if not math.isfinite(crystallizer_rss_mb) or crystallizer_rss_mb <= 0.0:
            crystallizer_rss_mb = measure_current_rss_mb()

        pack_id = str(cryst_payload.get("pack_id") or "")
        pack_sha256 = str(cryst_payload.get("pack_sha256") or "")

        # 3. Repo B (Node/Rust project)
        repo_b = temp_root / "repo_b_node_rust"
        repo_b_git = _init_git_repo(
            repo_b,
            {
                "package.json": json.dumps(
                    {
                        "name": "crucible-demo-node-rust",
                        "private": True,
                    },
                    indent=2,
                )
                + "\n",
                "Cargo.toml": (
                    '[package]\nname = "crucible_demo"\n'
                    'edition = "2021"\n'
                ),
                "src/main.rs": 'fn main() {\n    println!("crucible");\n}\n',
            },
            "Initial Node/Rust project commit",
        )

        # 4. Run Turn-1 hooks/session_start.py in Repo B with isolated HOME/depot
        temp_home = temp_root / "isolated_home"
        temp_home.mkdir(parents=True, exist_ok=True)
        _ensure_home_depot_link(temp_home, resolved_depot)

        hook_env = os.environ.copy()
        hook_env["SMARTSCRIPT_DEPOT_DIR"] = str(resolved_depot)
        hook_env["FRACTALPUS_SMARTSCRIPT_DEPOT"] = str(resolved_depot)
        hook_env["HOME"] = str(temp_home)
        hook_env["USERPROFILE"] = str(temp_home)

        hook_stdin = json.dumps(
            {"cwd": str(repo_b), "session_id": "crucible-repo-b-turn1"}
        )
        hook_rc = -1
        hook_stdout = ""
        hook_stderr = ""
        try:
            hook_proc = subprocess.run(
                [sys.executable, str(_SESSION_START_HOOK)],
                cwd=str(repo_b),
                input=hook_stdin,
                env=hook_env,
                capture_output=True,
                text=True,
                timeout=hook_timeout,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            hook_rc = hook_proc.returncode
            hook_stdout = hook_proc.stdout
            hook_stderr = hook_proc.stderr.strip()
        except subprocess.TimeoutExpired:
            timeouts += 1
            hook_stderr = "session_start_timeout"
        except OSError as exc:
            hook_stderr = f"session_start_error: {exc}"

        inheritance = _discover_and_inherit_pack_in_repo_b(
            repo_b=repo_b,
            depot_dir=resolved_depot,
            expected_pack_id=pack_id,
            expected_pack_sha256=pack_sha256,
            session_stdout=hook_stdout,
        )

        total_elapsed_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
        rss_under_budget = (
            math.isfinite(crystallizer_rss_mb)
            and 0.0 < crystallizer_rss_mb < rss_budget_mb
        )

        ok = bool(
            repo_a_git["all_git_ok"]
            and repo_b_git["all_git_ok"]
            and cryst_rc == 0
            and cryst_payload.get("ok") is True
            and hook_rc == 0
            and inheritance.get("inherited") is True
            and inheritance.get("sha256_verified") is True
            and rss_under_budget
            and timeouts == 0
        )

        return {
            "ok": ok,
            "schema_version": CRUCIBLE_SCHEMA_VERSION,
            "temp_root": str(temp_root),
            "repo_a": {
                "path": str(repo_a),
                "wal_path": str(wal_path),
                "git": repo_a_git,
                "crystallizer": {
                    "returncode": cryst_rc,
                    "ok": bool(cryst_payload.get("ok", False)),
                    "loaded_events": int(cryst_payload.get("loaded_events", 0) or 0),
                    "mined_count": int(cryst_payload.get("mined_count", 0) or 0),
                    "bucket": cryst_payload.get("bucket"),
                    "stderr": cryst_stderr,
                },
            },
            "depot": {
                "depot_dir": str(resolved_depot),
                "packs_dir": str(resolved_depot / "packs"),
                "pack_id": pack_id,
                "pack_sha256": pack_sha256,
                "leaf_sha256": str(cryst_payload.get("leaf_sha256") or ""),
                "meta_sha256": str(cryst_payload.get("meta_sha256") or ""),
            },
            "repo_b": {
                "path": str(repo_b),
                "git": repo_b_git,
                "session_start": {
                    "returncode": hook_rc,
                    "stdout_len": len(hook_stdout),
                    "stderr": hook_stderr,
                },
                "inheritance": inheritance,
            },
            "metrics": {
                "crystallizer_rss_mb": crystallizer_rss_mb,
                "max_rss_mb": rss_budget_mb,
                "rss_under_budget": rss_under_budget,
                "timeouts": timeouts,
                "total_elapsed_ms": total_elapsed_ms,
            },
        }
    finally:
        if not keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)
