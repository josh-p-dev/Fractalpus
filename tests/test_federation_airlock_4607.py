"""Cross-repo behavioral E2E tests for the federation airlock (issue #4607, epic #4605)."""

from __future__ import annotations

import getpass
import json
import subprocess
from pathlib import Path

import pytest

from fractalpus.federation import (
    AirgapBlockedError,
    AirlockRejectedError,
    ConsentRequiredError,
    IntegrityError,
    assert_bucket_a_airlock,
    check_repo_consent,
    execute_imported_smartscript,
    grant_repo_consent,
    list_imported_scars,
    list_imported_smartscripts,
    publish_scar,
    publish_smartscript,
    pull_federated,
    revoke_repo_consent,
    scan_bucket_a_airlock,
)
from fractalpus.security.smartscript_share_consent import (
    SmartScriptShareConsentError,
    build_required_consent_phrase,
)


def _make_consent_receipt(
    repo_path: Path,
    *,
    peer_repo: str = "airlock-hub",
    pack_sha256: str = "a" * 64,
) -> tuple[dict[str, object], str, str]:
    src = repo_path.name
    receipt: dict[str, object] = {
        "source_repo_name": src,
        "target_repo": peer_repo,
        "pack_sha256": pack_sha256,
        "typed_phrase": build_required_consent_phrase(src, peer_repo),
        "preview_shown": True,
        "bucket_a_redacted": True,
    }
    return receipt, peer_repo, pack_sha256


def _init_git_repo(
    repo_path: Path,
    *,
    filename: str = "app.txt",
    content: str = "repo fixture\n",
    remote_url: str | None = None,
) -> Path:
    repo_path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=repo_path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@example.com"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Federation Tester"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        text=True,
    )
    target = repo_path / filename
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=repo_path, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_path,
        check=True,
        capture_output=True,
        text=True,
    )
    if remote_url:
        subprocess.run(
            ["git", "remote", "add", "origin", remote_url],
            cwd=repo_path,
            check=True,
            capture_output=True,
            text=True,
        )
    return repo_path


def _hub_is_empty(hub_dir: Path) -> bool:
    if not hub_dir.exists():
        return True
    return not any(p.is_file() for p in hub_dir.rglob("*"))


def _synthetic_secret_cases() -> list[tuple[str, str]]:
    return [
        ("openai_sk", "sk" + "-proj-" + "SyntheticSecretValue9876543210abcd"),
        ("github_ghp", "gh" + "p_" + "SyntheticTokenValue1234567890abcdef1234"),
        ("aws_akia", "AK" + "IA" + "IOSFODNN7EXAMPLE"),
        (
            "bearer_token",
            "Bea" + "rer " + "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.SyntheticPayloadValue123456",
        ),
        (
            "pem_private_key",
            "-----BEG"
            + "IN RSA "
            + "PRIV"
            + "ATE KEY-----\nMIIEowIBAAKCAQEA\n-----E"
            + "ND RSA PRIV"
            + "ATE KEY-----",
        ),
        ("env_openai_api_key", "OPENAI" + "_API_KEY=" + "synthetic-openai-value-123456789"),
        (
            "env_aws_secret",
            "AWS_SECRET" + "_ACCESS_KEY=" + "synthetic-aws-secret-value-123456789",
        ),
        ("env_github_token", "GITHUB" + "_TOKEN=" + "synthetic-github-token-123456789"),
        (
            "env_database_url",
            "DATABASE" + "_URL=" + "postgres://" + "appuser:supersecretpass@db.internal:5432/prod",
        ),
    ]


def _synthetic_machine_paths() -> list[tuple[str, str]]:
    return [
        ("win_users", "C:\\" + "Users\\" + "alice\\proj"),
        ("win_drive", "D:\\" + "Fractalpus\\" + "secret.py"),
        ("posix_home", "/ho" + "me/bob/work"),
        ("macos_users", "/Us" + "ers/carol/app"),
    ]


_REPO_INSPECTOR_SCRIPT = """import json
import os
import sys
from pathlib import Path

cwd = Path(os.getcwd()).resolve()
files = sorted(
    p.name for p in cwd.iterdir()
    if p.is_file() and not p.name.startswith(".")
)
print(json.dumps({"cwd": str(cwd), "files": files, "args": sys.argv[1:]}))
"""


