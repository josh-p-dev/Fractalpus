"""Focused unit and CLI tests for scripts/graveyard_recall.py."""
from __future__ import annotations

import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

SCRIPT_PATH = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "graveyard_graph.py"

_SPEC = importlib.util.spec_from_file_location("graveyard_graph", SCRIPT_PATH)
assert _SPEC is not None and _SPEC.loader is not None
gr = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = gr
_SPEC.loader.exec_module(gr)


def _write_jsonl(path: pathlib.Path, records: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for rec in records:
        if isinstance(rec, str):
            lines.append(rec)
        else:
            lines.append(json.dumps(rec))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _run_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from scripts.graveyard_graph import recall_main; raise SystemExit(recall_main(sys.argv[1:]))",
            *args,
        ],
        cwd=str(SCRIPT_PATH.parent.parent),
        capture_output=True,
        text=True,
        check=False,
    )


def test_missing_and_empty_sources_graceful(tmp_path: pathlib.Path) -> None:
    missing_gy = tmp_path / ".ops" / "graveyard.jsonl"
    missing_scar = tmp_path / "missing_scars.jsonl"

    result = gr.query_graveyard_recall(
        tmp_path,
        graveyard_path=missing_gy,
        scar_paths=[missing_scar],
    )
    assert result["verified_dead_ends"] == []
    assert result["stale_entries"] == []
    assert result["astra_scars"] == []
    assert any("missing graveyard file" in w for w in result["warnings"])
    assert any("missing scar pack" in w for w in result["warnings"])

    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--scar-pack",
            str(missing_scar),
        ]
    )
    assert proc.returncode == 0
    root = ET.fromstring(proc.stdout.strip())
    assert root.tag == "graveyard_recall"
    assert root.attrib["total_matched"] == "0"
    assert root.attrib["omitted"] == "0"
    assert root.attrib["truncated"] == "false"
    assert root.find("warnings") is not None

    # Existing empty graveyard file should also succeed without crashing.
    _write_jsonl(missing_gy, [])
    empty_res = gr.query_graveyard_recall(tmp_path, graveyard_path=missing_gy)
    assert empty_res["verified_dead_ends"] == []
    assert empty_res["stale_entries"] == []
    assert empty_res["warnings"] == []


def test_corrupt_jsonl_lines_skipped_with_warnings(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            "{not valid json",
            json.dumps(["a", "list", "not", "dict"]),
            {
                "id": "gy-valid-1",
                "summary": "Valid dead end after corrupt lines",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest exit 1",
                "paths": ["scripts/foo.py"],
            },
        ],
    )
    scar_pack = tmp_path / "scars.jsonl"
    _write_jsonl(
        scar_pack,
        [
            "corrupt-line",
            "42",
            {
                "scar_id": "scar-valid-1",
                "title": "Valid Astra scar",
                "paths": ["scripts/bar.py"],
            },
        ],
    )

    result = gr.query_graveyard_recall(
        tmp_path,
        graveyard_path=gy,
        scar_paths=[scar_pack],
    )
    assert [e["id"] for e in result["verified_dead_ends"]] == ["gy-valid-1"]
    assert [s["scar_id"] for s in result["astra_scars"]] == ["scar-valid-1"]
    assert any("corrupt/non-dict line(s)" in w and str(gy) in w for w in result["warnings"])
    assert any("corrupt/non-dict item(s)" in w and str(scar_pack) in w for w in result["warnings"])

    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--scar-pack",
            str(scar_pack),
        ]
    )
    assert proc.returncode == 0
    assert "gy-valid-1" in proc.stdout
    assert "scar-valid-1" in proc.stdout


