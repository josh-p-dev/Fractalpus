"""Tests for FX-1 #9059: Pure-Blood S0 deterministic policy-pack evaluator crate."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
NATIVE_ROOT = REPO_ROOT / "fractalpus-native"
CRATE_DIR = NATIVE_ROOT / "policy_pack_s0"
WORKSPACE_FILE = NATIVE_ROOT / "workspace.blood"
CLI_PKG_FILE = NATIVE_ROOT / "cli" / "package.blood"
CLI_HEALTH_FILE = NATIVE_ROOT / "cli" / "health.blood"
LOCATOR_SCRIPT = NATIVE_ROOT / "toolchain" / "blood_locator.py"

EXPECTED_CAPS = "[.Env, .Fs, .Stdio]"
_FORBIDDEN_SRC_RE = re.compile(r"\b(?:unsafe|extern)\b|std\.Unsafe")


def _find_blood() -> str | None:
    if not LOCATOR_SCRIPT.is_file():
        return None
    proc = subprocess.run(
        [sys.executable, "-B", str(LOCATOR_SCRIPT), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    path = proc.stdout.strip()
    return path if path and Path(path).is_file() else None


def _strip_line_comments(source: str) -> str:
    return "\n".join(line.split("//", 1)[0] for line in source.splitlines())


def _normalize_host(host: str) -> str:
    cleaned = host.strip().lower()
    if "://" in cleaned:
        cleaned = cleaned.split("://", 1)[1]
    cleaned = cleaned.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if ":" in cleaned and not cleaned.startswith("["):
        cleaned = cleaned.split(":", 1)[0]
    return cleaned.rstrip(".")


def _host_matches(host: str, pattern: str) -> bool:
    norm_host = _normalize_host(host)
    norm_pat = _normalize_host(pattern)
    if not norm_host or not norm_pat:
        return False
    if norm_pat.startswith("*."):
        suffix = norm_pat[2:]
        return bool(suffix) and (norm_host == suffix or norm_host.endswith("." + suffix))
    return norm_host == norm_pat


def _parse_iso_utc(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _python_policy_oracle(payload: dict[str, Any]) -> dict[str, Any]:
    """Reference evaluator matching fractalpus.security.policy_pack semantics."""
    norm_model = str(payload.get("model_id") or "").strip().lower()
    norm_host = _normalize_host(str(payload.get("egress_host") or ""))
    pack = payload.get("policy_pack")
    if not isinstance(pack, dict):
        return {
            "ok": False,
            "allowed": False,
            "error_code": "MALFORMED_INPUT",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    if str(pack.get("schema_version") or "").strip() != "org-policy-pack.v1":
        return {
            "ok": False,
            "allowed": False,
            "error_code": "MALFORMED_INPUT",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    now_dt = _parse_iso_utc(str(payload.get("now_utc") or ""))
    if now_dt is None:
        return {
            "ok": False,
            "allowed": False,
            "error_code": "MALFORMED_INPUT",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    exp_raw = str(pack.get("expires_utc") or "").strip()
    exp_dt = _parse_iso_utc(exp_raw)
    if not exp_raw or exp_dt is None or now_dt >= exp_dt:
        return {
            "ok": False,
            "allowed": False,
            "error_code": "POLICY_EXPIRED",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    denied_models = [str(m).strip().lower() for m in pack.get("denied_models") or [] if str(m).strip()]
    allowed_models = [str(m).strip().lower() for m in pack.get("allowed_models") or [] if str(m).strip()]
    if norm_model and norm_model in denied_models:
        return {
            "ok": False,
            "allowed": False,
            "error_code": "POLICY_DENIED",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    if allowed_models and norm_model not in allowed_models:
        return {
            "ok": False,
            "allowed": False,
            "error_code": "POLICY_DENIED",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    denylist = [str(p) for p in pack.get("egress_denylist") or [] if str(p).strip()]
    allowlist = [str(p) for p in pack.get("egress_allowlist") or [] if str(p).strip()]
    if norm_host and any(_host_matches(norm_host, pat) for pat in denylist):
        return {
            "ok": False,
            "allowed": False,
            "error_code": "POLICY_DENIED",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    if allowlist and not any(_host_matches(norm_host, pat) for pat in allowlist):
        return {
            "ok": False,
            "allowed": False,
            "error_code": "POLICY_DENIED",
            "model_id": norm_model,
            "egress_host": norm_host,
        }
    return {
        "ok": True,
        "allowed": True,
        "error_code": "",
        "model_id": norm_model,
        "egress_host": norm_host,
    }


def _make_pack(
    *,
    schema_version: str = "org-policy-pack.v1",
    allowed_models: list[str] | None = None,
    denied_models: list[str] | None = None,
    egress_allowlist: list[str] | None = None,
    egress_denylist: list[str] | None = None,
    expires_utc: str = "2028-01-01T00:00:00Z",
) -> dict[str, Any]:
    return {
        "schema_version": schema_version,
        "allowed_models": allowed_models if allowed_models is not None else [],
        "denied_models": denied_models if denied_models is not None else [],
        "egress_allowlist": egress_allowlist if egress_allowlist is not None else [],
        "egress_denylist": egress_denylist if egress_denylist is not None else [],
        "expires_utc": expires_utc,
    }


def _run_cli(
    binary_path: Path,
    args: list[str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary_path), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def binary_path(tmp_path_factory: pytest.TempPathFactory) -> Generator[Path, None, None]:
    blood = _find_blood()
    if blood is None:
        pytest.skip("blood toolchain not installed")
    if not (CRATE_DIR / "package.blood").is_file():
        pytest.fail(f"crate manifest missing: {CRATE_DIR / 'package.blood'}")

    build_dir = tmp_path_factory.mktemp("policy_pack_s0_build")
    iso_db = build_dir / "blood_db"
    exe_name = "policy_pack_s0.exe" if sys.platform == "win32" else "policy_pack_s0"
    out_exe = build_dir / exe_name

    preexisting_target = (CRATE_DIR / "target").exists()
    preexisting_blood = (CRATE_DIR / ".blood").exists()
    try:
        proc = subprocess.run(
            [blood, "--db", str(iso_db), "build", "--release", "-o", str(out_exe)],
            cwd=str(CRATE_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            pytest.fail(
                f"blood build --release failed ({proc.returncode}):\n"
                f"stdout={proc.stdout}\n"
                f"stderr={proc.stderr}"
            )
        if not out_exe.is_file():
            pytest.fail(f"blood build --release succeeded but output binary missing: {out_exe}")
        yield out_exe
    finally:
        if not preexisting_target:
            shutil.rmtree(CRATE_DIR / "target", ignore_errors=True)
        if not preexisting_blood:
            shutil.rmtree(CRATE_DIR / ".blood", ignore_errors=True)
        shutil.rmtree(build_dir, ignore_errors=True)


def test_crate_structure_manifest_and_registration() -> None:
    assert (CRATE_DIR / ".gitignore").is_file(), f"missing crate .gitignore under {CRATE_DIR}"
    assert (CRATE_DIR / "package.blood").is_file(), f"missing crate manifest under {CRATE_DIR}"
    blood_files = sorted(CRATE_DIR.rglob("*.blood"))
    assert blood_files, f"expected .blood files under {CRATE_DIR}"
    blood_relpaths = {p.relative_to(CRATE_DIR).as_posix() for p in blood_files}
    assert "src/main.blood" in blood_relpaths
    assert "src/eval.blood" in blood_relpaths
    assert any(rel.startswith("tests/") and rel.endswith(".blood") for rel in blood_relpaths)

    manifest = (CRATE_DIR / "package.blood").read_text(encoding="utf-8")
    assert 'name: "policy_pack_s0"' in manifest
    assert 'version: "0.1.0"' in manifest
    assert 'entry: "policy_pack_s0.main"' in manifest
    assert f"caps: {EXPECTED_CAPS}" in manifest

    src_files = sorted((CRATE_DIR / "src").glob("*.blood"))
    assert src_files, "expected Blood source files under src/"
    for src_file in src_files:
        code = _strip_line_comments(src_file.read_text(encoding="utf-8"))
        match = _FORBIDDEN_SRC_RE.search(code)
        assert match is None, f"forbidden token {match.group(0)!r} in {src_file.name}"

    ws_text = WORKSPACE_FILE.read_text(encoding="utf-8")
    assert ws_text.count('"policy_pack_s0"') == 1

    cli_pkg_text = CLI_PKG_FILE.read_text(encoding="utf-8")
    dep_lines = [line for line in cli_pkg_text.splitlines() if 'name: "policy_pack_s0"' in line]
    assert len(dep_lines) == 1
    assert 'path: "../policy_pack_s0"' in dep_lines[0]
    assert f"caps: {EXPECTED_CAPS}" in dep_lines[0]

    cli_health_text = CLI_HEALTH_FILE.read_text(encoding="utf-8")
    assert cli_health_text.count('"policy_pack_s0"') == 1


def test_version_self_test_and_cli_usage(binary_path: Path) -> None:
    for flag in ("--version", "-V", "version"):
        ver = _run_cli(binary_path, [flag])
        assert ver.returncode == 0, f"{flag} failed: {ver.stderr}"
        assert ver.stdout.strip() == "policy_pack_s0 0.1.0"

    st = _run_cli(binary_path, ["self-test"])
    assert st.returncode == 0, f"self-test failed: {st.stderr}"
    payload = json.loads(st.stdout)
    assert payload["ok"] is True
    assert payload["crate"] == "policy_pack_s0"
    assert payload["version"] == "0.1.0"
    assert payload["checks_passed"] >= 5

    for bad_args in ([], ["unknown-cmd"], ["eval"]):
        bad = _run_cli(binary_path, bad_args)
        assert bad.returncode == 2, f"expected exit 2 for {bad_args}, got {bad.returncode}"


@pytest.mark.parametrize(
    ("case_name", "payload"),
    [
        (
            "exact_match",
            {
                "model_id": "deepseek-v4.1-flash-1214",
                "egress_host": "api.openrouter.ai",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["deepseek-v4.1-flash-1214"],
                    egress_allowlist=["api.openrouter.ai"],
                ),
            },
        ),
        (
            "wildcard_matches_apex",
            {
                "model_id": "deepseek-v4.1-flash-1214",
                "egress_host": "example.com",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["deepseek-v4.1-flash-1214"],
                    egress_allowlist=["*.example.com"],
                ),
            },
        ),
        (
            "wildcard_matches_subdomain",
            {
                "model_id": "deepseek-v4.1-flash-1214",
                "egress_host": "api.sub.example.com",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["deepseek-v4.1-flash-1214"],
                    egress_allowlist=["*.example.com"],
                ),
            },
        ),
        (
            "url_port_path_query_fragment_trailing_dot_normalization",
            {
                "model_id": "  DeepSeek-V4.1-Flash-1214  ",
                "egress_host": "  HTTPS://API.Example.COM:8443./v1/chat?foo=bar#frag  ",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["deepseek-v4.1-flash-1214"],
                    egress_allowlist=["*.example.com"],
                ),
            },
        ),
        (
            "case_insensitive_model_and_host",
            {
                "model_id": "MODEL-ALPHA",
                "egress_host": "GATEWAY.OPENROUTER.AI",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["model-alpha"],
                    egress_allowlist=["gateway.openrouter.ai"],
                ),
            },
        ),
        (
            "empty_allowlist_and_denylist_allows_valid_pack",
            {
                "model_id": "any-model",
                "egress_host": "https://service.internal:9000/health.",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(),
            },
        ),
    ],
)
def test_allow_cases_parity_with_python_oracle(
    binary_path: Path,
    case_name: str,
    payload: dict[str, Any],
) -> None:
    expected = _python_policy_oracle(payload)
    assert expected["ok"] is True
    proc = _run_cli(binary_path, ["eval-json"], stdin_text=json.dumps(payload))
    assert proc.returncode == 0, f"{case_name} failed: stdout={proc.stdout} stderr={proc.stderr}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is True
    assert resp["allowed"] is True
    assert resp["error_code"] == ""
    assert resp["model_id"] == expected["model_id"]
    assert resp["egress_host"] == expected["egress_host"]


@pytest.mark.parametrize(
    ("case_name", "payload"),
    [
        (
            "explicit_denied_model_case_insensitive",
            {
                "model_id": "BLOCKED-MODEL",
                "egress_host": "api.openrouter.ai",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(denied_models=["blocked-model"]),
            },
        ),
        (
            "unlisted_model_when_allowlist_non_empty",
            {
                "model_id": "other-model",
                "egress_host": "api.openrouter.ai",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(allowed_models=["approved-model"]),
            },
        ),
        (
            "denied_model_precedence_over_allowed",
            {
                "model_id": "dual-model",
                "egress_host": "api.openrouter.ai",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["dual-model"],
                    denied_models=["dual-model"],
                ),
            },
        ),
        (
            "explicit_egress_denylist",
            {
                "model_id": "approved-model",
                "egress_host": "https://EVIL.example.com:443/exfil",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["approved-model"],
                    egress_denylist=["evil.example.com"],
                ),
            },
        ),
        (
            "wildcard_egress_denylist",
            {
                "model_id": "approved-model",
                "egress_host": "sub.blocked.example.com",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["approved-model"],
                    egress_denylist=["*.blocked.example.com"],
                ),
            },
        ),
        (
            "unlisted_host_when_egress_allowlist_non_empty",
            {
                "model_id": "approved-model",
                "egress_host": "unlisted.example.org",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["approved-model"],
                    egress_allowlist=["*.example.com"],
                ),
            },
        ),
        (
            "egress_denied_precedence_over_allowed",
            {
                "model_id": "approved-model",
                "egress_host": "bad.example.com",
                "now_utc": "2027-06-01T12:00:00Z",
                "policy_pack": _make_pack(
                    allowed_models=["approved-model"],
                    egress_allowlist=["*.example.com"],
                    egress_denylist=["bad.example.com"],
                ),
            },
        ),
    ],
)
def test_model_and_egress_deny_cases(
    binary_path: Path,
    case_name: str,
    payload: dict[str, Any],
) -> None:
    expected = _python_policy_oracle(payload)
    assert expected["error_code"] == "POLICY_DENIED"
    proc = _run_cli(binary_path, ["eval-json"], stdin_text=json.dumps(payload))
    assert proc.returncode == 1, f"{case_name}: expected exit 1, got {proc.returncode}: {proc.stdout}"
    resp = json.loads(proc.stdout)
    assert resp["ok"] is False
    assert resp["allowed"] is False
    assert resp["error_code"] == "POLICY_DENIED"


@pytest.mark.parametrize(
    ("case_name", "now_utc", "expires_utc", "expected_code"),
    [
        ("exact_equality_expired", "2027-06-15T12:00:00Z", "2027-06-15T12:00:00Z", "POLICY_EXPIRED"),
        ("after_expiry", "2027-06-15T12:00:01Z", "2027-06-15T12:00:00Z", "POLICY_EXPIRED"),
        (
            "offset_one_second_before_expiry",
            "2027-06-15T09:59:59Z",
            "2027-06-15T12:00:00+02:00",
            "",
        ),
        (
            "offset_exact_expiry_utc",
            "2027-06-15T10:00:00Z",
            "2027-06-15T12:00:00+02:00",
            "POLICY_EXPIRED",
        ),
        (
            "missing_expires_utc",
            "2027-06-15T12:00:00Z",
            None,
            "POLICY_EXPIRED",
        ),
        (
            "empty_expires_utc",
            "2027-06-15T12:00:00Z",
            "",
            "POLICY_EXPIRED",
        ),
        (
            "malformed_expires_utc_invalid_leap_day",
            "2027-06-15T12:00:00Z",
            "2027-02-29T00:00:00Z",
            "POLICY_EXPIRED",
        ),
        (
            "malformed_expires_utc_garbage",
            "2027-06-15T12:00:00Z",
            "not-a-timestamp",
            "POLICY_EXPIRED",
        ),
    ],
)
def test_expiry_cases_and_timezone_offsets(
    binary_path: Path,
    case_name: str,
    now_utc: str,
    expires_utc: str | None,
    expected_code: str,
) -> None:
    pack = _make_pack(
        allowed_models=["approved-model"],
        egress_allowlist=["api.openrouter.ai"],
    )
    if expires_utc is None:
        del pack["expires_utc"]
    else:
        pack["expires_utc"] = expires_utc

    payload = {
        "model_id": "approved-model",
        "egress_host": "api.openrouter.ai",
        "now_utc": now_utc,
        "policy_pack": pack,
    }
    proc = _run_cli(binary_path, ["eval-json"], stdin_text=json.dumps(payload))
    resp = json.loads(proc.stdout)
    if expected_code == "":
        assert proc.returncode == 0, f"{case_name}: expected exit 0, got {proc.returncode}: {proc.stdout}"
        assert resp["ok"] is True
        assert resp["allowed"] is True
        assert resp["error_code"] == ""
    else:
        assert proc.returncode == 1, f"{case_name}: expected exit 1, got {proc.returncode}: {proc.stdout}"
        assert resp["ok"] is False
        assert resp["allowed"] is False
        assert resp["error_code"] == expected_code


def test_malformed_input_and_eval_file(
    binary_path: Path,
    tmp_path: Path,
) -> None:
    bad_cases = [
        ("empty_stdin", ""),
        ("invalid_json", "not-json"),
        ("empty_obj", "{}"),
        (
            "wrong_schema_version",
            json.dumps(
                {
                    "model_id": "approved-model",
                    "egress_host": "api.openrouter.ai",
                    "now_utc": "2027-06-15T12:00:00Z",
                    "policy_pack": _make_pack(schema_version="org-policy-pack.v999"),
                }
            ),
        ),
        (
            "malformed_now_utc",
            json.dumps(
                {
                    "model_id": "approved-model",
                    "egress_host": "api.openrouter.ai",
                    "now_utc": "2027-13-45T99:99:99Z",
                    "policy_pack": _make_pack(),
                }
            ),
        ),
    ]
    for label, raw in bad_cases:
        proc_bad = _run_cli(binary_path, ["eval-json"], stdin_text=raw)
        assert proc_bad.returncode == 1, f"{label}: expected exit 1, got {proc_bad.returncode}"
        resp_bad = json.loads(proc_bad.stdout)
        assert resp_bad["ok"] is False
        assert resp_bad["allowed"] is False
        assert resp_bad["error_code"] == "MALFORMED_INPUT"

    valid_file = tmp_path / "valid_policy.json"
    valid_payload = {
        "model_id": "approved-model",
        "egress_host": "api.openrouter.ai",
        "now_utc": "2027-06-15T12:00:00Z",
        "policy_pack": _make_pack(
            allowed_models=["approved-model"],
            egress_allowlist=["*.openrouter.ai"],
        ),
    }
    valid_file.write_text(json.dumps(valid_payload), encoding="utf-8")
    proc_ok = _run_cli(binary_path, ["eval", str(valid_file)])
    assert proc_ok.returncode == 0
    resp_ok = json.loads(proc_ok.stdout)
    assert resp_ok["ok"] is True
    assert resp_ok["allowed"] is True
    assert resp_ok["error_code"] == ""

    denied_file = tmp_path / "denied_policy.json"
    denied_payload = {
        "model_id": "blocked-model",
        "egress_host": "api.openrouter.ai",
        "now_utc": "2027-06-15T12:00:00Z",
        "policy_pack": _make_pack(denied_models=["blocked-model"]),
    }
    denied_file.write_text(json.dumps(denied_payload), encoding="utf-8")
    proc_denied = _run_cli(binary_path, ["eval", str(denied_file)])
    assert proc_denied.returncode == 1
    resp_denied = json.loads(proc_denied.stdout)
    assert resp_denied["ok"] is False
    assert resp_denied["allowed"] is False
    assert resp_denied["error_code"] == "POLICY_DENIED"

    missing_file = _run_cli(binary_path, ["eval", str(tmp_path / "does_not_exist.json")])
    assert missing_file.returncode == 1
    resp_missing = json.loads(missing_file.stdout)
    assert resp_missing["ok"] is False
    assert resp_missing["allowed"] is False
    assert resp_missing["error_code"] == "MALFORMED_INPUT"
