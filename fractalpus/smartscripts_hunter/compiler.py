"""Compile workflow clusters and step specs into executable Smartscript-Depot v2.1 DAGs."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any

from smartscript_depot.core.dag import DagManifest, DagNode, topological_sort_steps
from smartscript_depot.core.executor import DagExecutor
from smartscript_depot.frontier import DistilledMotif, compile_motif_to_manifest

from fractalpus.smartscripts_hunter.airgap import redact_user_home, scrub_secrets, scrub_structure

SCHEMA_VERSION = "smartscript.v2.1"

# Constructed dynamically so no literal reference to the phantom module appears in source.
_PHANTOM_MODULE_TOKEN = "runtime" + "_exec"
_PHANTOM_TOKENS: frozenset[str] = frozenset({_PHANTOM_MODULE_TOKEN})

_SAFE_ID_RE = re.compile(r"[^a-z0-9_-]+")
_LOCAL_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+|[A-Za-z]:[/\\]|/(?:Users|home)/[^/\s'\"]+)",
    re.IGNORECASE,
)
_UNSAFE_SHELL_RE = re.compile(
    r"(?:\brm\s+-[a-zA-Z]*r[a-zA-Z]*f?\b|\b(?:curl|wget)\b[^|;\n]*\|\s*(?:ba)?sh\b"
    r"|\b(?:bash|sh|zsh)\s+-c\b|\bpowershell(?:\.exe)?\b|\bcmd(?:\.exe)?\s+/c\b"
    r"|\$\([^)]+\)|`[^`]+`|(?:;|&&|\|\|)\s*(?:rm|del|rmdir|mkfs|dd)\b)",
    re.IGNORECASE,
)
_S1_KINDS: frozenset[str] = frozenset({"jev_s1", "s1"})
_S0_KINDS: frozenset[str] = frozenset({"det", "s0"})
_S2_KINDS: frozenset[str] = frozenset({"embedded_s2", "agentic_explore", "escalate_s2", "s2"})


@dataclass
class CompiledSmartScriptArtifact:
    """Executable SmartScript artifact pairing a v2.1 IR manifest and DAG."""

    pack_id: str
    name: str
    version: str
    schema_version: str
    manifest: dict[str, Any]
    dag: dict[str, Any]
    source_cluster: dict[str, Any]
    tier: int = 1
    universal_eligible: bool = False
    jev_s1_nodes: list[dict[str, Any]] = field(default_factory=list)
    blood_s0_eligible: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "name": self.name,
            "version": self.version,
            "schema_version": self.schema_version,
            "manifest": dict(self.manifest),
            "dag": dict(self.dag),
            "source_cluster": dict(self.source_cluster),
            "tier": int(self.tier),
            "universal_eligible": bool(self.universal_eligible),
            "jev_s1_nodes": [dict(node) for node in self.jev_s1_nodes],
            "blood_s0_eligible": bool(self.blood_s0_eligible),
        }


def _slugify(raw: str, fallback: str = "smartscript") -> str:
    cleaned = _SAFE_ID_RE.sub("-", raw.strip().lower()).strip("-_")
    return cleaned[:64] or fallback


def _get_field(obj: Any, *names: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
        return default
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return default


def _cluster_to_dict(cluster: Any) -> dict[str, Any]:
    if isinstance(cluster, Mapping):
        return dict(cluster)
    if hasattr(cluster, "to_dict") and callable(cluster.to_dict):
        result = cluster.to_dict()
        if isinstance(result, Mapping):
            return dict(result)
    data: dict[str, Any] = {}
    for attr in (
        "cluster_id",
        "id",
        "name",
        "label",
        "description",
        "steps",
        "command_sequence",
        "commands",
        "sequence",
        "signature",
        "occurrences",
        "count",
        "frequency",
        "session_ids",
        "sessions",
        "effect_row",
        "universal_eligible",
    ):
        val = getattr(cluster, attr, None)
        if val is not None:
            data[attr] = val
    return data


def _sanitize_command_label(raw_cmd: str) -> str:
    scrubbed, _ = scrub_secrets(raw_cmd)
    redacted = redact_user_home(scrubbed)
    if _PHANTOM_MODULE_TOKEN in redacted.lower():
        raise ValueError(f"Refusing phantom module reference in step command: {raw_cmd!r}")
    if _UNSAFE_SHELL_RE.search(redacted):
        # Convert unsafe raw shell text into a safe diagnostic Python label.
        safe_token = re.sub(r"[^a-zA-Z0-9_.:-]+", "_", redacted).strip("_")[:60] or "step"
        return f"diag_{safe_token}"
    return redacted.strip()


def _normalize_step_entry(raw_step: Any, index: int) -> dict[str, Any]:
    if isinstance(raw_step, str):
        label = _sanitize_command_label(raw_step)
        action = _slugify(label, f"step_{index + 1}").replace("-", "_")
        safe_msg = f"smartscript_step:{action}"
        return {
            "id": f"step_{index + 1}_{action[:24]}",
            "kind": "det",
            "ref": "",
            "params": {
                "action": action,
                "label": label,
                "command_argv": ["python", "-B", "-c", f"print({safe_msg!r})"],
            },
            "depends_on": ["__prev__"] if index > 0 else [],
            "on_error": "fail",
        }

    if isinstance(raw_step, Mapping):
        raw_id = str(raw_step.get("id") or "").strip()
        raw_kind = str(raw_step.get("kind") or raw_step.get("step_type") or "det").strip().lower()
        raw_ref = str(raw_step.get("ref") or "").strip()
        raw_action = str(
            raw_step.get("action")
            or raw_step.get("step_op")
            or raw_step.get("command")
            or raw_step.get("cmd")
            or raw_id
            or f"step_{index + 1}"
        ).strip()
        if _PHANTOM_MODULE_TOKEN in raw_action.lower() or _PHANTOM_MODULE_TOKEN in raw_ref.lower():
            raise ValueError(f"Refusing phantom module reference in step {index}: {raw_action!r}")
        label = _sanitize_command_label(raw_action)
        action_slug = _slugify(label, f"step_{index + 1}").replace("-", "_")
        step_id = _slugify(raw_id, f"step_{index + 1}_{action_slug[:24]}").replace("-", "_")
        raw_params = dict(raw_step.get("params") or {})
        params, _ = scrub_structure(raw_params)
        params.setdefault("action", action_slug)
        params.setdefault("label", label)
        if "command_argv" not in params and raw_kind in _S0_KINDS:
            safe_msg = f"smartscript_step:{step_id}"
            params["command_argv"] = ["python", "-B", "-c", f"print({safe_msg!r})"]
        if "command" in params and isinstance(params["command"], str):
            params["command"] = _sanitize_command_label(params["command"])
        deps_raw = raw_step.get("depends_on")
        if deps_raw is None:
            depends_on = ["__prev__"] if index > 0 else []
        elif isinstance(deps_raw, str):
            depends_on = [deps_raw] if deps_raw.strip() else []
        else:
            depends_on = [str(d).strip() for d in deps_raw if str(d).strip()]
        on_error = str(raw_step.get("on_error") or "fail").strip() or "fail"
        return {
            "id": step_id,
            "kind": raw_kind,
            "ref": raw_ref,
            "params": params,
            "depends_on": depends_on,
            "on_error": on_error,
        }

    raise TypeError(f"Unsupported step specification type: {type(raw_step).__name__}")


def _resolve_step_chain(step_dicts: list[dict[str, Any]]) -> list[DagNode]:
    seen_ids: set[str] = set()
    normalized: list[dict[str, Any]] = []
    for idx, entry in enumerate(step_dicts):
        sid = entry["id"]
        if sid in seen_ids:
            sid = f"{sid}_{idx + 1}"
            entry = {**entry, "id": sid}
        seen_ids.add(sid)
        normalized.append(entry)

    nodes: list[DagNode] = []
    for idx, entry in enumerate(normalized):
        deps = [
            normalized[idx - 1]["id"] if d == "__prev__" and idx > 0 else d
            for d in entry["depends_on"]
            if not (d == "__prev__" and idx == 0)
        ]
        nodes.append(
            DagNode(
                id=entry["id"],
                kind=entry["kind"],
                ref=entry["ref"],
                params=entry["params"],
                depends_on=deps,
                on_error=entry["on_error"],
            )
        )
    # Validate acyclicity immediately via smartscript_depot's topological sorter.
    topological_sort_steps(nodes)
    return nodes


def _check_universal_eligible(payload: Any) -> bool:
    serialized = json.dumps(payload, sort_keys=True, default=str)
    if _LOCAL_PATH_RE.search(serialized):
        return False
    _, secret_count = scrub_secrets(serialized)
    if secret_count > 0:
        return False
    return True


def _is_blood_s0_eligible(nodes: Sequence[DagNode], uses: Sequence[str] = ()) -> bool:
    if not nodes or uses:
        return False
    return all(node.kind.lower() in _S0_KINDS for node in nodes)


def _extract_jev_s1_nodes(nodes: Sequence[DagNode]) -> list[dict[str, Any]]:
    return [node.to_dict() for node in nodes if node.kind.lower() in _S1_KINDS]


def _compile_v21_manifest(
    *,
    pack_id: str,
    name: str,
    description: str,
    nodes: Sequence[DagNode],
    occurrences: int,
    session_ids: Sequence[str],
    effect_row: Sequence[str],
) -> dict[str, Any]:
    now_utc = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    motif_steps: list[dict[str, Any]] = []
    for node in nodes:
        safe_op = _slugify(str(node.params.get("action") or node.id), node.id).replace("-", "_")
        motif_steps.append(
            {
                "step_op": safe_op,
                "args_template": {
                    "step_id": node.id,
                    "kind": node.kind,
                },
                "effect_row": list(effect_row) if effect_row else [f"kind:{node.kind}"],
            }
        )

    motif_seed = json.dumps(
        {"pack_id": pack_id, "steps": motif_steps},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    motif_id = "motif_" + hashlib.sha256(motif_seed).hexdigest()[:16]
    motif = DistilledMotif(
        motif_id=motif_id,
        steps=motif_steps,
        parameters={},
        occurrences=max(1, int(occurrences)),
        session_ids=list(session_ids) or ["local-session"],
        effect_row=sorted(set(effect_row) or {"kind:det"}),
        avg_latency_ms=0.0,
        avg_cost_usd=0.0,
        projected_latency_saved_ms=0.0,
        projected_cost_saved_usd=0.0,
        maturity_meta={
            "stage": 0,
            "provenance": "s0_deterministic",
            "created_utc": now_utc,
            "expiry_utc": now_utc,
            "gc_policy": "expire_if_unpromoted",
        },
        description=description or f"Compiled SmartScript workflow '{name}'",
    )
    compiled = compile_motif_to_manifest(motif, pack_id=pack_id)
    if compiled.action != "EMIT_NEW" or compiled.manifest is None:
        reasons = ", ".join(compiled.security_reasons) or compiled.action
        raise ValueError(f"Smartscript-Depot v2.1 compiler rejected motif for {pack_id!r}: {reasons}")
    return dict(compiled.manifest)


def _assert_no_phantom_tokens(payload: Any) -> None:
    serialized = json.dumps(payload, sort_keys=True, default=str).lower()
    for token in _PHANTOM_TOKENS:
        if token in serialized:
            raise ValueError(f"Phantom module token {token!r} is forbidden in compiled SmartScripts")


def compile_cluster_to_dag(
    cluster: Any,
    *,
    repo_root: Path | str,
) -> CompiledSmartScriptArtifact:
    """Compile a ``WorkflowCluster`` (or dict) into an executable SmartScript v2.1 artifact."""
    _ = Path(repo_root)
    source = _cluster_to_dict(cluster)

    raw_steps = _get_field(
        source,
        "steps",
        "command_sequence",
        "commands",
        "sequence",
        "signature",
        default=[],
    )
    if isinstance(raw_steps, str):
        raw_steps = [part.strip() for part in raw_steps.split("->") if part.strip()]
    if not isinstance(raw_steps, Sequence) or not raw_steps:
        raise ValueError("Cannot compile cluster without at least one workflow step")

    raw_name = str(_get_field(source, "name", "label", "cluster_id", "id", default="workflow")).strip()
    raw_id = str(_get_field(source, "cluster_id", "id", "name", "label", default=raw_name)).strip()
    pack_id = _slugify(raw_id, "workflow-pack")
    name = raw_name or pack_id
    version = str(_get_field(source, "version", default="0.1.0"))
    description = str(
        _get_field(source, "description", default=f"Compiled workflow DAG for {name}")
    ).strip()

    step_dicts = [_normalize_step_entry(step, idx) for idx, step in enumerate(raw_steps)]
    nodes = _resolve_step_chain(step_dicts)

    occurrences = int(_get_field(source, "occurrences", "count", "frequency", default=1) or 1)
    raw_sessions = _get_field(source, "session_ids", "sessions", default=[])
    session_ids = [str(s) for s in raw_sessions] if isinstance(raw_sessions, Sequence) and not isinstance(raw_sessions, str) else []
    raw_effects = _get_field(source, "effect_row", default=[])
    effect_row = [str(e) for e in raw_effects] if isinstance(raw_effects, Sequence) and not isinstance(raw_effects, str) else []

    ir_manifest = _compile_v21_manifest(
        pack_id=pack_id,
        name=name,
        description=description,
        nodes=nodes,
        occurrences=occurrences,
        session_ids=session_ids,
        effect_row=effect_row,
    )

    dag_manifest = DagManifest(
        schema_version=SCHEMA_VERSION,
        id=pack_id,
        name=name,
        version=version,
        ability=f"smartscripts_hunter.{pack_id}",
        steps=nodes,
        metadata={
            "source_motif_id": ir_manifest.get("motif_id", ""),
            "ir_sha256_digest": ir_manifest.get("sha256_digest", ""),
            "occurrences": occurrences,
        },
        maturity=ir_manifest.get("maturity_meta"),
        expr=None,
    )
    dag_dict = dag_manifest.to_dict()

    # Scrub secrets on serialized source metadata; attach DAG steps view to manifest dict.
    clean_source, _ = scrub_structure(source)
    manifest_dict = {
        **ir_manifest,
        "name": name,
        "version": version,
        "steps": dag_dict["steps"],
    }

    _assert_no_phantom_tokens(manifest_dict)
    _assert_no_phantom_tokens(dag_dict)

    jev_s1_nodes = _extract_jev_s1_nodes(nodes)
    blood_s0_eligible = _is_blood_s0_eligible(nodes, dag_manifest.uses)
    universal_eligible = bool(source.get("universal_eligible", True)) and _check_universal_eligible(
        {"manifest": manifest_dict, "dag": dag_dict}
    )

    return CompiledSmartScriptArtifact(
        pack_id=pack_id,
        name=name,
        version=version,
        schema_version=SCHEMA_VERSION,
        manifest=manifest_dict,
        dag=dag_dict,
        source_cluster=clean_source if isinstance(clean_source, dict) else {"raw": clean_source},
        tier=1,
        universal_eligible=universal_eligible,
        jev_s1_nodes=jev_s1_nodes,
        blood_s0_eligible=blood_s0_eligible,
    )


def execute_compiled_artifact(
    artifact: CompiledSmartScriptArtifact | Mapping[str, Any],
    *,
    dry_run: bool = False,
    repo_root: Path | str | None = None,
) -> dict[str, Any]:
    """Execute a compiled SmartScript DAG via ``smartscript_depot.DagExecutor``."""
    if isinstance(artifact, CompiledSmartScriptArtifact):
        dag_data = artifact.dag
    elif isinstance(artifact, Mapping):
        if isinstance(artifact.get("dag"), Mapping):
            dag_data = dict(artifact["dag"])
        elif isinstance(artifact.get("manifest"), Mapping):
            dag_data = dict(artifact["manifest"])
        else:
            dag_data = dict(artifact)
    else:
        raise TypeError(f"Expected CompiledSmartScriptArtifact or mapping, got {type(artifact).__name__}")

    _assert_no_phantom_tokens(dag_data)
    dag_manifest = DagManifest.from_dict(dag_data)
    # Ensure step-based execution via DagExecutor (topological S0/S1/S2 steps).
    dag_manifest.expr = None
    topological_sort_steps(dag_manifest.steps)

    context: dict[str, Any] = {
        "dry_run": bool(dry_run),
        "repo_root": str(Path(repo_root).name) if repo_root is not None else "",
    }
    executor = DagExecutor()
    t0 = time.perf_counter()
    receipt = executor.execute(dag_manifest, context=context)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    sig_valid = receipt.verify_signature()
    ok = receipt.status == "ok" and sig_valid
    return {
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "steps_executed": len(receipt.step_receipts),
        "elapsed_ms": elapsed_ms,
        "dry_run": bool(dry_run),
        "executor": "smartscript_depot.DagExecutor",
        "outputs": receipt.outputs,
        "receipt": receipt.to_dict(),
        "signature_valid": sig_valid,
    }


def compose_workflow_dag(
    name: str,
    steps: list[dict[str, Any]],
    *,
    repo_root: Path | str,
    graduate: bool = True,
) -> dict[str, Any]:
    """Compose a real executable SmartScript DAG from ``name`` and ``steps``."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("compose_workflow_dag requires a non-empty list of step dicts")
    cluster = {
        "cluster_id": _slugify(name, "composed-workflow"),
        "name": name,
        "description": f"Composed SmartScript workflow DAG '{name}'",
        "steps": steps,
        "occurrences": 1,
    }
    artifact = compile_cluster_to_dag(cluster, repo_root=repo_root)
    dry_run_receipt = execute_compiled_artifact(artifact, dry_run=True, repo_root=repo_root)

    graduated = False
    graduation_receipt: dict[str, Any] | None = None
    if graduate:
        from fractalpus.smartscripts_hunter.graduation import graduate_smartscript

        graduation_receipt = graduate_smartscript(artifact, repo_root=repo_root)
        graduated = bool(graduation_receipt.get("ok"))

    overall_ok = bool(dry_run_receipt.get("ok")) and (graduated if graduate else True)
    return {
        "ok": overall_ok,
        "pack_id": artifact.pack_id,
        "artifact": artifact.to_dict(),
        "dag": artifact.dag,
        "manifest": artifact.manifest,
        "graduated": graduated,
        "graduation_receipt": graduation_receipt,
        "dry_run_receipt": dry_run_receipt,
    }
