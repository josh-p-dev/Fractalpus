"""CLI ergonomics tests for `scripts/graveyard_graph.py`."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import graveyard_graph as gg  # noqa: E402


def _get_subparser(parser: argparse.ArgumentParser, name: str) -> argparse.ArgumentParser:
    for action in parser._subparsers._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices[name]
    raise AssertionError(f"Subparser {name!r} not found")


def test_build_parser_prog_renders_in_help_and_record_help(
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = gg.build_parser(prog="fractalpus graveyard")

    with pytest.raises(SystemExit) as exc_top:
        parser.parse_args(["--help"])
    assert exc_top.value.code == 0
    top_help = capsys.readouterr().out
    assert "usage: fractalpus graveyard" in top_help

    with pytest.raises(SystemExit) as exc_rec:
        parser.parse_args(["record", "--help"])
    assert exc_rec.value.code == 0
    rec_help = capsys.readouterr().out
    assert "usage: fractalpus graveyard record" in rec_help


def test_record_help_lists_choices_and_receipt_mapping() -> None:
    parser = gg.build_parser(prog="fractalpus graveyard")
    rec_parser = _get_subparser(parser, "record")
    rec_help = rec_parser.format_help()

    for source in ("astra_catch", "ci_failure", "deopt_bailout", "manual", "tool_failure"):
        assert source in rec_help
    for severity in ("P0", "P1", "P2"):
        assert severity in rec_help
    for trust_tier in sorted(gg.VALID_GRAVEYARD_TRUST_TIERS):
        assert trust_tier in rec_help
    assert "--receipt" in rec_help
    assert "falsifying_receipt" in rec_help

    # Every record option (except built-in help) has non-empty help text.
    for action in rec_parser._actions:
        if action.dest == "help":
            continue
        assert action.help and action.help.strip(), f"Missing help text for {action.option_strings}"


@pytest.mark.parametrize(
    "argv",
    [
        ["record", "--symptom", "boom", "--source", "not_a_source"],
        ["record", "--symptom", "boom", "--severity", "P9"],
        ["record", "--symptom", "boom", "--trust-tier", "fake_tier"],
    ],
)
def test_record_invalid_choices_rejected_by_argparse(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    parser = gg.build_parser(prog="fractalpus graveyard")
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(argv)
    assert exc.value.code == 2
    stderr = capsys.readouterr().err
    assert "invalid choice" in stderr


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (["calc_cli discount"], ["calc_cli", "discount"]),
        (["calc_cli,discount"], ["calc_cli", "discount"]),
        (["calc_cli, discount  retry"], ["calc_cli", "discount", "retry"]),
        (["calc_cli", "discount"], ["calc_cli", "discount"]),
        (["  Calc_CLI ,\tDiscount\nretry  "], ["calc_cli", "discount", "retry"]),
    ],
)
def test_normalize_keywords_splits_commas_and_whitespace(
    raw: list[str],
    expected: list[str],
) -> None:
    assert gg.normalize_keywords(raw) == expected


def test_consult_matches_equivalently_across_keyword_forms(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    gy = tmp_path / "graveyard.jsonl"
    gy.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "scar-calc",
                        "signature": "calc_cli discount retry bug",
                        "symptom_pattern": "calc_cli discount retry failed",
                        "trust_tier": "receipt_verified",
                    }
                ),
                json.dumps(
                    {
                        "id": "scar-other",
                        "signature": "unrelated topic",
                        "symptom_pattern": "nothing matches here",
                        "trust_tier": "receipt_verified",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    keyword_invocations = [
        (["--keywords", "calc_cli discount"], ["calc_cli", "discount"]),
        (["--keywords", "calc_cli,discount"], ["calc_cli", "discount"]),
        (["--keywords", "calc_cli, discount  retry"], ["calc_cli", "discount", "retry"]),
        (["--keywords", "calc_cli", "--keywords", "discount"], ["calc_cli", "discount"]),
    ]

    for kw_args, expected_kws in keyword_invocations:
        rc_main = gg.main(
            ["consult", *kw_args, "--repo-root", str(tmp_path), "--graveyard-path", str(gy), "--json"]
        )
        assert rc_main == 0
        main_data = json.loads(capsys.readouterr().out)
        assert main_data["keywords"] == expected_kws
        assert [m["id"] for m in main_data["matches"]["graveyard"]] == ["scar-calc"]
        assert main_data["matches"]["graveyard"][0]["matched_keywords"] == expected_kws

        rc_consult = gg.consult_main(
            [*kw_args, "--repo-root", str(tmp_path), "--graveyard-path", str(gy), "--json"]
        )
        assert rc_consult == 0
        consult_data = json.loads(capsys.readouterr().out)
        assert consult_data == main_data


def test_consult_help_documents_comma_and_whitespace_keywords() -> None:
    main_consult_help = _get_subparser(gg.build_parser(), "consult").format_help().lower()
    standalone_consult_help = gg.build_consult_parser().format_help().lower()

    for help_text in (main_consult_help, standalone_consult_help):
        assert "--keywords" in help_text
        assert "comma" in help_text
        assert "whitespace" in help_text
        assert "repeat" in help_text
