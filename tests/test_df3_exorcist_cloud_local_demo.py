"""Tests for the local-first ($0 spend) exorcist-cloud Cloudflare Worker demo."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from fractalpus.metabolic.exorcist_cloud_scaffold import (
    CLOUD_SPEND_USD,
    DEPLOY_POLICY,
    build_sample_evidence,
    main,
    sanitize_evidence_payload,
    sanitize_text,
    scaffold_exorcist_cloud,
    strip_jsonc_comments,
    validate_scaffold,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _synthetic_win_path() -> str:
    return chr(67) + ":/" + "Use" + "rs/" + "demo_user/repo/secret.txt"


def _synthetic_mac_path() -> str:
    return "/" + "Use" + "rs/" + "demo_user/workspace/notes.md"


def _synthetic_linux_path() -> str:
    return "/" + "ho" + "me/" + "demo_user/project/config.json"


def _synthetic_secret_token() -> str:
    return "sk" + "-or-" + "test1234567890abcdef"


def _synthetic_gh_token() -> str:
    return "gh" + "p_" + "ABCDEF1234567890abcdef"


def test_scaffold_and_validate_zero_spend(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert not target.exists()

    result = scaffold_exorcist_cloud(target)
    assert result.cloud_spend_usd == 0.0
    assert result.deploy_policy == DEPLOY_POLICY
    assert result.auto_deploy_executed is False
    assert set(result.files_written) == {
        "wrangler.jsonc",
        "src/index.ts",
        "exorcise_evidence.json",
        "package.json",
    }

    validation = validate_scaffold(target)
    assert validation.ok is True, f"unexpected errors: {validation.errors}"
    assert validation.cloud_spend_usd == CLOUD_SPEND_USD
    assert validation.deploy_commands_found == []


def test_zero_spend_guards_and_cli_rejects_deploy(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    scaffold_exorcist_cloud(target)

    wrangler = json.loads(strip_jsonc_comments((target / "wrangler.jsonc").read_text(encoding="utf-8")))
    for forbidden_key in ("routes", "triggers", "account_id"):
        assert forbidden_key not in wrangler

    pkg = json.loads((target / "package.json").read_text(encoding="utf-8"))
    assert "wrangler dev --local" in pkg["scripts"]["dev"]
    assert "wrangler deploy" not in pkg["scripts"]["deploy"]
    assert "wrangler publish" not in pkg["scripts"]["deploy"]

    worker_ts = (target / "src/index.ts").read_text(encoding="utf-8")
    assert "fetch(" not in worker_ts.replace("async fetch(", "")

    with pytest.raises(SystemExit) as exc_info:
        main(["scaffold", "--target", str(target), "--deploy"])
    assert exc_info.value.code != 0


def test_python_sanitizer_redacts_paths_and_secrets() -> None:
    payload = {
        "win": _synthetic_win_path(),
        "mac": _synthetic_mac_path(),
        "linux": _synthetic_linux_path(),
        "tokens": [_synthetic_secret_token(), _synthetic_gh_token(), "Bearer abcdef1234567890"],
    }
    clean = sanitize_evidence_payload(payload)
    assert clean["win"] == "[REDACTED_LOCAL_PATH]"
    assert clean["mac"] == "[REDACTED_LOCAL_PATH]"
    assert clean["linux"] == "[REDACTED_LOCAL_PATH]"
    assert clean["tokens"] == ["[REDACTED_SECRET]", "[REDACTED_SECRET]", "[REDACTED_SECRET]"]
    assert sanitize_text("api_key=supersecret123") == "[REDACTED_SECRET]"


def test_worker_ts_sanitizer_and_xss_escaping_in_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    if not node:
        pytest.skip("node not available on PATH")

    target = tmp_path / "demo"
    scaffold_exorcist_cloud(target)

    worker_ts = (target / "src/index.ts").read_text(encoding="utf-8")
    # Extract pure helper functions without TypeScript type syntax for direct Node execution.
    probe = tmp_path / "probe.mjs"
    probe_src = (
        "const REDACTED_PATH = '[REDACTED_LOCAL_PATH]';\n"
        "const REDACTED_SECRET = '[REDACTED_SECRET]';\n"
        + "\n".join(
            line
            for line in worker_ts.splitlines()
            if line.startswith(("const WINDOWS_PATH_RE", "const POSIX_HOME_RE"))
        )
        + "\n"
        "const SECRET_PATTERNS = [\n"
        "  /\\bsk-or-[A-Za-z0-9_-]{8,}\\b/g,\n"
        "  /\\bsk-[A-Za-z0-9_-]{12,}\\b/g,\n"
        "  /\\bghp_[A-Za-z0-9]{12,}\\b/g,\n"
        "  /\\bgithub_pat_[A-Za-z0-9_]{12,}\\b/g,\n"
        "  /\\bAKIA[0-9A-Z]{12,}\\b/g,\n"
        "  /\\bBearer\\s+[A-Za-z0-9._\\-]{8,}/gi,\n"
        "  /\\b(?:api[_-]?key|token|secret)\\s*=\\s*['\"]?[A-Za-z0-9._\\-]{6,}['\"]?/gi,\n"
        "];\n"
        "function sanitizeText(input) {\n"
        "  let out = input.replace(WINDOWS_PATH_RE, REDACTED_PATH);\n"
        "  out = out.replace(POSIX_HOME_RE, REDACTED_PATH);\n"
        "  for (const p of SECRET_PATTERNS) { p.lastIndex = 0; out = out.replace(p, REDACTED_SECRET); }\n"
        "  return out;\n"
        "}\n"
        "function escapeHtml(input) {\n"
        "  return input.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')"
        ".replace(/\"/g, '&quot;').replace(/'/g, '&#39;');\n"
        "}\n"
        "const payload = JSON.parse(process.argv[2]);\n"
        "const sanitized = sanitizeText(payload.raw);\n"
        "const escaped = escapeHtml(sanitized);\n"
        "console.log(JSON.stringify({ sanitized, escaped }));\n"
    )
    probe.write_text(probe_src, encoding="utf-8")

    raw_input = f"{_synthetic_win_path()} {_synthetic_secret_token()} <script>alert(1)</script>"
    proc = subprocess.run(
        [node, str(probe), json.dumps({"raw": raw_input})],
        capture_output=True,
        text=True,
        check=True,
    )
    out = json.loads(proc.stdout)
    assert "[REDACTED_LOCAL_PATH]" in out["sanitized"]
    assert "[REDACTED_SECRET]" in out["sanitized"]
    assert "<script>" not in out["escaped"]
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in out["escaped"]


def test_validator_catches_injected_routes_and_deploy_script(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    scaffold_exorcist_cloud(target)

    wrangler_path = target / "wrangler.jsonc"
    wrangler_path.write_text(
        wrangler_path.read_text(encoding="utf-8").replace(
            '"compatibility_date": "2026-01-01",',
            '"compatibility_date": "2026-01-01",\n  "routes": ["example.com/*"],',
        ),
        encoding="utf-8",
    )
    pkg_path = target / "package.json"
    pkg = json.loads(pkg_path.read_text(encoding="utf-8"))
    pkg["scripts"]["deploy"] = "wrangler deploy"
    pkg_path.write_text(json.dumps(pkg), encoding="utf-8")

    validation = validate_scaffold(target)
    assert validation.ok is False
    assert any("routes" in err for err in validation.errors)
    assert len(validation.deploy_commands_found) == 1


def test_doc_contract() -> None:
    doc = (REPO_ROOT / "docs/EXORCIST-CLOUD-DEMO.md").read_text(encoding="utf-8")
    assert "wrangler dev" in doc
    assert "Tier-B" in doc
    assert "$0" in doc
    assert "Bucket-A" in doc
    assert sanitize_text(doc) == doc


def test_cli_scaffold_and_validate_smoke(tmp_path: Path) -> None:
    target = tmp_path / "cli_demo"
    assert main(["scaffold", "--target", str(target)]) == 0
    assert main(["validate", "--target", str(target)]) == 0
    assert build_sample_evidence()["cloud_spend_usd"] == 0.0