def test_verified_vs_stale_classification_and_xml_sections(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-verified",
                "summary": "Verified active dead end",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed rc=1",
                "expires_utc": "2027-01-01T00:00:00Z",
            },
            {
                "id": "gy-expired",
                "summary": "Expired dead end",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed rc=1",
                "expires_utc": "2025-01-01T00:00:00Z",
            },
            {
                "id": "gy-superseded",
                "summary": "Superseded by event",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed rc=1",
            },
            {
                "event": "supersede",
                "target_id": "gy-superseded",
                "superseded_by": "gy-verified",
            },
            {
                "id": "gy-quarantined",
                "summary": "Quarantined by event",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed rc=1",
            },
            {
                "event": "quarantine",
                "target_id": "gy-quarantined",
                "reason": "flaky repro",
            },
            {
                "id": "gy-unverified",
                "summary": "Unverified note entry",
                "trust_tier": "unverified_note",
                "falsifying_receipt": "none",
            },
        ],
    )

    result = gr.query_graveyard_recall(
        tmp_path,
        graveyard_path=gy,
        now_utc="2026-06-01T00:00:00Z",
    )
    assert [e["id"] for e in result["verified_dead_ends"]] == ["gy-verified"]
    stale_reasons = {e["id"]: e["_stale_reason"] for e in result["stale_entries"]}
    assert stale_reasons == {
        "gy-expired": "expired",
        "gy-superseded": "superseded",
        "gy-quarantined": "quarantined",
        "gy-unverified": "unverified_note",
    }

    xml_text = gr.render_graveyard_recall(result)
    root = ET.fromstring(xml_text)
    verified_text = "".join(root.find("verified_dead_ends").itertext())
    stale_text = "".join(root.find("stale_entries").itertext())

    assert "gy-verified" in verified_text
    for stale_id in ("gy-expired", "gy-superseded", "gy-quarantined", "gy-unverified"):
        assert stale_id not in verified_text
        assert stale_id in stale_text


def test_astra_scar_pack_formats_and_filtering(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(gy, [])

    scar_array = tmp_path / "scars_array.json"
    scar_array.write_text(
        json.dumps(
            [
                {
                    "scar_id": "scar-arr-1",
                    "title": "Alpha timeout race",
                    "paths": ["scripts/alpha/runner.py"],
                    "tags": ["timeout", "concurrency"],
                }
            ]
        ),
        encoding="utf-8",
    )

    scar_dict = tmp_path / "scars_dict.json"
    scar_dict.write_text(
        json.dumps(
            {
                "scars": [
                    {
                        "scar_id": "scar-dict-1",
                        "title": "Beta encoding issue",
                        "paths": ["scripts/beta/parser.py"],
                        "tags": ["utf8"],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    scar_jsonl = tmp_path / "scars.jsonl"
    _write_jsonl(
        scar_jsonl,
        [
            {
                "scar_id": "scar-jsonl-1",
                "title": "Alpha retry loop bug",
                "paths": ["scripts/alpha/retry.py"],
                "tags": ["retry"],
            }
        ],
    )

    # Filter by glob path + keyword via CLI --json
    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--scar-pack",
            str(scar_array),
            "--scar-pack",
            str(scar_dict),
            "--scar-pack",
            str(scar_jsonl),
            "--path",
            "scripts/alpha/*.py",
            "--keyword",
            "timeout",
            "--json",
        ]
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert [s["scar_id"] for s in payload["astra_scars"]] == ["scar-arr-1"]

    # Substring path match without keyword returns both alpha scars
    sub_res = gr.query_graveyard_recall(
        tmp_path,
        graveyard_path=gy,
        scar_paths=[scar_array, scar_dict, scar_jsonl],
        paths=["alpha/"],
    )
    assert [s["scar_id"] for s in sub_res["astra_scars"]] == ["scar-arr-1", "scar-jsonl-1"]


def test_explicit_truncation_by_max_items_and_max_chars(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    records = [
        {
            "id": f"gy-{i}",
            "summary": f"Dead end number {i} with some descriptive text",
            "trust_tier": "receipt_verified",
            "falsifying_receipt": "pytest exit 1",
        }
        for i in range(5)
    ]
    _write_jsonl(gy, records)
    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy)

    xml_items = gr.render_graveyard_recall(result, max_items=2, max_chars=4000)
    root_items = ET.fromstring(xml_items)
    assert root_items.attrib["total_matched"] == "5"
    assert root_items.attrib["omitted"] == "3"
    assert root_items.attrib["truncated"] == "true"

    xml_chars = gr.render_graveyard_recall(result, max_items=10, max_chars=300)
    root_chars = ET.fromstring(xml_chars)
    assert root_chars.attrib["total_matched"] == "5"
    assert root_chars.attrib["truncated"] == "true"
    assert int(root_chars.attrib["omitted"]) > 0
    assert len(xml_chars) <= 300


def test_citations_reference_real_file_line_and_id(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-line-1",
                "summary": "First entry",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "rc=1",
            },
            "{corrupt line 2",
            {
                "id": "gy-line-3",
                "summary": "Third entry",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "rc=2",
            },
        ],
    )
    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy)
    xml_text = gr.render_graveyard_recall(result)

    citations = re.findall(r"\[cite: (.+?):(\d+) id=([^\]]+)\]", xml_text)
    assert len(citations) == 2
    expected = {("gy-line-1", "1"), ("gy-line-3", "3")}
    actual = set()
    for src, line_no, rec_id in citations:
        assert pathlib.Path(src) == gy
        actual.add((rec_id, line_no))
    assert actual == expected


def test_read_only_guarantee(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    scar = tmp_path / "scars.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-ro",
                "summary": "Do not mutate me",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "rc=1",
            },
            {
                "event": "supersede",
                "target_id": "gy-ro",
                "superseded_by": "gy-new",
            },
        ],
    )
    _write_jsonl(scar, [{"scar_id": "scar-ro", "title": "Immutable scar"}])

    gy_before = gy.read_bytes()
    scar_before = scar.read_bytes()
    gy_mtime = os.stat(gy).st_mtime_ns
    scar_mtime = os.stat(scar).st_mtime_ns

    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy, scar_paths=[scar])
    _ = gr.render_graveyard_recall(result)

    assert gy.read_bytes() == gy_before
    assert scar.read_bytes() == scar_before
    assert os.stat(gy).st_mtime_ns == gy_mtime
    assert os.stat(scar).st_mtime_ns == scar_mtime


