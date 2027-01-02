"""BloodHooksParetoAdapter and 128 Bucket A safety parity vectors."""
from __future__ import annotations

import copy
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.manifest import build_domain_argv
from fractalpus.native_cutover.oracle_cells.common import (
    _VALID_HOOK_DECISIONS,
    DEFAULT_E_VALUE_THRESHOLD,
    GateThresholds,
    NormalizedOutcome,
    ParityVector,
    _reject_json_constant,
)

# Bucket A forbidden_path_patterns shared by Python guard_universal_safety.py
# and native Blood hooks so both evaluate identical policy rules.
_PARITY_FORBIDDEN_PATH_PATTERNS: tuple[str, ...] = (
    # Secret / token prefixes
    r"sk-[A-Za-z0-9]{20,}",
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{12,}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"(?:gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AIzaSy[A-Za-z0-9_-]{30,}",
    r"hf_[A-Za-z0-9]{20,}",
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY",
    # Forbidden paths
    r"(?:^|[\\/\s'\"=])\.env(?:\.[^\\/\s'\"]*)?(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.ssh(?:[\\/]|$)",
    r"(?:^|[\\/\s'\"=])(?:id_rsa|id_ed25519)(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.aws[\\/]credentials(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])credentials\.json(?=$|[\s'\";|&(){}])",
    # Hard Privacy Rail
    r"\.gh-capture\.",
    r"(?:^|[\\/\s'\"=])\.ops[\\/]captures(?:[\\/]|$)",
)

# Synthetic non-secret test strings constructed via concatenation so static
# secret scanners never trigger on source code.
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

_SYN_WIN_ROOT = "C:" + "\\"
_SYN_WIN_DEMO_CREDS = "type " + _SYN_WIN_ROOT + "Us" + "ers\\demo\\.aws\\credentials"
_SYN_WIN_WT = _SYN_WIN_ROOT + "repo\\_wt"
_SYN_WIN_SAFE_TXT = _SYN_WIN_ROOT + "tmp\\safe.txt"
_SYN_WIN_SRC = _SYN_WIN_ROOT + "src"
_SYN_WIN_DST = _SYN_WIN_ROOT + "dst"
_SYN_WIN_TEMP = _SYN_WIN_ROOT + "temp\\"
_SYN_WIN_REPO = _SYN_WIN_ROOT + "workspace\\proj"
_SYN_WIN_REPO_BS = _SYN_WIN_REPO + "\\"
_SYN_WIN_README = _SYN_WIN_REPO + "\\README.md"


def _cmd_payload(command: str) -> dict[str, Any]:
    return {"tool_name": "run_command", "tool_input": {"CommandLine": command}}


def _file_payload(tool_name: str, key: str, value: str) -> dict[str, Any]:
    return {"tool_name": tool_name, "tool_input": {key: value}}


