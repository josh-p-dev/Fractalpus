"""Behavioral and adversarial falsification tests for hook_sandbox_enforcer."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.security.hook_sandbox_enforcer import (
    ERR_HOOK_EMPTY_COMMAND,
    ERR_HOOK_FORBIDDEN_PATH,
    ERR_HOOK_PATH_OUTSIDE_ROOT,
    ERR_HOOK_SHELL_INJECTION,
    ERR_HOOK_SYMLINK_ESCAPE,
    ERR_HOOK_TIMEOUT,
    HookSandboxError,
    HookSandboxPolicy,
    run_sandboxed_hook,
    validate_hook_command,
)
from fractalpus.security.policy_pack import (
    ERR_POLICY_EXPIRED,
    OrgPolicyPackV1,
    PolicyPackError,
    PolicyPackEvaluator,
    sign_policy_pack,
)
from fractalpus.security.pqc_crypto import generate_keypair

_SECRET_ENV_VARS = {
    "API_KEY": "sk-test-api-key-value",
    "SECRET_TOKEN": "tok-test-secret-value",
    "DB_PASSWORD": "pw-test-db-password",
    "MY_CREDENTIAL": "cred-test-value",
    "OAUTH_AUTH": "auth-test-value",
    "AWS_SECRET_ACCESS_KEY": "aws-test-secret-key",
}


def _signed_policy_fixture(tmp_path: Path) -> tuple[PolicyPackEvaluator, datetime]:
    kp = generate_keypair()
    expires = datetime.now(timezone.utc) + timedelta(hours=2)
    pack = OrgPolicyPackV1(
        allowed_models=("gpt-5",),
        expires_utc=expires.isoformat(),
    )
    signed = sign_policy_pack(pack, kp, deterministic=True)
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(signed.to_json(), encoding="utf-8")
    evaluator = PolicyPackEvaluator(
        policy_path,
        trusted_root=tmp_path,
        trusted_public_keys={kp.key_id: kp.public_key},
    )
    return evaluator, expires


@pytest.fixture(scope="module")
def signed_policy(tmp_path_factory: pytest.TempPathFactory) -> tuple[PolicyPackEvaluator, datetime]:
    tmp_dir = tmp_path_factory.mktemp("hook_sandbox_policy")
    return _signed_policy_fixture(tmp_dir)


def test_secret_env_scrubbing_in_real_subprocess() -> None:
    env = dict(os.environ)
    env.update(_SECRET_ENV_VARS)
    env["SAFE_MARKER"] = "keep-me-visible"
    env["CUSTOM_ALLOW_KEY"] = "allowlisted-secret-shape"

    policy = HookSandboxPolicy(env_allowlist=("CUSTOM_ALLOW_KEY",))
    probe_script = "import json, os; print(json.dumps(dict(os.environ)))"
    receipt = run_sandboxed_hook(
        [sys.executable, "-c", probe_script],
        policy,
        env=env,
    )

    assert receipt.allowed is True
    assert receipt.ok is True
    assert receipt.error_code is None
    assert receipt.returncode == 0
    assert receipt.timed_out is False

    child_env = json.loads(receipt.stdout)
    for key in _SECRET_ENV_VARS:
        assert key not in child_env, f"secret env var leaked to child: {key}"
        assert key in receipt.scrubbed_env_keys, f"missing from scrubbed_env_keys: {key}"

    assert child_env["SAFE_MARKER"] == "keep-me-visible"
    assert child_env["CUSTOM_ALLOW_KEY"] == "allowlisted-secret-shape"
    assert any(k.upper() == "PATH" for k in child_env)
    assert "SAFE_MARKER" not in receipt.scrubbed_env_keys
    assert "CUSTOM_ALLOW_KEY" not in receipt.scrubbed_env_keys


@pytest.mark.parametrize("bad_command", [[], "   ", [""]])
def test_empty_command_rejected_pre_spawn(bad_command: list[str] | str) -> None:
    policy = HookSandboxPolicy()
    validation = validate_hook_command(bad_command, policy)
    assert validation.allowed is False
    assert validation.error_code == ERR_HOOK_EMPTY_COMMAND

    receipt = run_sandboxed_hook(bad_command, policy)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_EMPTY_COMMAND
    assert receipt.returncode is None


@pytest.mark.parametrize(
    "raw_command",
    [
        "echo hi && whoami",
        "echo a; echo b",
        "echo a | cat",
        "echo $(id)",
    ],
)
def test_shell_metacharacters_rejected_pre_spawn(raw_command: str) -> None:
    policy = HookSandboxPolicy()
    validation = validate_hook_command(raw_command, policy)
    assert validation.allowed is False
    assert validation.error_code == ERR_HOOK_SHELL_INJECTION

    receipt = run_sandboxed_hook(raw_command, policy)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_SHELL_INJECTION
    assert receipt.returncode is None


@pytest.mark.parametrize(
    "wrapper_command",
    [
        ["bash", "-c", "echo hi"],
        ["sh", "-c", "id"],
        ["cmd", "/c", "dir"],
        ["powershell", "-Command", "Get-ChildItem"],
    ],
)
def test_shell_wrappers_rejected_pre_spawn(wrapper_command: list[str]) -> None:
    policy = HookSandboxPolicy()
    validation = validate_hook_command(wrapper_command, policy)
    assert validation.allowed is False
    assert validation.error_code == ERR_HOOK_SHELL_INJECTION

    receipt = run_sandboxed_hook(wrapper_command, policy)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_SHELL_INJECTION
    assert receipt.returncode is None


@pytest.mark.parametrize(
    "forbidden_arg",
    [
        ".ssh/id_rsa",
        ".aws/credentials",
        ".env",
    ],
)
def test_forbidden_path_args_rejected_pre_spawn(forbidden_arg: str) -> None:
    policy = HookSandboxPolicy()
    command = [sys.executable, "-c", "print('should-not-run')", forbidden_arg]
    validation = validate_hook_command(command, policy)
    assert validation.allowed is False
    assert validation.error_code == ERR_HOOK_FORBIDDEN_PATH

    receipt = run_sandboxed_hook(command, policy)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_FORBIDDEN_PATH
    assert receipt.stdout == ""
    assert receipt.returncode is None


def test_forbidden_path_cwd_rejected_pre_spawn(tmp_path: Path) -> None:
    ssh_dir = tmp_path / ".ssh"
    ssh_dir.mkdir()
    policy = HookSandboxPolicy()
    command = [sys.executable, "-c", "print('should-not-run')"]

    receipt = run_sandboxed_hook(command, policy, cwd=ssh_dir)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_FORBIDDEN_PATH
    assert receipt.stdout == ""
    assert receipt.returncode is None


def test_allowed_roots_containment_and_outside_cwd(tmp_path: Path) -> None:
    allowed_root = tmp_path / "root"
    allowed_root.mkdir()
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("secret-outside-root", encoding="utf-8")

    policy = HookSandboxPolicy(allowed_roots=(str(allowed_root),))

    # Command targeting file outside allowed_root
    cmd_outside_arg = [sys.executable, str(outside_file)]
    receipt_arg = run_sandboxed_hook(cmd_outside_arg, policy, cwd=allowed_root)
    assert receipt_arg.allowed is False
    assert receipt_arg.ok is False
    assert receipt_arg.error_code == ERR_HOOK_PATH_OUTSIDE_ROOT
    assert receipt_arg.returncode is None

    # cwd outside allowed_root
    cmd_safe = [sys.executable, "-c", "print('ok')"]
    receipt_cwd = run_sandboxed_hook(cmd_safe, policy, cwd=outside_dir)
    assert receipt_cwd.allowed is False
    assert receipt_cwd.ok is False
    assert receipt_cwd.error_code == ERR_HOOK_PATH_OUTSIDE_ROOT
    assert receipt_cwd.returncode is None


def test_symlink_escape_rejected(tmp_path: Path) -> None:
    allowed_root = tmp_path / "root"
    allowed_root.mkdir()
    outside_file = tmp_path / "outside.txt"
    outside_file.write_text("escape-target", encoding="utf-8")
    escape_link = allowed_root / "escape.py"

    try:
        escape_link.symlink_to(outside_file)
    except OSError as exc:
        pytest.skip(f"OS does not permit symlink creation: {exc}")

    policy = HookSandboxPolicy(allowed_roots=(str(allowed_root),))
    command = [sys.executable, str(escape_link)]
    receipt = run_sandboxed_hook(command, policy, cwd=allowed_root)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_HOOK_SYMLINK_ESCAPE
    assert receipt.returncode is None


def test_runaway_timeout_enforced() -> None:
    policy = HookSandboxPolicy(timeout_seconds=0.3)
    receipt = run_sandboxed_hook(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        policy,
    )
    assert receipt.allowed is True
    assert receipt.ok is False
    assert receipt.timed_out is True
    assert receipt.error_code == ERR_HOOK_TIMEOUT


def test_policy_validation_rejects_non_positive_limits() -> None:
    with pytest.raises(HookSandboxError):
        HookSandboxPolicy(timeout_seconds=0)
    with pytest.raises(HookSandboxError):
        HookSandboxPolicy(timeout_seconds=-1.0)
    with pytest.raises(HookSandboxError):
        HookSandboxPolicy(memory_limit_bytes=0)
    with pytest.raises(HookSandboxError):
        HookSandboxPolicy(memory_limit_bytes=-1024)
    with pytest.raises(HookSandboxError):
        HookSandboxPolicy(memory_limit_bytes=True)


def test_policy_pack_evaluator_valid_and_forbidden(
    signed_policy: tuple[PolicyPackEvaluator, datetime],
) -> None:
    evaluator, expires = signed_policy
    valid_now = expires - timedelta(minutes=10)

    built_policy = evaluator.build_hook_sandbox_policy(
        timeout_seconds=10.0,
        now_utc=valid_now,
    )
    assert isinstance(built_policy, HookSandboxPolicy)
    assert built_policy.timeout_seconds == 10.0

    safe_cmd = [sys.executable, "-c", "print('ok')"]
    validation_ok = evaluator.evaluate_hook_command(safe_cmd, now_utc=valid_now)
    assert validation_ok.allowed is True
    assert validation_ok.error_code is None

    receipt_ok = evaluator.run_sandboxed_hook(safe_cmd, now_utc=valid_now)
    assert receipt_ok.allowed is True
    assert receipt_ok.ok is True
    assert receipt_ok.stdout.strip() == "ok"

    forbidden_cmd = [sys.executable, "-c", "print('nope')", ".ssh/id_rsa"]
    validation_bad = evaluator.evaluate_hook_command(forbidden_cmd, now_utc=valid_now)
    assert validation_bad.allowed is False
    assert validation_bad.error_code == ERR_HOOK_FORBIDDEN_PATH

    receipt_bad = evaluator.run_sandboxed_hook(forbidden_cmd, now_utc=valid_now)
    assert receipt_bad.allowed is False
    assert receipt_bad.ok is False
    assert receipt_bad.error_code == ERR_HOOK_FORBIDDEN_PATH
    assert receipt_bad.stdout == ""


def test_policy_pack_evaluator_expired_fails_closed(
    signed_policy: tuple[PolicyPackEvaluator, datetime],
    tmp_path: Path,
) -> None:
    evaluator, expires = signed_policy
    expired_now = expires + timedelta(minutes=5)
    marker = tmp_path / "should_not_exist.txt"
    cmd = [
        sys.executable,
        "-c",
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')",
    ]

    with pytest.raises(PolicyPackError) as exc_info:
        evaluator.build_hook_sandbox_policy(now_utc=expired_now)
    assert exc_info.value.error_code == ERR_POLICY_EXPIRED

    validation = evaluator.evaluate_hook_command(cmd, now_utc=expired_now)
    assert validation.allowed is False
    assert validation.error_code == ERR_POLICY_EXPIRED

    receipt = evaluator.run_sandboxed_hook(cmd, now_utc=expired_now)
    assert receipt.allowed is False
    assert receipt.ok is False
    assert receipt.error_code == ERR_POLICY_EXPIRED
    assert receipt.returncode is None
    assert not marker.exists()
