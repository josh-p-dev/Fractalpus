"""Unit tests for fractalpus.causal_replay."""

from __future__ import annotations

import dataclasses
import random
import pytest

from fractalpus.causal_replay import (
    BlameScore,
    CausalNode,
    CausalSCM,
    DoublyRobustOPE,
    ExecutionDAG,
    LoggedTrace,
    OPEResult,
    VouchAuditReceipt,
    VouchContract,
    sanitize_text,
)


def _build_linear_dag() -> ExecutionDAG:
    """Build a simple 3-node DAG: x -> y -> z."""
    nodes = {
        "x": CausalNode(node_id="x", parents=(), value=2.0),
        "y": CausalNode(
            node_id="y",
            parents=("x",),
            mechanism=lambda vals, noise: 3.0 * vals["x"] + noise.get("y", 0.0),
            value=6.0,
        ),
        "z": CausalNode(
            node_id="z",
            parents=("y",),
            mechanism=lambda vals, noise: vals["y"] + 1.0 + noise.get("z", 0.0),
            value=7.0,
        ),
    }
    return ExecutionDAG(nodes=nodes, trace_id="trace-linear-1")


class TestSanitizeText:
    def test_strips_windows_and_posix_paths(self) -> None:
        win_user = "C:\\" + "Users\\alice"
        posix_home = "/" + "home/bob"
        raw = (
            f"Error in {win_user}\\secret_repo\\main.py "
            f"and {posix_home}/private-proj/app.py"
        )
        cleaned = sanitize_text(raw)
        assert win_user not in cleaned
        assert posix_home not in cleaned

    def test_strips_tokens_and_secrets(self) -> None:
        gh_tok = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz"
        ant_tok = "sk-" + "ant-api03-abcdef123456"
        raw = f"auth={gh_tok} token={ant_tok}"
        cleaned = sanitize_text(raw)
        assert ("ghp_" + "1234567890") not in cleaned
        assert ant_tok not in cleaned

    def test_strips_private_repo_names(self) -> None:
        gh_secret = "ghp_" + "secret1234567890abcdef"
        raw = f"https://{gh_secret}@github.com/private-org/private-secret-repo.git"
        cleaned = sanitize_text(raw)
        assert gh_secret not in cleaned


class TestExecutionDAG:
    def test_topological_order_valid(self) -> None:
        dag = _build_linear_dag()
        order = dag.topological_order()
        assert order.index("x") < order.index("y") < order.index("z")

    def test_cycle_rejection_raises_value_error(self) -> None:
        nodes = {
            "a": CausalNode(node_id="a", parents=("b",)),
            "b": CausalNode(node_id="b", parents=("a",)),
        }
        dag = ExecutionDAG(nodes=nodes, trace_id="cycle-2")
        with pytest.raises(ValueError):
            dag.topological_order()

    def test_self_loop_rejection_raises_value_error(self) -> None:
        nodes = {"a": CausalNode(node_id="a", parents=("a",))}
        dag = ExecutionDAG(nodes=nodes, trace_id="self-loop")
        with pytest.raises(ValueError):
            dag.topological_order()

    def test_to_dict_from_dict_roundtrip(self) -> None:
        dag = _build_linear_dag()
        data = dag.to_dict()
        restored = ExecutionDAG.from_dict(data)
        assert set(restored.nodes.keys()) == {"x", "y", "z"}
        assert restored.trace_id == "trace-linear-1"
        assert restored.topological_order() == dag.topological_order()


class TestCausalSCM:
    def test_do_intervention_propagates_downstream(self) -> None:
        dag = _build_linear_dag()
        scm = CausalSCM()
        intervened = scm.intervene(dag, do={"x": 5.0})
        assert intervened.nodes["x"].value == pytest.approx(5.0)
        assert intervened.nodes["y"].value == pytest.approx(15.0)
        assert intervened.nodes["z"].value == pytest.approx(16.0)

    def test_counterfactual_replay_returns_outcome_and_delta(self) -> None:
        dag = _build_linear_dag()
        scm = CausalSCM()
        result = scm.counterfactual_replay(
            dag,
            do={"y": 10.0},
            outcome_node="z",
            baseline_outcome=7.0,
        )
        assert isinstance(result, dict)
        # z = y + 1 = 11.0, delta = 11.0 - 7.0 = 4.0
        assert any(
            abs(float(v) - 11.0) < 1e-6 for v in result.values() if isinstance(v, (int, float))
        )

    def test_attribute_causal_blame_identifies_root_cause(self) -> None:
        # Root cause 'bad_tool' flips outcome to failure (1.0)
        nodes = {
            "bad_tool": CausalNode(node_id="bad_tool", parents=(), value=1.0),
            "benign": CausalNode(node_id="benign", parents=(), value=0.0),
            "outcome": CausalNode(
                node_id="outcome",
                parents=("bad_tool", "benign"),
                mechanism=lambda vals, _noise: 1.0 if vals["bad_tool"] > 0.5 else 0.0,
                value=1.0,
            ),
        }
        dag = ExecutionDAG(nodes=nodes, trace_id="blame-1")
        scm = CausalSCM()
        scores = scm.attribute_causal_blame(
            dag,
            outcome_node="outcome",
            candidate_nodes=["bad_tool", "benign"],
            baseline_values={"bad_tool": 0.0, "benign": 0.0},
            failure_predicate=lambda v: float(v) > 0.5,
        )
        assert len(scores) == 2
        assert all(isinstance(s, BlameScore) for s in scores)
        by_id = {s.node_id: s for s in scores}
        assert by_id["bad_tool"].shapley_value > by_id["benign"].shapley_value
        assert by_id["bad_tool"].is_root_cause is True


