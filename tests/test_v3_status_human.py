"""Tests for fractalpus.status_reader.format_v3_status_human."""

from __future__ import annotations

from fractalpus.status_reader import SCHEMA_VERSION, format_v3_status_human


def _sample_view() -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "command": "fractalpus status",
        "mission": {"title": "Alpha Launch", "state": "active"},
        "progress": {"total": 4, "done": 2, "working": 1, "stuck": 1},
        "cost": {"state": "measured", "total_usd": 0.0},
        "blockers": [
            {
                "severity": "STUCK",
                "message": "Check failed with {'detail': 'boom'}",
                "fix": "fractalpus doctor",
            }
        ],
        "lanes": [
            {
                "name": "lane-1",
                "state": "WORK",
                "summary": "Running verification pcp_card {ok}",
            }
        ],
    }


def _assert_no_dict_repr(text: str) -> None:
    assert text.strip()
    assert "{" not in text
    assert "}" not in text


def test_raw_status_view_v1() -> None:
    out = format_v3_status_human(_sample_view())
    _assert_no_dict_repr(out)
    assert "Alpha Launch" in out
    assert "2/4 done, 1 working, 1 stuck" in out
    assert "$0.00 (verified free)" in out
    assert "[STUCK]" in out


def test_wrapper_with_status_reader() -> None:
    wrapper = {
        "ok": True,
        "mode": "v3",
        "status_reader": _sample_view(),
    }
    out = format_v3_status_human(wrapper)
    _assert_no_dict_repr(out)
    assert "Alpha Launch" in out
    assert "2/4 done" in out
    assert "lane-1" in out


def test_wrapper_with_summary_string() -> None:
    out = format_v3_status_human({"summary": "All checks green {'ok': True}"})
    _assert_no_dict_repr(out)
    assert "All checks green" in out
    assert "[OK]" in out


def test_wrapper_with_summary_dict_counts() -> None:
    out = format_v3_status_human(
        {
            "title": "Beta Wave",
            "summary": {"total": 5, "done": 3, "working": 2, "stuck": 0, "retries": 1},
        }
    )
    _assert_no_dict_repr(out)
    assert "Beta Wave" in out
    assert "3/5 done, 2 working, 0 stuck" in out
    assert "retries=1" in out


def test_wrapper_with_summary_dict_arbitrary_fields() -> None:
    out = format_v3_status_human(
        {
            "summary": {"passed": 10, "failed": 0, "meta": {"env": "win32"}},
        }
    )
    _assert_no_dict_repr(out)
    assert "passed: 10" in out
    assert "failed: 0" in out
    assert "env=win32" in out


def test_wrapper_with_summary_nested_status_view() -> None:
    out = format_v3_status_human({"summary": _sample_view()})
    _assert_no_dict_repr(out)
    assert "Alpha Launch" in out
    assert "2/4 done" in out


def test_fallback_unexpected_dict_shape() -> None:
    out = format_v3_status_human(
        {
            "health": "ok",
            "details": {"nested": {"flag": True}, "raw": "{'a': 1}"},
            "items": ["one", {"two": 2}],
        }
    )
    _assert_no_dict_repr(out)
    assert "health: ok" in out
    assert "nested=" in out
    assert "items:" in out


def test_empty_dict_fallback() -> None:
    out = format_v3_status_human({})
    _assert_no_dict_repr(out)
    assert "[OK]" in out