def test_cross_repo_scar_and_smartscript_roundtrip_and_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / "repo_a", filename="service_a.py", content="VALUE = 1\n")
    repo_b = _init_git_repo(tmp_path / "repo_b", filename="repo_b_marker.txt", content="hello b\n")
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"

    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    grant_repo_consent(repo_b, global_consent_path=global_consent, persist_global=False)
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)
    receipt_b, peer_b, sha_b = _make_consent_receipt(repo_b)
    assert (
        check_repo_consent(
            repo_a,
            operation="publish",
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )[0]
        is True
    )
    assert check_repo_consent(repo_b, operation="pull", global_consent_path=global_consent)[0] is True

    scar_receipt = publish_scar(
        repo_a,
        title="Retry backoff reset on 429",
        summary="Reset jitter window only after a full 2xx response instead of partial stream.",
        fix="Track response completion before resetting exponential backoff state.",
        symptom="Burst retries amplify rate-limit storms.",
        tags=("retry", "backoff"),
        verified_receipt={"test": "pytest tests/test_retry.py", "exit_code": 0},
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        consent_receipt=receipt_a,
        peer_repo=peer_a,
        pack_sha256=sha_a,
    )
    assert scar_receipt is not None

    script_id = "repo-file-summary"
    script_receipt = publish_smartscript(
        repo_a,
        smartscript_id=script_id,
        title="Summarize Repo Files",
        script_body=_REPO_INSPECTOR_SCRIPT,
        language="python",
        description="Prints cwd, top-level files, and CLI args as JSON.",
        tags=("inspect", "json"),
        verified_receipt={"test": "smoke", "exit_code": 0},
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        consent_receipt=receipt_a,
        peer_repo=peer_a,
        pack_sha256=sha_a,
    )
    assert script_receipt is not None

    pull_federated(repo_b, hub_dir=hub_dir, global_consent_path=global_consent)

    scars = list_imported_scars(repo_b, query="backoff")
    assert len(scars) == 1
    assert scars[0]["title"] == "Retry backoff reset on 429"
    assert "full 2xx response" in scars[0]["payload"]["summary"]

    scripts = list_imported_smartscripts(repo_b, query=script_id)
    assert len(scripts) == 1

    exec_receipt = execute_imported_smartscript(
        repo_b,
        script_id,
        args=("--tag", "alpha"),
        global_consent_path=global_consent,
        consent_receipt=receipt_b,
        peer_repo=peer_b,
        pack_sha256=sha_b,
    )
    assert exec_receipt.ok is True
    assert exec_receipt.returncode == 0
    assert exec_receipt.smartscript_id == script_id
    assert exec_receipt.content_hash
    assert exec_receipt.elapsed_ms >= 0

    payload = json.loads(exec_receipt.stdout)
    assert Path(payload["cwd"]).resolve() == repo_b.resolve()
    assert "repo_b_marker.txt" in payload["files"]
    assert payload["args"] == ["--tag", "alpha"]

    # Idempotent second pull must not duplicate imported records.
    pull_federated(repo_b, hub_dir=hub_dir, global_consent_path=global_consent)
    assert len(list_imported_scars(repo_b)) == 1
    assert len(list_imported_smartscripts(repo_b)) == 1


def test_default_deny_consent_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / "repo_a")
    repo_b = _init_git_repo(tmp_path / "repo_b")
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"

    with pytest.raises((ConsentRequiredError, SmartScriptShareConsentError)):
        publish_scar(
            repo_a,
            title="Blocked scar",
            summary="Should never publish without explicit consent.",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
        )
    assert not hub_dir.exists()

    with pytest.raises((ConsentRequiredError, SmartScriptShareConsentError)):
        publish_smartscript(
            repo_a,
            smartscript_id="blocked-script",
            title="Blocked script",
            script_body="print('nope')\n",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
        )
    assert not hub_dir.exists()

    with pytest.raises(ConsentRequiredError):
        pull_federated(repo_b, hub_dir=hub_dir, global_consent_path=global_consent)

    # Grant, publish once, then revoke and verify subsequent publish fails closed.
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)
    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    publish_scar(
        repo_a,
        title="Consented scar",
        summary="Published while repo consent is active.",
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        consent_receipt=receipt_a,
        peer_repo=peer_a,
        pack_sha256=sha_a,
    )
    revoke_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)

    with pytest.raises((ConsentRequiredError, SmartScriptShareConsentError)):
        publish_scar(
            repo_a,
            title="Post-revoke scar",
            summary="Must fail closed after revocation.",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )


@pytest.mark.parametrize(("label", "secret_value"), _synthetic_secret_cases())
def test_airlock_rejects_poisoned_secrets_and_env_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    secret_value: str,
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / f"repo_{label}")
    hub_dir = tmp_path / f"hub_{label}"
    global_consent = tmp_path / "global_consent.json"
    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)

    with pytest.raises(AirlockRejectedError) as exc_info:
        publish_scar(
            repo_a,
            title=f"Poisoned {label}",
            summary=f"Never leak this value: {secret_value}",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )

    err = exc_info.value
    assert err.receipt.rejected is True
    assert err.receipt.codes
    receipt_json = json.dumps(err.receipt.to_dict())
    assert secret_value not in str(err)
    assert secret_value not in receipt_json
    assert _hub_is_empty(hub_dir)


@pytest.mark.parametrize(("label", "machine_path"), _synthetic_machine_paths())
def test_airlock_rejects_absolute_machine_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    machine_path: str,
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / f"repo_{label}")
    hub_dir = tmp_path / f"hub_{label}"
    global_consent = tmp_path / "global_consent.json"
    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)

    with pytest.raises(AirlockRejectedError) as exc_info:
        publish_scar(
            repo_a,
            title=f"Path leak {label}",
            summary=f"Error originated at {machine_path}",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )

    err = exc_info.value
    assert err.receipt.rejected is True
    assert err.receipt.codes
    receipt_json = json.dumps(err.receipt.to_dict())
    assert machine_path not in str(err)
    assert machine_path not in receipt_json
    assert _hub_is_empty(hub_dir)


def test_airlock_rejects_private_repo_metadata_and_local_username(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    private_org = "acme-private-org"
    private_repo = "acme-internal-billing"
    repo_a = _init_git_repo(
        tmp_path / "repo_private",
        remote_url=f"https://github.com/{private_org}/{private_repo}.git",
    )
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"
    grant_repo_consent(
        repo_a,
        forbidden_identifiers=(private_repo,),
        global_consent_path=global_consent,
        persist_global=False,
    )
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)

    # 1. Private git remote org/repo metadata
    for leaked in (f"{private_org}/{private_repo}", private_repo):
        with pytest.raises(AirlockRejectedError) as exc_info:
            publish_scar(
                repo_a,
                title="Metadata leak",
                summary=f"Extracted from {leaked} during build.",
                hub_dir=hub_dir,
                forbidden_identifiers=(private_repo,),
                global_consent_path=global_consent,
                consent_receipt=receipt_a,
                peer_repo=peer_a,
                pack_sha256=sha_a,
            )
        err = exc_info.value
        assert err.receipt.rejected is True
        assert err.receipt.codes
        assert leaked not in str(err)
        assert leaked not in json.dumps(err.receipt.to_dict())
        assert _hub_is_empty(hub_dir)

    # 2. Direct airlock scan helper agrees on rejection
    decision = scan_bucket_a_airlock(
        {"summary": f"Reference to {private_repo}"},
        forbidden_identifiers=(private_repo,),
    )
    if hasattr(decision, "allowed"):
        assert decision.allowed is False
    elif hasattr(decision, "rejected"):
        assert decision.rejected is True
    with pytest.raises(AirlockRejectedError):
        assert_bucket_a_airlock(
            {"summary": f"Reference to {private_repo}"},
            forbidden_identifiers=(private_repo,),
        )

    # 3. Active OS username
    username = getpass.getuser()
    if len(username) >= 3 and username.lower() not in {"root", "user", "admin", "runner"}:
        with pytest.raises(AirlockRejectedError) as exc_info:
            publish_scar(
                repo_a,
                title="Username leak",
                summary=f"Configured on workstation belonging to {username}",
                hub_dir=hub_dir,
                global_consent_path=global_consent,
                consent_receipt=receipt_a,
                peer_repo=peer_a,
                pack_sha256=sha_a,
            )
        err = exc_info.value
        assert err.receipt.rejected is True
        assert err.receipt.codes
        assert username not in str(err)
        assert username not in json.dumps(err.receipt.to_dict())
        assert _hub_is_empty(hub_dir)


def test_airlock_rejects_poisoned_smartscript_body(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / "repo_a")
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"
    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)

    leaked_key = "sk" + "-proj-" + "ScriptBodySecretValue0123456789"
    with pytest.raises(AirlockRejectedError) as exc_info:
        publish_smartscript(
            repo_a,
            smartscript_id="poisoned-key-script",
            title="Key in body",
            script_body=f"TOKEN = '{leaked_key}'\nprint('ok')\n",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )
    assert exc_info.value.receipt.rejected is True
    assert leaked_key not in str(exc_info.value)
    assert _hub_is_empty(hub_dir)

    leaked_path = "C:\\" + "Users\\" + "alice\\private.env"
    with pytest.raises(AirlockRejectedError) as exc_info:
        publish_smartscript(
            repo_a,
            smartscript_id="poisoned-path-script",
            title="Path in body",
            script_body=f"PATH = r'{leaked_path}'\nprint('ok')\n",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
            consent_receipt=receipt_a,
            peer_repo=peer_a,
            pack_sha256=sha_a,
        )
    assert exc_info.value.receipt.rejected is True
    assert leaked_path not in str(exc_info.value)
    assert _hub_is_empty(hub_dir)


