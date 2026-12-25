"""Regression tests for scripts/astra_scar_harvester.py and benchmarks/astra_scar_eval_pack.json."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.scar_harvester import (  # noqa: E402
    apply_draft_actions,
    build_draft_actions_plan,
    dedupe_records,
    harvest_dirs,
    harvester_main as main,
    merge_records,
    parse_receipt_file,
    sanitize_path,
    validate_draft_actions_plan,
    validate_record,
)

REQUIRED_KEYS = {
    "id",
    "source_pr",
    "verdict",
    "severity",
    "title",
    "counterexample",
    "expected_behavior",
    "category",
    "affected_paths",
    "status",
}


def _make_record(
    *,
    record_id: str = "abcdef0123456789",
    source_pr: str = "#1320",
    verdict: str = "FAIL",
    severity: str = "P0",
    title: str = "Missing guard",
    counterexample: str = "Passes empty input without error.",
    expected_behavior: str = "Reject empty input with exit 2.",
    category: str = "validation",
    affected_paths: list[str] | None = None,
    status: str = "open",
) -> dict:
    return {
        "id": record_id,
        "source_pr": source_pr,
        "verdict": verdict,
        "severity": severity,
        "title": title,
        "counterexample": counterexample,
        "expected_behavior": expected_behavior,
        "category": category,
        "affected_paths": ["scripts/foo.py"] if affected_paths is None else affected_paths,
        "status": status,
    }


class TestSanitizePath:
    def test_strips_windows_drive_and_backslashes(self) -> None:
        raw = r"D:\Fractalpus-ops\worktrees\branch\scripts\foo.py:42"
        assert sanitize_path(raw) == "scripts/foo.py"

    def test_strips_windows_user_path(self) -> None:
        raw = "C:\\Use" + "rs\\alice\\projects\\Fractalpus\\src\\bar.py:10-20"
        result = sanitize_path(raw)
        assert "Users" not in result
        assert "alice" not in result
        assert "\\" not in result
        assert ":10" not in result
        assert result.endswith("bar.py")

    def test_strips_posix_user_path(self) -> None:
        raw = "/ho" + "me/bob/work/Fractalpus/scripts/astra_scar_harvester.py:123"
        result = sanitize_path(raw)
        assert ("/ho" + "me/") not in result
        assert "bob" not in result
        assert ":123" not in result
        assert result.endswith("astra_scar_harvester.py")

    def test_preserves_repo_relative_posix_path(self) -> None:
        assert sanitize_path("scripts/astra_scar_harvester.py") == "scripts/astra_scar_harvester.py"
        assert sanitize_path("`scripts/astra_scar_harvester.py:77`") == "scripts/astra_scar_harvester.py"


class TestParseReceiptFile:
    def test_parses_numbered_bold_finding(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1320.md"
        win_path = "C:\\Use" + "rs\\alice\\repo\\scripts\\run.py:12"
        receipt.write_text(
            "# Astra Review PR #1320\n"
            "Verdict: FAIL\n\n"
            f"1. **P0 — Unsanitized path leak.** Emits `{win_path}` directly.\n",
            encoding="utf-8",
        )
        records = parse_receipt_file(receipt)
        assert len(records) == 1
        rec = records[0]
        assert set(rec.keys()) == REQUIRED_KEYS
        assert rec["source_pr"] == "#1320"
        assert rec["verdict"] == "FAIL"
        assert rec["severity"] == "P0"
        assert "Unsanitized path leak" in rec["title"]
        assert "scripts/run.py" in rec["affected_paths"]
        assert "scripts/run.py" in rec["counterexample"]
        assert ("Use" + "rs") not in rec["counterexample"]
        assert validate_record(rec) == []

    def test_parses_bracketed_severity_and_sanitizes_secrets(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1330.md"
        posix_path = "/ho" + "me/bob/secret.txt"
        receipt.write_text(
            "# Astra Review PR #1330\n"
            "Verdict: FAIL\n\n"
            f"1. **[P1] Secret leak.** Found {posix_path} with token=abc123.\n",
            encoding="utf-8",
        )
        records = parse_receipt_file(receipt)
        assert len(records) == 1
        rec = records[0]
        assert rec["severity"] == "P1"
        assert ("/ho" + "me/") not in rec["counterexample"]
        assert "abc123" not in rec["counterexample"]
        assert "token=<REDACTED>" in rec["counterexample"]

    def test_table_findings_with_same_description_different_paths_do_not_collapse(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1331.md"
        receipt.write_text(
            "# Astra Review PR #1331\n"
            "Verdict: FAIL\n\n"
            "| Severity | Path | Finding |\n"
            "| --- | --- | --- |\n"
            "| P1 | `scripts/a.py:10` | Missing guard in `scripts/a.py`. Details here. |\n"
            "| P1 | `scripts/b.py:20` | Missing guard in `scripts/a.py`. Details here. |\n",
            encoding="utf-8",
        )
        records = parse_receipt_file(receipt)
        assert len(records) >= 2
        assert {r["affected_paths"][0] for r in records} == {"scripts/a.py", "scripts/b.py"}
        assert "scripts/a.py" in records[0]["title"]

    def test_parses_markdown_table_finding(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1321.md"
        receipt.write_text(
            "# Astra Review PR #1321\n"
            "Verdict: FAIL\n\n"
            "| Severity | Path | Finding |\n"
            "| --- | --- | --- |\n"
            "| P0 | `scripts/check.py:55` | Missing schema guard allows empty list |\n",
            encoding="utf-8",
        )
        records = parse_receipt_file(receipt)
        assert len(records) == 1
        rec = records[0]
        assert rec["source_pr"] == "#1321"
        assert rec["severity"] == "P0"
        assert "scripts/check.py" in rec["affected_paths"]
        assert validate_record(rec) == []

    def test_parses_heading_finding_under_severity_section(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1325.md"
        receipt.write_text(
            "# Astra Review PR #1325\n"
            "Verdict: FAIL\n\n"
            "## P1 findings\n\n"
            "### 1. Duplicate record emitted on rerun\n"
            "Running twice appends the same item in `scripts/harvester.py:88`.\n",
            encoding="utf-8",
        )
        records = parse_receipt_file(receipt)
        assert len(records) == 1
        rec = records[0]
        assert rec["source_pr"] == "#1325"
        assert rec["severity"] == "P1"
        assert "Duplicate record emitted on rerun" in rec["title"]
        assert validate_record(rec) == []

    def test_skips_not_assessed_receipt(self, tmp_path: Path) -> None:
        receipt = tmp_path / "astra_pr1399.md"
        receipt.write_text(
            "# Astra Review PR #1399\n"
            "Verdict: NOT ASSESSED\n\n"
            "1. **P0 — Should be skipped.** No verdict issued.\n",
            encoding="utf-8",
        )
        assert parse_receipt_file(receipt) == []


class TestValidateDedupeMerge:
    def test_validate_record_accepts_valid_and_rejects_invalid(self) -> None:
        assert validate_record(_make_record()) == []
        bad = _make_record(severity="P9", affected_paths=["C:\\Use" + "rs\\alice\\secret.py"])
        errors = validate_record(bad)
        assert errors
        assert validate_record(_make_record(severity=["P0"]))
        assert validate_record(_make_record(affected_paths=["../escape.py"]))

    def test_dedupe_records_by_stable_id(self) -> None:
        r1 = _make_record(record_id="1111111111111111", title="A")
        r2 = _make_record(record_id="1111111111111111", title="A duplicate")
        r3 = _make_record(record_id="2222222222222222", title="B")
        deduped = dedupe_records([r1, r2, r3])
        assert [r["id"] for r in deduped] == ["1111111111111111", "2222222222222222"]

    def test_merge_records_is_idempotent(self) -> None:
        existing = [_make_record(record_id="1111111111111111", status="fixed")]
        incoming = [
            _make_record(record_id="1111111111111111", status="open"),
            _make_record(record_id="2222222222222222", status="open"),
        ]
        merged = merge_records(existing, incoming)
        assert {r["id"] for r in merged} == {"1111111111111111", "2222222222222222"}
        merged_again = merge_records(merged, incoming)
        assert merged_again == merged


class TestHarvestAndCLI:
    def _seed_dir(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "astra_pr1320.md").write_text(
            "# PR #1320\n"
            "Verdict: FAIL\n\n"
            "1. **P0 — Critical bug.** Fails on empty input in `scripts/a.py:1`.\n"
            "2. **P1 — High bug.** Fails on bad encoding in `scripts/b.py:2`.\n"
            "3. **P2 — Low bug.** Minor typo in `scripts/c.py:3`.\n",
            encoding="utf-8",
        )
        return directory

    @pytest.mark.parametrize(
        ("min_sev", "expected_sevs"),
        [
            ("P0", {"P0"}),
            ("P1", {"P0", "P1"}),
            ("P2", {"P0", "P1", "P2"}),
        ],
    )
    def test_min_severity_filtering(self, tmp_path: Path, min_sev: str, expected_sevs: set[str]) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        records = harvest_dirs([src], min_severity=min_sev)
        assert {r["severity"] for r in records} == expected_sevs

    def test_cli_json_and_jsonl_output(self, tmp_path: Path) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "out.json"
        out_jsonl = tmp_path / "out.jsonl"

        assert main(["--input-dir", str(src), "--out", str(out_json), "--format", "json"]) == 0
        data = json.loads(out_json.read_text(encoding="utf-8"))
        assert isinstance(data, list) and len(data) == 3

        assert main(["--input-dir", str(src), "--out", str(out_jsonl), "--format", "jsonl"]) == 0
        lines = [line for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(lines) == len(data)
        for line in lines:
            assert set(json.loads(line).keys()) == REQUIRED_KEYS

    def test_cli_merge_existing_is_idempotent(self, tmp_path: Path) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "pack.json"

        assert main(["--input-dir", str(src), "--out", str(out_json)]) == 0
        first = json.loads(out_json.read_text(encoding="utf-8"))

        assert main(["--input-dir", str(src), "--out", str(out_json), "--merge-existing"]) == 0
        second = json.loads(out_json.read_text(encoding="utf-8"))
        assert second == first

    def test_cli_strict_exits_2_on_zero_receipts(self, tmp_path: Path) -> None:
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()
        out_json = tmp_path / "out.json"
        rc = main(["--input-dir", str(empty_dir), "--out", str(out_json), "--strict"])
        assert rc == 2

    def test_cli_strict_exits_2_on_invalid_existing_schema(self, tmp_path: Path) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "bad.json"
        out_json.write_text(json.dumps([{}]), encoding="utf-8")
        rc = main(["--input-dir", str(src), "--out", str(out_json), "--merge-existing", "--strict"])
        assert rc == 2


class TestSeedEvalPack:
    def test_eval_pack_schema_prs_and_zero_user_paths(self) -> None:
        pack_path = REPO_ROOT / "benchmarks" / "astra_scar_eval_pack.json"
        assert pack_path.exists(), f"Missing {pack_path}"
        records = json.loads(pack_path.read_text(encoding="utf-8"))
        assert isinstance(records, list) and len(records) >= 6

        for rec in records:
            assert set(rec.keys()) == REQUIRED_KEYS
            assert validate_record(rec) == []
            for p in rec["affected_paths"]:
                assert not p.startswith("/"), f"Absolute POSIX path found: {p}"
                assert "\\" not in p, f"Backslash path found: {p}"
                assert ":\\" not in p, f"Absolute Windows path found: {p}"

        prs = {rec["source_pr"] for rec in records}
        expected_prs = {"#1320", "#1321", "#1325", "#1326", "#1327", "#1328"}
        assert expected_prs.issubset(prs), f"Missing PRs: {expected_prs - prs}"

        raw_text = pack_path.read_text(encoding="utf-8")
        assert "C:\\Users\\" not in raw_text
        assert "D:\\Fractalpus-ops\\" not in raw_text
        assert "/home/" not in raw_text


class TestDraftActions:
    def _seed_dir(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "astra_pr1348.md").write_text(
            "# PR #1348\n"
            "Verdict: FAIL\n\n"
            "1. **P0 — Critical guard missing.** Fails on empty payload in `scripts/guard.py:10`.\n"
            "2. **P1 — Stale cache read.** Reads old state in `scripts/cache.py:22`.\n"
            "3. **P2 — Minor typo.** Cosmetic doc typo in `scripts/docs.py:5`.\n",
            encoding="utf-8",
        )
        return directory

    def test_schema_validation_and_determinism(self) -> None:
        records = [
            _make_record(record_id="bbbbbbbbbbbbbbbb", severity="P1", status="open", title="P1 item"),
            _make_record(record_id="cccccccccccccccc", severity="P0", status="open", title="P0 second"),
            _make_record(record_id="aaaaaaaaaaaaaaaa", severity="P0", status="open", title="P0 first"),
        ]
        plan_first = build_draft_actions_plan(records)
        plan_second = build_draft_actions_plan(records)

        assert plan_first == plan_second
        assert validate_draft_actions_plan(plan_first) == []

        actions = plan_first["actions"]
        assert [(a["severity"], a["scar_id"]) for a in actions] == [
            ("P0", "aaaaaaaaaaaaaaaa"),
            ("P0", "cccccccccccccccc"),
            ("P1", "bbbbbbbbbbbbbbbb"),
        ]

    def test_deduplication_by_record_id(self) -> None:
        r1 = _make_record(record_id="1111111111111111", severity="P0", status="open", title="Original")
        r2 = _make_record(record_id="1111111111111111", severity="P0", status="open", title="Duplicate")
        r3 = _make_record(record_id="2222222222222222", severity="P1", status="open", title="Distinct")

        plan = build_draft_actions_plan([r1, r2, r3])
        assert validate_draft_actions_plan(plan) == []
        actions = plan["actions"]
        assert len(actions) >= 1
        assert [a["scar_id"] for a in actions] == ["1111111111111111", "2222222222222222"]
        assert len({a["dedupe_key"] for a in actions}) == len(actions)
        assert actions[0]["dedupe_key"] == build_draft_actions_plan([r1])["actions"][0]["dedupe_key"]

    def test_filters_only_open_p0_and_p1(self) -> None:
        records = [
            _make_record(record_id="0000000000000001", severity="P0", status="open"),
            _make_record(record_id="0000000000000002", severity="P1", status="open"),
            _make_record(record_id="0000000000000003", severity="P2", status="open"),
            _make_record(record_id="0000000000000004", severity="P0", status="fixed"),
            _make_record(record_id="0000000000000005", severity="P1", status="verified"),
        ]
        plan = build_draft_actions_plan(records)
        assert validate_draft_actions_plan(plan) == []
        assert [a["scar_id"] for a in plan["actions"]] == [
            "0000000000000001",
            "0000000000000002",
        ]

    def test_cli_dry_run_default_never_invokes_subprocess(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "pack.json"
        draft_out = tmp_path / "draft_actions.json"

        def _forbid_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("subprocess.run must not be called in dry-run mode")

        monkeypatch.setattr("scripts.scar_harvester.subprocess.run", _forbid_run)

        rc = main(
            [
                "--input-dir",
                str(src),
                "--out",
                str(out_json),
                "--draft-actions-out",
                str(draft_out),
            ]
        )
        assert rc == 0
        plan = json.loads(draft_out.read_text(encoding="utf-8"))
        assert plan["dry_run"] is True
        assert validate_draft_actions_plan(plan) == []
        assert len(plan["actions"]) >= 1
        for action in plan["actions"]:
            ticket = action["gh_ticket_draft"]
            assert "status:ready" in ticket["labels"]
            assert "--dry-run" in ticket["board_cmd"]

    def test_apply_draft_actions_gating_and_idempotency(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        rec = _make_record(record_id="deadbeefcafebabe", severity="P0", status="open")
        dry_plan = build_draft_actions_plan([rec], dry_run=True)
        live_plan = build_draft_actions_plan([rec], dry_run=False)
        calls: list[list[str]] = []

        def _fake_runner(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        # dry_run=True plan does nothing
        assert apply_draft_actions(dry_plan, repo_root=tmp_path, runner=_fake_runner) == []
        assert calls == []
        assert list(tmp_path.rglob("*.py")) == []

        # dry_run=False plan writes pytest_stub idempotently and strips --dry-run
        res1 = apply_draft_actions(live_plan, repo_root=tmp_path, runner=_fake_runner)
        assert len(res1) == 1 and res1[0]["stub_written"] is True and res1[0]["returncode"] == 0
        create_calls = [c for c in calls if c[:3] == ["fractalpus", "board", "create"]]
        assert len(create_calls) == 1
        assert "--dry-run" not in create_calls[0]
        written_files = list(tmp_path.rglob("*.py"))
        assert len(written_files) == 1
        first_content = written_files[0].read_text(encoding="utf-8")

        # Re-running is idempotent
        res2 = apply_draft_actions(live_plan, repo_root=tmp_path, runner=_fake_runner)
        assert len(res2) == 1 and res2[0]["stub_written"] is False
        assert written_files[0].read_text(encoding="utf-8") == first_content

    def test_cli_apply_uses_subprocess_without_dry_run(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "pack.json"
        draft_out = tmp_path / "draft_actions.json"
        calls: list[list[str]] = []

        def _fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            return SimpleNamespace(returncode=0, stdout="{}", stderr="")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.scar_harvester.subprocess.run", _fake_run)

        rc = main(
            [
                "--input-dir",
                str(src),
                "--out",
                str(out_json),
                "--draft-actions-out",
                str(draft_out),
                "--apply",
            ]
        )
        assert rc == 0
        create_calls = [c for c in calls if c[:3] == ["fractalpus", "board", "create"]]
        assert len(create_calls) >= 1
        for cmd in create_calls:
            assert "--dry-run" not in cmd

    def test_abbreviated_apply_flag_rejected(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "pack.json"
        draft_out = tmp_path / "draft_actions.json"

        def _boom(*args, **kwargs):  # type: ignore[no-untyped-def]
            raise AssertionError("subprocess.run must never be invoked for --a")

        monkeypatch.setattr("scripts.scar_harvester.subprocess.run", _boom)
        with pytest.raises(SystemExit) as exc_info:
            main(
                [
                    "--input-dir",
                    str(src),
                    "--out",
                    str(out_json),
                    "--draft-actions-out",
                    str(draft_out),
                    "--a",
                ]
            )
        assert exc_info.value.code == 2

    def test_quoted_secret_sanitized_in_draft_plan(self) -> None:
        rec = _make_record(
            record_id="0011223344556677",
            severity="P0",
            status="open",
            title='Leak token="DUMMY" here',
            counterexample="Uses secret='XYZ123' in request.",
        )
        plan = build_draft_actions_plan([rec], dry_run=True)
        serialized = json.dumps(plan)
        assert "DUMMY" not in serialized
        assert "XYZ123" not in serialized
        assert "token=<REDACTED>" in serialized
        assert "secret=<REDACTED>" in serialized
        assert validate_draft_actions_plan(plan) == []

    def test_triple_quotes_in_scar_produce_valid_python_stub(self) -> None:
        rec = _make_record(
            record_id="8899aabbccddeeff",
            severity="P1",
            status="open",
            title='Bad """triple quotes""" title',
            counterexample='Input contains """closing docstring"""',
        )
        plan = build_draft_actions_plan([rec], dry_run=True)
        assert validate_draft_actions_plan(plan) == []
        stub = plan["actions"][0]["pytest_stub"]
        compile(stub, "<stub>", "exec")
        assert "{scar_id}" not in stub

    def test_apply_skips_existing_github_issue_duplicate(self, tmp_path: Path) -> None:
        from types import SimpleNamespace

        rec = _make_record(record_id="deadbeefcafebabe", severity="P0", status="open")
        live_plan = build_draft_actions_plan([rec], dry_run=False)
        calls: list[list[str]] = []

        def _fake_runner(cmd, **kwargs):  # type: ignore[no-untyped-def]
            calls.append(list(cmd))
            if cmd[:3] == ["gh", "issue", "list"]:
                return SimpleNamespace(
                    returncode=0,
                    stdout=json.dumps([{"number": 42, "title": "Existing scar:deadbeefcafebabe", "body": ""}]),
                    stderr="",
                )
            raise AssertionError("board create must be skipped for duplicate scar:<id>")

        results = apply_draft_actions(live_plan, repo_root=tmp_path, runner=_fake_runner)
        assert len(results) == 1
        assert results[0]["returncode"] == 0
        assert results[0]["skipped_duplicate"] is True
        assert all(c[:3] != ["fractalpus", "board", "create"] for c in calls)

    def test_cli_apply_propagates_nonzero_returncode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from types import SimpleNamespace

        src = self._seed_dir(tmp_path / "receipts")
        out_json = tmp_path / "pack.json"
        draft_out = tmp_path / "draft_actions.json"

        def _fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
            if cmd[:3] == ["gh", "issue", "list"]:
                return SimpleNamespace(returncode=0, stdout="[]", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="boom")

        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr("scripts.scar_harvester.subprocess.run", _fake_run)

        rc = main(
            [
                "--input-dir",
                str(src),
                "--out",
                str(out_json),
                "--draft-actions-out",
                str(draft_out),
                "--apply",
            ]
        )
        assert rc == 1

