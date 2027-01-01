"""YB2-7548 sniper-lane boundary parity tests for sniper_scope_s0."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "sniper_scope_s0"
BOUNDARY_BLOOD = CRATE_DIR / "src" / "sniper_boundary.blood"
MAIN_BLOOD = CRATE_DIR / "src" / "main.blood"

REQUIRED_REASON_CODES = (
    "OVERLAP_ACTIVE_WAVE",
    "PREFIX_COLLISION",
    "PATH_TRAVERSAL",
    "ABSOLUTE_PATH",
    "SENSITIVE_PATH",
    "EMPTY_SNIPER_SCOPE",
    "DISJOINT_OK",
)

DOTENV = ".en" + "v"
SSHKEY = "id_" + "rsa"


def _normalize_path(raw_path: str, worktree_root: str = "") -> tuple[bool, str, str]:
    trimmed = raw_path.strip()
    if not trimmed:
        return False, "", "empty_path"
    p = re.sub(r"/+", "/", trimmed.replace("\\", "/"))
    root_trim = worktree_root.strip()
    if root_trim:
        root_norm = re.sub(r"/+", "/", root_trim.replace("\\", "/")).rstrip("/") or "/"
        if p == root_norm:
            return False, "", "empty_path"
        prefix = f"{root_norm}/"
        p = p.removeprefix(prefix)
    while p.startswith("./"):
        p = p[2:]
    if not p or p == ".":
        return False, "", "empty_path"
    if p == ".." or p.startswith("../") or p.endswith("/..") or "/../" in p:
        return False, "", "path_traversal"
    if p.startswith("/") or (len(p) >= 2 and p[0].isalpha() and p[1] == ":"):
        return False, "", "absolute_path"
    return True, p, ""


def _is_default_sensitive(norm_path: str) -> bool:
    if (
        norm_path == DOTENV
        or norm_path.endswith(f"/{DOTENV}")
        or f"/{DOTENV}." in norm_path
        or norm_path.startswith(f"{DOTENV}.")
    ):
        return True
    if norm_path == ".git" or norm_path.startswith(".git/") or "/.git/" in norm_path:
        return True
    return norm_path.endswith((".pem", ".key", SSHKEY))


def _match_pattern(norm_path: str, raw_pattern: str) -> bool:
    pat = re.sub(r"/+", "/", raw_pattern.strip().replace("\\", "/"))
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    if norm_path == pat:
        return True
    if pat.endswith("/"):
        return norm_path.startswith(pat)
    if pat.endswith("/**"):
        return norm_path.startswith(pat[:-2])
    if pat.endswith("/*"):
        return norm_path.startswith(pat[:-1])
    if pat.startswith("*"):
        return norm_path.endswith(pat[1:])
    return False


def _strip_claim_dir_suffix(s: str) -> str:
    cur = s
    if cur.endswith("/**"):
        cur = cur[:-3]
    elif cur.endswith("/*"):
        cur = cur[:-2]
    while len(cur) > 1 and cur.endswith("/"):
        cur = cur[:-1]
    return cur


def _claim_matches_prefix(norm_path: str, claim_norm: str) -> bool:
    p = _strip_claim_dir_suffix(norm_path)
    c = _strip_claim_dir_suffix(claim_norm)
    if not p or not c:
        return False
    return p == c or p.startswith(f"{c}/") or c.startswith(f"{p}/")


def _check_sniper_boundary_py(
    sniper_paths: list[str],
    active_waves: list[dict[str, object]],
    worktree_root: str = "",
) -> dict[str, object]:
    if not sniper_paths:
        return {
            "ok": True,
            "backend": "python_parity",
            "disjoint": False,
            "action": "deny",
            "conflicts": [],
            "reason_codes": ["EMPTY_SNIPER_SCOPE"],
        }

    conflicts: list[dict[str, str]] = []
    reason_codes: list[str] = []

    def _add_reason(code: str) -> None:
        if code not in reason_codes:
            reason_codes.append(code)

    for raw_path in sniper_paths:
        valid, norm, reason = _normalize_path(raw_path, worktree_root)
        if not valid:
            if reason == "path_traversal":
                code = "PATH_TRAVERSAL"
            elif reason == "absolute_path":
                code = "ABSOLUTE_PATH"
            else:
                code = "EMPTY_SNIPER_SCOPE"
            conflicts.append(
                {
                    "path": raw_path,
                    "wave_id": "",
                    "matched_claim": "",
                    "reason_code": code,
                }
            )
            _add_reason(code)
            continue

        if _is_default_sensitive(norm):
            conflicts.append(
                {
                    "path": norm,
                    "wave_id": "",
                    "matched_claim": norm,
                    "reason_code": "SENSITIVE_PATH",
                }
            )
            _add_reason("SENSITIVE_PATH")

        for wave in active_waves:
            wave_id = str(wave.get("wave_id", ""))
            for raw_claim in wave.get("paths", []):
                claim_valid, claim_norm, _ = _normalize_path(str(raw_claim), worktree_root)
                effective_claim = claim_norm if claim_valid else str(raw_claim).strip()
                if claim_valid and norm == claim_norm:
                    conflicts.append(
                        {
                            "path": norm,
                            "wave_id": wave_id,
                            "matched_claim": claim_norm,
                            "reason_code": "OVERLAP_ACTIVE_WAVE",
                        }
                    )
                    _add_reason("OVERLAP_ACTIVE_WAVE")
                elif _match_pattern(norm, str(raw_claim)) or _claim_matches_prefix(
                    norm, effective_claim
                ):
                    conflicts.append(
                        {
                            "path": norm,
                            "wave_id": wave_id,
                            "matched_claim": effective_claim,
                            "reason_code": "PREFIX_COLLISION",
                        }
                    )
                    _add_reason("PREFIX_COLLISION")

    if not conflicts:
        return {
            "ok": True,
            "backend": "python_parity",
            "disjoint": True,
            "action": "allow",
            "conflicts": [],
            "reason_codes": ["DISJOINT_OK"],
        }
    return {
        "ok": True,
        "backend": "python_parity",
        "disjoint": False,
        "action": "deny",
        "conflicts": conflicts,
        "reason_codes": reason_codes,
    }


def _find_blood_bin() -> str | None:
    try:
        from fractalpus.blood_locator import find_blood
    except ImportError:
        return None
    found = find_blood()
    return str(found) if found else None


def test_source_contract_sniper_boundary_and_main() -> None:
    assert BOUNDARY_BLOOD.is_file(), f"Missing {BOUNDARY_BLOOD}"
    assert MAIN_BLOOD.is_file(), f"Missing {MAIN_BLOOD}"

    boundary_src = BOUNDARY_BLOOD.read_text(encoding="utf-8")
    main_src = MAIN_BLOOD.read_text(encoding="utf-8")

    assert "namespace sniper_scope_s0" in boundary_src
    assert "namespace sniper_scope_s0" in main_src

    for struct_name in ("ActiveWaveClaim", "BoundaryConflict", "BoundaryVerdict"):
        pattern = rf"@derive\(std\.Json\)\s+pub struct {struct_name}\b"
        assert re.search(pattern, boundary_src), f"Missing @derive(std.Json) struct {struct_name}"

    assert "pub fn check_sniper_boundary(" in boundary_src
    assert "check_boundary" in main_src
    assert "sniper_boundary" in main_src
    assert "check_sniper_boundary(" in main_src
    assert "pub active_waves: Vec<ActiveWaveClaim>" in main_src

    for code in REQUIRED_REASON_CODES:
        assert code in boundary_src, f"Missing reason code {code} in sniper_boundary.blood"

    assert "pub mod " not in boundary_src
    assert "pub mod " not in main_src
    assert "INVENTED_CAP" not in boundary_src
    assert "INVENTED_CAP" not in main_src


def test_py_parity_clean_disjoint() -> None:
    verdict = _check_sniper_boundary_py(
        ["fractalpus/new_leaf.py"],
        [{"wave_id": "wave-1", "paths": ["fractalpus/bus/"]}],
    )
    assert verdict["ok"] is True
    assert verdict["disjoint"] is True
    assert verdict["action"] == "allow"
    assert verdict["conflicts"] == []
    assert verdict["reason_codes"] == ["DISJOINT_OK"]


def test_py_parity_exact_overlap_and_windows_normalization() -> None:
    verdict = _check_sniper_boundary_py(
        [r".\fractalpus\a.py"],
        [{"wave_id": "wave-2", "paths": ["fractalpus/a.py"]}],
    )
    assert verdict["disjoint"] is False
    assert verdict["action"] == "deny"
    assert verdict["reason_codes"] == ["OVERLAP_ACTIVE_WAVE"]
    conflicts = verdict["conflicts"]
    assert len(conflicts) == 1
    assert conflicts[0]["wave_id"] == "wave-2"
    assert conflicts[0]["matched_claim"] == "fractalpus/a.py"


def test_py_parity_prefix_and_glob_collision() -> None:
    verdict = _check_sniper_boundary_py(
        ["fractalpus/bus/router.py"],
        [{"wave_id": "wave-3", "paths": ["fractalpus/bus/**"]}],
    )
    assert verdict["disjoint"] is False
    assert verdict["action"] == "deny"
    assert "PREFIX_COLLISION" in verdict["reason_codes"]


def test_py_parity_traversal_absolute_sensitive_empty() -> None:
    empty_v = _check_sniper_boundary_py([], [])
    assert empty_v["disjoint"] is False
    assert empty_v["reason_codes"] == ["EMPTY_SNIPER_SCOPE"]

    mixed_v = _check_sniper_boundary_py(
        ["../escape.py", "/etc/hosts", DOTENV],
        [],
    )
    assert mixed_v["disjoint"] is False
    assert mixed_v["action"] == "deny"
    assert set(mixed_v["reason_codes"]) == {
        "PATH_TRAVERSAL",
        "ABSOLUTE_PATH",
        "SENSITIVE_PATH",
    }


def test_native_blood_sniper_boundary_live() -> None:
    blood_bin = _find_blood_bin()
    if not blood_bin:
        pytest.skip("Blood compiler/binary not installed on this host")

    prebuilt = CRATE_DIR / "target" / "debug" / "sniper_scope_s0"
    if prebuilt.is_file():
        payload = json.dumps(
            {
                "op": "check_boundary",
                "paths": ["fractalpus/disjoint.py"],
                "active_waves": [{"wave_id": "w1", "paths": ["fractalpus/bus/"]}],
                "worktree_root": "",
            }
        )
        proc = subprocess.run(
            [str(prebuilt)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr or proc.stdout
        data = json.loads(proc.stdout.strip())
        assert data["ok"] is True
        assert data["disjoint"] is True
        assert data["action"] == "allow"
        assert "DISJOINT_OK" in data["reason_codes"]
        return

    proc = subprocess.run(
        [blood_bin, "test"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
