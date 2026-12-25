"""Focused behavioral tests for exorcist council manifest emission and dogfood fixes."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus import exorcist, org_bus

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.exorcist", *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


def test_council_manifest_emission_and_schema_validation(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    _write(repo / "CLAUDE.md", "# Rules\n- Never commit secrets.\n")
    _write(repo / "README.md", "# Sample\nA sample project.\n")
    _write(repo / "src" / "app.py", "def run() -> int:\n    return 1\n")

    manifest_out = tmp_path / "out" / "council_manifest.json"
    evidence_out = tmp_path / "out" / "evidence.json"

    proc = _run_cli(
        "--repo",
        str(repo),
        "--harvest",
        "--council-manifest-out",
        str(manifest_out),
        "--parent-cid",
        "cid-parent-123",
        "--council-level",
        "L2",
        "--json-out",
        str(evidence_out),
    )
    assert proc.returncode == 0, proc.stderr
    assert manifest_out.is_file()
    assert evidence_out.is_file()

    manifest = json.loads(manifest_out.read_text(encoding="utf-8"))
    schema_err = org_bus._validate_launch_manifest_schema(manifest)
    assert schema_err is None, f"Manifest failed org_bus schema validation: {schema_err}"

    assert manifest["parent_conversation_id"] == "cid-parent-123"
    assert manifest["no_gh_issue"] is True
    assert manifest["auto_role_layer"] is True
    assert set(manifest.keys()) <= set(org_bus._LAUNCH_MANIFEST_ALLOWED_KEYS)

    convs = manifest["conversations"]
    assert len(convs) == 4
    by_slot = {c["slot"]: c for c in convs}
    expected_slots = {
        "rule_archaeologist",
        "vision_detective",
        "theater_surgeon",
        "dual_blade_skeptic",
    }
    assert expected_slots.issubset(by_slot)
    assert by_slot["rule_archaeologist"]["role"] == "researcher"
    assert by_slot["vision_detective"]["role"] == "researcher"
    assert by_slot["theater_surgeon"]["role"] == "researcher"
    assert by_slot["dual_blade_skeptic"]["role"] == "skeptic"

    default_briefs_dir = manifest_out.parent / "briefs"
    for slot, entry in by_slot.items():
        assert entry["level"] == "L2"
        assert entry["auto_role_layer"] is True
        assert entry["no_gh_issue"] is True
        assert entry["parent_conversation_id"] == "cid-parent-123"
        assert entry["title"]
        brief_path = Path(entry["brief_file"])
        assert brief_path.parent == default_briefs_dir.resolve()
        assert brief_path.name == f"{slot}.md"
        assert brief_path.is_file()
        brief_text = brief_path.read_text(encoding="utf-8")
        assert "SemanticJudgment" in brief_text
        assert "deliverable.md" in brief_text
        assert "DONE.json" in brief_text
        assert str(evidence_out.resolve()) in brief_text

    payload = json.loads(evidence_out.read_text(encoding="utf-8"))
    assert "council_manifest" in payload
    assert payload["council_manifest"]["conversation_count"] == 4
    assert "council_manifest" in payload["exorcism_receipt"]

    # Also verify --no-council-no-gh-issue and custom --council-briefs-dir
    custom_manifest = tmp_path / "out2" / "manifest.json"
    custom_briefs = tmp_path / "custom_briefs"
    proc2 = _run_cli(
        "--repo",
        str(repo),
        "--harvest",
        "--council-manifest-out",
        str(custom_manifest),
        "--council-briefs-dir",
        str(custom_briefs),
        "--no-council-no-gh-issue",
    )
    assert proc2.returncode == 0, proc2.stderr
    m2 = json.loads(custom_manifest.read_text(encoding="utf-8"))
    assert org_bus._validate_launch_manifest_schema(m2) is None
    assert m2["no_gh_issue"] is False
    for entry in m2["conversations"]:
        assert "no_gh_issue" not in entry
        assert Path(entry["brief_file"]).parent == custom_briefs.resolve()


def test_dogfood_fix_a_exempts_protocol_abstractmethod_overload_from_empty_bodies(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "proto_repo"
    _write(
        repo / "pkg" / "contracts.py",
        "from abc import ABC, abstractmethod\n"
        "import typing\n"
        "from typing import Protocol, overload\n\n"
        "class Runner(Protocol):\n"
        "    def run(self, x: int) -> int:\n"
        "        ...\n\n"
        "    def describe(self) -> str:\n"
        '        """Return description."""\n\n'
        "class BaseWorker(ABC):\n"
        "    @abstractmethod\n"
        "    def execute(self) -> None:\n"
        "        ...\n\n"
        "@overload\n"
        "def parse(raw: str) -> int:\n"
        "    ...\n\n"
        "@typing.overload\n"
        "def parse(raw: bytes) -> int:\n"
        "    ...\n\n"
        "def parse(raw: str | bytes) -> int:\n"
        "    return int(raw)\n\n"
        "def concrete_empty_pass() -> None:\n"
        "    pass\n\n"
        "def concrete_empty_ellipsis() -> None:\n"
        "    ...\n",
    )

    ev = exorcist.harvest_repo_evidence(repo)
    symbols = {item["symbol"] for item in ev.structural_inventory.empty_bodies}
    assert "concrete_empty_pass" in symbols
    assert "concrete_empty_ellipsis" in symbols
    assert "run" not in symbols
    assert "describe" not in symbols
    assert "execute" not in symbols
    assert "parse" not in symbols


def test_dogfood_fix_b_todo_comments_python_tokenize_comment_only(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "todo_repo"
    _write(
        repo / "pkg" / "scanner.py",
        '"""Module docstring mentioning TODO: not a comment."""\n'
        'PATTERN = r"\\b(TODO|FIXME|HACK|XXX)\\b"\n'
        'MSG = "FIXME: string literal should be ignored"\n\n'
        "# TODO: real python comment\n"
        "def work() -> int:\n"
        "    return 42  # FIXME: inline comment\n",
    )
    _write(
        repo / "pkg" / "broken_tokens.py",
        "# HACK: before unterminated string\n"
        'UNTERMINATED = "never closes\n',
    )
    _write(
        repo / "README.md",
        "# Docs\nTODO: markdown docs should not be scanned as code TODOs.\n",
    )
    _write(
        repo / "notes.txt",
        "FIXME: plain text file should not be scanned.\n",
    )

    ev = exorcist.harvest_repo_evidence(repo)
    todos = ev.git_archaeology.todo_comments
    paths_and_tags = [(t["path"], t["tag"], t["line"]) for t in todos]

    assert ("pkg/scanner.py", "TODO", 5) in paths_and_tags
    assert ("pkg/scanner.py", "FIXME", 7) in paths_and_tags
    assert ("pkg/broken_tokens.py", "HACK", 1) in paths_and_tags
    assert all(t["path"] not in {"README.md", "notes.txt"} for t in todos)
    # String literals / docstrings / regex lines in scanner.py must not match
    scanner_lines = {t["line"] for t in todos if t["path"] == "pkg/scanner.py"}
    assert scanner_lines == {5, 7}


def test_dogfood_fix_c_dynamic_cellular_modules_vs_real_orphans(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "cellular_repo"
    # 1. Dynamic loader package via pkgutil/importlib/glob
    _write(
        repo / "app" / "plugins" / "__init__.py",
        "import importlib\n"
        "from pathlib import Path\n\n"
        "def load_all():\n"
        "    for p in Path(__file__).parent.glob('*.py'):\n"
        "        importlib.import_module(f'app.plugins.{p.stem}')\n",
    )
    _write(repo / "app" / "plugins" / "alpha.py", "VALUE = 1\n")

    # 2. Self-registering decorator module in an ordinary package
    _write(repo / "app" / "handlers" / "__init__.py", "")
    _write(
        repo / "app" / "handlers" / "my_handler.py",
        "def register_bus_command(name):\n"
        "    return lambda fn: fn\n\n"
        "@register_bus_command('ping')\n"
        "def handle_ping():\n"
        "    return 'pong'\n",
    )

    # 3. Standard plugin/cell directory patterns
    _write(repo / "app" / "commands" / "status_cmd.py", "def run():\n    return 0\n")
    _write(repo / "app" / "hooks" / "guards" / "safety.py", "def check():\n    return True\n")

    # 4. Genuinely unwired orphan module in an ordinary package
    _write(repo / "app" / "core" / "__init__.py", "")
    _write(repo / "app" / "core" / "wired.py", "def ok():\n    return True\n")
    _write(repo / "app" / "core" / "main.py", "from app.core.wired import ok\n")
    _write(repo / "app" / "core" / "shelfware_orphan.py", "def dead():\n    return 0\n")

    ev = exorcist.harvest_repo_evidence(repo)
    unreferenced_paths = {m["path"] for m in ev.structural_inventory.unreferenced_modules}

    assert "app/core/shelfware_orphan.py" in unreferenced_paths
    assert "app/plugins/alpha.py" not in unreferenced_paths
    assert "app/handlers/my_handler.py" not in unreferenced_paths
    assert "app/commands/status_cmd.py" not in unreferenced_paths
    assert "app/hooks/guards/safety.py" not in unreferenced_paths


def test_dogfood_fix_d_rule_archaeologist_packet_compact_and_high_snr(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "docs_repo"
    _write(repo / "CLAUDE.md", "# Rules\n- Keep secrets out of git.\n")
    _write(repo / "ARCHITECTURE.md", "# Architecture\n- Modular design.\n")
    _write(repo / "README.md", "# Repo\nOverview.\n")
    # Bulk reference docs under docs/
    bulk_body = "# Bulk Guide\n\n" + "\n".join(
        f"- Reference line {i}: detailed documentation text." for i in range(400)
    )
    _write(repo / "docs" / "large_reference.md", bulk_body)

    ev = exorcist.harvest_repo_evidence(repo)
    ra_packet = next(
        p for p in ev.council_review_packets if p["investigator"] == "rule_archaeologist"
    )

    assert "CLAUDE.md" in ra_packet["instruction_doc_paths"]
    assert "ARCHITECTURE.md" in ra_packet["instruction_doc_paths"]
    assert "README.md" in ra_packet["instruction_doc_paths"]
    assert "docs/large_reference.md" not in ra_packet["instruction_doc_paths"]
    assert all(u["path"] != "docs/large_reference.md" for u in ra_packet["units"])

    assert ra_packet["reference_doc_count"] == 1
    assert len(ra_packet["reference_doc_index"]) == 1
    ref_entry = ra_packet["reference_doc_index"][0]
    assert ref_entry["path"] == "docs/large_reference.md"
    assert ref_entry["line_count"] > 300
    assert ref_entry["byte_size"] > 10_000
    assert "Bulk Guide" in ref_entry["top_headings"]

    # Evidence packet itself should not duplicate bulk docs/*.md content/units
    ref_doc_fact = next(d for d in ev.instruction_docs if d.path == "docs/large_reference.md")
    assert ref_doc_fact.doc_kind == "reference_doc"
    assert ref_doc_fact.content == ""
    assert ref_doc_fact.units == ()