def test_cli_json_and_xml_modes_exit_zero(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-cli-1",
                "summary": "CLI test dead end",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed",
            }
        ],
    )

    xml_proc = _run_cli(["--repo-root", str(tmp_path)])
    assert xml_proc.returncode == 0
    root = ET.fromstring(xml_proc.stdout.strip())
    assert root.tag == "graveyard_recall"
    assert root.attrib["total_matched"] == "1"

    json_proc = _run_cli(["--repo-root", str(tmp_path), "--json"])
    assert json_proc.returncode == 0
    payload = json.loads(json_proc.stdout)
    assert [e["id"] for e in payload["verified_dead_ends"]] == ["gy-cli-1"]
    assert payload["stale_entries"] == []
    assert payload["astra_scars"] == []


def test_xml_envelope_valid_when_max_chars_tiny(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-tiny-1",
                "summary": "Entry exceeding tiny max_chars budget",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest failed rc=1",
            }
        ],
    )
    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy)
    xml_text = gr.render_graveyard_recall(result, max_chars=40)
    root = ET.fromstring(xml_text)
    assert root.tag == "graveyard_recall"
    assert root.attrib["total_matched"] == "1"
    assert root.attrib["omitted"] == "1"
    assert root.attrib["truncated"] == "true"


def test_invalid_evidence_and_explicit_expired_status_are_stale(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            {
                "id": "gy-false-receipt",
                "summary": "False boolean falsifying receipt",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": False,
            },
            {
                "id": "gy-status-expired",
                "summary": "Explicit expired status without expires_utc",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest exit 1",
                "status": "expired",
            },
        ],
    )
    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy)
    assert result["verified_dead_ends"] == []
    reasons = {e["id"]: e["_stale_reason"] for e in result["stale_entries"]}
    assert reasons == {
        "gy-false-receipt": "missing_receipt",
        "gy-status-expired": "expired",
    }


def test_idless_json_scars_have_unique_index_citations(tmp_path: pathlib.Path) -> None:
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(gy, [])
    pack = tmp_path / "idless_pack.json"
    pack.write_text(
        json.dumps(
            [
                {"title": "First idless scar"},
                {"title": "Second idless scar"},
            ]
        ),
        encoding="utf-8",
    )
    result = gr.query_graveyard_recall(tmp_path, graveyard_path=gy, scar_paths=[pack])
    xml_text = gr.render_graveyard_recall(result)
    assert f"[cite: {pack}[0] id=unknown]" in xml_text
    assert f"[cite: {pack}[1] id=unknown]" in xml_text


