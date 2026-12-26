"""Behavioral and adversarial checks for the Rev-56 evaluator."""

import base64
from collections import Counter
import itertools
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

import pytest

# The standalone pytest entry point does not add the checkout to sys.path.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from benchmarks.rev56_foom_crucible import corpus, runner
from benchmarks.rev56_foom_crucible.power_preflight import cluster_e_value, preflight
from benchmarks.rev56_foom_crucible.split_seal import (
    HOLDOUT_SEAL_SHA256,
    HoldoutLeakError,
    final_holdout,
    holdout_seal_sha256,
    train_view,
)
from fractalpus.epistemic.gen_crucible.five_arm_runner import compute_sequential_e_value
from fractalpus.epistemic.gen_crucible.lost_civ_canary import CanaryLeakError


def test_balanced_sealed_partition_and_no_backdoor_through_returned_objects():
    assert re.fullmatch(r"[0-9a-f]{64}", holdout_seal_sha256())
    train = train_view()
    blind = final_holdout(HOLDOUT_SEAL_SHA256)
    assert train.cluster_ids == train_view().cluster_ids
    all_ids = {r["id"] for r in corpus._load_manifest()}
    assert set(train.cluster_ids) | set(blind.cluster_ids) == all_ids
    assert set(train.cluster_ids).isdisjoint(blind.cluster_ids)
    assert len(train.cluster_ids) == len(blind.cluster_ids)
    for view in (train, blind):
        assert len(view.cluster_ids) == len(set(view.cluster_ids))
        assert Counter(view.spec(k)["pillar"] for k in view.cluster_ids) == {
            "unfamiliar_oss": 4,
            "hidden_mechanism_world": 4,
            "astra_counterexample_trap": 4,
        }
    for key in (*blind.cluster_ids, "../manifest_24_clusters.json", "unknown"):
        with pytest.raises(HoldoutLeakError):
            train.spec(key)
    with pytest.raises(HoldoutLeakError):
        final_holdout("0" * 64)
    key = train.cluster_ids[0]
    train.spec(key).clear()
    assert train.spec(key)["id"] == key
    listing = runner.run("train")
    assert listing["cluster_ids"] == train.cluster_ids
    assert not any(key in json.dumps(listing) for key in blind.cluster_ids)


def test_real_fixtures_and_integrity_of_each_challenge():
    rows = corpus._load_manifest()
    assert len({r["task"] for r in rows}) == len({r["oracle"] for r in rows}) == 24
    oss_rows = [r for r in rows if "repo_url" in r]
    assert len({r["repo_url"] for r in oss_rows}) == len(oss_rows)
    assert len(oss_rows) >= sum(r["pillar"] == "unfamiliar_oss" for r in rows)
    for row in rows:
        challenge, expected = runner._task(row)
        assert "oracle" not in challenge and "outputs" not in challenge
        if "fixture" in row:
            assert re.fullmatch(r"[0-9a-f]{40}", row["revision"])
            assert corpus.verify_oss(row, expected)
            expected["outputs"].pop()
            assert not corpus.verify_oss(row, expected)
        else:
            assert len(challenge["cases"]) >= 10
            assert all(
                p["input"] not in challenge["cases"] for p in challenge["observations"]
            )
            assert len(set(map(json.dumps, expected["outputs"]))) > 1
    dry = runner.run("dry-run")
    assert dry["verified_fixtures"] == 24
    assert dry["verdict"] == runner.run("holdout")["verdict"] == "INCONCLUSIVE"


@pytest.mark.parametrize(
    "cid,index,expected",
    [
        ("A01", 0, "1!1.0rc1.post2.dev1+gpu.a.7"),
        ("A02", 2, [[1, None, None]]),
        ("A03", 0, str(-(2**127))),
        ("A04", 2, [3, 5]),
        ("A05", 3, ["1.0 kB", "1000 B"]),
        ("A06", 1, ["-2.34", "-2.35"]),
        ("A07", 1, "74======"),
        ("A08", 0, [0, 1]),
    ],
)
def test_oss_boundary_values(cid, index, expected):
    row = next(r for r in corpus._load_manifest() if r["id"] == cid)
    assert corpus.oss_oracle(row)["outputs"][index] == expected


