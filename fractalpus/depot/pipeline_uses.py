"""Pipeline ``uses:`` resolver and validator for ``smartscript.v2`` playbooks.

Pure Python 3.10+ stdlib only (no external packages).

Resolves ``uses: "depot/<ns>/<name>@sha256:<hex>"`` references against a
:class:`DepotRegistry` / :class:`DepotStore`, fails closed on hash mismatches,
missing hashes, or OSS-Shield blocks, parses ``${{ steps.<id>.outputs.<port> }}``
bindings, enforces typed port compatibility via
:func:`fractalpus.smartscripts.port_graph.is_port_compatible`, and computes a
deterministic topological execution order with :class:`graphlib.TopologicalSorter`.
"""

from __future__ import annotations

import graphlib
import hmac
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.smartscripts.port_graph import (
    PLAN_SCHEMA_VERSION,
    PortSpec,
    is_port_compatible,
)

from .depot_registry import DepotRegistry, DepotRegistryError, PackRef
from .depot_store import DepotStore
from .depot_verifier import (
    DepotVerificationError,
    verify_manifest_signature_or_raise,
    verify_pack_or_raise,
)

__all__ = [
    "PipelineValidationError",
    "ProvenanceReceipt",
    "ResolvedPipeline",
    "ResolvedStep",
    "resolve_pipeline",
    "validate_playbook_spec",
]

_STEP_REF_RE = re.compile(
    r"\$\{\{\s*steps\.([a-zA-Z0-9._-]+)\.outputs\.([a-zA-Z0-9._-]+)\s*\}\}"
)


class PipelineValidationError(Exception):
    """Raised when a playbook pipeline specification fails validation."""


@dataclass(frozen=True)
class ProvenanceReceipt:
    """Verified provenance record for a resolved Depot pack step."""

    pack_ref: str
    sha256: str
    verified: bool
    pack_id: str
    signed: bool = False
    signer: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_ref": self.pack_ref,
            "sha256": self.sha256,
            "verified": self.verified,
            "pack_id": self.pack_id,
            "signed": self.signed,
            "signer": self.signer,
        }


@dataclass(frozen=True)
class ResolvedStep:
    """Resolved and validated step inside a :class:`ResolvedPipeline`."""

    step_id: str
    uses: str | None
    pack_id: str | None
    step_spec: dict[str, Any]
    depends_on: tuple[str, ...]
    input_bindings: dict[str, Any]
    inputs: tuple[PortSpec, ...]
    outputs: tuple[PortSpec, ...]
    provenance: ProvenanceReceipt | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "uses": self.uses,
            "pack_id": self.pack_id,
            "step_spec": dict(self.step_spec),
            "depends_on": list(self.depends_on),
            "input_bindings": dict(self.input_bindings),
            "inputs": [p.to_dict() for p in self.inputs],
            "outputs": [p.to_dict() for p in self.outputs],
            "provenance": self.provenance.to_dict() if self.provenance is not None else None,
        }


@dataclass(frozen=True)
class ResolvedPipeline:
    """Topologically ordered, verified playbook pipeline."""

    name: str
    schema_version: str
    steps: tuple[ResolvedStep, ...]
    order: tuple[str, ...]
    provenance: tuple[ProvenanceReceipt, ...]
    metadata: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "schema_version": self.schema_version,
            "steps": [s.to_dict() for s in self.steps],
            "order": list(self.order),
            "provenance": [p.to_dict() for p in self.provenance],
            "metadata": dict(self.metadata),
        }


def _parse_port_specs(raw: Any) -> tuple[PortSpec, ...]:
    if not raw or not isinstance(raw, (list, tuple)):
        return ()
    specs: list[PortSpec] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, PortSpec):
            spec = item
        elif isinstance(item, Mapping):
            spec = PortSpec.from_dict(item)
        elif isinstance(item, str):
            text = item.strip()
            if not text:
                continue
            if ":" in text:
                port_name, schema_type = text.split(":", 1)
                spec = PortSpec(port=port_name.strip(), schema_type=schema_type.strip())
            else:
                spec = PortSpec(port=text, schema_type=text)
        else:
            continue
        if spec.port in seen:
            continue
        seen.add(spec.port)
        specs.append(spec)
    return tuple(specs)