def test_huge_integer_json_handled_gracefully(tmp_path: pathlib.Path) -> None:
    huge = "9" * 4500
    gy = tmp_path / ".ops" / "graveyard.jsonl"
    _write_jsonl(
        gy,
        [
            f'{{"id":"gy-huge","big":{huge}}}',
            {
                "id": "gy-ok",
                "summary": "Valid record after huge int",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest exit 1",
            },
        ],
    )
    scar_jsonl = tmp_path / "huge.jsonl"
    _write_jsonl(scar_jsonl, [f'{{"big":{huge}}}'])
    scar_json = tmp_path / "huge.json"
    scar_json.write_text(f'[{{"big":{huge}}}]', encoding="utf-8")

    result = gr.query_graveyard_recall(
        tmp_path,
        graveyard_path=gy,
        scar_paths=[scar_jsonl, scar_json],
    )
    assert [e["id"] for e in result["verified_dead_ends"]] == ["gy-ok"]
    assert any("corrupt/non-dict line(s)" in w and str(gy) in w for w in result["warnings"])
    assert any("corrupt/non-dict item(s)" in w and str(scar_jsonl) in w for w in result["warnings"])
    assert any("corrupt JSON in scar pack" in w and str(scar_json) in w for w in result["warnings"])

    proc = _run_cli(
        [
            "--repo-root",
            str(tmp_path),
            "--scar-pack",
            str(scar_jsonl),
            "--scar-pack",
            str(scar_json),
        ]
    )
    assert proc.returncode == 0


def test_discover_graveyard_paths_canonical_order_and_dedup(tmp_path: pathlib.Path) -> None:
    repo_root = tmp_path / "repo"
    runtime_dir = tmp_path / "runtime"
    home_dir = tmp_path / "home"

    discovered = gr.discover_graveyard_paths(
        repo_root,
        ops_runtime_dir=runtime_dir,
        home_dir=home_dir,
    )
    expected = [
        (repo_root / ".ops" / "graveyard.jsonl").resolve(),
        (runtime_dir / ".ops" / "graveyard.jsonl").resolve(),
        (runtime_dir / "graveyard.jsonl").resolve(),
        (home_dir / ".config" / "fractalpus" / "graveyard.jsonl").resolve(),
    ]
    assert [p.resolve() for p in discovered] == expected

    # When ops_runtime_dir == repo_root, duplicate .ops/graveyard.jsonl is deduplicated preserving order.
    deduped = gr.discover_graveyard_paths(
        repo_root,
        ops_runtime_dir=repo_root,
        home_dir=home_dir,
    )
    expected_deduped = [
        (repo_root / ".ops" / "graveyard.jsonl").resolve(),
        (repo_root / "graveyard.jsonl").resolve(),
        (home_dir / ".config" / "fractalpus" / "graveyard.jsonl").resolve(),
    ]
    assert [p.resolve() for p in deduped] == expected_deduped


def test_multi_path_discovery_deduplicates_by_id_repo_wins(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    runtime_dir = tmp_path / "runtime"
    home_dir = tmp_path / "home"
    monkeypatch.setattr(pathlib.Path, "home", lambda: home_dir)

    repo_gy = repo_root / ".ops" / "graveyard.jsonl"
    runtime_gy = runtime_dir / "graveyard.jsonl"
    global_gy = home_dir / ".config" / "fractalpus" / "graveyard.jsonl"

    _write_jsonl(
        repo_gy,
        [
            {
                "id": "gy-shared",
                "summary": "Repo-local summary wins",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest repo rc=1",
            },
        ],
    )
    _write_jsonl(
        runtime_gy,
        [
            {
                "id": "gy-shared",
                "summary": "Runtime summary should lose",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest runtime rc=1",
            },
            {
                "id": "gy-runtime-only",
                "summary": "Runtime unique entry",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest runtime-only rc=1",
            },
        ],
    )
    _write_jsonl(
        global_gy,
        [
            {
                "id": "gy-shared",
                "summary": "Global summary should lose",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest global rc=1",
            },
            {
                "id": "gy-global-only",
                "summary": "Global unique entry",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest global-only rc=1",
            },
        ],
    )

    result = gr.query_graveyard_recall(repo_root, ops_runtime_dir=runtime_dir)
    by_id = {e["id"]: e for e in result["verified_dead_ends"]}
    assert set(by_id.keys()) == {"gy-shared", "gy-runtime-only", "gy-global-only"}
    assert by_id["gy-shared"]["summary"] == "Repo-local summary wins"

    checked_resolved = {pathlib.Path(p).resolve() for p in result["sources_checked"]}
    assert repo_gy.resolve() in checked_resolved
    assert runtime_gy.resolve() in checked_resolved
    assert global_gy.resolve() in checked_resolved

    xml_text = gr.render_graveyard_recall(result)
    root = ET.fromstring(xml_text)
    assert root.tag == "graveyard_recall"
    assert "gy-shared" in xml_text
    assert "gy-runtime-only" in xml_text
    assert "gy-global-only" in xml_text
    assert re.search(r"\[cite: .+ id=gy-shared\]", xml_text)
    assert re.search(r"\[cite: .+ id=gy-runtime-only\]", xml_text)
    assert re.search(r"\[cite: .+ id=gy-global-only\]", xml_text)


def test_multi_path_fail_soft_when_partial_or_none_exist(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = tmp_path / "repo"
    runtime_dir = tmp_path / "runtime"
    home_dir = tmp_path / "home"
    monkeypatch.setattr(pathlib.Path, "home", lambda: home_dir)

    none_result = gr.query_graveyard_recall(repo_root, ops_runtime_dir=runtime_dir)
    assert none_result["verified_dead_ends"] == []
    assert none_result["stale_entries"] == []
    assert none_result["astra_scars"] == []
    assert any("missing graveyard file" in w for w in none_result["warnings"])

    runtime_gy = runtime_dir / "graveyard.jsonl"
    _write_jsonl(
        runtime_gy,
        [
            {
                "id": "gy-rt-only",
                "summary": "Only runtime exists",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest rt rc=1",
            },
        ],
    )
    partial_result = gr.query_graveyard_recall(repo_root, ops_runtime_dir=runtime_dir)
    assert [e["id"] for e in partial_result["verified_dead_ends"]] == ["gy-rt-only"]
    assert not any("missing graveyard file" in w for w in partial_result["warnings"])


def test_seed_graveyard_entry_idempotent(tmp_path: pathlib.Path) -> None:
    target = tmp_path / "nested" / "dir" / "graveyard.jsonl"
    entry_1 = {
        "id": "gy-seed-1",
        "summary": "First seeded entry",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "pytest seed rc=1",
    }
    entry_2 = {
        "id": "gy-seed-2",
        "summary": "Second seeded entry",
        "trust_tier": "receipt_verified",
        "falsifying_receipt": "pytest seed rc=2",
    }

    assert gr.seed_graveyard_entry(entry_1, path=target) is True
    assert target.exists()
    content_after_first = target.read_text(encoding="utf-8")

    # Duplicate id is a no-op returning False.
    assert gr.seed_graveyard_entry(entry_1, path=target) is False
    assert target.read_text(encoding="utf-8") == content_after_first

    # New id appends returning True.
    assert gr.seed_graveyard_entry(entry_2, path=target) is True
    lines = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert [rec["id"] for rec in lines] == ["gy-seed-1", "gy-seed-2"]

    # Invalid inputs raise ValueError.
    with pytest.raises(ValueError):
        gr.seed_graveyard_entry({"summary": "missing id"}, path=target)
    with pytest.raises(ValueError):
        gr.seed_graveyard_entry({"id": "   ", "summary": "blank id"}, path=target)
    with pytest.raises(ValueError):
        gr.seed_graveyard_entry("not-a-dict", path=target)  # type: ignore[arg-type]


def test_cli_ops_runtime_dir_flag(tmp_path: pathlib.Path) -> None:
    repo_root = tmp_path / "repo"
    runtime_dir = tmp_path / "runtime"
    repo_root.mkdir(parents=True, exist_ok=True)
    runtime_gy = runtime_dir / "graveyard.jsonl"
    _write_jsonl(
        runtime_gy,
        [
            {
                "id": "gy-cli-rt-1",
                "summary": "CLI runtime graveyard entry",
                "trust_tier": "receipt_verified",
                "falsifying_receipt": "pytest cli-rt rc=1",
            },
        ],
    )

    proc = _run_cli(["--repo-root", str(repo_root), "--ops-runtime-dir", str(runtime_dir)])
    assert proc.returncode == 0
    root = ET.fromstring(proc.stdout.strip())
    assert root.tag == "graveyard_recall"
    assert "gy-cli-rt-1" in proc.stdout
