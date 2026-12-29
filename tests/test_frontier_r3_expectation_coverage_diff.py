"""Red-team falsification tests for AST Expectation Coverage Diff & Anti-Mock-Tautology Gate."""

from __future__ import annotations

import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

from fractalpus.neuro_pbt.expectation_coverage_diff import (
    FINDING_ASSERTION_DELETED,
    FINDING_ASSERTION_WEAKENED,
    FINDING_MOCK_TAUTOLOGY,
    FINDING_SKIP_OR_XFAIL_ADDED,
    FINDING_TEST_DELETED,
    FINDING_TOLERANCE_WIDENED,
    ORGAN_ID,
    SCHEMA_VERSION_REPORT,
    ExpectationDiffReportV1,
    ExpectationFinding,
    audit_test_suite_for_mock_tautologies,
    detect_mock_tautologies,
    diff_git_range,
    diff_test_files,
    diff_test_source,
    run_self_verification,
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")


# ---------------------------------------------------------------------------
# 1. Silent Assertion Weakening
# ---------------------------------------------------------------------------


def test_exact_eq_to_is_not_none_reports_exact_location() -> None:
    before = dedent(
        """\
        def test_compute():
            result = compute()
            assert result == 42
        """
    )
    after = dedent(
        """\
        def test_compute():
            result = compute()
            assert result is not None
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_sample.py")

    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.files_analyzed == 1
    assert report.tests_before == 1
    assert report.tests_after == 1
    assert report.assertions_before == 1
    assert report.assertions_after == 1
    assert report.findings_by_kind[FINDING_ASSERTION_WEAKENED] == 1

    finding = report.findings[0]
    assert finding.kind == FINDING_ASSERTION_WEAKENED
    assert finding.severity == "BLOCK"
    assert finding.file_path == "tests/test_sample.py"
    assert finding.test_name == "test_compute"
    assert finding.line_before == 3
    assert finding.line_after == 3
    assert finding.col_after == 4
    assert "==" in finding.before_expr
    assert "is not None" in finding.after_expr


@pytest.mark.parametrize(
    ("before_stmt", "after_stmt"),
    [
        ("assert result == 42", "assert result != None"),
        ("assert result == 42", "assert isinstance(result, int)"),
        ("assert result == 42", "assert result in (42, 43)"),
        ("assert result == 42", "assert bool(result)"),
        ("assert result == 42", "assert result"),
        ("assert result == 42", "assert True"),
        ("assert len(items) == 3", "assert len(items) >= 0"),
        ("assert score >= 0.9", "assert score >= 0.1"),
        ("assert err <= 0.01", "assert err <= 0.5"),
        ("assert x < 10", "assert x <= 10"),
        ("assert x > 0", "assert x >= 0"),
        ("self.assertEqual(result, 42)", "self.assertIsNotNone(result)"),
        ("self.assertEqual(result, 42)", "self.assertTrue(result)"),
    ],
)
def test_assertion_weakening_lattice(before_stmt: str, after_stmt: str) -> None:
    if before_stmt.startswith("self."):
        before = dedent(
            f"""\
            import unittest

            class TestCalc(unittest.TestCase):
                def test_case(self):
                    result = 42
                    {before_stmt}
            """
        )
        after = dedent(
            f"""\
            import unittest

            class TestCalc(unittest.TestCase):
                def test_case(self):
                    result = 42
                    {after_stmt}
            """
        )
    else:
        before = dedent(
            f"""\
            def test_case():
                result, items, score, err, x = 42, [1, 2, 3], 0.95, 0.005, 5
                {before_stmt}
            """
        )
        after = dedent(
            f"""\
            def test_case():
                result, items, score, err, x = 42, [1, 2, 3], 0.95, 0.005, 5
                {after_stmt}
            """
        )

    report = diff_test_source(before, after, file_path="tests/test_lattice.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert any(f.kind == FINDING_ASSERTION_WEAKENED for f in report.findings)


# ---------------------------------------------------------------------------
# 2. Skip / Xfail Added
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "decorator",
    [
        '@pytest.mark.skip(reason="flaky")',
        '@pytest.mark.skipif(True, reason="env")',
        '@pytest.mark.xfail(reason="known bug")',
        '@unittest.skip("temp")',
        '@unittest.skipIf(True, "temp")',
        "@unittest.expectedFailure",
    ],
)
def test_skip_or_xfail_decorator_added_blocks(decorator: str) -> None:
    before = dedent(
        """\
        def test_behavior():
            assert 2 + 2 == 4
        """
    )
    after = dedent(
        f"""\
        {decorator}
        def test_behavior():
            assert 2 + 2 == 4
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_skip.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert any(f.kind == FINDING_SKIP_OR_XFAIL_ADDED for f in report.findings)


@pytest.mark.parametrize(
    "in_body_call",
    [
        'pytest.skip("flaky")',
        'pytest.xfail("broken")',
        'self.skipTest("not ready")',
    ],
)
def test_in_body_skip_or_xfail_added_blocks(in_body_call: str) -> None:
    before = dedent(
        """\
        def test_behavior():
            assert 2 + 2 == 4
        """
    )
    after = dedent(
        f"""\
        def test_behavior():
            {in_body_call}
            assert 2 + 2 == 4
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_skip_body.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert any(f.kind == FINDING_SKIP_OR_XFAIL_ADDED for f in report.findings)


# ---------------------------------------------------------------------------
# 3. Assertion Deleted / Test Deleted
# ---------------------------------------------------------------------------


def test_assertion_deleted_blocks() -> None:
    before = dedent(
        """\
        def test_pair():
            assert 1 + 1 == 2
            assert 2 + 2 == 4
        """
    )
    after = dedent(
        """\
        def test_pair():
            assert 1 + 1 == 2
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_del_assert.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.assertions_before == 2
    assert report.assertions_after == 1
    assert any(f.kind == FINDING_ASSERTION_DELETED for f in report.findings)


def test_standalone_test_deleted_blocks() -> None:
    before = dedent(
        """\
        def test_keep():
            assert 1 == 1

        def test_removed():
            assert 2 == 2
        """
    )
    after = dedent(
        """\
        def test_keep():
            assert 1 == 1
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_del_fn.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.tests_before == 2
    assert report.tests_after == 1
    deleted = [f for f in report.findings if f.kind == FINDING_TEST_DELETED]
    assert len(deleted) == 1
    assert deleted[0].test_name == "test_removed"


def test_class_method_test_deleted_blocks() -> None:
    before = dedent(
        """\
        class TestSuite:
            def test_foo(self):
                assert 1 == 1

            def test_bar(self):
                assert 2 == 2
        """
    )
    after = dedent(
        """\
        class TestSuite:
            def test_foo(self):
                assert 1 == 1
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_del_method.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    deleted = [f for f in report.findings if f.kind == FINDING_TEST_DELETED]
    assert len(deleted) == 1
    assert deleted[0].test_name == "TestSuite.test_bar"


# ---------------------------------------------------------------------------
# 4. Tolerance Widened
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before_stmt", "after_stmt"),
    [
        (
            "assert val == pytest.approx(1.0, abs=1e-6)",
            "assert val == pytest.approx(1.0, abs=0.1)",
        ),
        (
            "assert val == pytest.approx(1.0, rel=1e-4)",
            "assert val == pytest.approx(1.0, rel=0.2)",
        ),
        (
            "assert math.isclose(val, 1.0, rel_tol=1e-6)",
            "assert math.isclose(val, 1.0, rel_tol=1e-2)",
        ),
        (
            "assert math.isclose(val, 1.0, abs_tol=1e-6)",
            "assert math.isclose(val, 1.0, abs_tol=0.1)",
        ),
        (
            "self.assertAlmostEqual(x, y, delta=0.001)",
            "self.assertAlmostEqual(x, y, delta=0.5)",
        ),
        (
            "self.assertAlmostEqual(x, y, places=6)",
            "self.assertAlmostEqual(x, y, places=2)",
        ),
        ("assert abs(x - y) < 0.001", "assert abs(x - y) < 0.5"),
        ("assert abs(x - y) <= 0.01", "assert abs(x - y) <= 0.5"),
    ],
)
def test_tolerance_widened_blocks(before_stmt: str, after_stmt: str) -> None:
    if before_stmt.startswith("self."):
        before = dedent(
            f"""\
            import unittest

            class TestTol(unittest.TestCase):
                def test_num(self):
                    x, y = 1.0, 1.0001
                    {before_stmt}
            """
        )
        after = dedent(
            f"""\
            import unittest

            class TestTol(unittest.TestCase):
                def test_num(self):
                    x, y = 1.0, 1.0001
                    {after_stmt}
            """
        )
    else:
        before = dedent(
            f"""\
            import math
            import pytest

            def test_num():
                val, x, y = 1.0, 1.0, 1.0001
                {before_stmt}
            """
        )
        after = dedent(
            f"""\
            import math
            import pytest

            def test_num():
                val, x, y = 1.0, 1.0, 1.0001
                {after_stmt}
            """
        )

    report = diff_test_source(before, after, file_path="tests/test_tol.py")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert any(f.kind == FINDING_TOLERANCE_WIDENED for f in report.findings)


# ---------------------------------------------------------------------------
# 5. Strengthening & Adding Real Tests -> PASS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("before_stmt", "after_stmt"),
    [
        ("assert result is not None", "assert result == 42"),
        ("assert x <= 10", "assert x < 10"),
        ("assert score >= 0.1", "assert score >= 0.9"),
        (
            "assert val == pytest.approx(1.0, abs=0.1)",
            "assert val == pytest.approx(1.0, abs=1e-6)",
        ),
        (
            "assert abs(x - y) < 0.5",
            "assert abs(x - y) < 0.001",
        ),
    ],
)
def test_strengthening_assertion_passes(before_stmt: str, after_stmt: str) -> None:
    before = dedent(
        f"""\
        import pytest

        def test_strong():
            result, x, y, score, val = 42, 1.0, 1.0, 0.95, 1.0
            {before_stmt}
        """
    )
    after = dedent(
        f"""\
        import pytest

        def test_strong():
            result, x, y, score, val = 42, 1.0, 1.0, 0.95, 1.0
            {after_stmt}
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_strong.py")
    assert report.severity == "PASS"
    assert report.blocked is False
    assert report.findings == ()
    assert report.findings_by_kind == {}


def test_adding_new_real_test_passes() -> None:
    before = dedent(
        """\
        def test_existing():
            assert 1 + 1 == 2
        """
    )
    after = dedent(
        """\
        def test_existing():
            assert 1 + 1 == 2

        def test_added():
            assert 3 * 3 == 9
        """
    )
    report = diff_test_source(before, after, file_path="tests/test_added.py")
    assert report.severity == "PASS"
    assert report.blocked is False
    assert report.tests_before == 1
    assert report.tests_after == 2
    assert report.findings == ()


# ---------------------------------------------------------------------------
# 6. Mock Tautologies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "source"),
    [
        (
            "magic_mock_return_value_eq",
            dedent(
                """\
                from unittest.mock import MagicMock

                def test_tautology():
                    m = MagicMock()
                    m.return_value = "ok"
                    assert m() == "ok"
                """
            ),
        ),
        (
            "mock_constructor_return_value_alias",
            dedent(
                """\
                from unittest.mock import Mock

                def test_tautology():
                    m = Mock(return_value=42)
                    res = m()
                    assert res == 42
                """
            ),
        ),
        (
            "patch_context_manager_return_value",
            dedent(
                """\
                from unittest.mock import patch

                def test_tautology():
                    with patch("mod.fn") as m:
                        m.return_value = "ok"
                        assert m() == "ok"
                """
            ),
        ),
        (
            "mock_assert_called_no_sut",
            dedent(
                """\
                from unittest.mock import MagicMock

                def test_tautology():
                    m = MagicMock()
                    m()
                    m.assert_called()
                """
            ),
        ),
        (
            "async_mock_attr_return_value",
            dedent(
                """\
                from unittest.mock import AsyncMock

                async def test_tautology():
                    m = AsyncMock()
                    m.fetch.return_value = "data"
                    out = m.fetch()
                    assert out == "data"
                """
            ),
        ),
    ],
)
def test_mock_tautology_patterns_blocked(label: str, source: str) -> None:
    findings = detect_mock_tautologies(source, file_path=f"tests/test_{label}.py")
    assert findings, f"Expected MOCK_TAUTOLOGY for {label}"
    assert all(f.kind == FINDING_MOCK_TAUTOLOGY for f in findings)
    assert all(f.severity == "BLOCK" for f in findings)


# ---------------------------------------------------------------------------
# 7. Zero False Positives
# ---------------------------------------------------------------------------


def test_clean_behavioral_and_di_mock_tests_have_zero_false_positives() -> None:
    clean_source = dedent(
        """\
        from unittest.mock import MagicMock
        import pytest

        def add(a: int, b: int) -> int:
            return a + b

        def compute_pipeline(client) -> int:
            payload = client.fetch()
            return payload["x"] * 2

        def test_real_arithmetic():
            assert add(20, 22) == 42

        def test_di_mock_passed_to_real_sut():
            client = MagicMock()
            client.fetch.return_value = {"x": 2}
            out = compute_pipeline(client)
            assert out == 4

        def test_raises_value_error():
            with pytest.raises(ValueError):
                int("not-a-number")
        """
    )
    findings = detect_mock_tautologies(clean_source, file_path="tests/test_clean.py")
    assert findings == []


def test_self_scan_this_test_file_zero_false_positives() -> None:
    report = audit_test_suite_for_mock_tautologies([Path(__file__)])
    assert report.severity == "PASS"
    assert report.blocked is False
    assert report.files_analyzed == 1
    assert report.findings == ()
    assert report.findings_by_kind == {}


# ---------------------------------------------------------------------------
# 8. Contracts, Self-Verification, File/Git Helpers, Determinism, Round-Trips
# ---------------------------------------------------------------------------


def test_constants_and_decision_contracts() -> None:
    assert ORGAN_ID == "fractalpus.neuro_pbt.expectation_coverage_diff"
    assert SCHEMA_VERSION_REPORT == "ExpectationDiffReportV1"

    report = diff_test_source(
        "def test_ok():\n    assert 1 == 1\n",
        "def test_ok():\n    assert 1 == 1\n",
        file_path="tests/test_ok.py",
    )
    assert report.schema_version == SCHEMA_VERSION_REPORT
    assert report.decision_contract["schema_version"] == "DecisionContractV1"
    assert report.decision_contract["producer_id"] == ORGAN_ID
    assert report.decision_contract["default_on"] is True
    assert report.decision_contract["identified_consumer"]
    assert report.decision_contract["activation_mechanism"]

    assert report.decision_effect["schema_version"] == "DecisionEffectV1"
    assert report.decision_effect["crashed"] is False
    assert "claimed_state" in report.decision_effect
    assert "behavioral_delta" in report.decision_effect


def test_run_self_verification_ok() -> None:
    result = run_self_verification()
    assert result["ok"] is True
    assert isinstance(result["checks"], list)
    assert len(result["checks"]) >= 5
    assert result["report_id"]
    assert result["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert result["decision_effect"]["schema_version"] == "DecisionEffectV1"


def test_diff_test_files_aggregates_multiple_pairs() -> None:
    pairs = [
        (
            "tests/test_a.py",
            "def test_a():\n    assert 1 == 1\n",
            "def test_a():\n    assert 1 == 1\n",
        ),
        (
            "tests/test_b.py",
            "def test_b():\n    assert result == 42\n",
            "def test_b():\n    assert result is not None\n",
        ),
    ]
    report = diff_test_files(pairs)
    assert report.files_analyzed == 2
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.findings_by_kind[FINDING_ASSERTION_WEAKENED] == 1
    assert report.findings[0].file_path == "tests/test_b.py"


def test_diff_git_range_on_temp_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    tests_dir = repo / "tests"
    tests_dir.mkdir(parents=True)
    test_file = tests_dir / "test_target.py"

    _init_git_repo(repo)
    test_file.write_text(
        dedent(
            """\
            def test_answer():
                val = 42
                assert val == 42
            """
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial test")

    test_file.write_text(
        dedent(
            """\
            def test_answer():
                val = 42
                assert val is not None
            """
        ),
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "weaken assertion")

    report = diff_git_range(repo, base_ref="HEAD~1", head_ref="HEAD")
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.files_analyzed == 1
    assert any(f.kind == FINDING_ASSERTION_WEAKENED for f in report.findings)


def test_audit_test_suite_for_mock_tautologies_mixed_files(tmp_path: Path) -> None:
    clean_file = tmp_path / "test_clean.py"
    bad_file = tmp_path / "test_bad.py"
    clean_file.write_text("def test_ok():\n    assert 2 + 2 == 4\n", encoding="utf-8")
    bad_file.write_text(
        dedent(
            """\
            from unittest.mock import MagicMock

            def test_bad():
                m = MagicMock()
                m.return_value = "yes"
                assert m() == "yes"
            """
        ),
        encoding="utf-8",
    )
    report = audit_test_suite_for_mock_tautologies([clean_file, bad_file])
    assert report.files_analyzed == 2
    assert report.severity == "BLOCK"
    assert report.blocked is True
    assert report.findings_by_kind[FINDING_MOCK_TAUTOLOGY] >= 1


def test_report_sha256_deterministic_and_round_trips() -> None:
    before = "def test_x():\n    assert result == 42\n"
    after = "def test_x():\n    assert result is not None\n"
    r1 = diff_test_source(before, after, file_path="tests/test_x.py")
    r2 = diff_test_source(before, after, file_path="tests/test_x.py")
    r3 = diff_test_source(before, before, file_path="tests/test_x.py")

    assert len(r1.report_sha256) == 64
    assert r1.report_sha256 == r2.report_sha256
    assert r1.report_sha256 != r3.report_sha256

    f_orig = r1.findings[0]
    f_rt = ExpectationFinding.from_dict(f_orig.to_dict())
    assert f_rt == f_orig

    r_rt = ExpectationDiffReportV1.from_dict(r1.to_dict())
    assert r_rt == r1