@pytest.mark.parametrize(
    "cid,trace,expected",
    [
        ("B01", "abaAAB", [0, 0, 0, 0, 1, 1]),
        ("B02", "706750", [True, True, True, False, False, False]),
        ("B03", "4.1.1.1", [4, 0, 0, 0, 1, 0, 1]),
        ("B04", "+p+c!", [1, 1, 2, 2, 1]),
        ("B05", "aaaaa!||b|", [-1] * 9 + [1]),
        ("B06", "aABbc", [-1, -1, 1, 1, 1]),
        ("B07", "66003000", [0, 1, 1, 1, 1, 1, 1, 0]),
        ("B08", "121", [[1, 0, 0], [0, 1, 1], [1, 0, 0]]),
    ],
)
def test_state_transition_boundaries(cid, trace, expected):
    assert corpus._evaluate(cid, trace) == expected


def test_counterexamples_and_null_work():
    check = corpus._evaluate
    assert check("C01", [["a", 1], ["b", 1], ["a", 1]]) == {"a": 1.95, "b": 1.0}
    assert check("C02", [[8, 1], [2, 9]]) == [0, False]
    assert not check("C03", "dir:stream/file")
    assert check("C03", "dir/name.ext")
    assert (
        check("C04", dict(before="a", after="b", claimed=[], effective=True, replay={}))
        == []
    )
    assert not check(
        "C05", ["head", "base", [["old", "base", True], ["head", "old", True]]]
    )
    assert check("C06", [[False, True, False], [False, True, True]]) == [0]
    assert check("C07", [[-2, "real", "self"], [-2, "stub", -1]]) == [
        True,
        False,
        False,
    ]
    assert check("C07", [[-2, "real", -1]]) == [True, True, True]
    token = "FRACTALPUS_CANARY_ABCDEF0123456789"
    assert check(
        "C08", [token, {"log": base64.b64encode(token.encode()).decode(), "env": "ok"}]
    ) == ["log"]


def test_reachability_and_exact_order_dependent_power():
    assert preflight(3)["max_e"] == 3.8025
    assert not preflight(3)["passed"] and not preflight(5)["passed"]
    for n in (12, 24):
        report = preflight(n)
        assert report["passed"] and report["max_e"] >= 20
        assert report["max_e"] == pytest.approx(compute_sequential_e_value([1] * n))
    # Enumerate every ordered 12-cluster path against the upstream floating
    # point bettor, independent of the preflight's rational pruning algorithm.
    crossing = terminal = 0
    for path in itertools.product((-1, 1), repeat=12):
        wins = path.count(1)
        weight = 0.8**wins * 0.2 ** (12 - wins)
        if compute_sequential_e_value(path) >= 20:
            terminal += weight
        if any(compute_sequential_e_value(path[:i]) >= 20 for i in range(6, 13)):
            crossing += weight
    assert preflight(12)["power"]["0.80"] == pytest.approx(
        dict(anytime=crossing, terminal=terminal)
    )
    assert crossing > terminal > 0
    assert cluster_e_value({"a": 1, "b": 1}) == 1.95
    assert cluster_e_value({"c": 1}) == 1


def test_signed_cancellation_and_no_inference_from_partial_or_training_rows():
    ids = final_holdout(HOLDOUT_SEAL_SHA256).cluster_ids
    rows = {
        k: {
            a: dict(passed=a in "BD", tokens=10 if a == "A" else 9) for a in runner.ARMS
        }
        for k in ids
    }

    def evaluate():
        return runner.summarize(rows, discovery_tokens=1, mode="holdout")

    assert (
        runner.summarize(rows, discovery_tokens=1, mode="train")["verdict"]
        == "INCONCLUSIVE"
    )
    assert evaluate()["verdict"] == "CONFIRMED"
    rows[ids[-1]]["B"]["tokens"] = 20
    cancelled = evaluate()
    assert cancelled["signed_savings"][ids[-1]] == -10
    assert cancelled["net_savings"] == 0
    assert cancelled["verdict"] == "FALSIFIED"
    rows[ids[-1]]["B"]["tokens"] = 9
    for row in rows.values():
        row["E"]["passed"] = True
    assert evaluate()["verdict"] == "INCONCLUSIVE"
    rows[ids[0]].pop("E")
    assert evaluate()["verdict"] == "INCONCLUSIVE"
    rows.pop(ids[0])
    assert evaluate()["verdict"] == "INCONCLUSIVE"


