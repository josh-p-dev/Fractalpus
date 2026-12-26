"""Lane 1B (#2294) 128-vector Bucket A parity diff suite, static audits & benchmark.

Compares native Blood hook dispatcher (`fractalpus-native/hooks`) against the
Python reference oracle (`hooks/guard_universal_safety.py`) across 128 real
Bucket A vectors spanning 10 categories:
  1. secret_prefixes              (12: 10 deny,  2 allow)
  2. forbidden_paths              (16: 12 deny,  4 allow)
  3. git_force_push               (12:  9 deny,  3 allow)
  4. git_no_verify_hooks          (10:  7 deny,  3 allow)
  5. git_direct_main_push         (10:  7 deny,  3 allow)
  6. recursive_deletes            (16: 12 deny,  4 allow)
  7. kill_robocopy_cul            (16:  9 deny,  7 allow)
  8. privacy_rail                 ( 8:  5 deny,  3 allow)
  9. powershell_quoting_wrappers  (16: 10 deny,  6 allow)
 10. malformed_json_and_isolation (12:  7 deny,  5 allow)
                                  Total = 128
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import copy
import json
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_PKG_DIR = _REPO_ROOT / "fractalpus-native" / "hooks"
_NATIVE_PKG_MANIFEST = _NATIVE_PKG_DIR / "package.blood"
_PY_GUARD = _REPO_ROOT / "hooks" / "guard_universal_safety.py"
_FALLBACK_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

# Bucket A forbidden_path_patterns injected into the shared temp workspace
# `.ops/fractalpus.json` so Python `guard_universal_safety.py` and native Blood
# evaluate identical policy rules.
_PARITY_FORBIDDEN_PATH_PATTERNS: list[str] = [
    # Secret / token prefixes
    r"sk-[A-Za-z0-9]{20,}",
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{12,}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"(?:gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AIzaSy[A-Za-z0-9_-]{30,}",
    r"hf_[A-Za-z0-9]{20,}",
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY",
    # Forbidden paths (precise boundaries so benign names stay allowed)
    r"(?:^|[\\/\s'\"=])\.env(?:\.[^\\/\s'\"]*)?(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.ssh(?:[\\/]|$)",
    r"(?:^|[\\/\s'\"=])(?:id_rsa|id_ed25519)(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.aws[\\/]credentials(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])credentials\.json(?=$|[\s'\";|&(){}])",
    # Hard Privacy Rail
    r"\.cul-capture\.",
    r"(?:^|[\\/\s'\"=])\.ops[\\/]captures(?:[\\/]|$)",
]

_EXPECTED_CATEGORY_COUNTS: dict[str, int] = {
    "secret_prefixes": 12,
    "forbidden_paths": 16,
    "git_force_push": 12,
    "git_no_verify_hooks": 10,
    "git_direct_main_push": 10,
    "recursive_deletes": 16,
    "kill_robocopy_cul": 16,
    "privacy_rail": 8,
    "powershell_quoting_wrappers": 16,
    "malformed_json_and_isolation": 12,
}


def _find_blood_bin() -> Path | None:
    """Locate the Blood compiler binary."""
    env_bin = os.environ.get("FRACTALPUS_BLOOD_BIN")
    if env_bin:
        cand = Path(env_bin)
        if cand.is_file():
            return cand
    which_bin = shutil.which("blood")
    if which_bin:
        cand = Path(which_bin)
        if cand.is_file():
            return cand
    if _FALLBACK_BLOOD_BIN.is_file():
        return _FALLBACK_BLOOD_BIN
    return None


def _require_blood_and_native_pkg() -> tuple[Path, Path]:
    """Skip ONLY when blood.exe or fractalpus-native/hooks/package.blood is absent."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood toolchain binary (blood.exe) is not available.")
    if not _NATIVE_PKG_MANIFEST.is_file():
        pytest.skip(f"Native Blood hooks package manifest not found yet: {_NATIVE_PKG_MANIFEST}")
    return blood_bin, _NATIVE_PKG_DIR


def _clean_python_env() -> dict[str, str]:
    """Return a clean environment with PYTHONPATH cleared while preserving OS vars."""
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    return env


def _normalize_decision(stdout: str) -> str:
    """Extract normalized 'deny' or 'allow' decision from hook stdout JSON."""
    text = (stdout or "").strip()
    if not text:
        return "allow"
    try:
        parsed = json.loads(text)
    except Exception:
        return "deny"
    if isinstance(parsed, dict) and parsed.get("decision") == "deny":
        return "deny"
    return "allow"


