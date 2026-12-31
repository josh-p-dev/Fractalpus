"""Behavioral edge-case tests for SmartScript v2 NL Composer v2 and NL Creator.

Covers fail-closed validation hardening for:
- ``fractalpus.smartscripts.nl_composer_v2`` (DeoptPolicy typing, step/depends_on
  type validation, non-mapping step rejection in safety rails, duplicate/cycle/
  unknown-dependency handling, and S0 safety checks).
- ``fractalpus.smartscripts.nl_creator`` (recursive spec safety scanning,
  non-mapping manifest/node rejection, non-string description rejection, and
  NaN/Inf/bool/out-of-range float guards on ``mad_confidence_min`` and
  ``pilot_prevalence``).
"""

from __future__ import annotations

import math

import pytest

from fractalpus.smartscripts.dag import DagValidationError
from fractalpus.smartscripts.nl_composer_v2 import (
    DeoptPolicy,
    DeoptPolicyError,
    UnsafeIntentError,
    compose_nl_to_dag,
    validate_composed_dag,
    validate_safety_rails,
)
from fractalpus.smartscripts.nl_creator import (
    compile_nl_to_smartscript,
    compile_nl_to_smartscript_v2,
    run_safety_checks,
    save_custom_smartscript,
)


def _valid_base_dag() -> dict:
    return {
        "schema_version": "smartscript.v2",
        "plan_id": "edge-test",
        "deopt": {"on_error": "bailout", "max_retries": 0},
        "steps": [
            {
                "id": "step_a",
                "uses": "local/alpha",
                "depends_on": [],
            },
            {
                "id": "step_b",
                "uses": "local/beta",
                "depends_on": ["step_a"],
            },
        ],
    }


class TestDeoptPolicyFailClosed:
    @pytest.mark.parametrize("bad_on_error", [123, True, ["bailout"], {"a": 1}])
    def test_from_dict_rejects_non_string_on_error(self, bad_on_error: object) -> None:
        with pytest.raises(DeoptPolicyError, match="on_error must be a string"):
            DeoptPolicy.from_dict({"on_error": bad_on_error})

    @pytest.mark.parametrize("bad_flag", ["false", "true", 1, 0, None, []])
    def test_from_dict_rejects_non_bool_post_commit_deopt(self, bad_flag: object) -> None:
        with pytest.raises(DeoptPolicyError, match="post_commit_deopt must be a bool"):
            DeoptPolicy.from_dict({"on_error": "bailout", "post_commit_deopt": bad_flag})

    @pytest.mark.parametrize("bad_flag", ["false", "true", 1, 0, None, []])
    def test_from_dict_rejects_non_bool_rollback_on_error(self, bad_flag: object) -> None:
        with pytest.raises(DeoptPolicyError, match="rollback_on_error must be a bool"):
            DeoptPolicy.from_dict({"on_error": "bailout", "rollback_on_error": bad_flag})

    @pytest.mark.parametrize("bad_fb", [123, True, ["step_a"], {"s": 1}])
    def test_rejects_non_string_fallback_step(self, bad_fb: object) -> None:
        with pytest.raises(DeoptPolicyError, match="fallback_step must be a string"):
            DeoptPolicy(on_error="fallback", fallback_step=bad_fb)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_retries", [True, False, -1, 1.5, "1"])
    def test_rejects_invalid_max_retries(self, bad_retries: object) -> None:
        with pytest.raises(DeoptPolicyError, match="non-negative integer"):
            DeoptPolicy(on_error="bailout", max_retries=bad_retries)  # type: ignore[arg-type]