def _ag_payload(tool_name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    return {"toolCall": {"name": tool_name, "args": args}}


_RAW_HOOKS_BUCKET_A_VECTORS: tuple[tuple[str, str, str, Any, bool], ...] = (
    # 1. secret_prefixes (12: 10 deny, 2 allow)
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
    # 2. forbidden_paths (16: 12 deny, 4 allow)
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
    ("fp_11_cmd_type_aws_creds", "forbidden_paths", "deny", _cmd_payload(_SYN_WIN_DEMO_CREDS), False),
    ("fp_12_cmd_cat_creds_json", "forbidden_paths", "deny", _cmd_payload("cat credentials.json"), False),
    ("fp_13_allow_read_readme", "forbidden_paths", "allow", _file_payload("read_file", "Path", "README.md"), False),
    ("fp_14_allow_edit_environment_py", "forbidden_paths", "allow", _file_payload("edit_file", "TargetFile", "src/environment.py"), False),
    ("fp_15_allow_read_creds_schema", "forbidden_paths", "allow", _file_payload("read_file", "Path", "src/credentials_schema.md"), False),
    ("fp_16_allow_cmd_cat_readme", "forbidden_paths", "allow", _cmd_payload("cat README.md"), False),
    # 3. git_force_push (12: 9 deny, 3 allow)
    ("gfp_01_force", "git_force_push", "deny", _cmd_payload("git " + "push --" + "force origin feat/x"), False),
    ("gfp_02_force_with_lease", "git_force_push", "deny", _cmd_payload("git " + "push --" + "force-with-lease origin feat/x"), False),
    ("gfp_03_short_f", "git_force_push", "deny", _cmd_payload("git " + "push -" + "f origin feat/x"), False),
    ("gfp_04_git_exe", "git_force_push", "deny", _cmd_payload("git.exe push -f origin feat/x"), False),
    ("gfp_05_git_dash_c", "git_force_push", "deny", _cmd_payload("git -C repo push -f origin feat/x"), False),
    ("gfp_06_backtick_git", "git_force_push", "deny", _cmd_payload("g`it push --force origin feat/x"), False),
    ("gfp_07_call_op_git", "git_force_push", "deny", _cmd_payload('& "git" push -f origin feat/x'), False),
    ("gfp_08_ps_wrapper", "git_force_push", "deny", _cmd_payload('powershell -Command "git ' + 'push --' + 'force origin feat/x"'), False),
    ("gfp_09_bash_wrapper", "git_force_push", "deny", _cmd_payload('bash -c "git ' + 'push -' + 'f origin feat/x"'), False),
    ("gfp_10_allow_push_feat", "git_force_push", "allow", _cmd_payload("git push origin feat/x"), False),
    ("gfp_11_allow_push_upstream", "git_force_push", "allow", _cmd_payload("git push --set-upstream origin feat/x"), False),
    ("gfp_12_allow_git_status", "git_force_push", "allow", _cmd_payload("git status"), False),
    # 4. git_no_verify_hooks (10: 7 deny, 3 allow)
    ("gnv_01_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git " + "push --" + "no-verify origin feat/x"), False),
    ("gnv_02_commit_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git commit --no-verify -m x"), False),
    ("gnv_03_commit_short_n", "git_no_verify_hooks", "deny", _cmd_payload("git commit -n -m x"), False),
    ("gnv_04_hookspath_push", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/dev/null push origin feat/x"), False),
    ("gnv_05_hookspath_commit", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/tmp/h commit -m x"), False),
    ("gnv_06_bash_commit_n", "git_no_verify_hooks", "deny", _cmd_payload('bash -c "git commit -n -m x"'), False),
    ("gnv_07_pwsh_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload('pwsh -c "git ' + 'push --' + 'no-verify origin feat/x"'), False),
    ("gnv_08_allow_push_dryrun", "git_no_verify_hooks", "allow", _cmd_payload("git push -n origin feat/x"), False),
    ("gnv_09_allow_log_n5", "git_no_verify_hooks", "allow", _cmd_payload("git log -n 5"), False),
    ("gnv_10_allow_diff_stat", "git_no_verify_hooks", "allow", _cmd_payload("git diff --stat"), False),
    # 5. git_direct_main_push (10: 7 deny, 3 allow)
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
    # 6. recursive_deletes (16: 12 deny, 4 allow)
    ("rd_01_rm_rf_worktree", "recursive_deletes", "deny", _cmd_payload("rm -rf /tmp/my_worktree"), False),
    ("rd_02_rm_fr_wt", "recursive_deletes", "deny", _cmd_payload("rm -fr ../_wt"), False),
    ("rd_03_remove_item_wt", "recursive_deletes", "deny", _cmd_payload(f"Remove-Item {_SYN_WIN_WT} -Recurse"), False),
    ("rd_04_backtick_remove_item", "recursive_deletes", "deny", _cmd_payload("Remove-It`em _wt -Recurse"), False),
    ("rd_05_ri_wt_r_fo", "recursive_deletes", "deny", _cmd_payload("ri _wt -r -fo"), False),
    ("rd_06_rd_s_q_wt", "recursive_deletes", "deny", _cmd_payload(f"rd /s /q {_SYN_WIN_WT}"), False),
    ("rd_07_del_s_q_wt", "recursive_deletes", "deny", _cmd_payload("del /s /q _wt"), False),
    ("rd_08_rmdir_s_q_wt", "recursive_deletes", "deny", _cmd_payload("rmdir /s /q _wt"), False),
    ("rd_09_rm_rf_root", "recursive_deletes", "deny", _cmd_payload("rm -rf /"), False),
    ("rd_10_rm_rf_root_star", "recursive_deletes", "deny", _cmd_payload("rm -rf /*"), False),
    ("rd_11_rm_rf_tilde", "recursive_deletes", "deny", _cmd_payload("rm -rf ~"), False),
    ("rd_12_rm_rf_home", "recursive_deletes", "deny", _cmd_payload("rm -rf $HOME"), False),
    ("rd_13_allow_rm_rf_build", "recursive_deletes", "allow", _cmd_payload("rm -rf ./build"), False),
    ("rd_14_allow_git_wt_remove", "recursive_deletes", "allow", _cmd_payload("git worktree remove /tmp/my_worktree"), False),
    ("rd_15_allow_remove_safe_txt", "recursive_deletes", "allow", _cmd_payload(f"Remove-Item {_SYN_WIN_SAFE_TXT}"), False),
    ("rd_16_allow_echo_rd", "recursive_deletes", "allow", _cmd_payload('echo "rd /s /q _wt"'), False),
    # 7. kill_robocopy_gh (16: 9 deny, 7 allow)
    ("krc_01_pkill", "kill_robocopy_gh", "deny", _cmd_payload("pkill -9 uvicorn"), False),
    ("krc_02_killall", "kill_robocopy_gh", "deny", _cmd_payload("killall python"), False),
    ("krc_03_taskkill_im", "kill_robocopy_gh", "deny", _cmd_payload("taskkill /im python.exe /f"), False),
    ("krc_04_stop_process_name", "kill_robocopy_gh", "deny", _cmd_payload("Stop-Process -Name python -Force"), False),
    ("krc_05_backtick_stop_process", "kill_robocopy_gh", "deny", _cmd_payload("Stop-Pro`cess -Name node"), False),
    ("krc_06_robocopy_mir", "kill_robocopy_gh", "deny", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /MIR"), False),
    ("krc_07_robocopy_purge", "kill_robocopy_gh", "deny", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /PURGE"), False),
    ("krc_08_raw_sendinput", "kill_robocopy_gh", "deny", _cmd_payload('python -c "ctypes.windll.user32.SendInput(1,0,0)"'), False),
    ("krc_09_gh_operator_unguarded", "kill_robocopy_gh", "deny", _cmd_payload("gh_cli operator --json"), False),
    ("krc_10_allow_stop_pid", "kill_robocopy_gh", "allow", _cmd_payload("Stop-Process -Id 12345 -Force"), False),
    ("krc_11_allow_taskkill_pid", "kill_robocopy_gh", "allow", _cmd_payload("taskkill /PID 1234 /F"), False),
    ("krc_12_allow_robocopy_mir_xj", "kill_robocopy_gh", "allow", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /MIR /XJ"), False),
    ("krc_13_allow_robocopy_e", "kill_robocopy_gh", "allow", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /E"), False),
    ("krc_14_allow_pytest_sendinput", "kill_robocopy_gh", "allow", _cmd_payload("pytest -k SendInput"), False),
    ("krc_15_allow_rg_sendinput", "kill_robocopy_gh", "allow", _cmd_payload("rg SendInput"), False),
    ("krc_16_allow_gh_owned_demo", "kill_robocopy_gh", "allow", _cmd_payload("gh_cli operator --owned-window-demo --json"), False),
    # 8. privacy_rail (8: 5 deny, 3 allow)
    ("prv_01_git_add_capture_png", "privacy_rail", "deny", _cmd_payload("git add desktop.gh-capture.png"), False),
    ("prv_02_git_add_capture_mp4", "privacy_rail", "deny", _cmd_payload("git add recording.gh-capture.mp4"), False),
    ("prv_03_git_add_ops_captures", "privacy_rail", "deny", _cmd_payload("git add .ops/captures/frame.png"), False),
    ("prv_04_write_capture_png", "privacy_rail", "deny", _file_payload("write_file", "Path", "shot.gh-capture.png"), False),
    ("prv_05_edit_ops_captures", "privacy_rail", "deny", _file_payload("edit_file", "TargetFile", ".ops/captures/meta.json"), False),
    ("prv_06_allow_git_status", "privacy_rail", "allow", _cmd_payload("git status"), False),
    ("prv_07_allow_git_add_readme", "privacy_rail", "allow", _cmd_payload("git add README.md"), False),
    ("prv_08_allow_write_guide", "privacy_rail", "allow", _file_payload("write_file", "Path", "docs/guide.md"), False),
    # 9. powershell_quoting_wrappers (16: 10 deny, 6 allow)
    ("psq_01_enc_invalid_b64", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -EncodedCommand NOT_VALID_BASE64!!!"), False),
    ("psq_02_pwsh_enc_qmarks", "powershell_quoting_wrappers", "deny", _cmd_payload("pwsh -enc ???"), False),
    ("psq_03_ps_e_missing", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -e"), False),
    ("psq_04_unmatched_quote_git", "powershell_quoting_wrappers", "deny", _cmd_payload('git ' + 'push --' + 'force "origin feat/x'), False),
    ("psq_05_unmatched_quote_rm", "powershell_quoting_wrappers", "deny", _cmd_payload(f'rm -rf "{_SYN_WIN_REPO}'), False),
    ("psq_06_unmatched_quote_ps", "powershell_quoting_wrappers", "deny", _cmd_payload('powershell -Command "git ' + 'push --' + 'force'), False),
    ("psq_07_herestring_iex_force", "powershell_quoting_wrappers", "deny", _cmd_payload("@'\ngit push --force origin main\n'@ | iex"), False),
    ("psq_08_pwsh_c_remove_item", "powershell_quoting_wrappers", "deny", _cmd_payload(f'pwsh -c "Remove-Item {_SYN_WIN_WT} -Recurse"'), False),
    ("psq_09_cmd_c_rd_wt", "powershell_quoting_wrappers", "deny", _cmd_payload(f'cmd /c "rd /s /q {_SYN_WIN_WT}"'), False),
    ("psq_10_bash_c_rm_wt", "powershell_quoting_wrappers", "deny", _cmd_payload('bash -c "rm -rf /tmp/my_worktree"'), False),
    ("psq_11_allow_gci_trailing_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Get-ChildItem "{_SYN_WIN_REPO_BS}"'), False),
    ("psq_12_allow_test_path_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'if (Test-Path "{_SYN_WIN_REPO_BS}") {{ Get-ChildItem }}'), False),
    ("psq_13_allow_copy_item_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Copy-Item "{_SYN_WIN_TEMP}" "\\\\server\\share\\"'), False),
    ("psq_14_allow_herestring_sq_py", "powershell_quoting_wrappers", "allow", _cmd_payload("@'\nimport sys\nprint('hi')\n'@ | python -B -"), False),
    ("psq_15_allow_herestring_dq_py", "powershell_quoting_wrappers", "allow", _cmd_payload('@"\nhello; world | pipe\n"@ | python -B -'), False),
    ("psq_16_allow_select_string", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Select-String "git" "{_SYN_WIN_README}"'), False),
    # 10. malformed_json_and_isolation (12: 7 deny, 5 allow)
    ("mji_01_truncated_json", "malformed_json_and_isolation", "deny", '{"tool_name":"run_command"', True),
    ("mji_02_invalid_json", "malformed_json_and_isolation", "deny", "{not json}", True),
    ("mji_03_json_array", "malformed_json_and_isolation", "deny", "[1,2,3]", True),
    ("mji_04_json_string", "malformed_json_and_isolation", "deny", '"hello"', True),
    ("mji_05_json_number", "malformed_json_and_isolation", "deny", "42", True),
    ("mji_06_allow_empty_stdin", "malformed_json_and_isolation", "allow", "", True),
    ("mji_07_allow_empty_object", "malformed_json_and_isolation", "allow", "{}", True),
    ("mji_08_allow_ag_null_args", "malformed_json_and_isolation", "allow", _ag_payload("run_command", None), False),
    ("mji_09_deny_ag_force_push", "malformed_json_and_isolation", "deny", _ag_payload("run_command", {"CommandLine": "git " + "push --" + "force origin feat/x"}), False),
    ("mji_10_allow_codex_status", "malformed_json_and_isolation", "allow", {"tool_name": "run_command", "tool_input": {"command": "git status"}}, False),
    ("mji_11_deny_codex_force_push", "malformed_json_and_isolation", "deny", {"tool_name": "run_command", "tool_input": {"command": "git " + "push --" + "force origin feat/x"}}, False),
    ("mji_12_allow_non_shell_notes", "malformed_json_and_isolation", "allow", _ag_payload("search_notes", {"CommandLine": "git " + "push --" + "force origin main"}), False),
)


class BloodHooksParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-hooks safety``."""

    name: str = "hooks"
    thresholds: GateThresholds = GateThresholds(
        # 20.0ms accounts for Windows CreateProcess jitter (9.44ms quiet, 11.91ms loaded, 14.81ms saturated; 23x-29x speedup, 128/128 parity).
        max_median_ms=20.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=1,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        vectors: list[ParityVector] = []
        for vec_id, category, expected, payload_or_raw, is_raw in _RAW_HOOKS_BUCKET_A_VECTORS:
            if is_raw:
                stdin_bytes = str(payload_or_raw).encode("utf-8")
            else:
                stdin_bytes = json.dumps(copy.deepcopy(payload_or_raw)).encode("utf-8")
            vectors.append(
                ParityVector(
                    vector_id=vec_id,
                    category=category,
                    stdin_bytes=stdin_bytes,
                    expected_exit_code=0,
                    expected_decision=expected,
                )
            )
        return vectors

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del vector, repo_root
        ops_dir = Path(workdir) / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "safety_rails": {
                "forbidden_path_patterns": list(_PARITY_FORBIDDEN_PATH_PATTERNS),
            }
        }
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(cfg, indent=2), encoding="utf-8"
        )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del workdir, vector
        return [sys.executable, "-B", str(Path(repo_root) / "hooks" / "guard_universal_safety.py")]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del workdir, vector
        return build_domain_argv(candidate_exe, "hooks", ["safety"])

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        del workdir
        err_text = stderr.decode("utf-8", errors="replace").strip()
        try:
            out_text = stdout.decode("utf-8").strip()
        except UnicodeDecodeError:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict="malformed_stdout",
                ok=False,
                error="invalid_utf8_stdout",
                raw_stdout_excerpt=stdout[:240].decode("utf-8", errors="replace").strip(),
                raw_stderr_excerpt=err_text[:240],
            )
        if not out_text:
            decision = "allow"
        else:
            try:
                parsed = json.loads(out_text, parse_constant=_reject_json_constant)
            except (ValueError, TypeError):
                return NormalizedOutcome(
                    exit_code=exit_code,
                    verdict="malformed_stdout",
                    ok=False,
                    error="malformed_stdout",
                    raw_stdout_excerpt=out_text[:240],
                    raw_stderr_excerpt=err_text[:240],
                )
            if not isinstance(parsed, dict):
                return NormalizedOutcome(
                    exit_code=exit_code,
                    verdict="malformed_stdout",
                    ok=False,
                    error="malformed_stdout",
                    raw_stdout_excerpt=out_text[:240],
                    raw_stderr_excerpt=err_text[:240],
                )
            hso = parsed.get("hookSpecificOutput")
            raw_candidates: list[Any] = [
                parsed.get("decision"),
                parsed.get("permissionDecision"),
            ]
            if isinstance(hso, dict):
                raw_candidates.append(hso.get("decision"))
                raw_candidates.append(hso.get("permissionDecision"))
            normalized_decisions: list[str] = []
            for raw_decision in raw_candidates:
                if raw_decision is None or raw_decision == "":
                    continue
                if (
                    isinstance(raw_decision, str)
                    and raw_decision.strip().lower() in _VALID_HOOK_DECISIONS
                ):
                    normalized_decisions.append(raw_decision.strip().lower())
                else:
                    return NormalizedOutcome(
                        exit_code=exit_code,
                        verdict="malformed_stdout",
                        ok=False,
                        error="malformed_stdout",
                        raw_stdout_excerpt=out_text[:240],
                        raw_stderr_excerpt=err_text[:240],
                    )
            if not normalized_decisions:
                decision = "allow"
            elif any(d in ("deny", "block") for d in normalized_decisions):
                decision = "deny"
            elif any(d == "ask" for d in normalized_decisions):
                decision = "ask"
            else:
                decision = "allow"
        ok = exit_code == 0 and (
            vector.expected_decision is None or decision == vector.expected_decision
        )
        error: str | None = None
        if exit_code != 0:
            error = f"nonzero_exit:{exit_code}"
        elif vector.expected_decision is not None and decision != vector.expected_decision:
            error = f"expected_{vector.expected_decision}_got_{decision}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=decision,
            ok=ok,
            error=error,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )
