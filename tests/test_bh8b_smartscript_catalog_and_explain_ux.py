"""Tests for BH-8B (#9488): SmartScript catalog/compound CLI --explain UX & SHA-384 cache."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from fractalpus.commands import smartscript_catalog_cmd as catalog_cmd
from fractalpus.commands import smartscript_compound_cmd as compound_cmd
from fractalpus.commands import smartscripts_cmd


def _build_catalog_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    catalog_cmd.register_parser(sub)
    return parser


def _build_compound_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="command")
    compound_cmd.register_parser(sub)
    return parser


def test_catalog_sha384_cache_hit_and_invalidation(tmp_path: Path) -> None:
    cache_file = tmp_path / "cache" / "catalog.json"
    calls = 0

    def compute(packs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"count": len(packs), "ids": [p["id"] for p in packs]}

    packs_v1 = [
        {"id": "alpha", "category": "ops"},
        {"id": "beta", "category": "qa"},
    ]
    summary1, hit1 = catalog_cmd.summarize_catalog_cached(
        packs_v1, compute_fn=compute, cache_path=cache_file
    )
    assert hit1 is False
    assert calls == 1
    assert summary1 == {"count": 2, "ids": ["alpha", "beta"]}

    summary2, hit2 = catalog_cmd.summarize_catalog_cached(
        packs_v1, compute_fn=compute, cache_path=cache_file
    )
    assert hit2 is True
    assert calls == 1
    assert summary2 == summary1

    packs_v2 = [*packs_v1, {"id": "gamma", "category": "ops"}]
    summary3, hit3 = catalog_cmd.summarize_catalog_cached(
        packs_v2, compute_fn=compute, cache_path=cache_file
    )
    assert hit3 is False
    assert calls == 2
    assert summary3 == {"count": 3, "ids": ["alpha", "beta", "gamma"]}


def test_catalog_cache_fail_open_on_corrupt_and_wrong_schema(tmp_path: Path) -> None:
    packs = [{"id": "alpha", "category": "ops"}]
    cache_file = tmp_path / "bad_cache.json"

    cache_file.write_text("{not valid json", encoding="utf-8")
    summary, hit = catalog_cmd.summarize_catalog_cached(packs, cache_path=cache_file)
    assert hit is False
    assert summary["count"] == 1

    cache_file.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
    summary, hit = catalog_cmd.summarize_catalog_cached(packs, cache_path=cache_file)
    assert hit is False
    assert summary["count"] == 1

    cache_file.write_text(
        json.dumps({"schema_version": "0.0", "digest": "wrong", "summary": {}}),
        encoding="utf-8",
    )
    summary, hit = catalog_cmd.summarize_catalog_cached(packs, cache_path=cache_file)
    assert hit is False
    assert summary["pack_ids"] == ["alpha"]


def test_bundled_smartscript_pack_discovery_cache(tmp_path: Path) -> None:
    packs_root = tmp_path / "packs"
    packs_root.mkdir()
    pack_file = packs_root / "demo.smartscript.json"
    pack_file.write_text(json.dumps({"id": "demo-pack", "name": "Demo"}), encoding="utf-8")
    cache_file = tmp_path / "bundled_cache.json"

    found1 = smartscripts_cmd.discover_bundled_smartscript_packs(
        search_roots=[packs_root], cache_path=cache_file
    )
    assert found1["demo-pack"] == pack_file
    assert cache_file.is_file()

    # Corrupt cache fails open cleanly
    cache_file.write_text("{broken", encoding="utf-8")
    found2 = smartscripts_cmd.discover_bundled_smartscript_packs(
        search_roots=[packs_root], cache_path=cache_file
    )
    assert found2["demo-pack"] == pack_file


def test_catalog_explain_text_mode_and_json_contract(
    monkeypatch: Any, capsys: Any
) -> None:
    fake_packs = [
        {
            "id": "demo-pack",
            "name": "Demo Pack",
            "category": "ops",
            "cost_tier": "S0",
            "description": "Demo description",
            "entrypoint": "demo:run",
            "callable_available": True,
            "example_cli": "fractalpus catalog run demo-pack",
        }
    ]
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.discover_library_packs",
        lambda **kwargs: fake_packs,
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.inspect_library_pack",
        lambda pack_id: fake_packs[0],
    )
    monkeypatch.setattr(
        "fractalpus.smartscripts.library.run_library_pack",
        lambda *args, **kwargs: {"ok": True, "pack_id": "demo-pack", "summary": "done"},
    )

    parser = _build_catalog_parser()

    for argv in (
        ["catalog", "list", "--explain"],
        ["catalog", "search", "demo", "--explain"],
        ["catalog", "inspect", "demo-pack", "--explain"],
        ["catalog", "run", "demo-pack", "--dry-run", "--explain"],
    ):
        args = parser.parse_args(argv)
        rc = args.func(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Explain:" in out
        assert "1." in out

    # JSON contracts preserved both with and without --explain
    for argv, expected_key in (
        (["catalog", "list", "--json"], "packs"),
        (["catalog", "list", "--explain", "--json"], "packs"),
        (["catalog", "search", "demo", "--json"], "query"),
        (["catalog", "inspect", "demo-pack", "--json"], "pack"),
        (["catalog", "run", "demo-pack", "--dry-run", "--json"], "ok"),
    ):
        args = parser.parse_args(argv)
        rc = args.func(args)
        assert rc == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["ok"] is True
        assert expected_key in payload


def test_compound_explain_preview_no_disk_mutation(
    tmp_path: Path, capsys: Any
) -> None:
    out_bundle = tmp_path / "bundle.json"
    out_report = tmp_path / "report.json"
    parser = _build_compound_parser()

    for argv in (
        ["smartscript-compound", "export", "--source-repo", str(tmp_path), "--output", str(out_bundle), "--explain"],
        ["smartscript-compound", "verify", "--bundle", str(out_bundle), "--explain"],
        ["smartscript-compound", "import", "--bundle", str(out_bundle), "--target-repo", str(tmp_path), "--explain"],
        [
            "smartscript-compound",
            "run",
            "--source-repo",
            str(tmp_path),
            "--target-repo",
            str(tmp_path),
            "--bundle",
            str(out_bundle),
            "--report",
            str(out_report),
            "--explain",
        ],
    ):
        args = parser.parse_args(argv)
        rc = args.func(args)
        assert rc == 0
        out = capsys.readouterr().out
        assert "Explain:" in out
        assert "1." in out

    assert not out_bundle.exists()
    assert not out_report.exists()


def test_smartscripts_explain_text_mode(tmp_path: Path, capsys: Any) -> None:
    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["inspect", "demo-pack", "--store-dir", str(tmp_path), "--explain"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Explain: smartscripts inspect demo-pack" in out
    assert "1." in out

    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["run", "demo-pack", "--store-dir", str(tmp_path), "--dry-run", "--explain"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Explain: smartscripts run demo-pack" in out
    assert "1." in out

    spec = json.dumps({"plan_id": "p1", "nodes": [{"id": "n1"}]})
    rc = smartscripts_cmd._dispatch_smartscripts_cli(
        ["exec-composition", "--spec", spec, "--dry-run", "--explain"]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "Explain: smartscripts exec-composition" in out
    assert "1." in out
