"""Behavioral tests ensuring volatile exact .py module-count drift does not fail `--check`.

Issue #4463: Under `#unlimited` parallel swarm merges, unrelated PRs adding new
`.py` modules under `fractalpus/` or `scripts/` must NOT break `sync_living_docs --check`
on exact module-count cement pins, while real version, CLI command, and marker drift
still fails closed.
"""

from __future__ import annotations

from pathlib import Path

from fractalpus.docs_sync.s0_facts import (
    _GENERATORS,
    check_s0_doc_content,
    collect_canonical_facts,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_adding_unrelated_py_module_does_not_fail_autogen_check() -> None:
    """Volatile `.py` module/script count drift in autogen blocks is non-blocking advisory."""
    facts = collect_canonical_facts(REPO_ROOT)
    doc_spec = {
        "path": "README.md",
        "autogen_blocks": [
            {
                "id": "architecture_runtime_snapshot",
                "start_marker": "<!-- FRACTALPUS:AUTOGEN:ARCH:START -->",
                "end_marker": "<!-- FRACTALPUS:AUTOGEN:ARCH:END -->",
                "generator": "architecture_runtime_snapshot",
                "required": True,
            }
        ],
    }

    # Render block with current facts, then simulate +4 new fractalpus/*.py and +1 scripts/*.py
    gen_fn = _GENERATORS["architecture_runtime_snapshot"]
    old_block = gen_fn(facts).strip("\n")
    doc_text = (
        "# README\n\n"
        "<!-- FRACTALPUS:AUTOGEN:ARCH:START -->\n"
        f"{old_block}\n"
        "<!-- FRACTALPUS:AUTOGEN:ARCH:END -->\n"
    )

    bumped_facts = dict(facts)
    bumped_facts["fractalpus_py_modules_count"] = int(facts["fractalpus_py_modules_count"]) + 4
    bumped_facts["script_count"] = int(facts["script_count"]) + 1

    matches, mismatches = check_s0_doc_content(doc_text, doc_spec, bumped_facts)
    assert mismatches == [], f"Volatile .py module count drift should not fail --check: {mismatches}"
    assert any(m["label"] == "autogen.architecture_runtime_snapshot.volatile_count_advisory" for m in matches)


def test_adding_unrelated_script_does_not_fail_llms_live_scripts_check() -> None:
    """Volatile `scripts/*.py` count drift in `llms.txt` is non-blocking advisory."""
    facts = collect_canonical_facts(REPO_ROOT)
    doc_spec = {"path": "llms.txt"}
    old_count = int(facts["script_count"])
    doc_text = f"- **Live Scripts (`{old_count}` `scripts/*.py` modules):**\n"

    bumped_facts = dict(facts)
    bumped_facts["script_count"] = old_count + 3

    matches, mismatches = check_s0_doc_content(doc_text, doc_spec, bumped_facts)
    assert mismatches == [], f"Volatile script count drift in llms.txt should not fail: {mismatches}"
    assert any(m["label"] == "llms.live_scripts_count.advisory" for m in matches)


def test_real_version_cli_and_marker_drift_still_fail_closed() -> None:
    """Real version parity, CLI command count parity, and missing markers still fail closed."""
    facts = collect_canonical_facts(REPO_ROOT)

    # 1. Real CLI count drift in llms.txt MUST fail closed
    cli_doc_spec = {"path": "llms.txt"}
    stale_cli_text = f"## {int(facts['cli_count']) - 2} Top-Level CLI Commands (scripts/fractalpus_cli.py)\n"
    _, cli_mismatches = check_s0_doc_content(stale_cli_text, cli_doc_spec, facts)
    assert any(m["label"] == "llms.top_level_cli_heading" for m in cli_mismatches)

    # 2. Real version drift in header MUST fail closed
    ver_doc_spec = {
        "path": "README.md",
        "expected_version_header": {
            "pattern": r"^> Version: v(?P<version>\d+\.\d+\.\d+)$",
            "template": "> Version: v{version}",
        },
    }
    _, ver_mismatches = check_s0_doc_content("> Version: v0.0.1\n", ver_doc_spec, facts)
    assert any(m["label"] == "expected_version_header" for m in ver_mismatches)

    # 3. Missing autogen end marker MUST fail closed
    marker_doc_spec = {
        "path": "README.md",
        "autogen_blocks": [
            {
                "id": "architecture_runtime_snapshot",
                "start_marker": "<!-- FRACTALPUS:AUTOGEN:ARCH:START -->",
                "end_marker": "<!-- FRACTALPUS:AUTOGEN:ARCH:END -->",
                "generator": "architecture_runtime_snapshot",
                "required": True,
            }
        ],
    }
    _, marker_mismatches = check_s0_doc_content(
        "<!-- FRACTALPUS:AUTOGEN:ARCH:START -->\nno end marker\n",
        marker_doc_spec,
        facts,
    )
    assert any(m["label"] == "autogen.architecture_runtime_snapshot.missing_end_marker" for m in marker_mismatches)