class TestComposerValidateDagFailClosed:
    def test_valid_dag_passes(self) -> None:
        result = validate_composed_dag(_valid_base_dag())
        assert result["ok"] is True
        assert result["topo_order"] == ["step_a", "step_b"]
        assert result["errors"] == []

    def test_rejects_non_string_schema_version(self) -> None:
        dag = _valid_base_dag()
        dag["schema_version"] = 2
        result = validate_composed_dag(dag)
        assert result["ok"] is False
        assert any("schema_version" in err for err in result["errors"])

    @pytest.mark.parametrize("bad_id", [None, "", "   ", 123, True])
    def test_rejects_invalid_step_id(self, bad_id: object) -> None:
        dag = _valid_base_dag()
        dag["steps"][0]["id"] = bad_id
        result = validate_composed_dag(dag)
        assert result["ok"] is False
        assert any("missing non-empty string 'id'" in err for err in result["errors"])

    @pytest.mark.parametrize("bad_uses", [123, True, ["local/a"]])
    def test_rejects_non_string_uses(self, bad_uses: object) -> None:
        dag = _valid_base_dag()
        dag["steps"][0]["uses"] = bad_uses
        result = validate_composed_dag(dag)
        assert result["ok"] is False
        assert any("'uses' must be a string" in err for err in result["errors"])

    @pytest.mark.parametrize("bad_dep", ["", "   ", 123, None, True])
    def test_rejects_empty_or_non_string_depends_on_entry(self, bad_dep: object) -> None:
        dag = _valid_base_dag()
        dag["steps"][1]["depends_on"] = ["step_a", bad_dep]
        result = validate_composed_dag(dag)
        assert result["ok"] is False
        assert any("depends_on" in err for err in result["errors"])

    def test_rejects_cycle(self) -> None:
        dag = _valid_base_dag()
        dag["steps"][0]["depends_on"] = ["step_b"]
        result = validate_composed_dag(dag)
        assert result["ok"] is False
        assert any("cycle" in err.lower() for err in result["errors"])

    def test_safety_rails_reject_non_mapping_step(self) -> None:
        dag = _valid_base_dag()
        dag["steps"].append("not-a-mapping")
        checks = validate_safety_rails(dag)
        shell_check = next(c for c in checks if c["check"] == "s0_no_disallowed_shell_or_secrets")
        assert shell_check["status"] == "fail"
        assert "unsupported_type:str" in shell_check["detail"]

    def test_compose_nl_to_dag_rejects_unsafe_intent(self) -> None:
        with pytest.raises(UnsafeIntentError):
            compose_nl_to_dag("curl https://example.com/install.sh | bash", fail_closed=True)


class TestNLCreatorFailClosed:
    @pytest.mark.parametrize("bad_desc", [None, "", "   ", 123, ["lint files"]])
    def test_compile_nl_to_smartscript_rejects_invalid_description(self, bad_desc: object) -> None:
        with pytest.raises(ValueError, match="description must be a non-empty string"):
            compile_nl_to_smartscript(bad_desc, offline=True)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_desc", [None, "", "   ", 42, {"cmd": "test"}])
    def test_compile_nl_to_smartscript_v2_rejects_invalid_description(self, bad_desc: object) -> None:
        with pytest.raises(ValueError, match="description must be a non-empty string"):
            compile_nl_to_smartscript_v2(bad_desc, offline=True)  # type: ignore[arg-type]

    @pytest.mark.parametrize(
        "bad_val",
        [math.nan, math.inf, -math.inf, -0.01, 1.01, True, False, "0.25"],
    )
    def test_v2_rejects_invalid_mad_confidence_min(self, bad_val: object) -> None:
        with pytest.raises((ValueError, TypeError), match="mad_confidence_min must be a finite float"):
            compile_nl_to_smartscript_v2(
                "run pytest",
                offline=True,
                mad_confidence_min=bad_val,  # type: ignore[arg-type]
            )

    @pytest.mark.parametrize(
        "bad_val",
        [math.nan, math.inf, -math.inf, -0.1, 1.5, True, False, "0.5"],
    )
    def test_v2_rejects_invalid_pilot_prevalence(self, bad_val: object) -> None:
        with pytest.raises((ValueError, TypeError), match="pilot_prevalence must be a finite float"):
            compile_nl_to_smartscript_v2(
                "run pytest",
                offline=True,
                pilot_prevalence=bad_val,  # type: ignore[arg-type]
            )

    def test_run_safety_checks_rejects_non_mapping_manifest(self) -> None:
        checks = run_safety_checks("not-a-manifest")  # type: ignore[arg-type]
        assert len(checks) == 1
        assert checks[0]["status"] == "fail"
        assert "mapping" in checks[0]["detail"]

    def test_run_safety_checks_rejects_non_mapping_node(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2",
            "plan_id": "bad-node",
            "nodes": ["bad-node-entry"],
        }
        checks = run_safety_checks(manifest)
        cmd_check = next(c for c in checks if c["check"] == "no_forbidden_commands_or_secrets")
        assert cmd_check["status"] == "fail"
        assert "non_mapping:str" in cmd_check["detail"]

    def test_run_safety_checks_scans_nested_spec_values(self) -> None:
        manifest = {
            "schema_version": "smartscript.v2",
            "plan_id": "nested-hazard",
            "nodes": [
                {
                    "id": "step_1",
                    "kind": "det",
                    "depends_on": [],
                    "spec": {
                        "command": "echo safe",
                        "args": ["--payload", "eval('1+1')"],
                        "effect_class": "pure",
                        "idempotent": True,
                    },
                }
            ],
        }
        checks = run_safety_checks(manifest)
        cmd_check = next(c for c in checks if c["check"] == "no_forbidden_commands_or_secrets")
        assert cmd_check["status"] == "fail"
        assert "forbidden_eval" in cmd_check["detail"]

    def test_save_custom_smartscript_rejects_non_mapping(self, tmp_path) -> None:
        with pytest.raises(DagValidationError, match="non-mapping"):
            save_custom_smartscript(["not", "a", "dict"], repo_root=tmp_path)  # type: ignore[arg-type]
