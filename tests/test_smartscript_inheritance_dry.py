"""Behavioral tests for composable SmartScript base, mixins & declarative extends."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import jev_s1_adapter
from fractalpus.smartscripts.base import SmartScript, SmartScriptRunReceipt
from fractalpus.smartscripts.dag import ACTIVE_NODE_KINDS, PLAN_SCHEMA_VERSION
from fractalpus.smartscripts.mixins import (
    DEFAULT_BASES_DIR,
    AirgapSafeMixin,
    CuriousS2Mixin,
    DoctrineGroundedMixin,
    InheritanceCycleError,
    TemplateNotFoundError,
    resolve_smartscript_inheritance,
)
from fractalpus.storage_io import sha256_canonical


@pytest.fixture(autouse=True)
def _clean_global_hooks() -> Any:
    SmartScript.clear_global_hooks()
    yield
    SmartScript.clear_global_hooks()


class _FakeEngine:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run(
        self,
        *,
        goal: str,
        context: dict[str, Any] | None = None,
        initial_files: list[str] | None = None,
        output_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        call = {
            "goal": goal,
            "context": dict(context or {}),
            "initial_files": list(initial_files) if initial_files is not None else None,
            "output_schema": dict(output_schema) if output_schema is not None else None,
        }
        self.calls.append(call)
        return {"ok": True, "goal": goal, "initial_files": call["initial_files"]}


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def test_stack_wide_dry_propagation_python_and_declarative(tmp_path: Path) -> None:
    """Adding one global hook or one base template step propagates to all 3 scripts."""

    class AlphaScript(SmartScript):
        name = "alpha"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            val = self.run_s0("compute", lambda x: x + 1, ctx["inputs"]["n"])
            return {"value": val}

    class BetaScript(SmartScript):
        name = "beta"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            val = self.run_s0("compute", lambda x: x * 2, ctx["inputs"]["n"])
            return {"value": val}

    class GammaScript(SmartScript):
        name = "gamma"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            val = self.run_s0("compute", lambda x: x - 1, ctx["inputs"]["n"])
            return {"value": val}

    seen_before_run: list[str] = []

    def telemetry_middleware(script: SmartScript, ctx: dict[str, Any]) -> None:
        seen_before_run.append(script.name)
        ctx["telemetry"]["global_middleware_tag"] = "propagated-v1"

    def step_audit(script: SmartScript, step_id: str, result: Any, ctx: dict[str, Any]) -> None:
        ctx["telemetry"].setdefault("audited_steps", []).append(f"{script.name}:{step_id}")

    SmartScript.register_global_hook("before_run", telemetry_middleware)
    SmartScript.register_global_hook("after_step", step_audit)

    for cls in (AlphaScript, BetaScript, GammaScript):
        receipt = cls(repo_root=tmp_path).execute({"n": 5})
        assert isinstance(receipt, SmartScriptRunReceipt)
        assert receipt.status == "ok"
        assert receipt.telemetry["global_middleware_tag"] == "propagated-v1"
        assert f"{cls.name}:compute" in receipt.telemetry["audited_steps"]
        assert any("telemetry_middleware" in h for h in receipt.hooks_fired)
        assert receipt.signature_sha256

    assert seen_before_run == ["alpha", "beta", "gamma"]

    # Declarative propagation via temp override of base-3gear-core
    base_dir = tmp_path / "bases"
    base_manifest = json.loads(
        (DEFAULT_BASES_DIR / "base-3gear-core.smartscript.json").read_text(encoding="utf-8")
    )
    base_manifest.setdefault("params", {})["global_dry_flag"] = "enabled-once"
    base_manifest.setdefault("nodes", []).append(
        {"id": "s_global_audit", "kind": "det", "action": "audit_receipt"}
    )
    _write_json(base_dir / "base-3gear-core.smartscript.json", base_manifest)

    for child_id in ("script-one", "script-two", "script-three"):
        manifest = {
            "schema_version": PLAN_SCHEMA_VERSION,
            "id": child_id,
            "extends": "base-3gear-core",
            "mixins": ["mixin-doctrine-grounded", "mixin-airgap-safe", "mixin-curious-s2"],
        }
        resolved = resolve_smartscript_inheritance(manifest, search_dirs=[base_dir, DEFAULT_BASES_DIR])
        assert resolved["params"]["global_dry_flag"] == "enabled-once"
        node_ids = [n["id"] for n in resolved["nodes"]]
        assert "s_global_audit" in node_ids
        assert resolved["_inheritance_chain"][-1] == child_id
        assert "extends" not in resolved
        assert "mixins" not in resolved


def test_register_global_hook_rejects_unknown_stage() -> None:
    with pytest.raises(ValueError):
        SmartScript.register_global_hook("not_a_stage", lambda *a: None)


def test_cycle_detection_direct_and_transitive() -> None:
    direct = {
        "a": {"id": "a", "extends": "a"},
    }
    with pytest.raises(InheritanceCycleError):
        resolve_smartscript_inheritance(direct["a"], registry=direct)

    transitive = {
        "a": {"id": "a", "extends": "b"},
        "b": {"id": "b", "extends": "c"},
        "c": {"id": "c", "extends": "a"},
    }
    with pytest.raises(InheritanceCycleError):
        resolve_smartscript_inheritance(transitive["a"], registry=transitive)

    mixin_cycle = {
        "m1": {"id": "m1", "mixins": ["m2"]},
        "m2": {"id": "m2", "extends": "m1"},
    }
    with pytest.raises(InheritanceCycleError):
        resolve_smartscript_inheritance(mixin_cycle["m1"], registry=mixin_cycle)


def test_missing_template_raises_not_found() -> None:
    with pytest.raises(TemplateNotFoundError):
        resolve_smartscript_inheritance(
            {"id": "orphan", "extends": "does-not-exist-anywhere"},
            registry={},
            search_dirs=[],
        )


def test_merge_override_order_deep_merge_and_non_mutation() -> None:
    registry = {
        "base": {
            "schema_version": PLAN_SCHEMA_VERSION,
            "id": "base",
            "params": {"nested": {"a": 1, "b": 2}, "keep": True},
            "env": {"MODE": "base"},
            "hooks": {"before_run": ["base_hook"]},
            "metadata": {"tier": "base", "tags": ["core"]},
            "nodes": [
                {"id": "n1", "kind": "det", "value": "base-n1"},
                {"id": "n2", "kind": "det", "value": "base-n2"},
            ],
            "steps": [
                {"step_id": "st1", "desc": "base-st1"},
                {"step_id": "st2", "desc": "base-st2"},
            ],
        },
        "mix-left": {
            "id": "mix-left",
            "params": {"nested": {"b": 20, "c": 30}},
            "metadata": {"order": "left"},
            "nodes": [{"id": "n2", "kind": "det", "value": "left-n2"}],
        },
        "mix-right": {
            "id": "mix-right",
            "params": {"nested": {"c": 300}},
            "metadata": {"order": "right"},
            "nodes": [
                {"id": "n2", "kind": "det", "value": "right-n2"},
                {"id": "n3", "kind": "det", "value": "right-n3"},
            ],
        },
    }
    child = {
        "id": "child",
        "extends": "base",
        "mixins": ["mix-left", "mix-right"],
        "params": {"nested": {"d": 4}},
        "nodes": [{"id": "n1", "kind": "det", "value": "child-n1"}],
        "steps": [{"step_id": "st1", "desc": "child-st1"}],
    }
    snapshot_registry = copy.deepcopy(registry)
    snapshot_child = copy.deepcopy(child)

    resolved = resolve_smartscript_inheritance(child, registry=registry)

    assert registry == snapshot_registry
    assert child == snapshot_child
    assert resolved["_inheritance_chain"] == ["base", "mix-left", "mix-right", "child"]
    assert resolved["params"] == {"nested": {"a": 1, "b": 20, "c": 300, "d": 4}, "keep": True}
    assert resolved["env"] == {"MODE": "base"}
    assert resolved["metadata"]["tier"] == "base"
    assert resolved["metadata"]["order"] == "right"
    assert [n["id"] for n in resolved["nodes"]] == ["n1", "n2", "n3"]
    assert resolved["nodes"][0]["value"] == "child-n1"
    assert resolved["nodes"][1]["value"] == "right-n2"
    assert resolved["nodes"][2]["value"] == "right-n3"
    assert [s["step_id"] for s in resolved["steps"]] == ["st1", "st2"]
    assert resolved["steps"][0]["desc"] == "child-st1"


def test_doctrine_grounded_mixin_loads_and_handles_missing(tmp_path: Path) -> None:
    class DoctrineScript(DoctrineGroundedMixin, SmartScript):
        name = "doc-check"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"doctrine": ctx.get("doctrine")}

    # Missing DOCTRINE.json -> {}
    r_missing = DoctrineScript(repo_root=tmp_path).execute()
    assert r_missing.status == "ok"
    assert r_missing.outputs["doctrine"] == {}

    # Present DOCTRINE.json -> loaded
    doctrine_payload = {"version": "1.0", "pillars": ["Programs", "Intelligence", "Experience"]}
    _write_json(tmp_path / "docs" / "DOCTRINE.json", doctrine_payload)
    r_present = DoctrineScript(repo_root=tmp_path).execute()
    assert r_present.status == "ok"
    assert r_present.outputs["doctrine"] == doctrine_payload


def test_airgap_safe_mixin_redacts_secrets_and_local_paths(tmp_path: Path) -> None:
    synth_openai = "sk-" + "aB12" * 7
    synth_gh = "gh" + "p_" + "xY90" * 9
    synth_win_secret = "\\".join(["C:", "Users", "alice", "secret", "file.txt"])
    synth_win_docs = "\\".join(["C:", "Users", "alice", "Documents", "notes.md"])
    synth_linux_path = "/".join(["", "home", "bob", "project", "token.txt"])

    class LeakyScript(AirgapSafeMixin, SmartScript):
        name = "leaky"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            ctx["telemetry"]["user_home"] = synth_win_secret
            ctx["telemetry"]["api_key"] = "super-secret-value-123"
            return {
                "openai_like": synth_openai,
                "github_like": synth_gh,
                "win_path": synth_win_docs,
                "linux_path": synth_linux_path,
                "nested": {"api_key": "inline-secret-value"},
                "safe_field": "hello-world",
            }

    receipt = LeakyScript(repo_root=tmp_path).execute()
    assert receipt.status == "ok"
    serialized_out = json.dumps(receipt.outputs)
    serialized_tel = json.dumps(receipt.telemetry)

    assert synth_openai not in serialized_out
    assert synth_gh not in serialized_out
    assert "alice" not in serialized_out.lower()
    assert "bob" not in serialized_out.lower()
    assert "inline-secret-value" not in serialized_out
    assert receipt.outputs["safe_field"] == "hello-world"
    assert "alice" not in serialized_tel.lower()
    assert "super-secret-value-123" not in serialized_tel


def test_curious_s2_mixin_merges_context_and_initial_files(tmp_path: Path) -> None:
    class ExplorerScript(CuriousS2Mixin, SmartScript):
        name = "explorer"
        default_initial_files = ("README.md", "docs/ARCHITECTURE.md")
        curiosity_context = {"exploration_mode": "deep", "shared": "from-mixin"}

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return self.run_s2(
                "explore",
                "Inspect smartscript architecture",
                context={"shared": "from-caller", "task": "audit"},
                initial_files=["docs/ARCHITECTURE.md", "fractalpus/smartscripts/base.py"],
            )

    fake = _FakeEngine()
    receipt = ExplorerScript(repo_root=tmp_path, engine=fake).execute()
    assert receipt.status == "ok"
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["context"] == {
        "exploration_mode": "deep",
        "shared": "from-caller",
        "task": "audit",
    }
    assert call["initial_files"] == [
        "README.md",
        "docs/ARCHITECTURE.md",
        "fractalpus/smartscripts/base.py",
    ]


def test_shipped_base_templates_are_valid_smartscript_v2() -> None:
    expected = (
        "base-3gear-core.smartscript.json",
        "mixin-doctrine-grounded.smartscript.json",
        "mixin-airgap-safe.smartscript.json",
        "mixin-curious-s2.smartscript.json",
    )
    for fname in expected:
        path = DEFAULT_BASES_DIR / fname
        assert path.is_file(), f"Missing shipped template: {path}"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data["schema_version"] == PLAN_SCHEMA_VERSION
        for node in data.get("nodes", []):
            assert node["kind"] in ACTIVE_NODE_KINDS

    resolved = resolve_smartscript_inheritance(
        {
            "schema_version": PLAN_SCHEMA_VERSION,
            "id": "demo-composed",
            "extends": "base-3gear-core",
            "mixins": ["mixin-doctrine-grounded", "mixin-airgap-safe", "mixin-curious-s2"],
        }
    )
    assert resolved["_inheritance_chain"] == [
        "base-3gear-core",
        "mixin-doctrine-grounded",
        "mixin-airgap-safe",
        "mixin-curious-s2",
        "demo-composed",
    ]
    assert resolved["metadata"]["doctrine_grounded"] is True
    assert resolved["metadata"]["airgap_safe"] is True
    assert resolved["metadata"]["curious_s2"] is True


def test_run_s0_s1_s2_and_receipt_signature_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured_s1: dict[str, Any] = {}

    def fake_ask_s1_pack(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        captured_s1["state"] = state
        captured_s1["questions"] = questions
        captured_s1["kwargs"] = kwargs
        return {"status": "ok", "tri_state": "act"}

    monkeypatch.setattr(jev_s1_adapter, "ask_s1_pack", fake_ask_s1_pack)

    class ThreeGearScript(SmartScript):
        name = "three-gear"
        version = "2.1.0"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            s0 = self.run_s0("facts", lambda: {"items": 3})
            s1 = self.run_s1(
                "gate",
                "triage",
                s0,
                questions=[{"id": "go", "type": "noul", "prompt": "Proceed?"}],
            )
            s2 = self.run_s2("reason", "Summarize", context={"s0": s0, "s1": s1})
            return {"s0": s0, "s1": s1, "s2": s2}

    fake_engine = _FakeEngine()
    receipt = ThreeGearScript(repo_root=tmp_path, engine=fake_engine).execute()
    assert receipt.status == "ok"
    assert receipt.steps_executed == ["facts", "gate", "reason"]
    assert captured_s1["kwargs"]["caller_scope"] == "smartscript.three-gear.triage"
    assert len(fake_engine.calls) == 1

    payload = receipt.to_dict()
    sig = payload.pop("signature_sha256")
    assert sig == sha256_canonical(payload)


def test_execute_captures_exception_into_error_receipt(tmp_path: Path) -> None:
    after_called: list[str] = []

    class BoomScript(SmartScript):
        name = "boom"

        def after_run(self, ctx: dict[str, Any], receipt: SmartScriptRunReceipt) -> None:
            after_called.append(receipt.status)

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("kaboom")

    receipt = BoomScript(repo_root=tmp_path).execute()
    assert receipt.status == "error"
    assert "kaboom" in (receipt.error or "")
    assert after_called == ["error"]
    assert receipt.signature_sha256


def test_capability_gap_hook_propagates_across_subclasses(tmp_path: Path) -> None:
    """Global on_capability_gap hook propagates to all 3 subclasses."""
    observed: list[tuple[str, str]] = []

    def global_kaizen(script: SmartScript, capability: str, ctx: dict[str, Any]) -> str:
        observed.append((script.name, capability))
        return f"composed:{capability}"

    SmartScript.register_global_hook("on_capability_gap", global_kaizen)

    class SubA(SmartScript):
        name = "sub-a"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"gap": self.emit_capability_gap("pdf_table_extract")}

    class SubB(SmartScript):
        name = "sub-b"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"gap": self.emit_capability_gap("cad_mesh_diff")}

    class SubC(SmartScript):
        name = "sub-c"

        def on_capability_gap(self, capability: str, ctx: dict[str, Any]) -> str:
            return f"instance:{capability}"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {"gap": self.emit_capability_gap("audio_diarize")}

    r_a = SubA(repo_root=tmp_path).execute()
    r_b = SubB(repo_root=tmp_path).execute()
    r_c = SubC(repo_root=tmp_path).execute()

    assert observed == [
        ("sub-a", "pdf_table_extract"),
        ("sub-b", "cad_mesh_diff"),
        ("sub-c", "audio_diarize"),
    ]
    assert r_a.outputs["gap"] == ["composed:pdf_table_extract"]
    assert r_b.outputs["gap"] == ["composed:cad_mesh_diff"]
    assert r_c.outputs["gap"] == ["composed:audio_diarize", "instance:audio_diarize"]
    assert r_a.telemetry["capability_gaps"][0]["capability"] == "pdf_table_extract"
    assert any("on_capability_gap" in h for h in r_a.hooks_fired)


def test_doctrine_wisdom_and_3outcome_alignment_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    doctrine_payload = {
        "version": "1.0",
        "generator_reasoning": "Expand intent, never flatten to mechanical proxy.",
        "known_flattening_modes": ["regex_proxy", "stub_wrapper"],
    }
    _write_json(tmp_path / "docs" / "DOCTRINE.json", doctrine_payload)

    verdicts_queue = ["ALIGNED", "VIOLATION", "ESCALATE_TO_CURIOUS_S2"]
    seen_payloads: list[dict[str, Any]] = []

    def fake_ask_s1_pack(state: Any, questions: Any, **kwargs: Any) -> dict[str, Any]:
        seen_payloads.append(dict(state))
        return {"status": "ok", "answer": verdicts_queue.pop(0)}

    monkeypatch.setattr(jev_s1_adapter, "ask_s1_pack", fake_ask_s1_pack)

    class GroundedScript(DoctrineGroundedMixin, SmartScript):
        name = "grounded"

        def run(self, ctx: dict[str, Any]) -> dict[str, Any]:
            return {
                "generator_reasoning": ctx.get("generator_reasoning"),
                "known_flattening_modes": ctx.get("known_flattening_modes"),
                "v1": self.evaluate_alignment({"action": "expand"}, ctx=ctx),
                "v2": self.evaluate_alignment({"action": "regex_proxy"}, ctx=ctx),
                "v3": self.evaluate_alignment({"action": "ambiguous"}, ctx=ctx),
            }

    receipt = GroundedScript(repo_root=tmp_path).execute()
    assert receipt.status == "ok"
    assert receipt.outputs["generator_reasoning"] == doctrine_payload["generator_reasoning"]
    assert receipt.outputs["known_flattening_modes"] == doctrine_payload["known_flattening_modes"]
    assert [receipt.outputs["v1"], receipt.outputs["v2"], receipt.outputs["v3"]] == [
        "ALIGNED",
        "VIOLATION",
        "ESCALATE_TO_CURIOUS_S2",
    ]
    assert seen_payloads[0]["generator_reasoning"] == doctrine_payload["generator_reasoning"]
    assert seen_payloads[0]["known_flattening_modes"] == doctrine_payload["known_flattening_modes"]

    # Shipped template metadata confirms caller independence & anti-flattening gate
    base_data = json.loads(
        (DEFAULT_BASES_DIR / "base-3gear-core.smartscript.json").read_text(encoding="utf-8")
    )
    assert base_data["metadata"]["caller_independent"] is True
    doc_data = json.loads(
        (DEFAULT_BASES_DIR / "mixin-doctrine-grounded.smartscript.json").read_text(encoding="utf-8")
    )
    assert doc_data["metadata"]["caller_independent"] is True
    assert doc_data["params"]["anti_flattening_outcomes"] == [
        "ALIGNED",
        "VIOLATION",
        "ESCALATE_TO_CURIOUS_S2",
    ]
    gate_nodes = [n for n in doc_data["nodes"] if n["kind"] == "jev_s1"]
    assert len(gate_nodes) == 1
    assert gate_nodes[0]["gate"]["outcomes"] == [
        "ALIGNED",
        "VIOLATION",
        "ESCALATE_TO_CURIOUS_S2",
    ]