def _merge_ports(base: tuple[PortSpec, ...], overrides: tuple[PortSpec, ...]) -> tuple[PortSpec, ...]:
    if not overrides:
        return base
    if not base:
        return overrides
    merged: dict[str, PortSpec] = {p.port: p for p in base}
    for spec in overrides:
        merged[spec.port] = spec
    return tuple(merged.values())


def _extract_step_refs(value: Any) -> list[tuple[str, str]]:
    """Recursively collect ``(step_id, output_port)`` template references."""
    refs: list[tuple[str, str]] = []
    if isinstance(value, str):
        for match in _STEP_REF_RE.finditer(value):
            refs.append((match.group(1), match.group(2)))
    elif isinstance(value, Mapping):
        for sub_val in value.values():
            refs.extend(_extract_step_refs(sub_val))
    elif isinstance(value, (list, tuple)):
        for item in value:
            refs.extend(_extract_step_refs(item))
    return refs


def _is_exact_step_ref(value: Any) -> tuple[str, str] | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    match = _STEP_REF_RE.fullmatch(stripped)
    if match is None:
        return None
    return match.group(1), match.group(2)


def _extract_string_list(raw: Any, *, field_name: str, step_id: str) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        cleaned = raw.strip()
        return [cleaned] if cleaned else []
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        result: list[str] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                raise PipelineValidationError(
                    f"Step '{step_id}' has invalid entry in '{field_name}': {item!r}"
                )
            result.append(item.strip())
        return result
    raise PipelineValidationError(
        f"Step '{step_id}' field '{field_name}' must be a string or list of strings"
    )


def _collect_input_bindings(step_spec: Mapping[str, Any]) -> dict[str, Any]:
    bindings: dict[str, Any] = {}
    raw_inputs = step_spec.get("inputs")
    if isinstance(raw_inputs, Mapping):
        bindings.update(dict(raw_inputs))
    raw_with = step_spec.get("with")
    if isinstance(raw_with, Mapping):
        bindings.update(dict(raw_with))
    return bindings


