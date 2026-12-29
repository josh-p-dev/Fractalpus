"""Behavioral tests for SmartScripts Pack (6): quality/*."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.library import quality_packs

REPO_ROOT = Path(__file__).resolve().parents[1]
PACKS_DIR = REPO_ROOT / "smartscripts" / "packs" / "quality"

REQUIRED_RESULT_KEYS = {
    "ok",
    "pack_id",
    "category",
    "cost_tier",
    "repo_root",
    "summary",
    "findings",
    "metrics",
    "markdown",
    "elapsed_ms",
}


def _assert_result_envelope(result: dict[str, Any], expected_pack_id: str) -> None:
    assert REQUIRED_RESULT_KEYS.issubset(result.keys())
    assert result["pack_id"] == expected_pack_id
    assert result["category"] == "quality"
    assert result["cost_tier"] == "s0_deterministic"
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0
    assert isinstance(result["markdown"], str) and expected_pack_id in result["markdown"]


def test_manifests_valid_and_entrypoints_resolve() -> None:
    expected_ids = sorted(quality_packs.PACK_HANDLERS.keys())
    assert len(expected_ids) == 6

    for pack_id in expected_ids:
        manifest_path = PACKS_DIR / f"{pack_id}.smartscript.json"
        assert manifest_path.is_file(), f"Missing manifest {manifest_path}"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert data["id"] == pack_id
        assert data["schema_version"] == "smartscript.v2"
        assert data["category"] == "quality"
        assert data["cost_tier"] == "s0_deterministic"
        assert isinstance(data["description"], str) and data["description"].strip()
        assert isinstance(data["tags"], list) and len(data["tags"]) >= 3
        assert isinstance(data["input_schema"], dict)
        assert isinstance(data["stages"], list) and len(data["stages"]) >= 3

        module_name, fn_name = data["entrypoint"].split(":", 1)
        mod = importlib.import_module(module_name)
        resolved = getattr(mod, fn_name)
        assert resolved is quality_packs.PACK_HANDLERS[pack_id]


def test_secret_airlock_detects_violations_and_passes_clean(tmp_path: Path) -> None:
    clean_file = tmp_path / "clean.py"
    clean_file.write_text('VALUE = "hello-world"\n', encoding="utf-8")

    clean_res = quality_packs.run_quality_secret_airlock(tmp_path)
    _assert_result_envelope(clean_res, "quality-secret-airlock")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    # Construct synthetic secret-like patterns via concatenation so test source stays clean.
    fake_api = "sk" + "-or-v1-" + "AbCdEfGhIjKlMnOpQrStUvWxYz012345"
    fake_home = "C:" + "\\" + "Users" + "\\" + "alice\\Documents\\notes.txt"
    fake_high_ent = "aB9xK2mQ7pL4vR8wZ1nC6tY3hJ5fD0sE"
    dirty_file = tmp_path / "leaky.py"
    dirty_file.write_text(
        f'KEY = "{fake_api}"\n'
        f'HOME_PATH = r"{fake_home}"\n'
        f'service_secret = "{fake_high_ent}"\n',
        encoding="utf-8",
    )

    dirty_res = quality_packs.run_quality_secret_airlock(tmp_path)
    _assert_result_envelope(dirty_res, "quality-secret-airlock")
    assert dirty_res["ok"] is False
    rules = {f["rule"] for f in dirty_res["findings"]}
    assert "api_key_openai_or_openrouter" in rules
    assert "leaked_windows_home_path" in rules
    assert "high_entropy_secret_assignment" in rules
    lines = {f["line"] for f in dirty_res["findings"]}
    assert {1, 2, 3}.issubset(lines)


def test_slop_audit_detects_slop_and_passes_clean(tmp_path: Path) -> None:
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Project\n\nThis tool validates local configuration files.\n",
        encoding="utf-8",
    )
    clean_res = quality_packs.run_quality_slop_audit(tmp_path)
    _assert_result_envelope(clean_res, "quality-slop-audit")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    readme.write_text(
        "#MalformedHeading\n"
        "Great question! Let us dive in.\n"
        "This isn't just a tool, it's a revolution.\n"
        "We leverage holistic synergy to unlock seamless paradigm shifts.\n"
        "Broken [link]() here.\n"
        "```python\n"
        "print('unclosed')\n",
        encoding="utf-8",
    )
    dirty_res = quality_packs.run_quality_slop_audit(tmp_path)
    _assert_result_envelope(dirty_res, "quality-slop-audit")
    assert dirty_res["ok"] is False
    rules = {f["rule"] for f in dirty_res["findings"]}
    assert "malformed_heading" in rules
    assert "sycophant_opener" in rules
    assert "contrast_crutch" in rules
    assert "jargon_overload" in rules
    assert "malformed_link" in rules
    assert "unclosed_code_fence" in rules


def test_test_theater_scan_detects_hollow_tests_and_passes_real(tmp_path: Path) -> None:
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    good_test = tests_dir / "test_real.py"
    good_test.write_text(
        "def test_addition():\n    assert 2 + 2 == 4\n",
        encoding="utf-8",
    )

    clean_res = quality_packs.run_quality_test_theater_scan(tmp_path)
    _assert_result_envelope(clean_res, "quality-test-theater-scan")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    bad_test = tests_dir / "test_theater.py"
    bad_test.write_text(
        "def test_pass_only():\n"
        "    pass\n\n"
        "def test_const_assert():\n"
        "    assert True\n\n"
        "def test_no_assert():\n"
        "    x = 1 + 1\n\n"
        "def test_mock_only(m):\n"
        "    m.run()\n"
        "    m.run.assert_called_once()\n",
        encoding="utf-8",
    )

    dirty_res = quality_packs.run_quality_test_theater_scan(tmp_path)
    _assert_result_envelope(dirty_res, "quality-test-theater-scan")
    assert dirty_res["ok"] is False
    rules = {f["rule"] for f in dirty_res["findings"]}
    assert "hollow_test_body" in rules
    assert "constant_truthy_assert" in rules
    assert "zero_assertions" in rules
    assert "mock_only_assertions" in rules


def test_windows_headless_check_detects_missing_flags_and_passes_compliant(tmp_path: Path) -> None:
    good_py = tmp_path / "good.py"
    good_py.write_text(
        "import subprocess\n"
        "from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs\n"
        "subprocess.run(['git', 'status'], **windows_silent_subprocess_kwargs())\n",
        encoding="utf-8",
    )
    clean_res = quality_packs.run_quality_windows_headless_check(tmp_path)
    _assert_result_envelope(clean_res, "quality-windows-headless-check")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    bad_py = tmp_path / "bad.py"
    bad_py.write_text(
        "import subprocess\n"
        "subprocess.run(['git', 'status'])\n"
        "subprocess.Popen(['echo', 'hi'])\n",
        encoding="utf-8",
    )
    dirty_res = quality_packs.run_quality_windows_headless_check(tmp_path)
    _assert_result_envelope(dirty_res, "quality-windows-headless-check")
    assert dirty_res["ok"] is False
    assert len(dirty_res["findings"]) == 2
    assert {f["line"] for f in dirty_res["findings"]} == {2, 3}


def test_doc_link_verify_detects_broken_links_and_passes_valid(tmp_path: Path) -> None:
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "guide.md").write_text("# Guide\n", encoding="utf-8")
    (docs_dir / "diagram.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    readme = tmp_path / "README.md"
    readme.write_text(
        "# Home\n"
        "See [Guide](docs/guide.md#intro) and [External](https://example.com).\n"
        '<img src="docs/diagram.png" />\n'
        "```md\n[Ignored](docs/does-not-exist.md)\n```\n",
        encoding="utf-8",
    )

    clean_res = quality_packs.run_quality_doc_link_verify(tmp_path)
    _assert_result_envelope(clean_res, "quality-doc-link-verify")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    readme.write_text(
        "# Home\n"
        "Broken [Missing](docs/missing.md) and "
        '<img src="docs/missing.png" />\n',
        encoding="utf-8",
    )
    dirty_res = quality_packs.run_quality_doc_link_verify(tmp_path)
    _assert_result_envelope(dirty_res, "quality-doc-link-verify")
    assert dirty_res["ok"] is False
    targets = {f["target"] for f in dirty_res["findings"]}
    assert targets == {"docs/missing.md", "docs/missing.png"}


def test_godfile_radar_ranks_and_proposes_splits(tmp_path: Path) -> None:
    small_py = tmp_path / "small.py"
    small_py.write_text("def helper():\n    return 1\n", encoding="utf-8")
    clean_res = quality_packs.run_quality_godfile_radar(tmp_path, threshold_loc=50)
    _assert_result_envelope(clean_res, "quality-godfile-radar")
    assert clean_res["ok"] is True
    assert clean_res["findings"] == []

    big_lines = [
        "def auth_login():\n    return 1\n",
        "def auth_logout():\n    return 2\n",
        "def billing_charge():\n    return 3\n",
        "def billing_refund():\n    return 4\n",
    ] + [f"# padding line {i}\n" for i in range(60)]
    big_py = tmp_path / "monolith.py"
    big_py.write_text("".join(big_lines), encoding="utf-8")

    dirty_res = quality_packs.run_quality_godfile_radar(tmp_path, threshold_loc=50)
    _assert_result_envelope(dirty_res, "quality-godfile-radar")
    assert dirty_res["ok"] is False
    assert len(dirty_res["findings"]) == 1
    finding = dirty_res["findings"][0]
    assert finding["file"] == "monolith.py"
    assert finding["top_level_symbols"] == 4
    clusters = {s["cluster"] for s in finding["proposed_splits"]}
    assert {"auth", "billing"}.issubset(clusters)


def test_cli_main_list_and_pack_json(tmp_path: Path, capsys: Any) -> None:
    rc_list = quality_packs.main(["--list", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed["packs"]) == 6

    (tmp_path / "clean.py").write_text("x = 1\n", encoding="utf-8")
    rc_run = quality_packs.main(
        ["--pack", "quality-windows-headless-check", "--repo-root", str(tmp_path), "--json"]
    )
    assert rc_run == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["pack_id"] == "quality-windows-headless-check"


def test_quality_packs_passes_self_checks() -> None:
    module_rel = "fractalpus/smartscripts/library/quality_packs.py"
    headless_res = quality_packs.run_quality_windows_headless_check(
        REPO_ROOT, targets=[module_rel]
    )
    assert headless_res["ok"] is True
    assert headless_res["findings"] == []

    secret_res = quality_packs.run_quality_secret_airlock(REPO_ROOT, targets=[module_rel])
    assert secret_res["ok"] is True
    assert secret_res["findings"] == []

    test_rel = "tests/test_smartscripts_quality_packs.py"
    theater_res = quality_packs.run_quality_test_theater_scan(REPO_ROOT, targets=[test_rel])
    assert theater_res["ok"] is True
    assert theater_res["findings"] == []
