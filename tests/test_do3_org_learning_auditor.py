"""Behavioral tests for cross-repo org learning uplift auditor and zombie detector."""

from __future__ import annotations

import json
import pathlib

from fractalpus.memory.org_learning_auditor import (
    DEFAULT_RECEIPT_REL_PATH,
    ORG_LEARNING_SCHEMA_VERSION,
    audit_org_learning,
)
from fractalpus.roles.outcomes import (
    OUTCOMES_REL_PATH,
    iter_role_outcome_summaries,
)


def _write_outcomes(repo_root: pathlib.Path, rows: list[dict[str, object]]) -> None:
    target = repo_root / OUTCOMES_REL_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(row) for row in rows]
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_cross_repo_uplift_and_zombie_detection(tmp_path: pathlib.Path) -> None:
    primary = tmp_path / "primary_repo"
    downstream = tmp_path / "downstream_repo"

    _write_outcomes(
        primary,
        [
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 100},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 100},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 100},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 100},
            {"role_id": "winner", "effective": False, "verified_pass": False, "scar_count": 1},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
        ],
    )
    _write_outcomes(
        downstream,
        [
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 50},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 50},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 50},
            {"role_id": "winner", "effective": True, "verified_pass": True, "tokens_saved": 50},
            {"role_id": "winner", "effective": False, "verified_pass": True},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
            {"role_id": "zombie", "effective": False, "verified_pass": False},
        ],
    )

    receipt = audit_org_learning(primary, [downstream])

    assert receipt["schema_version"] == ORG_LEARNING_SCHEMA_VERSION
    assert receipt["zombie_roles"] == ["zombie"]
    assert "winner" not in receipt["zombie_roles"]
    assert receipt["positive_uplift_roles"] == ["winner"]
    assert "zombie" not in receipt["positive_uplift_roles"]

    winner = receipt["roles"]["winner"]
    assert winner["invoked"] == 10
    assert winner["effective"] == 8
    assert winner["net_uplift"] > 0.0
    assert winner["per_repo"]["primary_repo"]["invoked"] == 5
    assert winner["per_repo"]["primary_repo"]["effective"] == 4
    assert winner["per_repo"]["downstream_repo"]["invoked"] == 5
    assert winner["per_repo"]["downstream_repo"]["effective"] == 4

    zombie = receipt["roles"]["zombie"]
    assert zombie["invoked"] == 6
    assert zombie["effective"] == 0
    assert zombie["net_uplift"] == 0.0
    assert zombie["per_repo"]["primary_repo"]["invoked"] == 3
    assert zombie["per_repo"]["downstream_repo"]["invoked"] == 3

    saved_path = primary / DEFAULT_RECEIPT_REL_PATH
    assert saved_path.is_file()
    saved = json.loads(saved_path.read_text(encoding="utf-8"))
    assert saved["schema_version"] == ORG_LEARNING_SCHEMA_VERSION
    assert saved["zombie_roles"] == ["zombie"]
    assert saved["positive_uplift_roles"] == ["winner"]


def test_below_threshold_zero_effective_not_flagged_as_zombie(tmp_path: pathlib.Path) -> None:
    primary = tmp_path / "primary_repo"
    _write_outcomes(
        primary,
        [
            {"role_id": "warmup_role", "effective": False, "verified_pass": False}
            for _ in range(4)
        ],
    )

    receipt = audit_org_learning(primary, write_receipt=False)

    assert receipt["zombie_roles"] == []
    assert receipt["positive_uplift_roles"] == []
    assert receipt["roles"]["warmup_role"]["invoked"] == 4
    assert receipt["roles"]["warmup_role"]["effective"] == 0
    assert receipt["roles"]["warmup_role"]["net_uplift"] == 0.0
    assert receipt["roles"]["warmup_role"]["is_zombie"] is False


def test_missing_or_empty_downstream_repo(tmp_path: pathlib.Path) -> None:
    primary = tmp_path / "primary_repo"
    missing = tmp_path / "does_not_exist"
    empty = tmp_path / "empty_repo"
    empty.mkdir()

    _write_outcomes(
        primary,
        [{"role_id": "solo", "effective": True, "verified_pass": True}],
    )

    receipt = audit_org_learning(primary, [missing, empty, primary], write_receipt=False)

    assert receipt["total_roles"] == 1
    assert receipt["total_invoked"] == 1
    assert receipt["total_effective"] == 1
    assert receipt["positive_uplift_roles"] == ["solo"]
    assert receipt["zombie_roles"] == []
    assert len(receipt["repos_scanned"]) == 3


def test_iter_role_outcome_summaries_deterministic(tmp_path: pathlib.Path) -> None:
    repo = tmp_path / "repo"
    _write_outcomes(
        repo,
        [
            {
                "role_id": "zeta",
                "effective": True,
                "verified_pass": True,
                "first_pass_ci": True,
                "tokens_used": 100,
                "tokens_saved": 25,
                "recorded_utc": "2027-01-01T00:00:01Z",
            },
            {
                "role_id": "alpha",
                "effective": False,
                "verified_pass": False,
                "scar_count": 2,
                "tokens_used": 50,
                "recorded_utc": "2027-01-01T00:00:02Z",
            },
        ],
    )

    summaries = list(iter_role_outcome_summaries(repo))
    assert [s["role_id"] for s in summaries] == ["alpha", "zeta"]
    assert summaries[0]["invoked"] == 1
    assert summaries[0]["scar_count"] == 2
    assert summaries[1]["effective"] == 1
    assert summaries[1]["first_pass_ci"] == 1
    assert summaries[1]["tokens_saved"] == 25