def _resolve_depot_step(
    *,
    step_id: str,
    uses: str,
    registry: DepotRegistry | None,
    store: DepotStore | None,
    require_signed: bool = False,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    verify_shell_patterns: bool = True,
) -> tuple[str, tuple[PortSpec, ...], tuple[PortSpec, ...], ProvenanceReceipt]:
    try:
        parsed_ref = PackRef.parse(uses)
    except DepotRegistryError as exc:
        raise PipelineValidationError(f"Step '{step_id}' has invalid depot ref '{uses}': {exc}") from exc

    if registry is not None:
        if store is not None:
            record = store.install(
                uses,
                registry,
                verifier=verify_pack_or_raise,
                require_signed=require_signed,
                signature_secret=signature_secret,
                trusted_keys=trusted_keys,
                public_key=public_key,
                verify_shell_patterns=verify_shell_patterns,
            )
            entry = registry.resolve(uses)
            is_signed = bool(entry.signature is not None or registry.manifest.signature is not None)
            receipt = ProvenanceReceipt(
                pack_ref=uses,
                sha256=record.sha256,
                verified=True,
                pack_id=entry.pack_id,
                signed=is_signed,
                signer=entry.signer or registry.manifest.signer,
            )
            return entry.pack_id, entry.inputs, entry.outputs, receipt

        entry = registry.resolve(uses)
        if registry.manifest.signature is not None:
            verify_manifest_signature_or_raise(
                registry.manifest.to_dict(),
                secret=signature_secret,
                trusted_keys=trusted_keys,
                public_key=public_key,
                require_signature=True,
                pack_id=entry.pack_id,
            )
        payload = registry.load_payload(entry)
        expected_hash = parsed_ref.sha256 or entry.sha256
        result = verify_pack_or_raise(
            payload,
            expected_sha256=expected_hash,
            require_hash=True,
            pack_id=entry.pack_id,
            manifest=entry.to_dict(),
            signature=entry.signature,
            signature_secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            signature_alg=entry.signature_alg,
            signer=entry.signer,
            require_signed=require_signed,
            check_shell_patterns=verify_shell_patterns,
        )
        is_signed = bool(entry.signature is not None or registry.manifest.signature is not None)
        receipt = ProvenanceReceipt(
            pack_ref=uses,
            sha256=result.sha256,
            verified=bool(result.ok),
            pack_id=entry.pack_id,
            signed=is_signed,
            signer=entry.signer or registry.manifest.signer,
        )
        return entry.pack_id, entry.inputs, entry.outputs, receipt

    if store is not None:
        result = store.verify_installed(parsed_ref.pack_id)
        if not result.ok:
            if result.reason == "not_installed":
                raise PipelineValidationError(
                    f"Step '{step_id}' references depot pack '{uses}' which is not installed and no registry was provided"
                )
            raise DepotVerificationError(
                f"Installed pack verification failed for {parsed_ref.pack_id}: {result.reason}",
                result,
            )
        if parsed_ref.sha256 and not hmac.compare_digest(result.sha256, parsed_ref.sha256):
            raise DepotVerificationError(
                f"Installed pack '{parsed_ref.pack_id}' SHA-256 does not match requested ref '{uses}'",
                result,
            )
        record = store.get_record(parsed_ref.pack_id)
        rec_meta = record.metadata if record is not None else {}
        is_signed = bool(rec_meta.get("signed"))
        if require_signed and not is_signed:
            raise DepotVerificationError(
                f"Installed pack '{parsed_ref.pack_id}' is unsigned but require_signed=True",
                result,
            )
        in_ports = _parse_port_specs(rec_meta.get("inputs")) if record else ()
        out_ports = _parse_port_specs(rec_meta.get("outputs")) if record else ()
        receipt = ProvenanceReceipt(
            pack_ref=uses,
            sha256=result.sha256,
            verified=True,
            pack_id=parsed_ref.pack_id,
            signed=is_signed,
            signer=str(rec_meta["signer"]) if rec_meta.get("signer") else None,
        )
        return parsed_ref.pack_id, in_ports, out_ports, receipt

    raise PipelineValidationError(
        f"Step '{step_id}' references depot pack '{uses}', but neither registry nor store was provided"
    )