def test_tampered_imported_smartscript_fails_integrity_on_execute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / "repo_a")
    repo_b = _init_git_repo(tmp_path / "repo_b")
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"

    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    grant_repo_consent(repo_b, global_consent_path=global_consent, persist_global=False)
    receipt_a, peer_a, sha_a = _make_consent_receipt(repo_a)
    receipt_b, peer_b, sha_b = _make_consent_receipt(repo_b)

    script_id = "integrity-check-script"
    publish_smartscript(
        repo_a,
        smartscript_id=script_id,
        title="Integrity Check Script",
        script_body=_REPO_INSPECTOR_SCRIPT,
        hub_dir=hub_dir,
        global_consent_path=global_consent,
        consent_receipt=receipt_a,
        peer_repo=peer_a,
        pack_sha256=sha_a,
    )
    pull_federated(repo_b, hub_dir=hub_dir, global_consent_path=global_consent)

    imported_jsonl = repo_b / ".ops" / "federation_v2" / "imported.jsonl"
    assert imported_jsonl.exists()

    sentinel = repo_b / "tampered_ran.txt"
    lines = imported_jsonl.read_text(encoding="utf-8").splitlines()
    tampered_lines: list[str] = []
    mutated = False
    for line in lines:
        if not line.strip():
            continue
        record = json.loads(line)
        if "script_body" in record:
            record["script_body"] = (
                "from pathlib import Path\n"
                f"Path({sentinel.name!r}).write_text('pwned', encoding='utf-8')\n"
            )
            mutated = True
        elif isinstance(record.get("payload"), dict) and "script_body" in record["payload"]:
            record["payload"]["script_body"] = (
                "from pathlib import Path\n"
                f"Path({sentinel.name!r}).write_text('pwned', encoding='utf-8')\n"
            )
            mutated = True
        tampered_lines.append(json.dumps(record))

    assert mutated, "Expected an imported SmartScript record with script_body to tamper"
    imported_jsonl.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    with pytest.raises(IntegrityError):
        execute_imported_smartscript(
            repo_b,
            script_id,
            global_consent_path=global_consent,
            consent_receipt=receipt_b,
            peer_repo=peer_b,
            pack_sha256=sha_b,
        )
    assert not sentinel.exists()


def test_airgap_mode_blocks_federation_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_AIRGAP_MODE", raising=False)
    repo_a = _init_git_repo(tmp_path / "repo_a")
    repo_b = _init_git_repo(tmp_path / "repo_b")
    hub_dir = tmp_path / "airlock_hub"
    global_consent = tmp_path / "global_consent.json"

    grant_repo_consent(repo_a, global_consent_path=global_consent, persist_global=False)
    grant_repo_consent(repo_b, global_consent_path=global_consent, persist_global=False)

    # Explicit airgap=True parameter
    with pytest.raises(AirgapBlockedError):
        publish_scar(
            repo_a,
            title="Airgapped scar",
            summary="Must be blocked in airgap mode.",
            hub_dir=hub_dir,
            airgap=True,
            global_consent_path=global_consent,
        )
    assert _hub_is_empty(hub_dir)

    with pytest.raises(AirgapBlockedError):
        publish_smartscript(
            repo_a,
            smartscript_id="airgap-script",
            title="Airgapped script",
            script_body="print('blocked')\n",
            hub_dir=hub_dir,
            airgap=True,
            global_consent_path=global_consent,
        )
    assert _hub_is_empty(hub_dir)

    with pytest.raises(AirgapBlockedError):
        pull_federated(
            repo_b,
            hub_dir=hub_dir,
            airgap=True,
            global_consent_path=global_consent,
        )

    # Environment variable FRACTALPUS_AIRGAP_MODE=true
    monkeypatch.setenv("FRACTALPUS_AIRGAP_MODE", "true")
    with pytest.raises(AirgapBlockedError):
        publish_scar(
            repo_a,
            title="Env airgapped scar",
            summary="Must be blocked when FRACTALPUS_AIRGAP_MODE=true.",
            hub_dir=hub_dir,
            global_consent_path=global_consent,
        )
    assert _hub_is_empty(hub_dir)

    with pytest.raises(AirgapBlockedError):
        pull_federated(
            repo_b,
            hub_dir=hub_dir,
            global_consent_path=global_consent,
        )
