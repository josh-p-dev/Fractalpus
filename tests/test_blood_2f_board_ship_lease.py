"""Blood 2F board_ship/lease contract, 16-process contention, stale-TTL reclaim race, and benchmark tests."""

from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LEASE_DIR = REPO_ROOT / "fractalpus-native" / "board_ship" / "lease"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")


def _discover_blood_bin() -> Path | None:
    env_bin = os.environ.get("BLOOD_BIN")
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    which_bin = shutil.which("blood")
    if which_bin:
        p = Path(which_bin)
        if p.is_file():
            return p
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _run_lease_cli(
    exe: Path,
    args: list[str],
    timeout: float = 15.0,
    *,
    test_mode: bool = True,
) -> tuple[int, dict[str, Any], str, str]:
    env = os.environ.copy()
    if test_mode:
        env["BLOOD_LEASE_TEST_MODE"] = "1"
    else:
        env.pop("BLOOD_LEASE_TEST_MODE", None)
    res = subprocess.run(
        [str(exe), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    stdout_stripped = res.stdout.strip()
    assert stdout_stripped, (
        f"Empty stdout for {args} (rc={res.returncode})\nSTDERR:\n{res.stderr}"
    )
    lines = stdout_stripped.splitlines()
    assert len(lines) == 1, (
        f"Expected single-line JSON on stdout for {args}, got {len(lines)} lines:\n{res.stdout}"
    )
    payload = json.loads(lines[0])
    assert isinstance(payload, dict), f"Expected JSON object, got {type(payload)}: {lines[0]}"
    return res.returncode, payload, res.stdout, res.stderr


def _percentile(samples: list[float], p: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    idx = min(len(ordered) - 1, max(0, int(round((p / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _python_claim_in_process(
    lease_dir: Path,
    pr: int,
    holder: str,
    ttl: int,
    now: int,
) -> dict[str, Any]:
    lease_dir.mkdir(parents=True, exist_ok=True)
    claim_path = lease_dir / f"pr_{pr}.claim"
    expires_at = now + ttl
    doc = {
        "pr": pr,
        "holder": holder,
        "acquired_at": now,
        "expires_at": expires_at,
    }
    raw = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    try:
        fd = os.open(str(claim_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
    except FileExistsError:
        return {
            "ok": False,
            "claimed": False,
            "pr": pr,
            "holder": holder,
            "error": "lease_held",
        }
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)
    return {
        "ok": True,
        "claimed": True,
        "pr": pr,
        "holder": holder,
        "acquired_at": now,
        "expires_at": expires_at,
        "reclaimed_stale": False,
        "error": "",
    }


def _python_status_in_process(lease_dir: Path, pr: int, now: int) -> dict[str, Any]:
    claim_path = lease_dir / f"pr_{pr}.claim"
    if not claim_path.is_file():
        return {"ok": True, "pr": pr, "held": False, "stale": False}
    data = json.loads(claim_path.read_text(encoding="utf-8"))
    return {
        "ok": True,
        "pr": pr,
        "held": True,
        "holder": data["holder"],
        "acquired_at": data["acquired_at"],
        "expires_at": data["expires_at"],
        "stale": int(data["expires_at"]) <= now,
    }


def _python_autoscale_in_process(
    queue_depth: int,
    active_shards: int,
    prs_per_shard: int = 1,
) -> dict[str, Any]:
    desired = (queue_depth + prs_per_shard - 1) // prs_per_shard if queue_depth > 0 else 0
    return {
        "ok": True,
        "queue_depth": queue_depth,
        "active_shards": active_shards,
        "prs_per_shard": prs_per_shard,
        "desired_shards": desired,
        "delta": desired - active_shards,
    }


# ---------------------------------------------------------------------------
# 1. Fast static-guard tests (always run even without blood.exe)
# ---------------------------------------------------------------------------


def test_package_blood_declares_name_entry_and_verify() -> None:
    pkg_path = LEASE_DIR / "package.blood"
    assert pkg_path.is_file(), f"Missing {pkg_path}"
    text = pkg_path.read_text(encoding="utf-8")
    assert 'name: "board_ship_lease"' in text
    assert 'entry: "board_ship_lease.main"' in text
    assert 'name: "verify"' in text


def test_zero_banned_hazards_and_caps_in_lease_blood_sources() -> None:
    blood_files = sorted(LEASE_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found in {LEASE_DIR}"
    banned_tokens = (
        "std.Unsafe",
        "std.crypto",
        "pkg/tls",
        "HARD_CAP",
        "MAX_WORKERS",
        "clamp_",
    )
    violations: list[str] = []
    for path in blood_files:
        content = path.read_text(encoding="utf-8")
        for token in banned_tokens:
            if token in content:
                violations.append(f"{path.name}: contains banned token {token!r}")
    assert not violations, "\n".join(violations)


def test_secure_map_used_and_no_unseeded_maps_in_lease_engine() -> None:
    engine_path = LEASE_DIR / "lease_engine.blood"
    assert engine_path.is_file(), f"Missing {engine_path}"
    content = engine_path.read_text(encoding="utf-8")
    assert "SecureMap" in content, "lease_engine.blood must use std.SecureMap"
    unseeded_patterns = (
        ("std.Map", re.compile(r"\bstd\.Map\b")),
        ("Map.new", re.compile(r"(?<![A-Za-z0-9_])Map\.new\b")),
        ("std.OrderedMap", re.compile(r"\bstd\.OrderedMap\b")),
        ("Set.new", re.compile(r"(?<![A-Za-z0-9_])Set\.new\b")),
    )
    violations: list[str] = []
    for label, pattern in unseeded_patterns:
        if pattern.search(content):
            violations.append(f"lease_engine.blood: forbidden unseeded map/set token {label!r}")
    assert not violations, "\n".join(violations)


def test_no_lease_model_symbol_collisions() -> None:
    formal_model_files = {
        "lease_model.blood",
        "verify_tests.blood",
    }
    collision_re = re.compile(
        r"^\s*(?:pub\s+)?(?:linear\s+)?(?:struct|enum|fn|type)\s+(?:LeaseModel|Lm)[A-Za-z0-9_]*",
        re.MULTILINE,
    )
    collisions: list[str] = []
    for path in sorted(LEASE_DIR.glob("*.blood")):
        if path.name in formal_model_files:
            continue
        content = path.read_text(encoding="utf-8")
        for match in collision_re.finditer(content):
            collisions.append(f"{path.name}: {match.group(0).strip()}")
    assert not collisions, "LeaseModel/Lm symbol collisions:\n" + "\n".join(collisions)


# ---------------------------------------------------------------------------
# 2. Module-scoped release build fixture with a private compiler store
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def lease_binary(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    blood_bin = _discover_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler binary not found (set BLOOD_BIN or install blood)")

    db_dir = tmp_path_factory.mktemp("blood_2f_lease_db")
    build_dir = tmp_path_factory.mktemp("blood_2f_lease_build")
    out_bin = build_dir / ("board_ship_lease.exe" if sys.platform == "win32" else "board_ship_lease")

    build_cmd = [
        str(blood_bin),
        "build",
        "--release",
        "--db",
        str(db_dir),
        "-o",
        str(out_bin),
    ]
    try:
        res = subprocess.run(
            build_cmd,
            cwd=str(LEASE_DIR),
            capture_output=True,
            text=True,
            timeout=180,
        )
        if res.returncode != 0:
            pytest.fail(
                f"blood build --release failed (rc={res.returncode}):\n"
                f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
            )
        assert out_bin.is_file(), f"Expected built binary at {out_bin}"
        yield out_bin
    finally:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            cwd=str(LEASE_DIR),
            timeout=60,
            check=True,
        )


# ---------------------------------------------------------------------------
# 3. Exact CLI contract tests
# ---------------------------------------------------------------------------


def test_claim_contention_and_status_lifecycle(lease_binary: Path, tmp_path: Path) -> None:
    lease_dir = tmp_path / "leases"
    pr = 42

    # Unheld status
    rc, st, _, _ = _run_lease_cli(
        lease_binary,
        ["status", "--lease-dir", str(lease_dir), "--pr", str(pr), "--now", "1000"],
    )
    assert rc == 0
    assert st["ok"] is True
    assert st["held"] is False

    # Initial claim succeeds
    rc, cl, _, _ = _run_lease_cli(
        lease_binary,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-alpha",
            "--ttl",
            "60",
            "--now",
            "1000",
        ],
    )
    assert rc == 0
    assert cl["ok"] is True
    assert cl["claimed"] is True
    assert cl["pr"] == pr
    assert cl["holder"] == "worker-alpha"
    assert cl["acquired_at"] == 1000
    assert cl["expires_at"] == 1060
    assert cl["lease_token"]

    # Duplicate claim rejected while active
    rc, cl2, _, _ = _run_lease_cli(
        lease_binary,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-beta",
            "--ttl",
            "60",
            "--now",
            "1010",
        ],
    )
    assert rc == 1
    assert cl2["ok"] is False
    assert cl2["claimed"] is False
    assert not cl2.get("lease_token")

    # Held & non-stale status
    rc, st_active, _, _ = _run_lease_cli(
        lease_binary,
        ["status", "--lease-dir", str(lease_dir), "--pr", str(pr), "--now", "1059"],
    )
    assert rc == 0
    assert st_active["ok"] is True
    assert st_active["held"] is True
    assert st_active["stale"] is False
    assert st_active["holder"] == "worker-alpha"
    assert st_active["expires_at"] == 1060
    assert not st_active.get("lease_token")

    # Held & stale status at exact boundary expires_at == now
    rc, st_stale, _, _ = _run_lease_cli(
        lease_binary,
        ["status", "--lease-dir", str(lease_dir), "--pr", str(pr), "--now", "1060"],
    )
    assert rc == 0
    assert st_stale["ok"] is True
    assert st_stale["held"] is True
    assert st_stale["stale"] is True


def test_renew_contract(lease_binary: Path, tmp_path: Path) -> None:
    lease_dir = tmp_path / "renew_leases"
    pr = 77

    # Missing lease rejected
    rc, r_miss, _, _ = _run_lease_cli(
        lease_binary,
        [
            "renew",
            "--lease-token",
            "missing",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-a",
            "--ttl",
            "30",
            "--now",
            "1000",
        ],
    )
    assert rc == 1
    assert r_miss["ok"] is False

    # Seed lease [1000, 1060]
    rc, cl, _, _ = _run_lease_cli(
        lease_binary,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-a",
            "--ttl",
            "60",
            "--now",
            "1000",
        ],
    )
    assert rc == 0 and cl["ok"] is True

    # Non-holder renew rejected
    rc, r_wrong, _, _ = _run_lease_cli(
        lease_binary,
        [
            "renew",
            "--lease-token",
            cl["lease_token"],
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-b",
            "--ttl",
            "60",
            "--now",
            "1020",
        ],
    )
    assert rc == 1
    assert r_wrong["ok"] is False

    # Holder renew extends expires_at
    rc, r_ok, _, _ = _run_lease_cli(
        lease_binary,
        [
            "renew",
            "--lease-token",
            cl["lease_token"],
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-a",
            "--ttl",
            "90",
            "--now",
            "1020",
        ],
    )
    assert rc == 0
    assert r_ok["ok"] is True
    assert r_ok["renewed"] is True
    assert r_ok["expires_at"] == 1110

    # Expired lease renew rejected
    rc, r_exp, _, _ = _run_lease_cli(
        lease_binary,
        [
            "renew",
            "--lease-token",
            cl["lease_token"],
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "worker-a",
            "--ttl",
            "60",
            "--now",
            "1110",
        ],
    )
    assert rc == 1
    assert r_exp["ok"] is False


def test_release_contract(lease_binary: Path, tmp_path: Path) -> None:
    lease_dir = tmp_path / "release_leases"
    pr = 88
    release = ["release", "--lease-dir", str(lease_dir), "--pr", str(pr)]

    # Missing lease rejected
    rc, rel_miss, _, _ = _run_lease_cli(
        lease_binary,
        [*release, "--holder", "owner", "--lease-token", "missing"],
    )
    assert rc == 1
    assert rel_miss["ok"] is False

    # Claim
    rc, cl, _, _ = _run_lease_cli(
        lease_binary,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            str(pr),
            "--holder",
            "owner",
            "--ttl",
            "120",
            "--now",
            "2000",
        ],
    )
    assert rc == 0 and cl["ok"] is True

    # Non-holder release rejected and lease stays intact
    rc, rel_wrong, _, _ = _run_lease_cli(
        lease_binary,
        [*release, "--holder", "intruder", "--lease-token", cl["lease_token"]],
    )
    assert rc == 1
    assert rel_wrong["ok"] is False

    rc, st_intact, _, _ = _run_lease_cli(
        lease_binary,
        ["status", "--lease-dir", str(lease_dir), "--pr", str(pr), "--now", "2010"],
    )
    assert rc == 0
    assert st_intact["held"] is True
    assert st_intact["holder"] == "owner"

    # Holder release succeeds and subsequent status shows held: false
    rc, rel_ok, _, _ = _run_lease_cli(
        lease_binary,
        [*release, "--holder", "owner", "--lease-token", cl["lease_token"]],
    )
    assert rc == 0
    assert rel_ok["ok"] is True
    assert rel_ok["released"] is True

    rc, st_after, _, _ = _run_lease_cli(
        lease_binary,
        ["status", "--lease-dir", str(lease_dir), "--pr", str(pr), "--now", "2010"],
    )
    assert rc == 0
    assert st_after["held"] is False


@pytest.mark.parametrize("expire", [True, False], ids=["expired", "released-same-second"])
def test_same_holder_cannot_mutate_successor(
    lease_binary: Path, tmp_path: Path, expire: bool
) -> None:
    owner = ["--lease-dir", str(tmp_path), "--pr", "17", "--holder", "worker"]
    claim = ["claim", *owner, "--ttl", "10", "--now"]
    release = ["release", *owner]
    rc, first, _, _ = _run_lease_cli(lease_binary, [*claim, "1000"])
    assert rc == 0 and first["lease_token"]
    old = ["--lease-token", first["lease_token"]]
    if not expire:
        rc, result, _, _ = _run_lease_cli(lease_binary, [*release, *old])
        assert rc == 0 and result["released"]

    now = "1010" if expire else "1000"
    rc, second, _, _ = _run_lease_cli(lease_binary, [*claim, now])
    assert rc == 0 and second["reclaimed_stale"] is expire
    assert second["lease_token"] and first["lease_token"] != second["lease_token"]
    path = tmp_path / "pr_17.claim"
    successor = path.read_bytes()
    assert json.loads(successor)["lease_token"] == second["lease_token"]

    renew = ["renew", *owner, "--ttl", "30", "--now", now]
    for command in (renew, release):
        for token_args in (old, []):
            rc, denied, _, _ = _run_lease_cli(lease_binary, [*command, *token_args])
            assert rc == 1 and denied["ok"] is False
            assert denied["error"] == "lease_token_mismatch"
            assert path.read_bytes() == successor

    current = ["--lease-token", second["lease_token"]]
    rc, renewed, _, _ = _run_lease_cli(lease_binary, [*renew, *current])
    assert rc == 0 and renewed["expires_at"] == int(now) + 30
    rc, released, _, _ = _run_lease_cli(lease_binary, [*release, *current])
    assert rc == 0 and released["released"] and not path.exists()


def test_production_rejects_injected_clock(lease_binary: Path, tmp_path: Path) -> None:
    target = ["--lease-dir", str(tmp_path), "--pr", "18"]
    owner = [*target, "--holder", "worker", "--ttl", "120"]
    before = int(time.time())
    rc, held, _, _ = _run_lease_cli(lease_binary, ["claim", *owner], test_mode=False)
    assert rc == 0 and before <= held["acquired_at"] <= int(time.time())
    assert held["expires_at"] == held["acquired_at"] + 120
    path = tmp_path / "pr_18.claim"
    original = path.read_bytes()
    for command in (
        ["claim", *owner],
        ["renew", *owner, "--lease-token", held["lease_token"]],
        ["status", *target],
    ):
        rc, denied, _, _ = _run_lease_cli(
            lease_binary, [*command, "--now", str(held["expires_at"])], test_mode=False
        )
        assert rc == 1 and denied["error"] == "test_mode_required"
        assert path.read_bytes() == original


def test_renew_waiting_on_lock_observes_expiry(lease_binary: Path, tmp_path: Path) -> None:
    owner = ["--lease-dir", str(tmp_path), "--pr", "22", "--holder", "worker"]
    # Keep the expiry 0.5–1.5 seconds away, inside lock_path_within's timeout.
    now = time.time()
    ttl = 1 if now % 1 < 0.5 else 2
    rc, held, _, _ = _run_lease_cli(
        lease_binary, ["claim", *owner, "--now", str(int(now)), "--ttl", str(ttl)]
    )
    assert rc == 0
    renew = ["renew", *owner, "--lease-token", held["lease_token"], "--ttl", "60"]
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with (tmp_path / ".pr_22.claim.lock").open("r+b") as sentinel:
            if os.name == "nt":
                import ctypes
                import msvcrt

                # Blood locks one byte past EOF at WIN_LOCK_OFFSET_HI << 32.
                handle = ctypes.c_void_p(msvcrt.get_osfhandle(sentinel.fileno()))
                assert ctypes.windll.kernel32.LockFile(handle, 0, 0x7FFF_FFFF, 1, 0)
            else:
                import fcntl

                fcntl.flock(sentinel, fcntl.LOCK_EX)
            pending = pool.submit(_run_lease_cli, lease_binary, renew, test_mode=False)
            time.sleep(max(0, held["expires_at"] - time.time()) + 0.05)
            assert not pending.done(), "Renewal bypassed the held OS lock"
        rc, denied, _, _ = pending.result()
    assert rc == 1 and denied["error"] == "lease_expired"


def test_expiry_overflow_never_publishes(lease_binary: Path, tmp_path: Path) -> None:
    limit = 2**63 - 1
    owner = ["--lease-dir", str(tmp_path), "--pr", "19", "--holder", "worker"]
    args = [*owner, "--now", str(limit - 10), "--ttl"]
    path = tmp_path / "pr_19.claim"
    rc, denied, _, _ = _run_lease_cli(lease_binary, ["claim", *args, "11"])
    assert rc == 1 and denied["error"] == "ttl_overflow"
    assert not path.exists()
    rc, held, _, _ = _run_lease_cli(lease_binary, ["claim", *args, "10"])
    assert rc == 0 and held["expires_at"] == limit
    original = path.read_bytes()
    rc, denied, _, _ = _run_lease_cli(
        lease_binary, ["renew", *args, "11", "--lease-token", held["lease_token"]]
    )
    assert rc == 1 and denied["error"] == "ttl_overflow"
    assert path.read_bytes() == original


def test_recovers_abandoned_lock_and_partial_claim(lease_binary: Path, tmp_path: Path) -> None:
    target = ["--lease-dir", str(tmp_path), "--pr", "20", "--now", "1000"]
    path = tmp_path / "pr_20.claim"
    path.write_bytes(b'{"pr":20,"holder":')
    (tmp_path / "pr_20.reclaim.lock").write_bytes(b"")
    (tmp_path / ".pr_20.claim.lock").write_bytes(b"interrupted")
    rc, unknown, _, _ = _run_lease_cli(lease_binary, ["status", *target])
    assert rc == 1 and unknown["ok"] is False and unknown["held"] is True
    rc, result, _, _ = _run_lease_cli(
        lease_binary, ["claim", *target, "--holder", "worker", "--ttl", "30"]
    )
    assert rc == 0 and result["claimed"]
    assert json.loads(path.read_bytes())["lease_token"] == result["lease_token"]


def test_unreadable_claim_never_reports_free(lease_binary: Path, tmp_path: Path) -> None:
    target = ["--lease-dir", str(tmp_path), "--pr", "21"]
    # Directories cause read errors even when permission bits are ignored.
    path = tmp_path / "pr_21.claim"
    path.mkdir()
    rc, result, _, _ = _run_lease_cli(lease_binary, ["status", *target])
    assert rc == 1 and result["ok"] is False and result["held"] is True
    rc, denied, _, _ = _run_lease_cli(
        lease_binary, ["claim", *target, "--holder", "worker", "--ttl", "30"]
    )
    assert rc == 1 and denied["claimed"] is False and path.is_dir()


def test_autoscale_unbounded_math(lease_binary: Path) -> None:
    cases = [
        (["autoscale", "--queue-depth", "0", "--active-shards", "5"], 0, -5),
        (
            [
                "autoscale",
                "--queue-depth",
                "10",
                "--active-shards",
                "1",
                "--prs-per-shard",
                "3",
            ],
            4,
            3,
        ),
        (
            [
                "autoscale",
                "--queue-depth",
                "500",
                "--active-shards",
                "2",
                "--prs-per-shard",
                "1",
            ],
            500,
            498,
        ),
    ]
    for args, expected_desired, expected_delta in cases:
        rc, resp, _, _ = _run_lease_cli(lease_binary, args)
        assert rc == 0
        assert resp["ok"] is True
        assert resp["desired_shards"] == expected_desired
        assert resp["delta"] == expected_delta


def test_input_validation_rejects_bad_args(lease_binary: Path, tmp_path: Path) -> None:
    lease_dir = tmp_path / "validation_leases"
    invalid_invocations = [
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "0",
            "--holder",
            "w1",
            "--ttl",
            "30",
        ],
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "10",
            "--holder",
            "w1",
            "--ttl",
            "0",
        ],
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "10",
            "--holder",
            "",
            "--ttl",
            "30",
        ],
    ]
    for args in invalid_invocations:
        rc, resp, _, _ = _run_lease_cli(lease_binary, args)
        assert rc == 1, f"Expected rc=1 for {args}, got {rc}: {resp}"
        assert resp["ok"] is False


# ---------------------------------------------------------------------------
# 4. 16-process contention stress test (5 rounds)
# ---------------------------------------------------------------------------


def test_16_process_contention_stress_5_rounds(lease_binary: Path, tmp_path: Path) -> None:
    num_procs = 16
    num_rounds = 5

    for round_idx in range(num_rounds):
        lease_dir = tmp_path / f"contention_round_{round_idx}"
        lease_dir.mkdir(parents=True, exist_ok=True)
        pr = 1000 + round_idx
        barrier = threading.Barrier(num_procs)

        def _contender(worker_idx: int) -> tuple[int, dict[str, Any], str]:
            holder = f"r{round_idx}-proc-{worker_idx:02d}"
            barrier.wait(timeout=15.0)
            rc, payload, _, stderr = _run_lease_cli(
                lease_binary,
                [
                    "claim",
                    "--lease-dir",
                    str(lease_dir),
                    "--pr",
                    str(pr),
                    "--holder",
                    holder,
                    "--ttl",
                    "120",
                    "--now",
                    "5000",
                ],
                timeout=30.0,
            )
            return rc, payload, stderr

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_procs) as pool:
            futures = [pool.submit(_contender, i) for i in range(num_procs)]
            results = [f.result(timeout=45.0) for f in futures]

        winners = [
            payload
            for rc, payload, _ in results
            if rc == 0 and payload.get("ok") is True and payload.get("claimed") is True
        ]
        rejections = [
            payload
            for rc, payload, _ in results
            if rc == 1 and payload.get("ok") is False and payload.get("claimed") is False
        ]
        assert len(winners) == 1, (
            f"Round {round_idx}: expected exactly 1 winner, got {len(winners)}: {winners}"
        )
        assert len(rejections) == num_procs - 1, (
            f"Round {round_idx}: expected {num_procs - 1} clean rejections, "
            f"got {len(rejections)}; results={results}"
        )

        claim_file = lease_dir / f"pr_{pr}.claim"
        assert claim_file.is_file(), f"Round {round_idx}: missing claim file {claim_file}"
        on_disk = json.loads(claim_file.read_text(encoding="utf-8"))
        assert on_disk["holder"] == winners[0]["holder"], (
            f"Round {round_idx}: on-disk holder mismatch: {on_disk} vs {winners[0]}"
        )


# ---------------------------------------------------------------------------
# 5. Stale-TTL reclaim race test (3 rounds)
# ---------------------------------------------------------------------------


def test_stale_ttl_reclaim_race_3_rounds(lease_binary: Path, tmp_path: Path) -> None:
    num_procs = 16
    race_now_values = [1005, 1006, 1005]

    for round_idx, reclaim_now in enumerate(race_now_values):
        lease_dir = tmp_path / f"stale_round_{round_idx}"
        pr = 2000 + round_idx

        # Seed expired lease: acquired at 1000, ttl 5 -> expires_at 1005
        rc_seed, seed_payload, _, _ = _run_lease_cli(
            lease_binary,
            [
                "claim",
                "--lease-dir",
                str(lease_dir),
                "--pr",
                str(pr),
                "--holder",
                "expired-owner",
                "--ttl",
                "5",
                "--now",
                "1000",
            ],
        )
        assert rc_seed == 0 and seed_payload["ok"] is True
        assert seed_payload["expires_at"] == 1005

        barrier = threading.Barrier(num_procs)

        def _reclaimer(worker_idx: int) -> tuple[int, dict[str, Any], str]:
            holder = f"reclaim-r{round_idx}-w{worker_idx:02d}"
            barrier.wait(timeout=15.0)
            rc, payload, _, stderr = _run_lease_cli(
                lease_binary,
                [
                    "claim",
                    "--lease-dir",
                    str(lease_dir),
                    "--pr",
                    str(pr),
                    "--holder",
                    holder,
                    "--ttl",
                    "60",
                    "--now",
                    str(reclaim_now),
                ],
                timeout=30.0,
            )
            return rc, payload, stderr

        with concurrent.futures.ThreadPoolExecutor(max_workers=num_procs) as pool:
            futures = [pool.submit(_reclaimer, i) for i in range(num_procs)]
            results = [f.result(timeout=45.0) for f in futures]

        winners = [
            payload
            for rc, payload, _ in results
            if (
                rc == 0
                and payload.get("ok") is True
                and payload.get("claimed") is True
                and payload.get("reclaimed_stale") is True
            )
        ]
        rejections = [
            payload
            for rc, payload, _ in results
            if rc == 1 and payload.get("ok") is False and payload.get("claimed") is False
        ]
        assert len(winners) == 1, (
            f"Stale round {round_idx} (now={reclaim_now}): expected 1 reclaimer winner, "
            f"got {len(winners)}: {winners}"
        )
        assert len(rejections) == num_procs - 1, (
            f"Stale round {round_idx} (now={reclaim_now}): expected {num_procs - 1} rejections, "
            f"got {len(rejections)}; results={results}"
        )

        claim_file = lease_dir / f"pr_{pr}.claim"
        assert claim_file.is_file(), f"Stale round {round_idx}: missing claim file"
        on_disk = json.loads(claim_file.read_text(encoding="utf-8"))
        assert on_disk["holder"] == winners[0]["holder"], (
            f"Stale round {round_idx}: on-disk holder mismatch: {on_disk} vs {winners[0]}"
        )


# ---------------------------------------------------------------------------
# 6. Latency benchmark: Blood release binary vs pure-Python helper
# ---------------------------------------------------------------------------


def test_latency_benchmark_blood_vs_python(lease_binary: Path, tmp_path: Path) -> None:
    iterations = 20
    blood_dir = tmp_path / "bench_blood"
    py_sub_dir = tmp_path / "bench_py_sub"
    py_inp_dir = tmp_path / "bench_py_inp"
    py_sub_dir.mkdir(parents=True, exist_ok=True)
    py_inp_dir.mkdir(parents=True, exist_ok=True)

    py_claim_snippet = (
        "import json, os, sys; "
        "d, pr, h, ttl, now = sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]), int(sys.argv[5]); "
        "os.makedirs(d, exist_ok=True); "
        "p = os.path.join(d, f'pr_{pr}.claim'); "
        "fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_RDWR); "
        "os.write(fd, json.dumps({'pr':pr,'holder':h,'acquired_at':now,'expires_at':now+ttl}, separators=(',',':')).encode()); "
        "os.close(fd); "
        "print(json.dumps({'ok':True,'claimed':True,'pr':pr}))"
    )

    blood_claim_ms: list[float] = []
    blood_status_ms: list[float] = []
    blood_autoscale_ms: list[float] = []
    py_sub_claim_ms: list[float] = []
    py_inp_claim_ms: list[float] = []
    py_inp_status_ms: list[float] = []
    py_inp_autoscale_ms: list[float] = []

    for i in range(iterations):
        pr = 3000 + i

        # Blood claim / status / autoscale (subprocess)
        t0 = time.perf_counter()
        rc, resp, _, _ = _run_lease_cli(
            lease_binary,
            [
                "claim",
                "--lease-dir",
                str(blood_dir),
                "--pr",
                str(pr),
                "--holder",
                f"b-{i}",
                "--ttl",
                "60",
                "--now",
                "9000",
            ],
        )
        blood_claim_ms.append((time.perf_counter() - t0) * 1000.0)
        assert rc == 0 and resp["ok"] is True

        t0 = time.perf_counter()
        rc, resp, _, _ = _run_lease_cli(
            lease_binary,
            ["status", "--lease-dir", str(blood_dir), "--pr", str(pr), "--now", "9010"],
        )
        blood_status_ms.append((time.perf_counter() - t0) * 1000.0)
        assert rc == 0 and resp["held"] is True

        t0 = time.perf_counter()
        rc, resp, _, _ = _run_lease_cli(
            lease_binary,
            ["autoscale", "--queue-depth", str(i * 10), "--active-shards", "2"],
        )
        blood_autoscale_ms.append((time.perf_counter() - t0) * 1000.0)
        assert rc == 0 and resp["ok"] is True

        # Python subprocess claim
        t0 = time.perf_counter()
        sub = subprocess.run(
            [sys.executable, "-c", py_claim_snippet, str(py_sub_dir), str(pr), f"p-{i}", "60", "9000"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        py_sub_claim_ms.append((time.perf_counter() - t0) * 1000.0)
        assert sub.returncode == 0

        # Python in-process claim / status / autoscale
        t0 = time.perf_counter()
        r_inp = _python_claim_in_process(py_inp_dir, pr, f"pi-{i}", 60, 9000)
        py_inp_claim_ms.append((time.perf_counter() - t0) * 1000.0)
        assert r_inp["ok"] is True

        t0 = time.perf_counter()
        s_inp = _python_status_in_process(py_inp_dir, pr, 9010)
        py_inp_status_ms.append((time.perf_counter() - t0) * 1000.0)
        assert s_inp["held"] is True

        t0 = time.perf_counter()
        a_inp = _python_autoscale_in_process(i * 10, 2)
        py_inp_autoscale_ms.append((time.perf_counter() - t0) * 1000.0)
        assert a_inp["ok"] is True

    print(
        f"\n[bench N={iterations}] "
        f"blood_claim med={statistics.median(blood_claim_ms):.2f}ms p95={_percentile(blood_claim_ms, 95):.2f}ms | "
        f"blood_status med={statistics.median(blood_status_ms):.2f}ms p95={_percentile(blood_status_ms, 95):.2f}ms | "
        f"blood_autoscale med={statistics.median(blood_autoscale_ms):.2f}ms p95={_percentile(blood_autoscale_ms, 95):.2f}ms | "
        f"py_sub_claim med={statistics.median(py_sub_claim_ms):.2f}ms p95={_percentile(py_sub_claim_ms, 95):.2f}ms | "
        f"py_inp_claim med={statistics.median(py_inp_claim_ms):.3f}ms p95={_percentile(py_inp_claim_ms, 95):.3f}ms | "
        f"py_inp_status med={statistics.median(py_inp_status_ms):.3f}ms p95={_percentile(py_inp_status_ms, 95):.3f}ms | "
        f"py_inp_autoscale med={statistics.median(py_inp_autoscale_ms):.3f}ms p95={_percentile(py_inp_autoscale_ms, 95):.3f}ms"
    )

    for label, samples in (
        ("blood_claim", blood_claim_ms),
        ("blood_status", blood_status_ms),
        ("blood_autoscale", blood_autoscale_ms),
        ("py_sub_claim", py_sub_claim_ms),
        ("py_inp_claim", py_inp_claim_ms),
    ):
        p95 = _percentile(samples, 95)
        assert 0.0 < p95 < 5000.0, f"{label} p95 out of sane range: {p95:.2f}ms"