def resolve_pipeline(
    spec: Mapping[str, Any],
    *,
    registry: DepotRegistry | None = None,
    store: DepotStore | None = None,
    require_signed: bool = False,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    verify_shell_patterns: bool = True,
) -> ResolvedPipeline:
    """Resolve and validate a ``smartscript.v2`` playbook pipeline specification."""
    if not isinstance(spec, Mapping):
        raise PipelineValidationError("Pipeline spec must be a mapping")

    name = str(spec.get("name") or spec.get("id") or "unnamed").strip() or "unnamed"
    schema_version = str(spec.get("schema_version") or PLAN_SCHEMA_VERSION).strip()
    raw_meta = spec.get("metadata")
    metadata: dict[str, Any] = dict(raw_meta) if isinstance(raw_meta, Mapping) else {}
    if "description" in spec and "description" not in metadata:
        metadata["description"] = spec["description"]

    raw_steps = spec.get("steps")
    if not isinstance(raw_steps, (list, tuple)):
        raise PipelineValidationError("Pipeline spec must contain a 'steps' list")

    # Pass 1: parse steps, reject duplicate IDs, resolve & verify depot packs.
    parsed_steps: dict[str, dict[str, Any]] = {}
    for index, raw_step in enumerate(raw_steps):
        if not isinstance(raw_step, Mapping):
            raise PipelineValidationError(f"Step at index {index} must be a mapping")

        raw_id = raw_step.get("id") or raw_step.get("step_id") or raw_step.get("name")
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise PipelineValidationError(f"Step at index {index} is missing a valid 'id'")
        step_id = raw_id.strip()
        if step_id in parsed_steps:
            raise PipelineValidationError(f"Duplicate step id '{step_id}'")

        raw_uses = raw_step.get("uses")
        uses = str(raw_uses).strip() if isinstance(raw_uses, str) and raw_uses.strip() else None

        step_in_overrides = _parse_port_specs(raw_step.get("consumes"))
        if not step_in_overrides and isinstance(raw_step.get("inputs"), (list, tuple)):
            step_in_overrides = _parse_port_specs(raw_step.get("inputs"))

        step_out_overrides = _parse_port_specs(raw_step.get("produces"))
        if not step_out_overrides:
            step_out_overrides = _parse_port_specs(raw_step.get("outputs"))

        pack_id: str | None = None
        pack_inputs: tuple[PortSpec, ...] = ()
        pack_outputs: tuple[PortSpec, ...] = ()
        provenance: ProvenanceReceipt | None = None

        if uses is not None and uses.startswith("depot/"):
            pack_id, pack_inputs, pack_outputs, provenance = _resolve_depot_step(
                step_id=step_id,
                uses=uses,
                registry=registry,
                store=store,
                require_signed=require_signed,
                signature_secret=signature_secret,
                trusted_keys=trusted_keys,
                public_key=public_key,
                verify_shell_patterns=verify_shell_patterns,
            )

        inputs = _merge_ports(pack_inputs, step_in_overrides)
        outputs = _merge_ports(pack_outputs, step_out_overrides)
        input_bindings = _collect_input_bindings(raw_step)

        explicit_deps: list[str] = []
        for field_name in ("needs", "depends_on"):
            for dep in _extract_string_list(raw_step.get(field_name), field_name=field_name, step_id=step_id):
                if dep not in explicit_deps:
                    explicit_deps.append(dep)

        parsed_steps[step_id] = {
            "step_id": step_id,
            "uses": uses,
            "pack_id": pack_id,
            "step_spec": dict(raw_step),
            "explicit_deps": explicit_deps,
            "input_bindings": input_bindings,
            "inputs": inputs,
            "outputs": outputs,
            "provenance": provenance,
        }

    # Pass 2: validate references, required inputs, and port type compatibility.
    deps_by_id: dict[str, list[str]] = {}
    for step_id, info in parsed_steps.items():
        deps: list[str] = []

        for dep_id in info["explicit_deps"]:
            if dep_id not in parsed_steps:
                raise PipelineValidationError(
                    f"Step '{step_id}' depends on unknown upstream step '{dep_id}'"
                )
            if dep_id not in deps:
                deps.append(dep_id)

        inputs_by_name: dict[str, PortSpec] = {p.port: p for p in info["inputs"]}
        bindings: dict[str, Any] = info["input_bindings"]

        for input_name, bound_value in bindings.items():
            refs = _extract_step_refs(bound_value)
            for up_step_id, up_port_name in refs:
                if up_step_id not in parsed_steps:
                    raise PipelineValidationError(
                        f"Step '{step_id}' input '{input_name}' references unknown step '{up_step_id}'"
                    )
                if up_step_id not in deps:
                    deps.append(up_step_id)

                up_outputs: dict[str, PortSpec] = {
                    p.port: p for p in parsed_steps[up_step_id]["outputs"]
                }
                if up_port_name not in up_outputs:
                    raise PipelineValidationError(
                        f"Step '{step_id}' input '{input_name}' references unknown output port "
                        f"'{up_port_name}' on step '{up_step_id}'"
                    )

            exact_ref = _is_exact_step_ref(bound_value)
            if exact_ref is not None and input_name in inputs_by_name:
                up_step_id, up_port_name = exact_ref
                producer_spec = {
                    p.port: p for p in parsed_steps[up_step_id]["outputs"]
                }[up_port_name]
                consumer_spec = inputs_by_name[input_name]
                if not is_port_compatible(producer_spec.schema_type, consumer_spec.schema_type):
                    raise PipelineValidationError(
                        f"Port type mismatch on step '{step_id}' input '{input_name}': "
                        f"'{up_step_id}.outputs.{up_port_name}' produces "
                        f"'{producer_spec.schema_type}', which is incompatible with "
                        f"'{consumer_spec.schema_type}'"
                    )

        raw_defaults = info["step_spec"].get("defaults")
        defaults_map = raw_defaults if isinstance(raw_defaults, Mapping) else {}
        for port_spec in info["inputs"]:
            if not port_spec.required:
                continue
            if port_spec.port in bindings:
                continue
            if port_spec.port in defaults_map:
                continue
            raise PipelineValidationError(
                f"Step '{step_id}' is missing required input '{port_spec.port}'"
            )

        deps_by_id[step_id] = deps

    # Pass 3: topological sort & cycle detection.
    sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter(
        {step_id: set(deps) for step_id, deps in deps_by_id.items()}
    )
    try:
        order = tuple(sorter.static_order())
    except graphlib.CycleError as exc:
        raise PipelineValidationError(
            f"Dependency cycle detected in pipeline '{name}': {exc}"
        ) from exc

    resolved_steps: list[ResolvedStep] = []
    provenance_list: list[ProvenanceReceipt] = []
    for step_id in order:
        info = parsed_steps[step_id]
        prov: ProvenanceReceipt | None = info["provenance"]
        if prov is not None:
            provenance_list.append(prov)
        resolved_steps.append(
            ResolvedStep(
                step_id=step_id,
                uses=info["uses"],
                pack_id=info["pack_id"],
                step_spec=info["step_spec"],
                depends_on=tuple(deps_by_id[step_id]),
                input_bindings=dict(info["input_bindings"]),
                inputs=info["inputs"],
                outputs=info["outputs"],
                provenance=prov,
            )
        )

    return ResolvedPipeline(
        name=name,
        schema_version=schema_version,
        steps=tuple(resolved_steps),
        order=order,
        provenance=tuple(provenance_list),
        metadata=metadata,
    )


