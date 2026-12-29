"""Behavioral E2E tests for Gen-3 Track B4 (#3957):
1. ``cone_context`` ``depot://context/descend`` adapter + Track C-1 API compatibility.
2. ``cerebellum/distiller`` ``smartscript.v2.1`` IR emission + ``SmartScriptFactory`` execution.
3. Graceful optional-dependency fallback when ``smartscript_depot`` is absent.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cerebellum.distiller import (
    SMARTSCRIPT_V21_SCHEMA_VERSION,
    CerebellumDistiller,
    build_v21_expr,
    compile_pack_with_factory,
    is_depot_distill_available,
    pack_to_depot_v21_ir,
)
from fractalpus.cerebellum.evolution_ledger import EvolutionLedger
from fractalpus.cerebellum.motif_miner import MotifCandidate
from fractalpus.context_membrane import cone_context
from fractalpus.context_membrane.cone_context import (
    DEPOT_CONTEXT_DESCEND_URI,
    ConeContextCache,
    ContextNeedV1,
    ContextSliceV1,
    HostGrantV1,
    build_cone_context,
    depot_slice_to_cone_slice,
    is_depot_context_available,
    resolve_depot_context_descend,
    to_depot_context_grant,
    to_depot_context_need,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _create_mini_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "mini_repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "alpha.py").write_text(
        "def compute_score(x: int) -> int:\n    return x * 2\n",
        encoding="utf-8",
    )
    (repo / "src" / "beta.py").write_text(
        "from src.alpha import compute_score\n\ndef run(x: int) -> int:\n    return compute_score(x) + 1\n",
        encoding="utf-8",
    )
    return repo


def _create_mini_vault(tmp_path: Path) -> Any:
    from smartscript_depot.context.obsidian_store import ObsidianVaultStore

    vault_dir = tmp_path / "vault"
    notes_dir = vault_dir / "preferences"
    notes_dir.mkdir(parents=True)
    (notes_dir / "deploy_style.md").write_text(
        "---\n"
        "id: deploy_style\n"
        "scopes: [preferences, engineering]\n"
        "basis: declared\n"
        "as_of: 2026-12-01T00:00:00Z\n"
        "---\n"
        "# Deploy Style\n"
        "- deploy_cadence: canary_first\n"
        "- max_batch: 4\n",
        encoding="utf-8",
    )
    store = ObsidianVaultStore(vault_dir, namespace="taste")
    store.refresh()
    return store


def _clean_motif(motif_id: str = "motif-b4-001") -> MotifCandidate:
    steps = ["ruff check src/", "pytest tests/unit -q"]
    return MotifCandidate(
        motif_id=motif_id,
        fingerprint="fp-b4-001",
        occurrences=5,
        sample_steps=steps,
        failure_rate=0.0,
        avg_latency_ms=420.0,
        fenced_trace="<untrusted:motif_trace>\n" + "\n".join(steps) + "\n</untrusted:motif_trace>",
        airlock_clean=True,
        injection_detected=False,
        security_reason=None,
        source_files=["events.jsonl"],
        mining_ms=1.0,
    )


def _sample_v2_pack(pack_id: str = "b4_verify_pack") -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "id": pack_id,
        "version": "1.2.0",
        "description": "Lint then run targeted unit tests",
        "nodes": [
            {"id": "run_tests", "kind": "command", "command": "pytest tests/unit -q", "depends_on": ["lint_code"]},
            {"id": "lint_code", "kind": "command", "command": "ruff check src/"},
        ],
        "edges": [{"from": "lint_code", "to": "run_tests"}],
    }


# ---------------------------------------------------------------------------
# 1. cone_context depot://context/descend adapter + Track C-1 compatibility
# ---------------------------------------------------------------------------


def test_cone_context_depot_available_and_contracts_round_trip() -> None:
    pytest.importorskip("smartscript_depot.context")
    from smartscript_depot.context.contracts import ContextGrant, ContextNeed, narrow_need

    assert is_depot_context_available() is True

    need = ContextNeedV1(
        slot="deploy_prefs",
        mode="required",
        purpose="select_deploy_strategy",
        decision="Choose rollout cadence for service release",
        scopes=("preferences", "engineering"),
        fields=("deploy_cadence", "max_batch"),
        may_influence=("prompt_context",),
        processing="local_only",
        max_bytes=1024,
        max_depth=2,
        max_nodes=12,
        max_model_calls=4,
        deadline_ms=2500.0,
    )
    grant = HostGrantV1(
        grant_id="g-b4",
        app_id="fractalpus",
        person_id="tester",
        allowed_scopes=("preferences",),
        allowed_processing=("local_only",),
        allowed_may_influence=("prompt_context", "local_ranking"),
        max_bytes=512,
        max_depth=1,
        max_nodes=8,
        max_model_calls=2,
        deadline_ms=1000.0,
    )

    depot_need = to_depot_context_need(need)
    depot_grant = to_depot_context_grant(grant, allowed_fields=("deploy_cadence", "max_batch"))
    assert isinstance(depot_need, ContextNeed)
    assert isinstance(depot_grant, ContextGrant)

    narrowed, reason = narrow_need(depot_need, depot_grant)
    assert reason is None
    assert narrowed is not None
    assert narrowed.scopes == ("preferences",)
    assert narrowed.processing == "local_only"
    assert narrowed.budget.max_tokens == 512 // 4
    assert narrowed.budget.max_nodes == 8
    assert narrowed.budget.max_depth == 1


def test_resolve_depot_context_descend_uses_real_depot_engine(tmp_path: Path) -> None:
    pytest.importorskip("smartscript_depot.context")
    from smartscript_depot.context.contracts import ContextBudget, ContextGrant
    from smartscript_depot.context.descend import ContextDescendEngine

    vault = _create_mini_vault(tmp_path)
    need = ContextNeedV1(
        slot="deploy_prefs",
        mode="required",
        purpose="release_config",
        decision="deploy style canary cadence",
        scopes=("preferences",),
        fields=("deploy_cadence", "max_batch"),
        may_influence=("prompt_context",),
        processing="local_only",
        max_bytes=2048,
        max_depth=3,
        max_nodes=16,
        max_model_calls=8,
        deadline_ms=5000.0,
    )
    grant = HostGrantV1(
        app_id="fractalpus",
        person_id="p1",
        allowed_scopes=("preferences",),
        allowed_processing=("local_only",),
        allowed_may_influence=("prompt_context",),
        max_bytes=2048,
        max_depth=3,
        max_nodes=16,
        max_model_calls=8,
        deadline_ms=5000.0,
    )

    # Direct depot engine resolution mapped via depot_slice_to_cone_slice
    depot_grant = ContextGrant(
        app_id="fractalpus",
        person_id="p1",
        allowed_scopes=frozenset({"preferences"}),
        allowed_fields=frozenset({"deploy_cadence", "max_batch"}),
        allowed_influences=frozenset({"prompt_context"}),
        allowed_processing=frozenset({"local_only"}),
        max_budget=ContextBudget(
            max_nodes=16, max_depth=3, max_model_calls=8, max_tokens=512, deadline_ms=5000
        ),
    )
    engine = ContextDescendEngine(taste_store=vault)
    depot_res = engine.resolve_with_receipt(to_depot_context_need(need), depot_grant)
    cone_slice = depot_slice_to_cone_slice(
        depot_res.slice, slot=need.slot, receipt=depot_res.receipt, max_bytes=1024
    )
    assert isinstance(cone_slice, ContextSliceV1)
    assert cone_slice.status == "ready"
    assert len(cone_slice.signals) >= 1
    assert all(sig.authority == "untrusted_evidence" for sig in cone_slice.signals)
    assert "[UNTRUSTED_EVIDENCE_SLICE" in cone_slice.rendered_text
    assert "canary_first" in cone_slice.rendered_text
    assert cone_slice.rendered_bytes <= 1024
    assert cone_slice.nodes_visited >= 1

    # Also test URI validation on resolve_depot_context_descend
    with pytest.raises(ValueError, match="Unsupported depot URI"):
        resolve_depot_context_descend("depot://unknown/endpoint", need, grant=grant)

    # End-to-end resolve_depot_context_descend against local repo fallback when taste_store is None
    repo = _create_mini_repo(tmp_path)
    repo_need = ContextNeedV1(
        slot="repo_cone",
        mode="optional",
        purpose="code_edit",
        decision="modify compute_score in beta.py",
        repo_root=str(repo),
        target_paths=("src/beta.py",),
        scopes=("ast_cone",),
        fields=("file_cone_node",),
        may_influence=("prompt_context",),
        processing="local_only",
        max_bytes=1024,
    )
    repo_grant = HostGrantV1(
        allowed_scopes=("ast_cone",),
        allowed_processing=("local_only",),
        allowed_may_influence=("prompt_context",),
        max_bytes=1024,
    )
    resolved = resolve_depot_context_descend(
        DEPOT_CONTEXT_DESCEND_URI, repo_need, grant=repo_grant, enable_jev=False
    )
    assert resolved.status == "ready"
    assert "src/beta.py" in resolved.rendered_text
    assert resolved.rendered_bytes <= 1024


def test_cone_context_track_c1_api_preserved(tmp_path: Path) -> None:
    repo = _create_mini_repo(tmp_path)
    cache = ConeContextCache()
    need = ContextNeedV1(
        slot="repo_cone",
        mode="optional",
        decision="edit compute_score",
        repo_root=str(repo),
        target_paths=("src/beta.py",),
        scopes=("ast_cone",),
        processing="local_only",
        max_bytes=512,
    )
    first = build_cone_context(need, cache=cache, enable_jev=False)
    assert first.status == "ready"
    assert first.cache_hit is False
    assert first.rendered_bytes <= 512
    assert cache.content_size == 1

    second = build_cone_context(need, cache=cache, enable_jev=False)
    assert second.status == "ready"
    assert second.cache_hit is True


# ---------------------------------------------------------------------------
# 2. cerebellum/distiller v2.1 IR emission & SmartScriptFactory execution
# ---------------------------------------------------------------------------


def test_distiller_emits_valid_v21_ir_and_executes_via_smartscript_factory() -> None:
    pytest.importorskip("smartscript_depot.core.algebra")
    pytest.importorskip("smartscript_depot.core.dag")
    pytest.importorskip("smartscript_depot.core.factory")
    from smartscript_depot.core.algebra import compile_expr
    from smartscript_depot.core.dag import DagManifest

    assert is_depot_distill_available() is True

    pack = _sample_v2_pack()
    expr = build_v21_expr(pack["nodes"], edges=pack["edges"])
    assert expr["op"] == "pipe"
    assert "steps" in expr and "children" not in expr
    invoke_targets = [s["target"] for s in expr["steps"] if s.get("op") == "invoke"]
    # Topological sort must place lint_code before run_tests
    assert invoke_targets == ["lint_code", "run_tests"]

    ir = pack_to_depot_v21_ir(pack)
    assert ir["schema_version"] == SMARTSCRIPT_V21_SCHEMA_VERSION
    assert ir["id"] == "b4_verify_pack"
    assert isinstance(ir["sha256_digest"], str) and len(ir["sha256_digest"]) == 64

    # Real DagManifest deserialization
    manifest = DagManifest.from_dict(ir)
    assert manifest.schema_version == "smartscript.v2.1"
    assert [s.id for s in manifest.steps] == ["lint_code", "run_tests"]

    # Real compile_expr compilation
    comb = compile_expr(ir["expr"])
    assert comb is not None

    # Real SmartScriptFactory compilation and end-to-end execution
    script_cls = compile_pack_with_factory(pack, name="B4VerifyScript")
    called_targets: list[str] = []

    def _lint_fn(inp: Any) -> dict[str, Any]:
        called_targets.append("lint_code")
        return {"lint_ok": True, "prev": inp}

    def _test_fn(inp: Any) -> dict[str, Any]:
        called_targets.append("run_tests")
        return {"tests_ok": True, "prev": inp}

    script_instance = script_cls()
    script_instance.bindings = {"lint_code": _lint_fn, "run_tests": _test_fn}
    receipt = script_instance.execute(context={"run_id": "b4-run-1", "repo": "demo"})

    assert receipt.status == "ok"
    assert called_targets == ["lint_code", "run_tests"]
    assert receipt.verdict.verdict == "ALIGNED"
    assert receipt.hmac_signature


def test_distiller_pipeline_emits_v21_ir_and_trace_event_delegation(tmp_path: Path) -> None:
    pytest.importorskip("smartscript_depot.core.factory")
    pytest.importorskip("smartscript_depot.frontier.distill")
    ledger = EvolutionLedger(tmp_path / "ledger.jsonl", hmac_key=b"b4-test-key")
    pack = _sample_v2_pack(pack_id="b4_distilled_pack")

    def _jev(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"call_id": "jev-b4-1", "probability": 0.96}

    def _openrouter(payload: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": "or-b4-1",
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
            "choices": [{"message": {"role": "assistant", "content": json.dumps(pack)}}],
        }

    distiller = CerebellumDistiller(
        ledger=ledger,
        store_dir=tmp_path / "packs",
        jev_transport=_jev,
        openrouter_transport=_openrouter,
    )
    receipt = distiller.distill(_clean_motif())
    assert receipt.status == "distilled"
    assert receipt.depot_v21_ir is not None
    assert receipt.depot_v21_ir["schema_version"] == "smartscript.v2.1"

    saved = json.loads(Path(receipt.pack_path).read_text(encoding="utf-8"))
    assert saved["schema_version"] == "smartscript.v2"
    assert saved["expr"]["op"] == "pipe"
    assert len(saved["steps"]) == 2

    script_cls = distiller.build_factory_script(saved)
    assert script_cls().execute(context={"run_id": "b4-pipe"}).status == "ok"

    # Real delegation to smartscript_depot.frontier.distill
    events = [
        {"session_id": f"s{s}", "step_op": op, "args_template": {"target": "src"}, "effect_row": ["read_only"], "latency_ms": 10.0, "cost_usd": 0.0, "ok": True, "timestamp_utc": f"2026-12-28T10:0{i}:00Z"}
        for s in range(3)
        for i, op in enumerate(["scan_files", "check_lint"])
    ]
    results = distiller.distill_trace_events(events, pack_id="b4_trace_pack")
    assert len(results) >= 1
    assert results[0]["action"] == "EMIT_NEW"
    assert results[0]["manifest"]["schema_version"] == "smartscript.v2.1"


# ---------------------------------------------------------------------------
# 3. Graceful optional-dependency fallback when smartscript_depot is absent
# ---------------------------------------------------------------------------


def test_graceful_fallback_when_smartscript_depot_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fresh subprocess blocking the depot submodules imported by cone_context & distiller
    # (note: excluded fractalpus/smartscripts/** files currently have unguarded top-level
    # imports of smartscript_depot.constitution.kernel and smartscript_depot.core.algebra/dag)
    code = (
        "import sys\n"
        "class _BlockDepot:\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        for prefix in ('smartscript_depot.context', 'smartscript_depot.core.factory', 'smartscript_depot.frontier'):\n"
        "            if fullname == prefix or fullname.startswith(prefix + '.'):\n"
        "                raise ModuleNotFoundError('simulated missing ' + fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockDepot())\n"
        "from fractalpus.context_membrane import cone_context as cc\n"
        "from fractalpus.cerebellum import distiller as cd\n"
        "assert cc.is_depot_context_available() is False\n"
        "assert cd.is_depot_distill_available() is False\n"
        "need_dict = cc.to_depot_context_need(cc.ContextNeedV1(decision='fallback check'))\n"
        "assert isinstance(need_dict, dict) and need_dict['kind'] == 'context.need.v1'\n"
        "grant_dict = cc.to_depot_context_grant(cc.HostGrantV1())\n"
        "assert isinstance(grant_dict, dict) and 'max_budget' in grant_dict\n"
        "ir = cd.pack_to_depot_v21_ir({'schema_version':'smartscript.v2','id':'p1','nodes':[{'id':'a','kind':'command','command':'echo ok'}]})\n"
        "assert ir['schema_version'] == 'smartscript.v2.1'\n"
        "print('FALLBACK_OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "FALLBACK_OK" in proc.stdout

    # In-process fallback checks
    from fractalpus.cerebellum import distiller as distiller_mod

    monkeypatch.setattr(cone_context, "_HAS_SMARTSCRIPT_DEPOT_CONTEXT", False)
    monkeypatch.setattr(distiller_mod, "_HAS_SMARTSCRIPT_DEPOT_DISTILL", False)

    repo = _create_mini_repo(tmp_path)
    res = resolve_depot_context_descend(
        DEPOT_CONTEXT_DESCEND_URI,
        ContextNeedV1(
            decision="fallback repo cone",
            repo_root=str(repo),
            target_paths=("src/alpha.py",),
            scopes=("ast_cone",),
            processing="local_only",
        ),
        enable_jev=False,
    )
    assert res.status == "ready"
    assert "src/alpha.py" in res.rendered_text

    with pytest.raises(RuntimeError, match="smartscript_depot is not installed"):
        compile_pack_with_factory(_sample_v2_pack())

    distiller = CerebellumDistiller(
        ledger=EvolutionLedger(tmp_path / "fb.jsonl", hmac_key=b"fb-key"),
        store_dir=tmp_path / "fb_packs",
    )
    with pytest.raises(RuntimeError, match="smartscript_depot is not installed"):
        distiller.distill_trace_events([], pack_id="fb_pack")
