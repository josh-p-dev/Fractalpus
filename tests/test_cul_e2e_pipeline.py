"""End-to-end CLI pipeline tests: cul_research_scout -> cul_jev_parser -> cul_web_rag."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
_SCOUT_PATH = _SCRIPTS_DIR / "cul_research_scout.py"
_JEV_PATH = _SCRIPTS_DIR / "cul_jev_parser.py"
_WEB_RAG_PATH = _SCRIPTS_DIR / "cul_web_rag.py"
_TEST_PATH = Path(__file__).resolve()


def _load_cul_web_rag():
    spec = importlib.util.spec_from_file_location("cul_web_rag_e2e", _WEB_RAG_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _env_without_jev_key() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("JEV_API_KEY", None)
    return env


def test_no_sys_path_mutations() -> None:
    prefix = "sys" + ".path"
    forbidden = (f"{prefix}.insert", f"{prefix}.append", f"{prefix}.extend", f"{prefix}[")
    for path in (_SCOUT_PATH, _JEV_PATH, _WEB_RAG_PATH, _TEST_PATH):
        source = path.read_text(encoding="utf-8")
        for needle in forbidden:
            assert needle not in source, f"Found forbidden {needle!r} in {path}"


def test_cli_pipe_scout_to_jev_parser() -> None:
    urls = ["https://example.com/bench", "https://example.com/docs"]
    scout_proc = subprocess.run(
        [sys.executable, str(_SCOUT_PATH), "--mode", "mock", "--urls", *urls],
        capture_output=True,
        text=True,
        env=_env_without_jev_key(),
        check=False,
    )
    assert scout_proc.returncode == 0, scout_proc.stderr
    scout_payload = json.loads(scout_proc.stdout)
    assert scout_payload["tool"] == "cul_research_scout"
    assert scout_payload["urls_requested"] == 2

    jev_proc = subprocess.run(
        [sys.executable, str(_JEV_PATH), "--query", "example bench", "--input", "-"],
        input=scout_proc.stdout,
        capture_output=True,
        text=True,
        env=_env_without_jev_key(),
        check=False,
    )
    assert jev_proc.returncode == 0, jev_proc.stderr
    jev_payload = json.loads(jev_proc.stdout)
    assert jev_payload["query"] == "example bench"
    assert jev_payload["jev_mode"] == "fallback"
    assert jev_payload["total_capsules"] == 2
    assert jev_payload["kept_count"] >= 1
    assert isinstance(jev_payload["evidence"], list)


def test_cli_web_rag_matches_piped_pipeline() -> None:
    urls = ["https://example.com/bench", "https://example.com/docs"]
    query = "example bench"
    env = _env_without_jev_key()

    scout_proc = subprocess.run(
        [sys.executable, str(_SCOUT_PATH), "--mode", "mock", "--urls", *urls],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert scout_proc.returncode == 0, scout_proc.stderr

    jev_proc = subprocess.run(
        [sys.executable, str(_JEV_PATH), "--query", query, "--input", "-"],
        input=scout_proc.stdout,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert jev_proc.returncode == 0, jev_proc.stderr
    piped = json.loads(jev_proc.stdout)

    rag_proc = subprocess.run(
        [
            sys.executable,
            str(_WEB_RAG_PATH),
            "--query",
            query,
            "--urls",
            *urls,
            "--scout-mode",
            "mock",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert rag_proc.returncode == 0, rag_proc.stderr
    rag = json.loads(rag_proc.stdout)

    assert rag["tool"] == "cul_web_rag"
    assert rag["honesty_label"] == "unit_verified"
    assert rag["scout_mode"] == "mock"
    assert rag["total_capsules"] == piped["total_capsules"]
    assert rag["kept_count"] == piped["kept_count"]
    assert rag["filtered_count"] == piped["filtered_count"]
    assert rag["jev_mode"] == piped["jev_mode"]
    assert [(e["url"], e["category"]) for e in rag["evidence"]] == [
        (e["url"], e["category"]) for e in piped["evidence"]
    ]


def test_cli_web_rag_urls_file_and_out(tmp_path: Path) -> None:
    urls_file = tmp_path / "urls.json"
    urls_file.write_text(
        json.dumps({"urls": ["https://example.com/bench", "https://example.com/docs"]}),
        encoding="utf-8",
    )
    out_md = tmp_path / "evidence.md"

    proc = subprocess.run(
        [
            sys.executable,
            str(_WEB_RAG_PATH),
            "--query",
            "example bench",
            "--urls-file",
            str(urls_file),
            "--scout-mode",
            "mock",
            "--format",
            "markdown",
            "--out",
            str(out_md),
        ],
        capture_output=True,
        text=True,
        env=_env_without_jev_key(),
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert out_md.is_file()
    written = out_md.read_text(encoding="utf-8")
    assert "# Evidence Capsule: example bench" in written
    assert "honesty_label" in written


def test_jev_api_key_live_parity_unset() -> None:
    urls = ["https://example.com/bench"]
    query = "example bench"
    env = _env_without_jev_key()
    env.pop("JEV_API_KEY_FILE", None)

    scout_proc = subprocess.run(
        [sys.executable, str(_SCOUT_PATH), "--mode", "mock", "--urls", *urls],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert scout_proc.returncode == 0, scout_proc.stderr

    # NC-P4-01: --live / --jev-live must fail closed (non-zero exit) when no API key resolves.
    # Mask host winreg lookup in the child process so the test is deterministic on machines with
    # a key persisted in the Windows user registry.
    _run_no_key_cli = (
        "import importlib.util, os, sys; "
        "os.environ.pop('JEV_API_KEY', None); "
        "os.environ.pop('JEV_API_KEY_FILE', None); "
        "path = sys.argv[1]; argv = sys.argv[2:]; "
        "spec = importlib.util.spec_from_file_location('target_cli', path); "
        "mod = importlib.util.module_from_spec(spec); "
        "spec.loader.exec_module(mod); "
        "from scripts import jev_adapter as ja; "
        "ja._read_winreg_key = lambda *_a, **_kw: None; "
        "ja._read_local_config_key = lambda *_a, **_kw: None; "
        "raise SystemExit(mod.main(argv))"
    )

    jev_proc = subprocess.run(
        [sys.executable, "-c", _run_no_key_cli, str(_JEV_PATH), "--query", query, "--input", "-", "--live"],
        input=scout_proc.stdout,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert jev_proc.returncode != 0, jev_proc.stdout + jev_proc.stderr
    jev_payload = json.loads(jev_proc.stdout)
    assert jev_payload.get("jev_mode") == "error"
    assert jev_payload.get("status") == "error"

    rag_proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _run_no_key_cli,
            str(_WEB_RAG_PATH),
            "--query",
            query,
            "--urls",
            *urls,
            "--scout-mode",
            "mock",
            "--jev-live",
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert rag_proc.returncode != 0, rag_proc.stdout + rag_proc.stderr
    rag_payload = json.loads(rag_proc.stdout)
    assert rag_payload.get("jev_mode") == "error"
    assert rag_payload.get("status") == "error"


def test_web_rag_jev_live_mocked_fn() -> None:
    cul_web_rag = _load_cul_web_rag()

    def fake_jev(_payload: dict, _questions: list[dict]) -> dict:
        return {
            "answers": {
                "category": {"choice": "benchmark"},
                "relevance_score": {"score": 0.92},
            }
        }

    result = cul_web_rag.run_web_rag(
        query="latency benchmark",
        urls=["https://example.com/bench"],
        scout_mode="mock",
        jev_live=True,
        jev_fn=fake_jev,
    )
    assert result["jev_mode"] == "live"
    assert result["kept_count"] == 1
    assert result["evidence"][0]["category"] == "benchmark"