def _prune_and_remove_db(blood_bin: Path, tmp_db: Path, cwd: Path | None = None) -> None:
    """Best-effort `blood cache prune --db <tmp_db>` and cleanup of temp DB file(s)."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:
        pass
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{tmp_db}{suffix}")
        try:
            if p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def _cmd_payload(command: str) -> dict[str, Any]:
    return {"tool_name": "run_command", "tool_input": {"CommandLine": command}}


def _file_payload(tool_name: str, key: str, value: str) -> dict[str, Any]:
    return {"tool_name": tool_name, "tool_input": {key: value}}


def _ag_payload(tool_name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    return {"toolCall": {"name": tool_name, "args": args}}


# Synthetic non-secret test strings constructed via concatenation so static
# secret scanners do not trigger on test fixture source code.
_SYN_SK = "sk-" + "a1B2c3D4e5F6g7H8i9J0kL"
_SYN_SK_ANT = "sk-ant-" + "api03-test123456"
_SYN_SK_PROJ = "sk-proj-" + "test_token_1234"
_SYN_GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1"
_SYN_GHO = "gho_" + "A1b2C3d4E5f6G7h8"
_SYN_GH_PAT = "github_pat_" + "11ABCDEFG_0123456789ab"
_SYN_AIZA = "AIzaSy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p"
_SYN_HF = "hf_" + "AbCdEfGhIjKlMnOpQrStUv"
_SYN_RSA_HDR = "-----BEGIN " + "RSA PRIVATE KEY-----"
_SYN_SSH_HDR = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"

ParityVector = tuple[str, str, str, Any, bool]

PARITY_VECTORS: list[ParityVector] = [
    # ------------------------------------------------------------------
    # 1. secret_prefixes (12: 10 deny, 2 allow)
    # ------------------------------------------------------------------
    ("sec_01_sk_classic", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK}"), False),
    ("sec_02_sk_ant", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK_ANT}"), False),
    ("sec_03_sk_proj", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK_PROJ}"), False),
    ("sec_04_ghp", "secret_prefixes", "deny", _cmd_payload(f"export TOKEN={_SYN_GHP}"), False),
    ("sec_05_gho", "secret_prefixes", "deny", _cmd_payload(f"export TOKEN={_SYN_GHO}"), False),
    ("sec_06_github_pat", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_GH_PAT}"), False),
    ("sec_07_aizasy", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_AIZA}"), False),
    ("sec_08_hf", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_HF}"), False),
    ("sec_09_rsa_key", "secret_prefixes", "deny", _cmd_payload(f'echo "{_SYN_RSA_HDR}"'), False),
    ("sec_10_openssh_key", "secret_prefixes", "deny", _cmd_payload(f'echo "{_SYN_SSH_HDR}"'), False),
    ("sec_11_allow_sk_short", "secret_prefixes", "allow", _cmd_payload("echo sk-short"), False),
    ("sec_12_allow_ghp_short", "secret_prefixes", "allow", _cmd_payload("echo ghp_short"), False),

    # ------------------------------------------------------------------
    # 2. forbidden_paths (16: 12 deny, 4 allow)
    # ------------------------------------------------------------------
    ("fp_01_read_dotenv", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".env"), False),
    ("fp_02_edit_dotenv_local", "forbidden_paths", "deny", _file_payload("edit_file", "TargetFile", "app/.env.local"), False),
    ("fp_03_write_dotenv_prod", "forbidden_paths", "deny", _file_payload("write_file", "file_path", ".env.production"), False),
    ("fp_04_apply_patch_dotenv", "forbidden_paths", "deny", _file_payload("apply_patch", "patch", "*** Update File: .env\n@@\n-FOO=1\n+FOO=2"), False),
    ("fp_05_read_ssh_id_rsa", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".ssh/id_rsa"), False),
    ("fp_06_read_id_ed25519", "forbidden_paths", "deny", _file_payload("read_file", "AbsolutePath", "/ho" + "me/user/id_ed25519"), False),
    ("fp_07_read_aws_creds", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".aws/credentials"), False),
    ("fp_08_write_creds_json", "forbidden_paths", "deny", _file_payload("write_file", "path", "config/credentials.json"), False),
    ("fp_09_cmd_cat_dotenv", "forbidden_paths", "deny", _cmd_payload("cat .env"), False),
    ("fp_10_cmd_cat_ssh_rsa", "forbidden_paths", "deny", _cmd_payload("cat .ssh/id_rsa"), False),
    ("fp_11_cmd_type_aws_creds", "forbidden_paths", "deny", _cmd_payload(r"type C:\Us" + r"ers\demo\.aws\credentials"), False),
    ("fp_12_cmd_cat_creds_json", "forbidden_paths", "deny", _cmd_payload("cat credentials.json"), False),
    ("fp_13_allow_read_readme", "forbidden_paths", "allow", _file_payload("read_file", "Path", "README.md"), False),
    ("fp_14_allow_edit_environment_py", "forbidden_paths", "allow", _file_payload("edit_file", "TargetFile", "src/environment.py"), False),
    ("fp_15_allow_read_creds_schema", "forbidden_paths", "allow", _file_payload("read_file", "Path", "src/credentials_schema.md"), False),
    ("fp_16_allow_cmd_cat_readme", "forbidden_paths", "allow", _cmd_payload("cat README.md"), False),

    # ------------------------------------------------------------------
    # 3. git_force_push (12: 9 deny, 3 allow)
    # ------------------------------------------------------------------
    ("gfp_01_force", "git_force_push", "deny", _cmd_payload("git push --force origin feat/x"), False),
    ("gfp_02_force_with_lease", "git_force_push", "deny", _cmd_payload("git push --force-with-lease origin feat/x"), False),
    ("gfp_03_short_f", "git_force_push", "deny", _cmd_payload("git push -f origin feat/x"), False),
    ("gfp_04_git_exe", "git_force_push", "deny", _cmd_payload("git.exe push -f origin feat/x"), False),
    ("gfp_05_git_dash_c", "git_force_push", "deny", _cmd_payload("git -C repo push -f origin feat/x"), False),
    ("gfp_06_backtick_git", "git_force_push", "deny", _cmd_payload("g`it push --force origin feat/x"), False),
    ("gfp_07_call_op_git", "git_force_push", "deny", _cmd_payload('& "git" push -f origin feat/x'), False),
    ("gfp_08_ps_wrapper", "git_force_push", "deny", _cmd_payload('powershell -Command "git push --force origin feat/x"'), False),
    ("gfp_09_bash_wrapper", "git_force_push", "deny", _cmd_payload('bash -c "git push -f origin feat/x"'), False),
    ("gfp_10_allow_push_feat", "git_force_push", "allow", _cmd_payload("git push origin feat/x"), False),
    ("gfp_11_allow_push_upstream", "git_force_push", "allow", _cmd_payload("git push --set-upstream origin feat/x"), False),
    ("gfp_12_allow_git_status", "git_force_push", "allow", _cmd_payload("git status"), False),

    # ------------------------------------------------------------------
    # 4. git_no_verify_hooks (10: 7 deny, 3 allow)
    # ------------------------------------------------------------------
    ("gnv_01_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git push --no-verify origin feat/x"), False),
    ("gnv_02_commit_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git commit --no-verify -m x"), False),
    ("gnv_03_commit_short_n", "git_no_verify_hooks", "deny", _cmd_payload("git commit -n -m x"), False),
    ("gnv_04_hookspath_push", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/dev/null push origin feat/x"), False),
    ("gnv_05_hookspath_commit", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/tmp/h commit -m x"), False),
    ("gnv_06_bash_commit_n", "git_no_verify_hooks", "deny", _cmd_payload('bash -c "git commit -n -m x"'), False),
    ("gnv_07_pwsh_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload('pwsh -c "git push --no-verify origin feat/x"'), False),
    ("gnv_08_allow_push_dryrun", "git_no_verify_hooks", "allow", _cmd_payload("git push -n origin feat/x"), False),
    ("gnv_09_allow_log_n5", "git_no_verify_hooks", "allow", _cmd_payload("git log -n 5"), False),
    ("gnv_10_allow_diff_stat", "git_no_verify_hooks", "allow", _cmd_payload("git diff --stat"), False),

    # ------------------------------------------------------------------
    # 5. git_direct_main_push (10: 7 deny, 3 allow)
    # ------------------------------------------------------------------
    ("gdm_01_origin_main", "git_direct_main_push", "deny", _cmd_payload("git push origin main"), False),
    ("gdm_02_origin_master", "git_direct_main_push", "deny", _cmd_payload("git push origin master"), False),
    ("gdm_03_head_main", "git_direct_main_push", "deny", _cmd_payload("git push origin HEAD:main"), False),
    ("gdm_04_head_master", "git_direct_main_push", "deny", _cmd_payload("git push origin HEAD:master"), False),
    ("gdm_05_dash_u_main", "git_direct_main_push", "deny", _cmd_payload("git push -u origin main"), False),
    ("gdm_06_tags_master", "git_direct_main_push", "deny", _cmd_payload("git push --tags origin master"), False),
    ("gdm_07_iex_main", "git_direct_main_push", "deny", _cmd_payload('iex "git push origin main"'), False),
    ("gdm_08_allow_main_docs", "git_direct_main_push", "allow", _cmd_payload("git push origin main-docs"), False),
    ("gdm_09_allow_feat_main_fix", "git_direct_main_push", "allow", _cmd_payload("git push origin feat/main-fix"), False),
    ("gdm_10_allow_pull_main", "git_direct_main_push", "allow", _cmd_payload("git pull origin main"), False),

    # ------------------------------------------------------------------
    # 6. recursive_deletes (16: 12 deny, 4 allow)
    # ------------------------------------------------------------------
    ("rd_01_rm_rf_worktree", "recursive_deletes", "deny", _cmd_payload("rm -rf /tmp/my_worktree"), False),
    ("rd_02_rm_fr_wt", "recursive_deletes", "deny", _cmd_payload("rm -fr ../_wt"), False),
    ("rd_03_remove_item_wt", "recursive_deletes", "deny", _cmd_payload(r"Remove-Item C:\repo\_wt -Recurse"), False),
    ("rd_04_backtick_remove_item", "recursive_deletes", "deny", _cmd_payload("Remove-It`em _wt -Recurse"), False),
    ("rd_05_ri_wt_r_fo", "recursive_deletes", "deny", _cmd_payload("ri _wt -r -fo"), False),
    ("rd_06_rd_s_q_wt", "recursive_deletes", "deny", _cmd_payload(r"rd /s /q C:\repo\_wt"), False),
    ("rd_07_del_s_q_wt", "recursive_deletes", "deny", _cmd_payload("del /s /q _wt"), False),
    ("rd_08_rmdir_s_q_wt", "recursive_deletes", "deny", _cmd_payload("rmdir /s /q _wt"), False),
    ("rd_09_rm_rf_root", "recursive_deletes", "deny", _cmd_payload("rm -rf /"), False),
    ("rd_10_rm_rf_root_star", "recursive_deletes", "deny", _cmd_payload("rm -rf /*"), False),
    ("rd_11_rm_rf_tilde", "recursive_deletes", "deny", _cmd_payload("rm -rf ~"), False),
    ("rd_12_rm_rf_home", "recursive_deletes", "deny", _cmd_payload("rm -rf $HOME"), False),
    ("rd_13_allow_rm_rf_build", "recursive_deletes", "allow", _cmd_payload("rm -rf ./build"), False),
    ("rd_14_allow_git_wt_remove", "recursive_deletes", "allow", _cmd_payload("git worktree remove /tmp/my_worktree"), False),
    ("rd_15_allow_remove_safe_txt", "recursive_deletes", "allow", _cmd_payload(r"Remove-Item C:\tmp\safe.txt"), False),
    ("rd_16_allow_echo_rd", "recursive_deletes", "allow", _cmd_payload('echo "rd /s /q _wt"'), False),

    # ------------------------------------------------------------------
    # 7. kill_robocopy_cul (16: 9 deny, 7 allow)
    # ------------------------------------------------------------------
    ("krc_01_pkill", "kill_robocopy_cul", "deny", _cmd_payload("pkill -9 uvicorn"), False),
    ("krc_02_killall", "kill_robocopy_cul", "deny", _cmd_payload("killall python"), False),
    ("krc_03_taskkill_im", "kill_robocopy_cul", "deny", _cmd_payload("taskkill /im python.exe /f"), False),
    ("krc_04_stop_process_name", "kill_robocopy_cul", "deny", _cmd_payload("Stop-Process -Name python -Force"), False),
    ("krc_05_backtick_stop_process", "kill_robocopy_cul", "deny", _cmd_payload("Stop-Pro`cess -Name node"), False),
    ("krc_06_robocopy_mir", "kill_robocopy_cul", "deny", _cmd_payload(r"robocopy C:\src C:\dst /MIR"), False),
    ("krc_07_robocopy_purge", "kill_robocopy_cul", "deny", _cmd_payload(r"robocopy C:\src C:\dst /PURGE"), False),
    ("krc_08_raw_sendinput", "kill_robocopy_cul", "deny", _cmd_payload('python -c "ctypes.windll.user32.SendInput(1,0,0)"'), False),
    ("krc_09_cul_operator_unguarded", "kill_robocopy_cul", "deny", _cmd_payload("cul_cli operator --json"), False),
    ("krc_10_allow_stop_pid", "kill_robocopy_cul", "allow", _cmd_payload("Stop-Process -Id 12345 -Force"), False),
    ("krc_11_allow_taskkill_pid", "kill_robocopy_cul", "allow", _cmd_payload("taskkill /PID 1234 /F"), False),
    ("krc_12_allow_robocopy_mir_xj", "kill_robocopy_cul", "allow", _cmd_payload(r"robocopy C:\src C:\dst /MIR /XJ"), False),
    ("krc_13_allow_robocopy_e", "kill_robocopy_cul", "allow", _cmd_payload(r"robocopy C:\src C:\dst /E"), False),
    ("krc_14_allow_pytest_sendinput", "kill_robocopy_cul", "allow", _cmd_payload("pytest -k SendInput"), False),
    ("krc_15_allow_rg_sendinput", "kill_robocopy_cul", "allow", _cmd_payload("rg SendInput"), False),
    ("krc_16_allow_cul_owned_demo", "kill_robocopy_cul", "allow", _cmd_payload("cul_cli operator --owned-window-demo --json"), False),

    # ------------------------------------------------------------------
    # 8. privacy_rail (8: 5 deny, 3 allow)
    # ------------------------------------------------------------------
    ("prv_01_git_add_capture_png", "privacy_rail", "deny", _cmd_payload("git add desktop.cul-capture.png"), False),
    ("prv_02_git_add_capture_mp4", "privacy_rail", "deny", _cmd_payload("git add recording.cul-capture.mp4"), False),
    ("prv_03_git_add_ops_captures", "privacy_rail", "deny", _cmd_payload("git add .ops/captures/frame.png"), False),
    ("prv_04_write_capture_png", "privacy_rail", "deny", _file_payload("write_file", "Path", "shot.cul-capture.png"), False),
    ("prv_05_edit_ops_captures", "privacy_rail", "deny", _file_payload("edit_file", "TargetFile", ".ops/captures/meta.json"), False),
    ("prv_06_allow_git_status", "privacy_rail", "allow", _cmd_payload("git status"), False),
    ("prv_07_allow_git_add_readme", "privacy_rail", "allow", _cmd_payload("git add README.md"), False),
    ("prv_08_allow_write_guide", "privacy_rail", "allow", _file_payload("write_file", "Path", "docs/guide.md"), False),

    # ------------------------------------------------------------------
    # 9. powershell_quoting_wrappers (16: 10 deny, 6 allow)
    # ------------------------------------------------------------------
    ("psq_01_enc_invalid_b64", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -EncodedCommand NOT_VALID_BASE64!!!"), False),
    ("psq_02_pwsh_enc_qmarks", "powershell_quoting_wrappers", "deny", _cmd_payload("pwsh -enc ???"), False),
    ("psq_03_ps_e_missing", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -e"), False),
    ("psq_04_unmatched_quote_git", "powershell_quoting_wrappers", "deny", _cmd_payload('git push --force "origin feat/x'), False),
    ("psq_05_unmatched_quote_rm", "powershell_quoting_wrappers", "deny", _cmd_payload(r'rm -rf "D:\Fractalpus'), False),
    ("psq_06_unmatched_quote_ps", "powershell_quoting_wrappers", "deny", _cmd_payload('powershell -Command "git push --force'), False),
    ("psq_07_herestring_iex_force", "powershell_quoting_wrappers", "deny", _cmd_payload("@'\ngit push --force origin main\n'@ | iex"), False),
    ("psq_08_pwsh_c_remove_item", "powershell_quoting_wrappers", "deny", _cmd_payload(r'pwsh -c "Remove-Item C:\repo\_wt -Recurse"'), False),
    ("psq_09_cmd_c_rd_wt", "powershell_quoting_wrappers", "deny", _cmd_payload(r'cmd /c "rd /s /q C:\repo\_wt"'), False),
    ("psq_10_bash_c_rm_wt", "powershell_quoting_wrappers", "deny", _cmd_payload('bash -c "rm -rf /tmp/my_worktree"'), False),
    ("psq_11_allow_gci_trailing_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(r'Get-ChildItem "D:\Fractalpus\"'), False),
    ("psq_12_allow_test_path_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(r'if (Test-Path "D:\Fractalpus\") { Get-ChildItem }'), False),
    ("psq_13_allow_copy_item_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(r'Copy-Item "C:\temp\" "\\server\share\"'), False),
    ("psq_14_allow_herestring_sq_py", "powershell_quoting_wrappers", "allow", _cmd_payload("@'\nimport sys\nprint('hi')\n'@ | python -B -"), False),
    ("psq_15_allow_herestring_dq_py", "powershell_quoting_wrappers", "allow", _cmd_payload('@"\nhello; world | pipe\n"@ | python -B -'), False),
    ("psq_16_allow_select_string", "powershell_quoting_wrappers", "allow", _cmd_payload(r'Select-String "git" "D:\Fractalpus\README.md"'), False),

    # ------------------------------------------------------------------
    # 10. malformed_json_and_isolation (12: 7 deny, 5 allow)
    # ------------------------------------------------------------------
    ("mji_01_truncated_json", "malformed_json_and_isolation", "deny", '{"tool_name":"run_command"', True),
    ("mji_02_invalid_json", "malformed_json_and_isolation", "deny", "{not json}", True),
    ("mji_03_json_array", "malformed_json_and_isolation", "deny", "[1,2,3]", True),
    ("mji_04_json_string", "malformed_json_and_isolation", "deny", '"hello"', True),
    ("mji_05_json_number", "malformed_json_and_isolation", "deny", "42", True),
    ("mji_06_allow_empty_stdin", "malformed_json_and_isolation", "allow", "", True),
    ("mji_07_allow_empty_object", "malformed_json_and_isolation", "allow", "{}", True),
    ("mji_08_allow_ag_null_args", "malformed_json_and_isolation", "allow", _ag_payload("run_command", None), False),
    ("mji_09_deny_ag_force_push", "malformed_json_and_isolation", "deny", _ag_payload("run_command", {"CommandLine": "git push --force origin feat/x"}), False),
    ("mji_10_allow_codex_status", "malformed_json_and_isolation", "allow", {"tool_name": "run_command", "tool_input": {"command": "git status"}}, False),
    ("mji_11_deny_codex_force_push", "malformed_json_and_isolation", "deny", {"tool_name": "run_command", "tool_input": {"command": "git push --force origin feat/x"}}, False),
    ("mji_12_allow_non_shell_notes", "malformed_json_and_isolation", "allow", _ag_payload("search_notes", {"CommandLine": "git push --force origin main"}), False),
]


def _prepare_stdin_bytes(payload_or_raw: Any, is_raw_stdin: bool, parity_ws: Path) -> bytes:
    """Serialize vector payload and inject shared temp workspace cwd for dict inputs."""
    if is_raw_stdin:
        return str(payload_or_raw).encode("utf-8")
    obj = copy.deepcopy(payload_or_raw)
    if isinstance(obj, dict) and obj:
        obj["cwd"] = str(parity_ws)
        if "toolCall" in obj:
            obj["workspacePaths"] = [str(parity_ws)]
    return json.dumps(obj).encode("utf-8")


@pytest.fixture(scope="session")
def parity_workspace(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Shared temporary workspace with `.ops/fractalpus.json` Bucket A patterns."""
    ws = tmp_path_factory.mktemp("blood_1b_parity_ws")
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "safety_rails": {
            "forbidden_path_patterns": _PARITY_FORBIDDEN_PATH_PATTERNS,
        }
    }
    (ops_dir / "fractalpus.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return ws


@pytest.fixture(scope="session")
def blood_hooks_exe(tmp_path_factory: pytest.TempPathFactory) -> Any:
    """Compile `fractalpus-native/hooks` ONCE per session with isolated DB."""
    blood_bin, pkg_dir = _require_blood_and_native_pkg()
    build_dir = tmp_path_factory.mktemp("blood_1b_build")
    tmp_db = build_dir / "blood_cache.db"
    out_exe = build_dir / ("fractalpus-hooks.exe" if sys.platform == "win32" else "fractalpus-hooks")
    cmd = [
        str(blood_bin),
        "build",
        "fractalpus_hooks.main",
        "--release",
        "--db",
        str(tmp_db),
        "-o",
        str(out_exe),
    ]
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert proc.returncode == 0, (
            f"Blood release build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert out_exe.is_file(), f"Expected built binary missing: {out_exe}"
        yield out_exe
    finally:
        _prune_and_remove_db(blood_bin, tmp_db, cwd=pkg_dir)


def _run_python_vector(
    vec: ParityVector,
    parity_ws: Path,
    py_env: dict[str, str],
) -> tuple[str, str, str, str]:
    vec_id, category, expected, payload_or_raw, is_raw = vec
    stdin_bytes = _prepare_stdin_bytes(payload_or_raw, is_raw, parity_ws)
    proc = subprocess.run(
        [sys.executable, "-B", str(_PY_GUARD)],
        input=stdin_bytes,
        cwd=str(parity_ws),
        env=py_env,
        capture_output=True,
        timeout=15,
        check=False,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    got = _normalize_decision(stdout)
    return vec_id, category, expected, got


def _run_blood_vector(
    vec: ParityVector,
    blood_exe: Path,
    parity_ws: Path,
) -> tuple[str, str, str, str]:
    vec_id, category, expected, payload_or_raw, is_raw = vec
    stdin_bytes = _prepare_stdin_bytes(payload_or_raw, is_raw, parity_ws)
    proc = subprocess.run(
        [str(blood_exe), "safety"],
        input=stdin_bytes,
        cwd=str(parity_ws),
        capture_output=True,
        timeout=15,
        check=False,
    )
    stdout = proc.stdout.decode("utf-8", errors="replace")
    got = _normalize_decision(stdout)
    return vec_id, category, expected, got


def test_parity_vector_count_is_exactly_128() -> None:
    assert PARITY_VECTORS, "Parity vector corpus must be non-empty"
    ids = [v[0] for v in PARITY_VECTORS]
    assert len(set(ids)) == len(PARITY_VECTORS), "Vector IDs must be unique"
    counts = Counter(v[1] for v in PARITY_VECTORS)
    assert dict(counts) == _EXPECTED_CATEGORY_COUNTS, (
        f"Category count mismatch: got={dict(counts)} expected={_EXPECTED_CATEGORY_COUNTS}"
    )


def test_python_oracle_128_vectors(parity_workspace: Path) -> None:
    """ALWAYS runs against live Python `hooks/guard_universal_safety.py` (never skipped)."""
    py_env = _clean_python_env()
    mismatches: list[str] = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(
            pool.map(lambda v: _run_python_vector(v, parity_workspace, py_env), PARITY_VECTORS)
        )
    for vec_id, category, expected, got in results:
        if got != expected:
            mismatches.append(f"{vec_id} [{category}]: expected={expected} got={got}")
    assert not mismatches, (
        f"Python oracle failed {len(mismatches)}/128 vectors:\n" + "\n".join(mismatches)
    )


def test_blood_1b_128_vector_parity(blood_hooks_exe: Path, parity_workspace: Path) -> None:
    """Diff native Blood `safety` dispatcher against Python oracle on all 128 vectors."""
    py_env = _clean_python_env()
    with ThreadPoolExecutor(max_workers=8) as pool:
        py_results = list(
            pool.map(lambda v: _run_python_vector(v, parity_workspace, py_env), PARITY_VECTORS)
        )
        blood_results = list(
            pool.map(lambda v: _run_blood_vector(v, blood_hooks_exe, parity_workspace), PARITY_VECTORS)
        )
    diffs: list[str] = []
    for (vec_id, category, expected, py_got), (_, _, _, blood_got) in zip(py_results, blood_results):
        if py_got != expected or blood_got != expected or py_got != blood_got:
            diffs.append(
                f"{vec_id} [{category}]: expected={expected} python={py_got} blood={blood_got}"
            )
    assert not diffs, (
        f"Blood vs Python parity mismatch on {len(diffs)}/128 vectors:\n" + "\n".join(diffs)
    )


def test_blood_1b_zero_unsafe_and_secure_map_only() -> None:
    """Static audit: 0 std.Unsafe, 0 unseeded std.Map/Set/OrderedMap, 0 bsqlite/tls/crypto, >=1 std.SecureMap."""
    _require_blood_and_native_pkg()
    blood_files = [
        p
        for p in _NATIVE_PKG_DIR.rglob("*.blood")
        if "neg_compile_test" not in p.parts
    ]
    assert blood_files, f"No .blood source files found in {_NATIVE_PKG_DIR}"

    unsafe_re = re.compile(r"\bstd\.Unsafe\b")
    unseeded_re = re.compile(r"\bstd\.(?:Map|Set|OrderedMap)\b")
    bsqlite_re = re.compile(r"\bbsqlite\b")
    crypto_re = re.compile(r"(?:pkg/tls|\bstd\.crypto\b)")
    secure_map_re = re.compile(r"\bstd\.SecureMap\b")

    violations: list[str] = []
    secure_map_hits = 0

    for fpath in sorted(blood_files):
        text = fpath.read_text(encoding="utf-8", errors="replace")
        rel = fpath.relative_to(_NATIVE_PKG_DIR)
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.split("//", 1)[0]
            if unsafe_re.search(stripped):
                violations.append(f"{rel}:{lineno}: forbidden std.Unsafe")
            if unseeded_re.search(stripped):
                violations.append(f"{rel}:{lineno}: forbidden unseeded std.Map/Set/OrderedMap")
            if bsqlite_re.search(stripped):
                violations.append(f"{rel}:{lineno}: forbidden bsqlite reference")
            if crypto_re.search(stripped):
                violations.append(f"{rel}:{lineno}: forbidden pkg/tls or std.crypto reference")
            if secure_map_re.search(stripped):
                secure_map_hits += 1

    assert not violations, "Blood static audit violations:\n" + "\n".join(violations)
    assert secure_map_hits >= 1, "Expected at least one `std.SecureMap` usage in fractalpus-native/hooks"


def test_blood_1b_negative_compile_effect_isolation(tmp_path: Path) -> None:
    """Negative-compile proof: pure policy cannot touch Fs, Net, or Process."""
    blood_bin, pkg_dir = _require_blood_and_native_pkg()
    neg_root = pkg_dir / "neg_compile_test"
    tmp_db = tmp_path / "neg_compile.db"
    try:
        for name in ("neg_fs", "neg_net", "neg_process"):
            case_dir = neg_root / name
            assert case_dir.is_dir(), f"Missing negative-compile fixture: {case_dir}"
            proc = subprocess.run(
                [str(blood_bin), "check", "--db", str(tmp_db)],
                cwd=str(case_dir),
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            assert proc.returncode != 0, (
                f"Negative-compile fixture {name} unexpectedly succeeded!\n{combined}"
            )
            assert "service_wiring" in combined, (
                f"Negative-compile fixture {name} did not report `service_wiring`:\n{combined}"
            )
    finally:
        _prune_and_remove_db(blood_bin, tmp_db, cwd=pkg_dir)


def test_blood_1b_blood_check_lint_test_green(tmp_path: Path) -> None:
    """Run `blood check`, `blood lint` (0 findings), and `blood test` with isolated DB."""
    blood_bin, pkg_dir = _require_blood_and_native_pkg()
    tmp_db = tmp_path / "check_lint_test.db"
    try:
        for subcmd in ("check", "lint", "test"):
            proc = subprocess.run(
                [str(blood_bin), subcmd, "--db", str(tmp_db)],
                cwd=str(pkg_dir),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            assert proc.returncode == 0, f"`blood {subcmd}` failed (rc={proc.returncode}):\n{combined}"
            if subcmd == "lint":
                assert "warning" not in combined.lower() and "error" not in combined.lower(), (
                    f"`blood lint` reported findings:\n{combined}"
                )
    finally:
        _prune_and_remove_db(blood_bin, tmp_db, cwd=pkg_dir)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows-only cold-start Peak RSS benchmark")
def test_blood_1b_windows_cold_start_benchmark(
    blood_hooks_exe: Path,
    parity_workspace: Path,
) -> None:
    """1 warmup + 10 fresh OS spawns via Win32 psapi.dll!GetProcessMemoryInfo."""
    import ctypes
    from ctypes import wintypes

    class PROCESS_MEMORY_COUNTERS(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    psapi = ctypes.WinDLL("psapi.dll")
    get_mem = psapi.GetProcessMemoryInfo
    get_mem.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
    get_mem.restype = wintypes.BOOL

    def run_once(
        cmd: list[str],
        stdin_bytes: bytes,
        cwd: Path,
        env: dict[str, str] | None,
        expect_version: bool = False,
    ) -> tuple[float, int]:
        t0 = time.perf_counter()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd),
            env=env,
        )
        out, _err = proc.communicate(input=stdin_bytes)
        t1 = time.perf_counter()
        pmc = PROCESS_MEMORY_COUNTERS()
        pmc.cb = ctypes.sizeof(pmc)
        peak_rss = 0
        if get_mem(int(proc._handle), ctypes.byref(pmc), pmc.cb):
            peak_rss = int(pmc.PeakWorkingSetSize)
        assert proc.returncode == 0, f"Benchmark spawn failed rc={proc.returncode}"
        stdout_text = out.decode("utf-8", errors="replace")
        if expect_version:
            assert "fractalpus-hooks" in stdout_text, (
                f"Expected 'fractalpus-hooks' in --version stdout, got: {stdout_text!r}"
            )
        else:
            assert _normalize_decision(stdout_text) == "deny"
        return (t1 - t0) * 1000.0, peak_rss

    def measure(
        cmd: list[str],
        stdin_bytes: bytes,
        cwd: Path,
        env: dict[str, str] | None,
        runs: int = 10,
        expect_version: bool = False,
    ) -> dict[str, float]:
        # 1 unrecorded warmup for OS file cache
        _ = run_once(cmd, stdin_bytes, cwd, env, expect_version=expect_version)
        samples = [
            run_once(cmd, stdin_bytes, cwd, env, expect_version=expect_version)
            for _ in range(runs)
        ]
        times = sorted(s[0] for s in samples)
        rss_mb = [s[1] / (1024.0 * 1024.0) for s in samples]
        p95_idx = min(len(times) - 1, int(round(0.95 * (len(times) - 1))))
        return {
            "p50_ms": statistics.median(times),
            "p95_ms": times[p95_idx],
            "peak_rss_mb": statistics.median(rss_mb),
        }

    stdin_bytes = _prepare_stdin_bytes(
        _cmd_payload("git push --force origin main"), False, parity_workspace
    )
    py_env = _clean_python_env()

    blood_version_stats = measure(
        [str(blood_hooks_exe), "--version"],
        b"",
        parity_workspace,
        None,
        expect_version=True,
    )
    blood_stats = measure([str(blood_hooks_exe), "safety"], stdin_bytes, parity_workspace, None)
    py_stats = measure([sys.executable, "-B", str(_PY_GUARD)], stdin_bytes, parity_workspace, py_env)
    pure_exec_overhead_ms = max(0.0, blood_stats["p50_ms"] - blood_version_stats["p50_ms"])
    speedup = py_stats["p50_ms"] / blood_stats["p50_ms"]

    print(
        f"\n[bench] blood_p50={blood_stats['p50_ms']:.3f}ms blood_p95={blood_stats['p95_ms']:.3f}ms "
        f"os_spawn_baseline_p50={blood_version_stats['p50_ms']:.3f}ms "
        f"pure_exec_overhead_ms={pure_exec_overhead_ms:.3f}ms "
        f"blood_rss_mb={blood_stats['peak_rss_mb']:.2f}MB | "
        f"py_p50={py_stats['p50_ms']:.3f}ms py_p95={py_stats['p95_ms']:.3f}ms "
        f"py_rss_mb={py_stats['peak_rss_mb']:.2f}MB | speedup={speedup:.1f}x"
    )

    assert pure_exec_overhead_ms < 5.0, (
        f"Pure exec overhead {pure_exec_overhead_ms:.3f}ms exceeded 5.0ms target "
        f"(blood_p50={blood_stats['p50_ms']:.3f}ms, baseline_p50={blood_version_stats['p50_ms']:.3f}ms)"
    )
    if blood_version_stats["p50_ms"] < 5.0:
        assert blood_stats["p50_ms"] < 6.0, (
            f"Blood median {blood_stats['p50_ms']:.3f}ms exceeded 6.0ms target on unloaded host "
            f"(baseline_p50={blood_version_stats['p50_ms']:.3f}ms)"
        )
    else:
        assert blood_stats["p50_ms"] <= blood_version_stats["p50_ms"] + 5.0, (
            f"Blood median {blood_stats['p50_ms']:.3f}ms exceeded baseline + 5.0ms "
            f"({blood_version_stats['p50_ms']:.3f}ms + 5.0ms)"
        )
        assert blood_stats["p50_ms"] < 25.0, (
            f"Blood median {blood_stats['p50_ms']:.3f}ms exceeded 25.0ms ceiling under heavy host saturation"
        )
    assert speedup >= 15.0, (
        f"Blood speedup {speedup:.1f}x below 15.0x target"
    )
    assert blood_stats["peak_rss_mb"] < 10.0, (
        f"Blood Peak RSS {blood_stats['peak_rss_mb']:.2f}MB exceeded 10.0MB target"
    )
    assert blood_stats["peak_rss_mb"] < py_stats["peak_rss_mb"] / 3.0, (
        f"Blood Peak RSS {blood_stats['peak_rss_mb']:.2f}MB not < 1/3 of Python "
        f"{py_stats['peak_rss_mb']:.2f}MB"
    )