class TestDoublyRobustOPE:
    def test_dr_reduces_confounding_bias_vs_naive(self) -> None:
        """Confounded observational data where naive mean is biased, DR recovers true value."""
        rng = random.Random(123)
        traces: list[LoggedTrace] = []
        # True reward: y = 2.0 * x + (1.0 if action == "treat" else 0.0)
        # Target policy always picks "treat". True value under E[x]=0.5 is 2.0*0.5 + 1.0 = 2.0.
        # Confounding: when x=1 (high), logging policy mostly picks "control" (p_treat=0.2);
        # when x=0 (low), logging policy mostly picks "treat" (p_treat=0.8).
        # Naive average of "treat" traces over-represents x=0, biasing naive downward (~1.4).
        for i in range(400):
            x = 1.0 if rng.random() < 0.5 else 0.0
            p_treat = 0.2 if x == 1.0 else 0.8
            action = "treat" if rng.random() < p_treat else "control"
            propensity = p_treat if action == "treat" else (1.0 - p_treat)
            reward = 2.0 * x + (1.0 if action == "treat" else 0.0) + rng.gauss(0.0, 0.05)
            traces.append(
                LoggedTrace(
                    trace_id=f"t-{i}",
                    context={"x": x},
                    action=action,
                    propensity=propensity,
                    reward=reward,
                )
            )

        treat_rewards = [t.reward for t in traces if t.action == "treat"]
        naive_treat = sum(treat_rewards) / len(treat_rewards)
        true_value = 2.0

        ope = DoublyRobustOPE()
        res = ope.evaluate_counterfactual_policy(
            logged_traces=traces,
            target_policy=lambda _ctx: "treat",
            outcome_model=lambda ctx, act: 2.0 * ctx["x"] + (1.0 if act == "treat" else 0.0),
            min_ess=30.0,
            baseline_value=1.0,
            seed=42,
        )
        assert isinstance(res, OPEResult)
        assert abs(res.dr - true_value) < abs(naive_treat - true_value)
        assert abs(res.dr - true_value) < 0.2

    def test_fail_closed_low_ess_returns_inconclusive(self) -> None:
        traces = [
            LoggedTrace(
                trace_id=f"t-{i}",
                context={"x": i},
                action="a",
                propensity=0.5,
                reward=1.0,
            )
            for i in range(5)
        ]
        ope = DoublyRobustOPE()
        res = ope.evaluate_counterfactual_policy(
            logged_traces=traces,
            target_policy=lambda _ctx: "a",
            min_ess=30.0,
        )
        assert res.verdict == "INCONCLUSIVE"
        assert res.ess < 30.0

    def test_fail_closed_empty_traces_returns_inconclusive(self) -> None:
        ope = DoublyRobustOPE()
        res = ope.evaluate_counterfactual_policy(
            logged_traces=[],
            target_policy=lambda _ctx: "a",
        )
        assert res.verdict == "INCONCLUSIVE"
        assert res.n_traces == 0

    def test_fail_closed_extreme_clipping_returns_inconclusive(self) -> None:
        # Tiny propensities -> importance weights > clip_max -> high clipping_rate
        traces = [
            LoggedTrace(
                trace_id=f"t-{i}",
                context={"x": i},
                action="a",
                propensity=0.001,
                reward=1.0,
            )
            for i in range(50)
        ]
        ope = DoublyRobustOPE()
        res = ope.evaluate_counterfactual_policy(
            logged_traces=traces,
            target_policy=lambda _ctx: "a",
            min_ess=10.0,
            clip_max=20.0,
        )
        assert res.verdict == "INCONCLUSIVE"
        assert res.clipping_rate > 0.25


class TestVouchContract:
    def test_commit_and_audit_valid_contract(self) -> None:
        contract = VouchContract.commit_prediction(
            policy_name="p-test",
            intervention={"max_retries": 2},
            predicted_delta_tokens=-100.0,
            predicted_delta_latency_s=-0.5,
            predicted_delta_pass_rate=0.05,
            contract_id="vc-1",
        )
        receipt = VouchContract.audit_contract(
            contract,
            observed_outcome={
                "delta_tokens": -95.0,
                "delta_latency_s": -0.4,
                "delta_pass_rate": 0.05,
            },
        )
        assert isinstance(receipt, VouchAuditReceipt)

    def test_hash_tamper_rejected_fail_closed(self) -> None:
        contract = VouchContract.commit_prediction(
            policy_name="p-test",
            intervention={"max_retries": 2},
            predicted_delta_tokens=-100.0,
            predicted_delta_latency_s=-0.5,
            predicted_delta_pass_rate=0.05,
            contract_id="vc-tamper",
        )
        # Tamper with a predicted field without updating hash
        tampered = dataclasses.replace(contract, predicted_delta_pass_rate=0.99)
        receipt = VouchContract.audit_contract(
            tampered,
            observed_outcome={
                "delta_tokens": -100.0,
                "delta_latency_s": -0.5,
                "delta_pass_rate": 0.05,
            },
        )
        assert receipt.hash_verified is False
        assert receipt.status == "TAMPERED"