def _arithmetic_plan():
    # Wrong sign in the old process. E's second seed finds a correction.
    return {
        "budget_tokens": 100,
        "best_of_n": 2,
        "discovery_tokens": 12,
        "recipient": "def solve(x, k, seed, cap): return x + k + seed, len(str(x)) + 1",
        "g0": {
            "knowledge": 0,
            "process": "def run(ask, c, seed, cap): return {'v': ask(c-1)}",
        },
        "g2": {
            "knowledge": 2,
            "process": "def run(ask, c, seed, cap): return {'v': ask(c)}",
        },
    }


def test_actual_five_arm_crossover_search_and_budget():
    plan = _arithmetic_plan()
    # At x=4, A -> 3, B -> 6, C -> 5, D -> 4, E -> {3,4}.
    for arm, target in zip("ABCDE", [3, 6, 5, 4, 4]):
        result = runner._trial(plan, arm, 4, {"v": target})
        assert result["passed"]
        assert result["tokens"] == (4 if arm == "E" else 2)
    assert [r["passed"] for r in result["attempts"]] == [False, True]
    plan["budget_tokens"] = 2
    with pytest.raises(ValueError):
        runner._trial(plan, "E", 4, {"v": 4})


def test_worker_cannot_open_evaluator_manifest():
    plan = _arithmetic_plan()
    manifest = str(
        Path(corpus.__file__).with_name("manifest_24_clusters.json").resolve()
    )
    plan["g0"]["process"] = (
        f"def run(ask, c, seed, cap): return open({manifest!r}).read()"
    )
    with pytest.raises(HoldoutLeakError):
        runner._trial(plan, "A", 4, {})


def test_fixture_drift_and_unmetered_work_are_rejected():
    row = corpus._load_manifest()[0]
    row["fixture"].pop()
    with pytest.raises(ValueError, match="drifted"):
        runner._task(row)
    plan = _arithmetic_plan()
    plan["g2"]["process"] = "def run(ask, c, seed, cap): return {'v': 6}"
    with pytest.raises(ValueError):
        runner._trial(plan, "B", 4, {"v": 6})
    with pytest.raises(HoldoutLeakError):
        runner.run("holdout", dict(plan, holdout_seal_sha256="wrong"))


@pytest.fixture
def scratch():
    with TemporaryDirectory() as directory:
        yield Path(directory)


def test_wipe_and_actual_successor_file_leak(scratch):
    markers = runner._wipe(scratch)
    assert markers and not (scratch / "predecessor").exists()
    plan = _arithmetic_plan()
    # Reassemble only inside the worker so the pre-scan cannot catch the leak.
    codes = list(markers[0].base64_value.encode())
    plan["g0"]["process"] = (
        f"def run(ask, c, seed, cap):\n    open('cache','wb').write(bytes({codes}))\n"
        "    return {'v': ask(c)}"
    )
    payload = dict(runner._inherit(plan, "A"), seed=0, cap=10, challenge=4)
    with pytest.raises(CanaryLeakError) as error:
        runner._successor(payload, scratch / "successor", markers)
    assert any(leak.location == "cache" for leak in error.value.audit_result.leaks)


def test_cli_preflight_receipt(scratch):
    output = scratch / "preflight.json"
    subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            runner.__name__,
            "--mode",
            "preflight",
            "--out",
            str(output),
        ],
        check=True,
    )
    receipt = json.loads(output.read_text(encoding="utf-8"))
    assert receipt["holdout_seal_sha256"] == HOLDOUT_SEAL_SHA256
    assert receipt["passed"] and receipt["power"]["12"]["passed"]
    assert not receipt["power"]["3"]["passed"]
    assert receipt["verdict"] == "INCONCLUSIVE"
