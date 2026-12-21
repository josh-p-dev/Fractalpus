from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import re

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "cul_web_rag.py"
_TEST_PATH = Path(__file__).resolve()


def _load_cul_web_rag():
    spec = importlib.util.spec_from_file_location("cul_web_rag", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_cul_web_rag = _load_cul_web_rag()


def test_no_sys_path_mutations() -> None:
    prefix = "sys" + ".path"
    forbidden = (f"{prefix}.insert", f"{prefix}.append", f"{prefix}.extend", f"{prefix}[")
    for path in (_SCRIPT_PATH, _TEST_PATH):
        source = path.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in source, f"Found forbidden {needle!r} in {path}"


def test_run_web_rag_mock_default() -> None:
    urls = ["https://example.com/bench", "https://example.com/risk"]
    result = _cul_web_rag.run_web_rag(query="cdp benchmark", urls=urls)

    assert result["tool"] == "cul_web_rag"
    assert result["honesty_label"] == "unit_verified"
    assert result["scout_mode"] == "mock"
    assert result["jev_mode"] == "fallback"
    assert result["raw_chars"] >= result["capsule_chars"]
    assert 0.0 <= result["reduction_pct"] <= 100.0

    md = result["markdown"]
    assert "->" in md
    assert re.search(r"\[[^\]]+\]\(https://example\.com/[^)]+\)", md)
    assert any(f"`{item['category']}`" in md for item in result["evidence"])


def test_cli_markdown_and_json(capsys) -> None:
    md_rc = _cul_web_rag.main(
        [
            "--query",
            "cdp benchmark",
            "--urls",
            "https://example.com/bench",
            "https://example.com/risk",
        ]
    )
    assert md_rc == 0
    md_out = capsys.readouterr().out
    assert "# Evidence Capsule: cdp benchmark" in md_out
    assert "->" in md_out

    json_rc = _cul_web_rag.main(
        [
            "--query",
            "cdp benchmark",
            "--urls",
            "https://example.com/bench",
            "https://example.com/risk",
            "--json",
        ]
    )
    assert json_rc == 0
    json_out = capsys.readouterr().out
    payload = json.loads(json_out)
    assert payload["tool"] == "cul_web_rag"
    assert payload["honesty_label"] == "unit_verified"
    assert payload["scout_mode"] == "mock"
    assert payload["jev_mode"] == "fallback"


def test_render_markdown_empty_evidence() -> None:
    md = _cul_web_rag.render_markdown_capsule(
        {
            "query": "empty check",
            "honesty_label": "unit_verified",
            "scout_mode": "mock",
            "jev_mode": "fallback",
            "raw_chars": 0,
            "capsule_chars": 0,
            "reduction_pct": 0.0,
            "kept_count": 0,
            "total_capsules": 0,
            "evidence": [],
        }
    )
    assert "No evidence matched" in md