def validate_playbook_spec(
    spec: Mapping[str, Any],
    *,
    registry: DepotRegistry | None = None,
    store: DepotStore | None = None,
    require_signed: bool = False,
    signature_secret: bytes | str | None = None,
    trusted_keys: Mapping[str, bytes | str] | None = None,
    public_key: bytes | str | None = None,
    verify_shell_patterns: bool = True,
) -> dict[str, Any]:
    """Validate a playbook specification and return a structured summary dict."""
    schema_version = (
        str(spec.get("schema_version") or PLAN_SCHEMA_VERSION)
        if isinstance(spec, Mapping)
        else PLAN_SCHEMA_VERSION
    )
    name = (
        str(spec.get("name") or spec.get("id") or "unnamed")
        if isinstance(spec, Mapping)
        else "unnamed"
    )
    raw_steps = spec.get("steps") if isinstance(spec, Mapping) else None
    step_count = len(raw_steps) if isinstance(raw_steps, (list, tuple)) else 0

    try:
        resolved = resolve_pipeline(
            spec,
            registry=registry,
            store=store,
            require_signed=require_signed,
            signature_secret=signature_secret,
            trusted_keys=trusted_keys,
            public_key=public_key,
            verify_shell_patterns=verify_shell_patterns,
        )
    except (PipelineValidationError, DepotVerificationError, DepotRegistryError) as exc:
        return {
            "ok": False,
            "schema_version": schema_version,
            "name": name,
            "step_count": step_count,
            "order": [],
            "provenance": [],
            "errors": [str(exc)],
        }

    return {
        "ok": True,
        "schema_version": resolved.schema_version,
        "name": resolved.name,
        "step_count": len(resolved.steps),
        "order": list(resolved.order),
        "provenance": [p.to_dict() for p in resolved.provenance],
        "errors": [],
    }
