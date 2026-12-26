"""Real behavior tests for synced Blood skill, PCP role composition, hygiene, and living docs."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "skills" / "blood"
SKILL_MD = SKILL_DIR / "SKILL.md"
LICENSE_MIT = SKILL_DIR / "LICENSE.MIT"
REFERENCES_DIR = SKILL_DIR / "references"
EXAMPLES_DIR = SKILL_DIR / "examples"
PCP_ROLE_MD = REPO_ROOT / "pcp" / "roles" / "blood_worker.md"
PCP_REGISTRY_JSON = REPO_ROOT / "pcp" / "roles" / "registry.json"
README_MD = REPO_ROOT / "README.md"

EXPECTED_REFERENCES = ("errors.md", "language.md", "traps.md")
EXPECTED_EXAMPLE_COUNT = 16
MAX_ROLE_CHARS = 2600
MAX_PCP_CHARS = 8192
MAX_README_LINES = 250

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
_GENERATED_BLOCK_RE = re.compile(
    r"<!--\s*BEGIN GENERATED:\s*guide-std\s*-->(.*?)<!--\s*END GENERATED:\s*guide-std\s*-->",
    re.DOTALL,
)
_CIRCUIT_BREAKER_RE = re.compile(r"4[×x]", re.IGNORECASE)
_CRYPTO_TLS_RE = re.compile(r"(?=.*crypto)(?=.*tls)", re.IGNORECASE | re.DOTALL)
_BLOOD_DOCTOR_BAN_RE = re.compile(
    r"(?:never|ban|banned|forbid|forbidden|do not|don't|prohibit|avoid|skip|block|disallow).{0,120}blood doctor"
    r"|blood doctor.{0,120}(?:ban|banned|forbid|forbidden|never|crash|broken|prohibit|blocked|disallowed)",
    re.IGNORECASE | re.DOTALL,
)


def _assert_all_ten_hazard_guards(text: str, source_label: str) -> None:
    literal_guards = (
        "--db",
        "blood cache prune",
        "bsqlite",
        "std.SecureMap",
        "std.Unsafe",
        "VCRUNTIME140.dll",
        "blood doctor",
        "crates/fractalpus-cul",
        "dual_mode_dispatch.py",
        "BLOOD_CALLS",
    )
    missing = [token for token in literal_guards if token not in text]
    assert not missing, f"{source_label} missing hazard guards: {missing}"
    assert _CRYPTO_TLS_RE.search(text), (
        f"{source_label} must guard against unaudited crypto/TLS"
    )
    assert _CIRCUIT_BREAKER_RE.search(text), (
        f"{source_label} must include the 4×/4x circuit breaker guard"
    )


def _parse_frontmatter(text: str) -> dict[str, str]:
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, "SKILL.md must begin with valid YAML frontmatter (--- ... ---)"
    parsed: dict[str, str] = {}
    for raw_line in match.group(1).splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        parsed[key.strip()] = value.strip().strip("\"'")
    return parsed


def test_blood_skill_tree_exists_and_is_nonempty_utf8() -> None:
    assert SKILL_DIR.is_dir(), f"Missing skill directory: {SKILL_DIR}"
    assert SKILL_MD.is_file(), f"Missing SKILL.md: {SKILL_MD}"
    assert LICENSE_MIT.is_file(), f"Missing LICENSE.MIT: {LICENSE_MIT}"

    for ref_name in EXPECTED_REFERENCES:
        ref_path = REFERENCES_DIR / ref_name
        assert ref_path.is_file(), f"Missing reference doc: {ref_path}"

    cli_main = EXAMPLES_DIR / "cli" / "main.blood"
    assert cli_main.is_file(), f"Missing CLI example: {cli_main}"

    blood_examples = sorted(EXAMPLES_DIR.rglob("*.blood"))
    assert len(blood_examples) == EXPECTED_EXAMPLE_COUNT, (
        f"Expected {EXPECTED_EXAMPLE_COUNT} .blood examples under {EXAMPLES_DIR}, "
        f"found {len(blood_examples)}: {[str(p.relative_to(REPO_ROOT)) for p in blood_examples]}"
    )

    all_files = sorted(p for p in SKILL_DIR.rglob("*") if p.is_file())
    assert all_files, f"No files found under {SKILL_DIR}"
    for path in all_files:
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty or whitespace-only file under skills/blood: {path}"


def test_blood_skill_md_frontmatter_attribution_generated_block_and_guards() -> None:
    text = SKILL_MD.read_text(encoding="utf-8")

    frontmatter = _parse_frontmatter(text)
    assert frontmatter.get("name") == "blood", (
        f"Expected SKILL.md frontmatter name='blood', got {frontmatter.get('name')!r}"
    )

    for attribution_token in ("anomalyco/blood", "v0.0.23", "f7deca4", "LICENSE.MIT"):
        assert attribution_token in text, (
            f"SKILL.md missing MIT attribution token: {attribution_token!r}"
        )

    gen_match = _GENERATED_BLOCK_RE.search(text)
    assert gen_match is not None, (
        "SKILL.md must preserve <!-- BEGIN GENERATED: guide-std --> ... "
        "<!-- END GENERATED: guide-std -->"
    )
    assert gen_match.group(1).strip(), (
        "SKILL.md generated guide-std block must not be empty"
    )

    for cmd in ("blood map --sig", "blood show --docs", "blood guide", "bootstrap_blood.py"):
        assert cmd in text, f"SKILL.md missing required command/tool reference: {cmd!r}"

    _assert_all_ten_hazard_guards(text, "skills/blood/SKILL.md")


def test_blood_license_mit_contains_notice_and_copyright() -> None:
    text = LICENSE_MIT.read_text(encoding="utf-8")
    assert "MIT License" in text, "LICENSE.MIT must contain 'MIT License'"
    assert "Permission is hereby granted, free of charge" in text, (
        "LICENSE.MIT must contain standard MIT permission grant"
    )
    assert "Copyright (c) 2026 Anomaly" in text, (
        "LICENSE.MIT must contain 'Copyright (c) 2026 Anomaly'"
    )


def test_blood_worker_pcp_role_content_and_registration() -> None:
    assert PCP_ROLE_MD.is_file(), f"Missing PCP role file: {PCP_ROLE_MD}"
    role_text = PCP_ROLE_MD.read_text(encoding="utf-8")
    assert role_text.strip(), "pcp/roles/blood_worker.md must not be empty"
    assert len(role_text) <= MAX_ROLE_CHARS, (
        f"pcp/roles/blood_worker.md exceeds {MAX_ROLE_CHARS} chars (got {len(role_text)})"
    )

    for required in ("blood map --sig", "BLOOD_CALLS", "provide { std.sys.MemFs", "std.Tape"):
        assert required in role_text, (
            f"pcp/roles/blood_worker.md missing required directive: {required!r}"
        )
    assert _BLOOD_DOCTOR_BAN_RE.search(role_text), (
        "pcp/roles/blood_worker.md must explicitly forbid running 'blood doctor'"
    )
    _assert_all_ten_hazard_guards(role_text, "pcp/roles/blood_worker.md")

    import importlib.util

    pcp_spec = importlib.util.spec_from_file_location("worktree_pcp_engine", REPO_ROOT / "scripts" / "pcp_engine.py")
    assert pcp_spec and pcp_spec.loader
    pcp_engine = importlib.util.module_from_spec(pcp_spec)
    pcp_spec.loader.exec_module(pcp_engine)

    shared_probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import json, sys; sys.path.insert(0, sys.argv[1]); "
            "from fractalpus.bus_cells._shared import COMPOSABLE_ROLES; "
            "print(json.dumps(sorted(COMPOSABLE_ROLES)))",
            str(REPO_ROOT),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    COMPOSABLE_ROLES = json.loads(shared_probe.stdout)

    assert "blood_worker" in pcp_engine.VALID_ROLES, (
        "scripts/pcp_engine.py VALID_ROLES must include 'blood_worker'"
    )
    assert "blood_worker" in COMPOSABLE_ROLES, (
        "fractalpus/bus_cells/_shared.py COMPOSABLE_ROLES must include 'blood_worker'"
    )

    registry = json.loads(PCP_REGISTRY_JSON.read_text(encoding="utf-8"))
    core_roles = registry.get("core_roles", [])
    assert "blood_worker" in core_roles, (
        "pcp/roles/registry.json core_roles must include 'blood_worker'"
    )


@pytest.mark.parametrize("level", ("l3", "worker"))
def test_blood_worker_pcp_composes_within_budget(level: str) -> None:
    import importlib.util

    pcp_spec = importlib.util.spec_from_file_location("worktree_pcp_engine", REPO_ROOT / "scripts" / "pcp_engine.py")
    assert pcp_spec and pcp_spec.loader
    pcp_engine = importlib.util.module_from_spec(pcp_spec)
    pcp_spec.loader.exec_module(pcp_engine)

    rendered = pcp_engine.render_pcp(
        card={
            "level": level,
            "role": "blood_worker",
            "slot": f"blood-1e-{level}",
            "workspace_root": str(REPO_ROOT),
        },
        plugin_root=REPO_ROOT,
        workspace_root=REPO_ROOT,
        checkpoint_count=1,
    )
    assert rendered["role"] == "blood_worker"
    assert rendered["chars"] <= MAX_PCP_CHARS, (
        f"Composed PCP for level={level} exceeded {MAX_PCP_CHARS} chars (got {rendered['chars']})"
    )
    assert not rendered["truncated"], (
        f"Composed PCP for level={level} must not truncate core layers"
    )
    loaded = set(rendered["layers_loaded"])
    assert "plugin:pcp/base.md" in loaded
    assert f"plugin:pcp/levels/{level}.md" in loaded
    assert "plugin:pcp/roles/blood_worker.md" in loaded
    assert "blood map --sig" in rendered["text"]
    assert "BLOOD_CALLS" in rendered["text"]


def test_public_hygiene_strict_json_passes() -> None:
    import importlib.util

    hygiene_path = REPO_ROOT / "scripts" / "check_public_hygiene.py"
    spec = importlib.util.spec_from_file_location("worktree_check_public_hygiene", hygiene_path)
    assert spec and spec.loader
    check_public_hygiene = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(check_public_hygiene)

    for rel_path in ("skills/blood/SKILL.md", "pcp/roles/blood_worker.md"):
        file_path = REPO_ROOT / rel_path
        assert file_path.is_file(), f"Missing file for hygiene scan: {file_path}"
        findings = check_public_hygiene.scan_file_text(
            rel_path,
            file_path.read_text(encoding="utf-8"),
        )
        assert findings == [], f"Expected 0 hygiene findings for {rel_path}, got: {findings}"


def test_sync_living_docs_check_and_readme_line_budget(tmp_path: Path) -> None:
    import os
    import tarfile

    isolated_ops = tmp_path / ".ops"
    isolated_shifts = isolated_ops / "shifts"
    isolated_shifts.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["HOME"] = str(tmp_path)
    env["USERPROFILE"] = str(tmp_path)
    env["FRACTALPUS_OPS_DIR"] = str(isolated_ops)
    env["FRACTALPUS_OPS_RUNTIME_DIR"] = str(isolated_ops)
    env["FRACTALPUS_SHIFTS_DIR"] = str(isolated_shifts)

    # Create an isolated clean repo copy from HEAD (no `.git` file that could point
    # back to the primary repo's `.ops/smartscripts/`).
    clean_repo = tmp_path / "clean_repo"
    clean_repo.mkdir(parents=True, exist_ok=True)
    archive_tar = tmp_path / "head.tar"
    subprocess.run(
        ["git", "archive", "--format=tar", "-o", str(archive_tar), "HEAD"],
        cwd=str(REPO_ROOT),
        check=True,
        capture_output=True,
    )
    with tarfile.open(archive_tar, "r") as tf:
        tf.extractall(clean_repo)

    sync_script = clean_repo / "scripts" / "sync_living_docs.py"
    write_proc = subprocess.run(
        [sys.executable, "-B", str(sync_script), "--write", "--json"],
        cwd=str(clean_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert write_proc.returncode == 0, (
        f"sync_living_docs.py --write failed (rc={write_proc.returncode}):\n"
        f"stdout:\n{write_proc.stdout}\nstderr:\n{write_proc.stderr}"
    )

    check_proc = subprocess.run(
        [sys.executable, "-B", str(sync_script), "--check", "--json"],
        cwd=str(clean_repo),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_proc.returncode == 0, (
        f"sync_living_docs.py --check failed (rc={check_proc.returncode}):\n"
        f"stdout:\n{check_proc.stdout}\nstderr:\n{check_proc.stderr}"
    )
    payload = json.loads(check_proc.stdout)
    assert payload.get("exit_code") == 0, f"Expected exit_code=0, got: {payload}"
    assert payload.get("mismatches") == [], f"Expected mismatches=[], got: {payload}"

    llms_text = (clean_repo / "llms.txt").read_text(encoding="utf-8")
    assert "smartscripts_count=0" in llms_text, (
        "clean_repo llms.txt must record smartscripts_count=0 for clean archive / CI parity"
    )
    readme_lines = README_MD.read_text(encoding="utf-8").splitlines()
    assert len(readme_lines) <= MAX_README_LINES, (
        f"README.md exceeds {MAX_README_LINES} lines (got {len(readme_lines)})"
    )
