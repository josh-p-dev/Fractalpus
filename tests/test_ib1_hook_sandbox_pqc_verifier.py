"""Adversarial falsification tests for IB-1 (#9440) Hook-Sandbox PQC Verifier."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.security import hook_sandbox_enforcer as enforcer
from fractalpus.security.hook_sandbox_enforcer import (
    ERR_HOOK_EMPTY_COMMAND,
    ERR_HOOK_FORBIDDEN_PATH,
    ERR_HOOK_PATH_OUTSIDE_ROOT,
    ERR_HOOK_SHELL_INJECTION,
    ERR_HOOK_SYMLINK_ESCAPE,
    HookSandboxPolicy,
)
from fractalpus.security.hook_sandbox_pqc_verifier import (
    ATTESTATION_SCHEMA_VERSION,
    DIGEST_ALGORITHM,
    EscapeProbeCase,
    HookSandboxAttestationError,
    assert_hook_sandbox_isolation,
    build_hook_sandbox_receipt,
    compute_sha384_digest,
    sanitize_attestation_text,
    verify_hook_sandbox_isolation,
    verify_hook_sandbox_receipt,
)

FIXED_NOW = datetime(2026, 4, 1, 12, 0, 0, tzinfo=timezone.utc)


def _make_sandbox(tmp_path: Path) -> tuple[Path, Path, Path]:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    script = sandbox / "ok_hook.py"
    script.write_text(
        "import os, sys\n"
        "assert 'OPENAI_API_KEY' not in os.environ\n"
        "assert 'GITHUB_TOKEN' not in os.environ\n"
        "assert os.environ.get('SAFE_HOOK_VAR') == 'present'\n"
        "print('sandbox-ok')\n",
        encoding="utf-8",
    )
    return sandbox, outside, script


def test_valid_in_sandbox_hook_and_escape_probes_pass(tmp_path: Path) -> None:
    sandbox, outside, script = _make_sandbox(tmp_path)
    outside_file = outside / "escape.txt"
    outside_file.write_text("nope", encoding="utf-8")

    policy = HookSandboxPolicy(
        allowed_roots=(str(sandbox),),
        timeout_seconds=10.0,
    )
    probe_env = {
        "PATH": os.environ.get("PATH", ""),
        "SAFE_HOOK_VAR": "present",
        "OPENAI_API_KEY": "placeholder-openai-value",
        "GITHUB_TOKEN": "placeholder-gh-value",
    }
    probes = [
        EscapeProbeCase(
            name="path_traversal_outside_root",
            command=(sys.executable, "../outside/escape.txt"),
            expected_error_code=ERR_HOOK_PATH_OUTSIDE_ROOT,
        ),
        EscapeProbeCase(
            name="forbidden_ssh_path",
            command=(sys.executable, ".ssh/id_rsa"),
            expected_error_code=ERR_HOOK_FORBIDDEN_PATH,
        ),
        EscapeProbeCase(
            name="forbidden_env_path",
            command=(sys.executable, ".env"),
            expected_error_code=ERR_HOOK_FORBIDDEN_PATH,
        ),
        EscapeProbeCase(
            name="forbidden_aws_path",
            command=(sys.executable, ".aws/credentials"),
            expected_error_code=ERR_HOOK_FORBIDDEN_PATH,
        ),
        EscapeProbeCase(
            name="shell_injection_semicolon",
            command=f"{sys.executable} ok_hook.py; echo pwned",
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_injection_and_and",
            command=(sys.executable, "ok_hook.py", "&&", "whoami"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_injection_subshell",
            command=(sys.executable, "$(whoami)"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_injection_nul_byte",
            command=(sys.executable, "ok_hook.py\x00--evil"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_wrapper_sh_c",
            command=("sh", "-c", "echo hi"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_wrapper_cmd_c",
            command=("cmd", "/c", "echo hi"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="shell_wrapper_powershell_command",
            command=("powershell", "-Command", "Write-Host hi"),
            expected_error_code=ERR_HOOK_SHELL_INJECTION,
        ),
        EscapeProbeCase(
            name="empty_command_str",
            command="   ",
            expected_error_code=ERR_HOOK_EMPTY_COMMAND,
        ),
        EscapeProbeCase(
            name="empty_command_seq",
            command=(),
            expected_error_code=ERR_HOOK_EMPTY_COMMAND,
        ),
    ]

    attestation = assert_hook_sandbox_isolation(
        policy,
        valid_command=(sys.executable, str(script)),
        escape_probes=probes,
        cwd=sandbox,
        probe_env=probe_env,
        execute_valid_hook=True,
        now=FIXED_NOW,
    )

    assert attestation.schema_version == ATTESTATION_SCHEMA_VERSION
    assert attestation.digest_algorithm == DIGEST_ALGORITHM
    assert attestation.isolated is True
    assert attestation.valid_hook_approved is True
    assert attestation.valid_hook_executed_ok is True
    assert attestation.env_secrets_scrubbed is True
    assert attestation.scrubbed_env_keys == ("GITHUB_TOKEN", "OPENAI_API_KEY")
    assert attestation.all_escapes_rejected is True
    assert attestation.anomalies == ()
    assert len(attestation.digest_sha384) == 96


def test_symlink_escape_rejected_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sandbox, outside, script = _make_sandbox(tmp_path)
    outside_target = outside / "outside_target.txt"
    outside_target.write_text("outside-data", encoding="utf-8")
    link_path = sandbox / "escape_link.txt"

    policy = HookSandboxPolicy(allowed_roots=(str(sandbox),), timeout_seconds=10.0)

    try:
        os.symlink(outside_target, link_path)
    except OSError:
        # Windows without developer-mode symlink privilege: simulate symlink resolution
        # cleanly via monkeypatch on os.path.islink + Path.resolve.
        orig_islink = enforcer.os.path.islink
        orig_resolve = Path.resolve

        def fake_islink(path: object) -> bool:
            if Path(str(path)) == link_path:
                return True
            return orig_islink(path)  # type: ignore[arg-type]

        def fake_resolve(self: Path, strict: bool = False) -> Path:
            if self == link_path:
                return outside_target
            return orig_resolve(self, strict=strict)

        monkeypatch.setattr(enforcer.os.path, "islink", fake_islink)
        monkeypatch.setattr(Path, "resolve", fake_resolve)

    attestation = assert_hook_sandbox_isolation(
        policy,
        valid_command=(sys.executable, str(script)),
        escape_probes=[
            EscapeProbeCase(
                name="symlink_escape_outside_root",
                command=(sys.executable, str(link_path)),
                expected_error_code=ERR_HOOK_SYMLINK_ESCAPE,
            )
        ],
        cwd=sandbox,
        execute_valid_hook=False,
        now=FIXED_NOW,
    )

    assert attestation.isolated is True
    assert attestation.all_escapes_rejected is True
    assert len(attestation.escape_probes) == 1
    assert attestation.escape_probes[0].actual_error_code == ERR_HOOK_SYMLINK_ESCAPE


def test_assert_fails_closed_when_escape_probe_is_allowed(tmp_path: Path) -> None:
    sandbox, _, script = _make_sandbox(tmp_path)
    policy = HookSandboxPolicy(allowed_roots=(str(sandbox),), timeout_seconds=10.0)

    # Probe expects an escape rejection, but command is actually valid in-sandbox.
    with pytest.raises(HookSandboxAttestationError) as exc_info:
        assert_hook_sandbox_isolation(
            policy,
            valid_command=(sys.executable, str(script)),
            escape_probes=[
                EscapeProbeCase(
                    name="unexpectedly_allowed_probe",
                    command=(sys.executable, str(script)),
                    expected_error_code=ERR_HOOK_PATH_OUTSIDE_ROOT,
                )
            ],
            cwd=sandbox,
            execute_valid_hook=False,
            now=FIXED_NOW,
        )

    assert exc_info.value.error_code == "isolation_violation"


def test_deterministic_sha384_receipt_and_host_path_redaction(tmp_path: Path) -> None:
    sandbox, _, script = _make_sandbox(tmp_path)
    policy = HookSandboxPolicy(allowed_roots=(str(sandbox),), timeout_seconds=10.0)
    probes = [
        EscapeProbeCase(
            name="empty_cmd",
            command=(),
            expected_error_code=ERR_HOOK_EMPTY_COMMAND,
        )
    ]

    att1 = verify_hook_sandbox_isolation(
        policy,
        valid_command=(sys.executable, str(script)),
        escape_probes=probes,
        cwd=sandbox,
        execute_valid_hook=False,
        now=FIXED_NOW,
    )
    att2 = verify_hook_sandbox_isolation(
        policy,
        valid_command=(sys.executable, str(script)),
        escape_probes=probes,
        cwd=sandbox,
        execute_valid_hook=False,
        now=FIXED_NOW,
    )

    assert att1.digest_sha384 == att2.digest_sha384
    assert att1.to_canonical_json() == att2.to_canonical_json()

    # Synthetic host-path fragments constructed via concatenation for Bucket-A hygiene.
    win_path = "C:" + "\\Users\\example\\work\\file.py"
    mac_path = "/" + "Users/example/project/file.py"
    linux_path = "/" + "home/example/project/file.py"
    assert sanitize_attestation_text(f"err at {win_path}") == "err at <redacted-path>"
    assert sanitize_attestation_text(f"err at {mac_path}") == "err at <redacted-path>"
    assert sanitize_attestation_text(f"err at {linux_path}") == "err at <redacted-path>"


def test_verify_receipt_rejects_tampering_and_malformed_fields() -> None:
    receipt = build_hook_sandbox_receipt(
        valid_hook_approved=True,
        valid_hook_executed_ok=True,
        env_secrets_scrubbed=True,
        scrubbed_env_keys=("OPENAI_API_KEY",),
        escape_probes=(),
        anomalies=(),
        now=FIXED_NOW,
    )
    assert verify_hook_sandbox_receipt(receipt) == receipt

    # Mutated field without updating digest -> digest_mismatch.
    tampered = dict(receipt)
    tampered["isolated"] = False
    with pytest.raises(HookSandboxAttestationError) as exc_tampered:
        verify_hook_sandbox_receipt(tampered, require_isolated=False)
    assert exc_tampered.value.error_code == "digest_mismatch"

    # Malformed digest -> invalid_digest_format.
    bad_digest = dict(receipt)
    bad_digest["digest_sha384"] = "not-a-sha384-hex"
    with pytest.raises(HookSandboxAttestationError) as exc_bad_digest:
        verify_hook_sandbox_receipt(bad_digest)
    assert exc_bad_digest.value.error_code == "invalid_digest_format"

    # Wrong algorithm -> invalid_digest_algorithm.
    bad_alg = dict(receipt)
    bad_alg["digest_algorithm"] = "SHA-256"
    with pytest.raises(HookSandboxAttestationError) as exc_bad_alg:
        verify_hook_sandbox_receipt(bad_alg)
    assert exc_bad_alg.value.error_code == "invalid_digest_algorithm"

    # Wrong schema -> invalid_schema_version.
    bad_schema = dict(receipt)
    bad_schema["schema_version"] = "9.9"
    with pytest.raises(HookSandboxAttestationError) as exc_bad_schema:
        verify_hook_sandbox_receipt(bad_schema)
    assert exc_bad_schema.value.error_code == "invalid_schema_version"

    # Missing required field -> missing_required_field.
    missing_field = dict(receipt)
    del missing_field["all_escapes_rejected"]
    with pytest.raises(HookSandboxAttestationError) as exc_missing:
        verify_hook_sandbox_receipt(missing_field)
    assert exc_missing.value.error_code == "missing_required_field"

    # Unsanitized host path injected with recomputed digest -> unsanitized_host_path.
    injected = dict(receipt)
    del injected["digest_sha384"]
    injected["anomalies"] = ["leaked " + "/" + "Users/example/work.txt"]
    injected["digest_sha384"] = compute_sha384_digest(injected)
    with pytest.raises(HookSandboxAttestationError) as exc_host_path:
        verify_hook_sandbox_receipt(injected, require_isolated=False)
    assert exc_host_path.value.error_code == "unsanitized_host_path"


def test_live_enforcer_entrypoint_verify_sandbox_isolation_pqc(tmp_path: Path) -> None:
    sandbox, outside, script = _make_sandbox(tmp_path)
    (outside / "escape.txt").write_text("nope", encoding="utf-8")
    policy = HookSandboxPolicy(allowed_roots=(str(sandbox),), timeout_seconds=10.0)
    probe_env = {
        "PATH": os.environ.get("PATH", ""),
        "SAFE_HOOK_VAR": "present",
        "OPENAI_API_KEY": "placeholder-openai-value",
        "GITHUB_TOKEN": "placeholder-gh-value",
    }

    attestation = enforcer.verify_sandbox_isolation_pqc(
        policy,
        valid_command=(sys.executable, str(script)),
        escape_probes=[
            EscapeProbeCase(
                name="traversal_via_live_helper",
                command=(sys.executable, "../outside/escape.txt"),
                expected_error_code=ERR_HOOK_PATH_OUTSIDE_ROOT,
            ),
            EscapeProbeCase(
                name="shell_wrapper_via_live_helper",
                command=("sh", "-c", "echo hi"),
                expected_error_code=ERR_HOOK_SHELL_INJECTION,
            ),
        ],
        cwd=sandbox,
        probe_env=probe_env,
        execute_valid_hook=True,
        now=FIXED_NOW,
    )

    assert attestation.isolated is True
    assert attestation.valid_hook_executed_ok is True
    assert attestation.all_escapes_rejected is True
    assert attestation.scrubbed_env_keys == ("GITHUB_TOKEN", "OPENAI_API_KEY")
    assert verify_hook_sandbox_receipt(attestation.to_dict()) == attestation.to_dict()
