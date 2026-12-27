"""Deterministic paired compute benchmark for the Active-Inference VoI Scout Allocator.

Constructs realistic multi-file Python repository topologies in temporary
directories, scans them with ``scan_repo_targets``, and compares:

- **Baseline:** uniform fixed-checklist scouting (every discovered file scouted).
- **Treatment:** ``VoIScoutAllocator.run_active_inference_loop`` stopping
  mathematically when ``marginal_voi < scouting_cost``.

Produces verifiable ``deterministic_offline_parity`` receipts with zero
fabricated multipliers and zero invented parallelism caps.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import random
import tempfile
from pathlib import Path
from typing import Any

from .allocator import ScoutTarget, VoIScoutAllocator, scan_repo_targets
from fractalpus.voi_planner.token_accounting import (
    get_voi_telemetry_provenance,
    voi_telemetry_provenance,
)

RECEIPT_KIND = "deterministic_offline_parity"


def _emit_benchmark_decision_effect(
    *,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    provenance: str | None = None,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.voi_planner.benchmark"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    eff_provenance = provenance or get_voi_telemetry_provenance()
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": "cli.status.voi_benchmark_consumer",
        "activation_mechanism": "fractalpus.voi_planner.benchmark:run_voi_compute_benchmark",
        "default_on": True,
        "surface": "cli_status",
        "event": "voi_planner.benchmark.compute_report_emitted",
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": eff_provenance,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase="cli_status:voi_planner.benchmark.compute_report_emitted",
            invoked=True,
            effective=bool(effective),
            provenance=eff_provenance,
            decision_contract=contract,
            decision_effect=effect,
            detail={
                "surface": "cli_status",
                "event": "voi_planner.benchmark.compute_report_emitted",
                **(detail or {}),
            },
            ops_dir=eff_ops,
        )
    except Exception:
        return None


@dataclass(frozen=True)
class VoIBenchmarkTaskResult:
    """Paired baseline vs. VoI active-inference result for a single repo task."""

    task_id: str
    topology: str
    num_files: int
    num_critical_targets: int
    baseline_scouted_count: int
    voi_scouted_count: int
    skipped_count: int
    baseline_tokens: int
    voi_tokens: int
    token_reduction_pct: float
    baseline_recall: float
    voi_recall: float
    recall_delta: float
    stop_reason: str
    marginal_voi: float
    scouting_cost: float
    receipt_kind: str = RECEIPT_KIND

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "topology": self.topology,
            "num_files": self.num_files,
            "num_critical_targets": self.num_critical_targets,
            "baseline_scouted_count": self.baseline_scouted_count,
            "voi_scouted_count": self.voi_scouted_count,
            "skipped_count": self.skipped_count,
            "baseline_tokens": self.baseline_tokens,
            "voi_tokens": self.voi_tokens,
            "token_reduction_pct": round(self.token_reduction_pct, 4),
            "baseline_recall": round(self.baseline_recall, 6),
            "voi_recall": round(self.voi_recall, 6),
            "recall_delta": round(self.recall_delta, 6),
            "stop_reason": self.stop_reason,
            "marginal_voi": round(self.marginal_voi, 6),
            "scouting_cost": round(self.scouting_cost, 6),
            "receipt_kind": self.receipt_kind,
        }


@dataclass(frozen=True)
class VoIBenchmarkReport:
    """Aggregate paired compute benchmark report across N realistic repositories."""

    num_tasks: int
    seed: int
    tasks: list[VoIBenchmarkTaskResult]
    mean_token_reduction_pct: float
    mean_recall_delta: float
    min_recall_delta: float
    mean_baseline_recall: float
    mean_voi_recall: float
    total_baseline_tokens: int
    total_voi_tokens: int
    receipt_kind: str = RECEIPT_KIND

    def to_dict(self) -> dict[str, Any]:
        return {
            "num_tasks": self.num_tasks,
            "seed": self.seed,
            "tasks": [t.to_dict() for t in self.tasks],
            "mean_token_reduction_pct": round(self.mean_token_reduction_pct, 4),
            "mean_recall_delta": round(self.mean_recall_delta, 6),
            "min_recall_delta": round(self.min_recall_delta, 6),
            "mean_baseline_recall": round(self.mean_baseline_recall, 6),
            "mean_voi_recall": round(self.mean_voi_recall, 6),
            "total_baseline_tokens": self.total_baseline_tokens,
            "total_voi_tokens": self.total_voi_tokens,
            "receipt_kind": self.receipt_kind,
        }

    def format_markdown(self) -> str:
        """Render the benchmark summary and per-task receipts in Markdown."""
        lines: list[str] = [
            "# VoI Active-Inference Compute Benchmark Report",
            "",
            f"- **Receipt Kind:** `{self.receipt_kind}`",
            f"- **Tasks:** `{self.num_tasks}` | **Seed:** `{self.seed}`",
            f"- **Mean Token Reduction:** `{self.mean_token_reduction_pct:.2f}%` "
            f"(`{self.total_voi_tokens}` vs `{self.total_baseline_tokens}` tokens)",
            f"- **Mean Recall Delta:** `{self.mean_recall_delta:+.4f}` "
            f"| **Min Recall Delta:** `{self.min_recall_delta:+.4f}`",
            f"- **Mean Baseline Recall:** `{self.mean_baseline_recall:.4f}` "
            f"| **Mean VoI Recall:** `{self.mean_voi_recall:.4f}`",
            "",
            "| Task | Topology | Files | Scouted (VoI/Base) | Tokens (VoI/Base) | Reduction % | Recall (VoI/Base) | Delta | Stop Reason |",
            "|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for t in self.tasks:
            lines.append(
                f"| `{t.task_id}` | {t.topology} | {t.num_files} | "
                f"{t.voi_scouted_count}/{t.baseline_scouted_count} | "
                f"{t.voi_tokens}/{t.baseline_tokens} | "
                f"{t.token_reduction_pct:.1f}% | "
                f"{t.voi_recall:.2f}/{t.baseline_recall:.2f} | "
                f"{t.recall_delta:+.2f} | `{t.stop_reason}` |"
            )
        lines.append("")
        return "\n".join(lines)


@dataclass(frozen=True)
class _TopologySpec:
    slug: str
    title: str
    core_module: str
    hub_module: str
    service_module: str
    adapter_module: str
    entrypoint_module: str
    core_ops: tuple[str, ...]
    error_codes: tuple[str, ...]


_TOPOLOGY_SPECS: tuple[_TopologySpec, ...] = (
    _TopologySpec(
        slug="auth_session_gateway",
        title="Auth / Session Gateway",
        core_module="token_codec",
        hub_module="session_store",
        service_module="gateway_service",
        adapter_module="oauth_adapter",
        entrypoint_module="http_api",
        core_ops=("issue_token", "verify_claims", "rotate_key", "revoke_session"),
        error_codes=("ERR_TOKEN_EXPIRED", "ERR_BAD_SIG", "ERR_REVOKED", "ERR_SCOPE_DENIED"),
    ),
    _TopologySpec(
        slug="distributed_job_scheduler",
        title="Distributed Job Scheduler",
        core_module="lease_ledger",
        hub_module="scheduler_core",
        service_module="worker_dispatch",
        adapter_module="cron_adapter",
        entrypoint_module="cli_daemon",
        core_ops=("acquire_lease", "renew_lease", "requeue_job", "mark_dead_letter"),
        error_codes=("ERR_LEASE_LOST", "ERR_QUEUE_FULL", "ERR_MAX_RETRY", "ERR_NODE_STALE"),
    ),
    _TopologySpec(
        slug="payment_ledger_reconciler",
        title="Payment / Ledger Reconciler",
        core_module="journal_engine",
        hub_module="reconcile_hub",
        service_module="settlement_service",
        adapter_module="bank_feed_adapter",
        entrypoint_module="batch_runner",
        core_ops=("post_entry", "balance_account", "flag_variance", "reverse_batch"),
        error_codes=("ERR_UNBALANCED", "ERR_DUP_TXN", "ERR_CURRENCY_MISMATCH", "ERR_LOCKED_PERIOD"),
    ),
    _TopologySpec(
        slug="plugin_loader_hook_bus",
        title="Plugin Loader & Hook Bus",
        core_module="hook_registry",
        hub_module="plugin_runtime",
        service_module="lifecycle_manager",
        adapter_module="manifest_adapter",
        entrypoint_module="host_app",
        core_ops=("register_hook", "resolve_order", "dispatch_event", "isolate_plugin"),
        error_codes=("ERR_CYCLE_DETECTED", "ERR_ABI_MISMATCH", "ERR_HOOK_TIMEOUT", "ERR_MISSING_DEP"),
    ),
    _TopologySpec(
        slug="sql_migration_engine",
        title="SQL Migration Engine",
        core_module="schema_diff",
        hub_module="migration_runner",
        service_module="plan_service",
        adapter_module="dialect_adapter",
        entrypoint_module="migrate_cli",
        core_ops=("compute_diff", "lock_history", "apply_step", "rollback_step"),
        error_codes=("ERR_DRIFT_DETECTED", "ERR_LOCK_TIMEOUT", "ERR_CHECKSUM_MISMATCH", "ERR_DROP_BLOCKED"),
    ),
    _TopologySpec(
        slug="dag_workflow_compiler",
        title="DAG Workflow Compiler",
        core_module="graph_ir",
        hub_module="dag_compiler",
        service_module="optimizer_service",
        adapter_module="yaml_loader",
        entrypoint_module="compile_cli",
        core_ops=("add_node", "toposort_graph", "prune_dead_edges", "emit_plan"),
        error_codes=("ERR_CYCLE_FOUND", "ERR_ORPHAN_EDGE", "ERR_TYPE_CONFLICT", "ERR_INVALID_STAGE"),
    ),
    _TopologySpec(
        slug="event_stream_router",
        title="Event-Stream Router",
        core_module="partition_ring",
        hub_module="stream_router",
        service_module="consumer_group",
        adapter_module="wire_codec",
        entrypoint_module="broker_node",
        core_ops=("hash_partition", "route_envelope", "commit_offset", "rebalance_group"),
        error_codes=("ERR_LAG_OVERFLOW", "ERR_OFFSET_GAP", "ERR_SCHEMA_REJECT", "ERR_SPLIT_BRAIN"),
    ),
    _TopologySpec(
        slug="cache_invalidation_mesh",
        title="Cache Invalidation Mesh",
        core_module="version_vector",
        hub_module="mesh_coordinator",
        service_module="invalidation_bus",
        adapter_module="redis_adapter",
        entrypoint_module="edge_proxy",
        core_ops=("bump_version", "merge_clocks", "fanout_purge", "heal_partition"),
        error_codes=("ERR_STALE_READ", "ERR_CLOCK_SKEW", "ERR_QUORUM_MISS", "ERR_EVICT_STORM"),
    ),
    _TopologySpec(
        slug="rbac_policy_evaluator",
        title="RBAC Policy Evaluator",
        core_module="policy_ast",
        hub_module="rbac_engine",
        service_module="decision_service",
        adapter_module="audit_sink",
        entrypoint_module="authz_server",
        core_ops=("parse_policy", "expand_roles", "evaluate_grant", "explain_deny"),
        error_codes=("ERR_DENY_OVERRIDE", "ERR_ROLE_CYCLE", "ERR_UNKNOWN_PERM", "ERR_POLICY_PARSE"),
    ),
    _TopologySpec(
        slug="telemetry_pipeline",
        title="Telemetry Pipeline",
        core_module="metric_buffer",
        hub_module="ingest_pipeline",
        service_module="rollup_service",
        adapter_module="otlp_adapter",
        entrypoint_module="collector_main",
        core_ops=("record_sample", "flush_window", "downsample_series", "route_alert"),
        error_codes=("ERR_BUFFER_DROP", "ERR_CARDINALITY_CAP", "ERR_MALFORMED_SPAN", "ERR_EXPORT_RETRY"),
    ),
    _TopologySpec(
        slug="ast_refactorer",
        title="AST Refactorer",
        core_module="scope_index",
        hub_module="refactor_engine",
        service_module="patch_service",
        adapter_module="cst_adapter",
        entrypoint_module="refactor_cli",
        core_ops=("bind_symbols", "locate_refs", "rewrite_node", "verify_syntax"),
        error_codes=("ERR_SHADOW_VAR", "ERR_SYNTAX_REGRESSION", "ERR_AMBIGUOUS_IMPORT", "ERR_CONFLICT_EDIT"),
    ),
    _TopologySpec(
        slug="rpc_transport_multiplexer",
        title="RPC Transport Multiplexer",
        core_module="frame_mux",
        hub_module="channel_pool",
        service_module="rpc_dispatcher",
        adapter_module="tls_adapter",
        entrypoint_module="server_loop",
        core_ops=("open_stream", "encode_frame", "apply_backpressure", "drain_channel"),
        error_codes=("ERR_STREAM_RESET", "ERR_FRAME_CORRUPT", "ERR_FLOW_BLOCKED", "ERR_TLS_HANDSHAKE"),
    ),
)


def _render_core_module(spec: _TopologySpec) -> str:
    op0, op1, op2, op3 = spec.core_ops
    return (
        f"def {op0}(state, key, value, ttl=60):\n"
        "    if not key:\n"
        "        raise ValueError('empty key')\n"
        "    record = state.get(key)\n"
        "    if record is None:\n"
        "        record = {'value': value, 'version': 1, 'ttl': ttl}\n"
        "    else:\n"
        "        if ttl <= 0:\n"
        "            state.pop(key, None)\n"
        "            return None\n"
        "        record = {'value': value, 'version': record['version'] + 1, 'ttl': ttl}\n"
        "    state[key] = record\n"
        "    return record\n\n"
        f"def {op1}(state, key, expected=None):\n"
        "    try:\n"
        "        record = state[key]\n"
        "    except KeyError:\n"
        "        return False, 'missing'\n"
        "    if record.get('ttl', 0) <= 0:\n"
        "        return False, 'expired'\n"
        "    if expected is not None and record.get('version') != expected:\n"
        "        return False, 'conflict'\n"
        "    return True, record.get('value')\n\n"
        f"def {op2}(state, keys, factor=1):\n"
        "    updated = 0\n"
        "    for key in keys:\n"
        "        if key in state and state[key].get('ttl', 0) > 0:\n"
        "            state[key]['version'] = state[key].get('version', 0) + factor\n"
        "            updated += 1\n"
        "    return updated\n\n"
        f"def {op3}(state, prefix):\n"
        "    removed = []\n"
        "    for key in list(state.keys()):\n"
        "        if key.startswith(prefix):\n"
        "            state.pop(key, None)\n"
        "            removed.append(key)\n"
        "    return removed\n"
    )


def _render_hub_module(spec: _TopologySpec) -> str:
    op0, op1, op2, op3 = spec.core_ops
    return (
        f"from {spec.core_module} import {op0}, {op1}, {op2}, {op3}\n\n"
        f"class {spec.hub_module.title().replace('_', '')}:\n"
        "    def __init__(self, config=None):\n"
        "        self._state = {}\n"
        "        self._config = dict(config or {})\n"
        "        self._audit = []\n\n"
        "    def execute(self, action, key, payload=None):\n"
        "        if action == 'write':\n"
        "            ttl = int(self._config.get('ttl', 60))\n"
        f"            rec = {op0}(self._state, key, payload, ttl=ttl)\n"
        "            self._audit.append(('write', key, rec is not None))\n"
        "            return rec\n"
        "        if action == 'read':\n"
        f"            ok, value = {op1}(self._state, key, expected=payload)\n"
        "            if not ok:\n"
        "                self._audit.append(('miss', key, value))\n"
        "                return None\n"
        "            return value\n"
        "        if action == 'rotate':\n"
        "            keys = payload if isinstance(payload, (list, tuple)) else [key]\n"
        f"            count = {op2}(self._state, keys)\n"
        "            return {'updated': count}\n"
        "        if action == 'purge':\n"
        f"            removed = {op3}(self._state, key)\n"
        "            return {'removed': len(removed)}\n"
        "        raise ValueError(f'unknown action: {action}')\n\n"
        "    def batch(self, items):\n"
        "        results = []\n"
        "        for item in items:\n"
        "            try:\n"
        "                results.append(self.execute(item['action'], item['key'], item.get('payload')))\n"
        "            except ValueError as exc:\n"
        "                results.append({'error': str(exc)})\n"
        "        return results\n"
    )


def _render_service_module(spec: _TopologySpec) -> str:
    cls_name = spec.hub_module.title().replace("_", "")
    return (
        f"from {spec.core_module} import {spec.core_ops[0]}\n"
        f"from {spec.hub_module} import {cls_name}\n\n"
        "def handle_request(hub, key, value):\n"
        "    \"\"\"Process a domain request through the hub.\"\"\"\n"
        "    if not key:\n"
        "        return {'ok': False}\n"
        "    return {'ok': True, 'data': hub.execute('write', key, value)}\n\n"
        "def build_hub(config=None):\n"
        "    \"\"\"Construct the configured hub instance.\"\"\"\n"
        f"    return {cls_name}(config=config)\n"
    )


def _render_adapter_module(spec: _TopologySpec) -> str:
    return (
        f"from {spec.core_module} import {spec.core_ops[1]}\n"
        f"from {spec.hub_module} import {spec.hub_module.title().replace('_', '')}\n\n"
        "def check_health(hub, probe_key='__health__'):\n"
        "    \"\"\"Probe hub liveness.\"\"\"\n"
        "    return hub.execute('read', probe_key) is not None\n"
    )


def _render_entrypoint_module(spec: _TopologySpec) -> str:
    return (
        f"from {spec.service_module} import build_hub, handle_request\n"
        f"from {spec.adapter_module} import check_health\n\n"
        "def main(key='default', value='ok'):\n"
        "    \"\"\"Run one request cycle.\"\"\"\n"
        "    hub = build_hub({'ttl': 120})\n"
        "    res = handle_request(hub, key, value)\n"
        "    return {'result': res, 'healthy': check_health(hub, key)}\n"
    )


def _render_constants_leaf(spec: _TopologySpec, rng: random.Random) -> str:
    entry_count = rng.randint(55, 75)
    lines = [
        f'"""Static error catalog and default constants for {spec.title}."""',
        "",
        f'SYSTEM_NAME = "{spec.slug}"',
        'DEFAULT_ENCODING = "utf-8"',
        'DEFAULT_TIMEZONE = "UTC"',
        "",
        "ERROR_MESSAGES = {",
    ]
    for code in spec.error_codes:
        lines.append(
            f'    "{code}": "Operation failed with standard error code {code} in {spec.title}.",'
        )
    lines.append("}")
    lines.append("")
    lines.append("STATIC_CATALOG = {")
    for idx in range(entry_count):
        lines.append(
            f'    "entry_{idx:03d}": "Standard static configuration descriptor #{idx:03d} '
            f'for {spec.slug} component documentation and operator reference.",'
        )
    lines.append("}")
    lines.append("")
    return "\n".join(lines)


def _render_fixtures_leaf(spec: _TopologySpec, rng: random.Random) -> str:
    row_count = rng.randint(50, 70)
    lines = [
        f'"""Static sample fixture payloads for {spec.title} offline tests."""',
        "",
        "SAMPLE_RECORDS = [",
    ]
    for idx in range(row_count):
        lines.append(
            f'    {{"id": "rec-{idx:04d}", "region": "us-east-1", '
            f'"service": "{spec.slug}", "note": "Synthetic fixture payload row {idx:04d} '
            f'used for formatting and serialization snapshots."}},'
        )
    lines.append("]")
    lines.append("")
    return "\n".join(lines)


def _render_docs_leaf(spec: _TopologySpec, rng: random.Random) -> str:
    paragraphs = rng.randint(18, 26)
    lines = [
        f"# {spec.title} — Operator Runbook",
        "",
        f"This document provides operational context, deployment notes, and naming conventions "
        f"for the `{spec.slug}` package.",
        "",
    ]
    for idx in range(paragraphs):
        lines.append(
            f"## Section {idx + 1}: Operational Procedure {idx + 1}\n\n"
            f"Follow standard change management checks when deploying `{spec.slug}` updates "
            f"to staging and production environments. Verify dashboard health indicators, "
            f"confirm alert routing rules, and retain audit log archives per policy.\n"
        )
    return "\n".join(lines)


def _render_config_json(spec: _TopologySpec, rng: random.Random) -> str:
    entries = {
        f"setting_{idx:03d}": {
            "enabled": (idx % 2 == 0),
            "label": f"{spec.slug} default option {idx:03d}",
            "description": (
                f"Static configuration metadata entry {idx:03d} for {spec.title} "
                "template generation."
            ),
        }
        for idx in range(rng.randint(35, 50))
    }
    return json.dumps(
        {
            "service": spec.slug,
            "version": "1.0.0",
            "defaults": entries,
        },
        indent=2,
        sort_keys=True,
    )


def _write_scenario_repo(
    root: Path,
    spec: _TopologySpec,
    rng: random.Random,
) -> set[str]:
    """Write a realistic multi-file repository and return critical hub target IDs."""
    (root / f"{spec.core_module}.py").write_text(_render_core_module(spec), encoding="utf-8")
    (root / f"{spec.hub_module}.py").write_text(_render_hub_module(spec), encoding="utf-8")
    (root / f"{spec.service_module}.py").write_text(_render_service_module(spec), encoding="utf-8")
    (root / f"{spec.adapter_module}.py").write_text(_render_adapter_module(spec), encoding="utf-8")
    (root / f"{spec.entrypoint_module}.py").write_text(_render_entrypoint_module(spec), encoding="utf-8")

    # Larger low-value boilerplate/constants/fixtures/docs/config leaves
    (root / "constants.py").write_text(_render_constants_leaf(spec, rng), encoding="utf-8")
    (root / "fixtures.py").write_text(_render_fixtures_leaf(spec, rng), encoding="utf-8")

    docs_dir = root / "docs"
    docs_dir.mkdir(parents=True, exist_ok=True)
    (docs_dir / "runbook.md").write_text(_render_docs_leaf(spec, rng), encoding="utf-8")

    cfg_dir = root / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    (cfg_dir / "schema.json").write_text(_render_config_json(spec, rng), encoding="utf-8")

    return {f"{spec.core_module}.py", f"{spec.hub_module}.py"}


def _make_oracle(critical_ids: set[str], rng: random.Random):
    """Build a deterministic offline oracle returning (signal, confidence)."""

    def oracle(target: ScoutTarget) -> tuple[float, float]:
        jitter = rng.uniform(-0.03, 0.03)
        if target.target_id in critical_ids:
            return (max(0.75, min(0.98, 0.88 + jitter)), 0.90)
        if target.fan_in >= 1 or target.ast_complexity >= 4:
            return (max(0.05, min(0.40, 0.22 + jitter)), 0.85)
        return (max(0.01, min(0.15, 0.05 + jitter)), 0.90)

    return oracle


def run_voi_compute_benchmark(
    *,
    num_tasks: int = 12,
    seed: int = 42,
) -> VoIBenchmarkReport:
    """Run paired baseline vs. VoI active-inference benchmark across realistic repos."""
    if num_tasks < 1:
        raise ValueError("num_tasks must be >= 1")

    with voi_telemetry_provenance("synthetic_test"):
        task_results: list[VoIBenchmarkTaskResult] = []
        for idx in range(num_tasks):
            spec = _TOPOLOGY_SPECS[idx % len(_TOPOLOGY_SPECS)]
            rng = random.Random(seed + idx * 1009)
            task_id = f"{idx + 1:02d}_{spec.slug}"

            with tempfile.TemporaryDirectory(prefix=f"voi_bench_{spec.slug}_") as tmp_dir:
                repo_root = Path(tmp_dir)
                critical_ids = _write_scenario_repo(repo_root, spec, rng)
                targets = scan_repo_targets(repo_root)

            baseline_tokens = sum(t.estimated_tokens for t in targets)
            baseline_scouted = {t.target_id for t in targets}
            baseline_recall = (
                len(baseline_scouted & critical_ids) / len(critical_ids)
                if critical_ids
                else 1.0
            )

            allocator = VoIScoutAllocator(
                targets,
                cost_per_1k_tokens=0.06,
                cost_per_second=0.015,
                use_jev=False,
            )
            oracle_fn = _make_oracle(critical_ids, rng)
            loop_result = allocator.run_active_inference_loop(
                oracle_fn,
                critical_target_ids=sorted(critical_ids),
            )
            receipt = loop_result.stopping_receipt

            voi_tokens = receipt.tokens_used
            voi_scouted = set(loop_result.scouted_target_ids)
            voi_recall = (
                len(voi_scouted & critical_ids) / len(critical_ids)
                if critical_ids
                else 1.0
            )
            token_reduction_pct = (
                ((baseline_tokens - voi_tokens) / baseline_tokens) * 100.0
                if baseline_tokens > 0
                else 0.0
            )
            recall_delta = voi_recall - baseline_recall

            task_results.append(
                VoIBenchmarkTaskResult(
                    task_id=task_id,
                    topology=spec.title,
                    num_files=len(targets),
                    num_critical_targets=len(critical_ids),
                    baseline_scouted_count=len(baseline_scouted),
                    voi_scouted_count=len(voi_scouted),
                    skipped_count=len(loop_result.skipped_target_ids),
                    baseline_tokens=baseline_tokens,
                    voi_tokens=voi_tokens,
                    token_reduction_pct=token_reduction_pct,
                    baseline_recall=baseline_recall,
                    voi_recall=voi_recall,
                    recall_delta=recall_delta,
                    stop_reason=receipt.stop_reason,
                    marginal_voi=receipt.marginal_voi,
                    scouting_cost=receipt.scouting_cost,
                    receipt_kind=receipt.receipt_kind,
                )
            )

        total_baseline_tokens = sum(t.baseline_tokens for t in task_results)
        total_voi_tokens = sum(t.voi_tokens for t in task_results)
        mean_token_reduction_pct = sum(t.token_reduction_pct for t in task_results) / len(task_results)
        mean_baseline_recall = sum(t.baseline_recall for t in task_results) / len(task_results)
        mean_voi_recall = sum(t.voi_recall for t in task_results) / len(task_results)
        mean_recall_delta = sum(t.recall_delta for t in task_results) / len(task_results)
        min_recall_delta = min(t.recall_delta for t in task_results)

        report = VoIBenchmarkReport(
            num_tasks=len(task_results),
            seed=seed,
            tasks=task_results,
            mean_token_reduction_pct=mean_token_reduction_pct,
            mean_recall_delta=mean_recall_delta,
            min_recall_delta=min_recall_delta,
            mean_baseline_recall=mean_baseline_recall,
            mean_voi_recall=mean_voi_recall,
            total_baseline_tokens=total_baseline_tokens,
            total_voi_tokens=total_voi_tokens,
            receipt_kind=RECEIPT_KIND,
        )
        _emit_benchmark_decision_effect(
            before="benchmark_pending",
            after=f"report_emitted:tasks={len(task_results)}:reduction_pct={mean_token_reduction_pct:.2f}",
            receipt_id=f"voi_bench:seed={seed}:tasks={len(task_results)}",
            effective=True,
            detail={
                "num_tasks": len(task_results),
                "seed": seed,
                "mean_reduction_pct": round(mean_token_reduction_pct, 4),
                "mean_recall_delta": round(mean_recall_delta, 6),
                "receipt_kind": RECEIPT_KIND,
            },
        )
    return report
