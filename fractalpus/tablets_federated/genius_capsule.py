"""Executable, proof-carrying Genius Capsules (v1) for federated skill transfer.

Bundles a compact (< 4096 bytes) C5 ``DomainPackTablet`` with validated
``smartscript.v2`` executable DAG portals, hydratable ``SquadTopology``
cartridge specs, counterfactual verifier specifications, a SHA-256 proof
certificate, zero-leakage hygiene attestation, and detached cryptographic
signatures.

Pure Python 3.10+ stdlib + internal Fractalpus imports. ``python -I`` safe.
"""

# wiring-exempt: reason=OURO05 disjoint 9-file lane; __main__.py CLI consumer wired in follow-up integration PR expiry=2027-01-31

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, replace
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any
import uuid

from fractalpus.federation_consent import DEFAULT_FEDERATION_DIR_REL
from fractalpus.octopus_ledger.emitter import record_organ_activation
from fractalpus.security.github_airlock_gate import (
    AirlockBlockedError,
    check_github_egress_airlock,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagValidationError,
    canonical_hash,
    compile_dag,
    lift_plan,
)
from fractalpus.sovereign.ephemeral_mind import IndividualCartridge
from fractalpus.sovereign.squad_process import SquadMemberSlot, SquadTopology
from fractalpus.tablets_federated.federation_bridge import check_tablet_federation_consent
from fractalpus.tablets_federated.schema import (
    CANONICAL_PROVENANCES,
    DOMAIN_PACK_KINDS,
    SIGNATURE_SCHEMES,
    DomainPackTablet,
    TabletBudgetError,
    TabletExportReceipt,
    TabletImportReceipt,
    TabletSchemaError,
    canonical_json_bytes,
    compute_capsule_id,
    parse_iso_utc,
    utc_now_iso,
    validate_tablet_budget,
)
from fractalpus.tablets_federated.scrubber import (
    TabletHygieneReport,
    assert_tablet_clean,
    scan_tablet_hygiene,
)
from fractalpus.tablets_federated.signing import (
    TabletKeyring,
    TabletSigningError,
    TabletTrustPolicy,
    TabletVerificationResult,
)

GENIUS_CAPSULE_SCHEMA_VERSION = "1.0"
GENIUS_CAPSULE_KIND = "genius_capsule_v1"
GENIUS_CAPSULE_EXPORT_CAPABILITY_ID = "tablets_federated.genius_capsule_export"
GENIUS_CAPSULE_IMPORT_CAPABILITY_ID = "tablets_federated.genius_capsule_import"
DEFAULT_GENIUS_CAPSULES_SUBDIR = "genius_capsules"

VALID_VERIFIER_KINDS: frozenset[str] = frozenset(
    {
        "file_contains",
        "file_absent",
        "json_field",
        "python_expr",
        "callable_ref",
        "counterfactual_probe",
    }
)

__all__ = [
    "DEFAULT_GENIUS_CAPSULES_SUBDIR",
    "GENIUS_CAPSULE_EXPORT_CAPABILITY_ID",
    "GENIUS_CAPSULE_IMPORT_CAPABILITY_ID",
    "GENIUS_CAPSULE_KIND",
    "GENIUS_CAPSULE_SCHEMA_VERSION",
    "VALID_VERIFIER_KINDS",
    "GeniusCapsuleV1",
    "GeniusSquadCartridgeSpec",
    "GeniusVerifierSpec",
    "build_genius_capsule",
    "export_genius_capsule",
    "import_genius_capsules",
    "verify_genius_capsule",
]

_SHA256_ID_RE = re.compile(r"^sha256:([0-9a-f]{64})$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")

_EXPORT_CONSUMER_ID = "tablets_federated.federation_store"
_IMPORT_CONSUMER_ID = "tablets_federated.capsule_consumer"

_REQUIRED_CAPSULE_KEYS: frozenset[str] = frozenset(
    {
        "schema_version",
        "capsule_kind",
        "capsule_id",
        "domain_pack",
        "title",
        "version",
        "publisher_id",
        "created_utc",
        "expiry_utc",
        "min_fractalpus_version",
        "parent_capsule_ids",
        "arrival_tablet",
        "executable_portals",
        "squad_cartridges",
        "verifiers",
        "proof_certificate",
        "leakage_attestation_digest",
        "signature_scheme",
    }
)

_REQUIRED_VERIFIER_KEYS: frozenset[str] = frozenset(
    {"verifier_id", "description", "kind", "target", "expected"}
)

_REQUIRED_SQUAD_KEYS: frozenset[str] = frozenset(
    {"topology_id", "name", "description", "cartridges", "slots"}
)


def _elapsed_ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 3)


def _validate_provenance(provenance: str) -> str:
    if not isinstance(provenance, str) or provenance not in CANONICAL_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(CANONICAL_PROVENANCES)}"
        )
    return provenance


def _resolve_federation_dir(federation_dir: str | Path | None) -> Path:
    if federation_dir is not None:
        return Path(federation_dir)
    return Path.home() / DEFAULT_FEDERATION_DIR_REL


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write *data* to *dest* via same-dir tempfile + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(dest.parent),
            prefix=".tmp-",
            suffix=".json",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, dest)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def _require_non_empty_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TabletSchemaError(f"{field_name} must be a non-empty string")
    return value


def _require_sha256_id(value: Any, field_name: str) -> str:
    if not isinstance(value, str) or not _SHA256_ID_RE.match(value):
        raise TabletSchemaError(f"{field_name} must match 'sha256:<64-lowercase-hex>'")
    return value


def _require_str_tuple(
    value: Any,
    field_name: str,
    *,
    allow_empty: bool = True,
) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TabletSchemaError(f"{field_name} must be a sequence of non-empty strings")
    if not allow_empty and len(value) == 0:
        raise TabletSchemaError(
            f"{field_name} must be a non-empty sequence of non-empty strings"
        )
    items: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item.strip():
            raise TabletSchemaError(f"{field_name}[{idx}] must be a non-empty string")
        items.append(item)
    return tuple(items)


def _validate_mapping_copy(value: Any, field_name: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise TabletSchemaError(f"{field_name} must be a mapping")
    copied = copy.deepcopy(dict(value))
    canonical_json_bytes(copied)
    return copied


def _validate_mapping_tuple(value: Any, field_name: str) -> tuple[dict[str, Any], ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise TabletSchemaError(f"{field_name} must be a sequence of mappings")
    return tuple(
        _validate_mapping_copy(item, f"{field_name}[{idx}]")
        for idx, item in enumerate(value)
    )


def _validate_signature_dict(signature: Any, expected_scheme: str) -> dict[str, Any]:
    if not isinstance(signature, Mapping):
        raise TabletSchemaError("signature must be a mapping")
    copied = copy.deepcopy(dict(signature))
    canonical_json_bytes(copied)
    alg = copied.get("algorithm")
    if not isinstance(alg, str) or alg not in SIGNATURE_SCHEMES:
        raise TabletSchemaError(
            f"signature.algorithm must be one of {SIGNATURE_SCHEMES}"
        )
    if alg != expected_scheme:
        raise TabletSchemaError(
            f"signature.algorithm ({alg!r}) does not match signature_scheme ({expected_scheme!r})"
        )
    _require_non_empty_str(copied.get("key_id"), "signature.key_id")
    sig_hex = copied.get("sig_hex")
    if (
        not isinstance(sig_hex, str)
        or not sig_hex
        or len(sig_hex) % 2 != 0
        or not _HEX_RE.match(sig_hex)
    ):
        raise TabletSchemaError("signature.sig_hex must be a non-empty even-length hex string")
    return copied


def _validate_portal_dict(raw_portal: Any) -> dict[str, Any]:
    if not isinstance(raw_portal, Mapping):
        raise DagValidationError("portal must be a mapping")
    plan = lift_plan(raw_portal)
    compiled = compile_dag(plan.plan_id, plan.nodes, metadata=plan.metadata)
    if compiled.schema_version != PLAN_SCHEMA_VERSION:
        raise DagValidationError(
            f"Portal schema_version must be {PLAN_SCHEMA_VERSION!r}, got {compiled.schema_version!r}"
        )
    return compiled.to_dict()


def _emit_decision_activation(
    repo_root: str | Path,
    *,
    organ_id: str,
    consumer_id: str,
    activation_mechanism: str,
    provenance: str,
    effective: bool,
    latency_ms: float,
    behavioral_delta: Mapping[str, Any],
    detail: Mapping[str, Any],
) -> None:
    """Emit linked DecisionContractV1 + DecisionEffectV1 ledger event(s)."""
    canonical_prov = _validate_provenance(provenance)
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "consumer_id": consumer_id,
        "default_on": True,
        "activation_mechanism": activation_mechanism,
        "provenance": canonical_prov,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "consumer_id": consumer_id,
        "default_on": True,
        "activation_mechanism": activation_mechanism,
        "provenance": canonical_prov,
        "behavioral_delta": copy.deepcopy(dict(behavioral_delta)),
    }
    payload_detail = copy.deepcopy(dict(detail))
    payload_detail["consumer_id"] = consumer_id
    payload_detail["default_on"] = True
    payload_detail["activation_mechanism"] = activation_mechanism
    record_organ_activation(
        organ_id,
        phase="runtime",
        invoked=True,
        effective=effective,
        latency_ms=latency_ms,
        detail=payload_detail,
        ops_dir=Path(repo_root) / ".ops",
        execution_id=f"gcapsule-{uuid.uuid4().hex[:16]}",
        kind="organ",
        provenance=canonical_prov,
        decision_contract=contract,
        decision_effect=effect,
    )


@dataclass(frozen=True)
class GeniusVerifierSpec:
    """Declarative verifier specification carried inside a Genius Capsule."""

    verifier_id: str
    description: str
    kind: str
    target: str
    expected: Any
    counterfactual_mutant: Mapping[str, Any] | None = None

    def __post_init__(self) -> None:
        _require_non_empty_str(self.verifier_id, "verifier_id")
        _require_non_empty_str(self.description, "description")
        _require_non_empty_str(self.target, "target")
        if not isinstance(self.kind, str) or self.kind not in VALID_VERIFIER_KINDS:
            raise TabletSchemaError(
                f"verifier kind must be one of {sorted(VALID_VERIFIER_KINDS)}, got {self.kind!r}"
            )
        expected_copy = copy.deepcopy(self.expected)
        canonical_json_bytes(expected_copy)
        object.__setattr__(self, "expected", expected_copy)
        if self.counterfactual_mutant is not None:
            mutant_copy = _validate_mapping_copy(
                self.counterfactual_mutant, "counterfactual_mutant"
            )
            object.__setattr__(self, "counterfactual_mutant", mutant_copy)

    def to_dict(self) -> dict[str, Any]:
        """Serialize this verifier specification to a JSON-compatible dict."""
        return {
            "verifier_id": self.verifier_id,
            "description": self.description,
            "kind": self.kind,
            "target": self.target,
            "expected": copy.deepcopy(self.expected),
            "counterfactual_mutant": (
                copy.deepcopy(dict(self.counterfactual_mutant))
                if self.counterfactual_mutant is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GeniusVerifierSpec:
        """Strictly parse and validate a ``GeniusVerifierSpec`` from a mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("GeniusVerifierSpec data must be a mapping")
        missing = sorted(k for k in _REQUIRED_VERIFIER_KEYS if k not in data)
        if missing:
            raise TabletSchemaError(
                f"Missing required GeniusVerifierSpec keys: {', '.join(missing)}"
            )
        raw_mutant = data.get("counterfactual_mutant")
        mutant = (
            _validate_mapping_copy(raw_mutant, "counterfactual_mutant")
            if raw_mutant is not None
            else None
        )
        return cls(
            verifier_id=data["verifier_id"],
            description=data["description"],
            kind=data["kind"],
            target=data["target"],
            expected=data["expected"],
            counterfactual_mutant=mutant,
        )


@dataclass(frozen=True)
class GeniusSquadCartridgeSpec:
    """Serializable specification for hydrating a multi-stage ``SquadTopology``."""

    topology_id: str
    name: str
    description: str
    cartridges: tuple[dict[str, Any], ...]
    slots: tuple[dict[str, Any], ...]

    def __post_init__(self) -> None:
        _require_non_empty_str(self.topology_id, "topology_id")
        _require_non_empty_str(self.name, "name")
        _require_non_empty_str(self.description, "description")
        object.__setattr__(
            self,
            "cartridges",
            _validate_mapping_tuple(self.cartridges, "cartridges"),
        )
        object.__setattr__(
            self,
            "slots",
            _validate_mapping_tuple(self.slots, "slots"),
        )

    def to_individual_cartridges(self) -> tuple[IndividualCartridge, ...]:
        """Hydrate ``cartridges`` into validated ``IndividualCartridge`` instances."""
        hydrated: list[IndividualCartridge] = []
        seen_ids: set[str] = set()
        for idx, raw in enumerate(self.cartridges):
            cid = _require_non_empty_str(
                raw.get("cartridge_id"), f"cartridges[{idx}].cartridge_id"
            )
            if cid in seen_ids:
                raise TabletSchemaError(f"Duplicate cartridge_id: {cid!r}")
            seen_ids.add(cid)
            specialty = _require_non_empty_str(
                raw.get("specialty"), f"cartridges[{idx}].specialty"
            )
            system_prompt = raw.get("system_prompt")
            if not isinstance(system_prompt, str):
                raise TabletSchemaError(
                    f"cartridges[{idx}].system_prompt must be a string"
                )
            allowed_tools = _require_str_tuple(
                raw.get("allowed_tools", ()),
                f"cartridges[{idx}].allowed_tools",
                allow_empty=True,
            )
            evolved_scars = _require_str_tuple(
                raw.get("evolved_scars", ()),
                f"cartridges[{idx}].evolved_scars",
                allow_empty=True,
            )
            reasoning_effort = raw.get("reasoning_effort", "none")
            routing_mode = raw.get("routing_mode", "standard")
            version = raw.get("version", "1.0.0")
            hydrated.append(
                IndividualCartridge(
                    cartridge_id=cid,
                    specialty=specialty,
                    system_prompt=system_prompt,
                    allowed_tools=allowed_tools,
                    reasoning_effort=str(reasoning_effort),
                    routing_mode=str(routing_mode),
                    evolved_scars=evolved_scars,
                    version=str(version),
                )
            )
        return tuple(hydrated)

    def to_squad_topology(self) -> SquadTopology:
        """Hydrate this spec into a validated ``SquadTopology``."""
        if not self.slots:
            raise TabletSchemaError(
                f"Squad topology {self.topology_id!r} requires at least one slot"
            )
        cartridges = self.to_individual_cartridges()
        by_id = {c.cartridge_id: c for c in cartridges}
        member_slots: list[SquadMemberSlot] = []
        for idx, raw_slot in enumerate(self.slots):
            slot_id = _require_non_empty_str(
                raw_slot.get("slot_id"), f"slots[{idx}].slot_id"
            )
            role = _require_non_empty_str(raw_slot.get("role"), f"slots[{idx}].role")
            cid = _require_non_empty_str(
                raw_slot.get("cartridge_id"), f"slots[{idx}].cartridge_id"
            )
            cartridge = by_id.get(cid)
            if cartridge is None:
                raise TabletSchemaError(
                    f"slots[{idx}] references unknown cartridge_id {cid!r}"
                )
            stage_raw = raw_slot.get("stage", 0)
            if isinstance(stage_raw, bool) or not isinstance(stage_raw, int) or stage_raw < 0:
                raise TabletSchemaError(
                    f"slots[{idx}].stage must be a non-negative integer"
                )
            max_turns_raw = raw_slot.get("max_turns", 5)
            if (
                isinstance(max_turns_raw, bool)
                or not isinstance(max_turns_raw, int)
                or max_turns_raw < 1
            ):
                raise TabletSchemaError(
                    f"slots[{idx}].max_turns must be a positive integer"
                )
            out_schema_raw = raw_slot.get("output_schema")
            output_schema = (
                _validate_mapping_copy(out_schema_raw, f"slots[{idx}].output_schema")
                if out_schema_raw is not None
                else None
            )
            member_slots.append(
                SquadMemberSlot(
                    slot_id=slot_id,
                    role=role,
                    cartridge=cartridge,
                    stage=stage_raw,
                    max_turns=max_turns_raw,
                    output_schema=output_schema,
                )
            )
        return SquadTopology(
            topology_id=self.topology_id,
            name=self.name,
            slots=tuple(member_slots),
            description=self.description,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this squad cartridge specification to a JSON-compatible dict."""
        return {
            "topology_id": self.topology_id,
            "name": self.name,
            "description": self.description,
            "cartridges": [copy.deepcopy(c) for c in self.cartridges],
            "slots": [copy.deepcopy(s) for s in self.slots],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GeniusSquadCartridgeSpec:
        """Strictly parse and validate a ``GeniusSquadCartridgeSpec`` from a mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("GeniusSquadCartridgeSpec data must be a mapping")
        missing = sorted(k for k in _REQUIRED_SQUAD_KEYS if k not in data)
        if missing:
            raise TabletSchemaError(
                f"Missing required GeniusSquadCartridgeSpec keys: {', '.join(missing)}"
            )
        return cls(
            topology_id=data["topology_id"],
            name=data["name"],
            description=data["description"],
            cartridges=_validate_mapping_tuple(data["cartridges"], "cartridges"),
            slots=_validate_mapping_tuple(data["slots"], "slots"),
        )


@dataclass(frozen=True)
class GeniusCapsuleV1:
    """Signed, proof-carrying Genius Capsule bundling knowledge, DAGs, squads, and verifiers."""

    schema_version: str
    capsule_kind: str
    capsule_id: str
    domain_pack: str
    title: str
    version: str
    publisher_id: str
    created_utc: str
    expiry_utc: str
    min_fractalpus_version: str
    parent_capsule_ids: tuple[str, ...]
    arrival_tablet: dict[str, Any]
    executable_portals: tuple[dict[str, Any], ...]
    squad_cartridges: tuple[dict[str, Any], ...]
    verifiers: tuple[dict[str, Any], ...]
    proof_certificate: dict[str, Any]
    leakage_attestation_digest: str
    signature_scheme: str
    signature: dict[str, Any] | None = None

    def canonical_body(self) -> dict[str, Any]:
        """Return canonical payload excluding ``capsule_id`` and ``signature``."""
        return {
            "schema_version": self.schema_version,
            "capsule_kind": self.capsule_kind,
            "domain_pack": self.domain_pack,
            "title": self.title,
            "version": self.version,
            "publisher_id": self.publisher_id,
            "created_utc": self.created_utc,
            "expiry_utc": self.expiry_utc,
            "min_fractalpus_version": self.min_fractalpus_version,
            "parent_capsule_ids": list(self.parent_capsule_ids),
            "arrival_tablet": copy.deepcopy(self.arrival_tablet),
            "executable_portals": [copy.deepcopy(p) for p in self.executable_portals],
            "squad_cartridges": [copy.deepcopy(s) for s in self.squad_cartridges],
            "verifiers": [copy.deepcopy(v) for v in self.verifiers],
            "proof_certificate": copy.deepcopy(self.proof_certificate),
            "leakage_attestation_digest": self.leakage_attestation_digest,
            "signature_scheme": self.signature_scheme,
        }

    def to_dict(self) -> dict[str, Any]:
        """Serialize the full capsule including ``capsule_id`` and ``signature``."""
        data = self.canonical_body()
        data["capsule_id"] = self.capsule_id
        data["signature"] = (
            copy.deepcopy(self.signature) if self.signature is not None else None
        )
        return data

    def canonical_bytes(self) -> bytes:
        """Serialize the full capsule as deterministic UTF-8 canonical JSON bytes."""
        return canonical_json_bytes(self.to_dict())

    def signing_bytes(self) -> bytes:
        """Return canonical UTF-8 JSON bytes covered by the detached signature."""
        payload = self.canonical_body()
        payload["capsule_id"] = self.capsule_id
        return canonical_json_bytes(payload)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> GeniusCapsuleV1:
        """Strictly parse and validate a ``GeniusCapsuleV1`` mapping."""
        if not isinstance(data, Mapping):
            raise TabletSchemaError("GeniusCapsuleV1 data must be a mapping")
        missing = sorted(k for k in _REQUIRED_CAPSULE_KEYS if k not in data)
        if missing:
            raise TabletSchemaError(
                f"Missing required GeniusCapsuleV1 keys: {', '.join(missing)}"
            )

        schema_version = _require_non_empty_str(
            data.get("schema_version"), "schema_version"
        )
        capsule_kind = data.get("capsule_kind")
        if capsule_kind != GENIUS_CAPSULE_KIND:
            raise TabletSchemaError(
                f"capsule_kind must equal {GENIUS_CAPSULE_KIND!r}"
            )
        capsule_id = _require_sha256_id(data.get("capsule_id"), "capsule_id")
        domain_pack = data.get("domain_pack")
        if not isinstance(domain_pack, str) or domain_pack not in DOMAIN_PACK_KINDS:
            raise TabletSchemaError(
                f"domain_pack must be one of {DOMAIN_PACK_KINDS}"
            )
        title = _require_non_empty_str(data.get("title"), "title")
        version = _require_non_empty_str(data.get("version"), "version")
        publisher_id = _require_non_empty_str(data.get("publisher_id"), "publisher_id")

        created_utc = data.get("created_utc")
        expiry_utc = data.get("expiry_utc")
        created_dt = parse_iso_utc(created_utc, "created_utc")
        expiry_dt = parse_iso_utc(expiry_utc, "expiry_utc")
        if expiry_dt <= created_dt:
            raise TabletSchemaError("expiry_utc must be strictly after created_utc")

        min_version = _require_non_empty_str(
            data.get("min_fractalpus_version"), "min_fractalpus_version"
        )
        raw_parents = _require_str_tuple(
            data.get("parent_capsule_ids"), "parent_capsule_ids", allow_empty=True
        )
        parent_ids = tuple(
            _require_sha256_id(pid, f"parent_capsule_ids[{idx}]")
            for idx, pid in enumerate(raw_parents)
        )
        arrival_tablet = _validate_mapping_copy(
            data.get("arrival_tablet"), "arrival_tablet"
        )
        executable_portals = _validate_mapping_tuple(
            data.get("executable_portals"), "executable_portals"
        )
        squad_cartridges = _validate_mapping_tuple(
            data.get("squad_cartridges"), "squad_cartridges"
        )
        verifiers = _validate_mapping_tuple(data.get("verifiers"), "verifiers")
        proof_certificate = _validate_mapping_copy(
            data.get("proof_certificate"), "proof_certificate"
        )
        leakage_digest = _require_non_empty_str(
            data.get("leakage_attestation_digest"), "leakage_attestation_digest"
        )
        signature_scheme = data.get("signature_scheme")
        if (
            not isinstance(signature_scheme, str)
            or signature_scheme not in SIGNATURE_SCHEMES
        ):
            raise TabletSchemaError(
                f"signature_scheme must be one of {SIGNATURE_SCHEMES}"
            )
        raw_sig = data.get("signature")
        signature = (
            _validate_signature_dict(raw_sig, signature_scheme)
            if raw_sig is not None
            else None
        )

        return cls(
            schema_version=schema_version,
            capsule_kind=capsule_kind,
            capsule_id=capsule_id,
            domain_pack=domain_pack,
            title=title,
            version=version,
            publisher_id=publisher_id,
            created_utc=created_utc,
            expiry_utc=expiry_utc,
            min_fractalpus_version=min_version,
            parent_capsule_ids=parent_ids,
            arrival_tablet=arrival_tablet,
            executable_portals=executable_portals,
            squad_cartridges=squad_cartridges,
            verifiers=verifiers,
            proof_certificate=proof_certificate,
            leakage_attestation_digest=leakage_digest,
            signature_scheme=signature_scheme,
            signature=signature,
        )


def build_genius_capsule(
    arrival_tablet: DomainPackTablet,
    *,
    executable_portals: Sequence[Mapping[str, Any]],
    squad_cartridges: Sequence[GeniusSquadCartridgeSpec | Mapping[str, Any]] = (),
    verifiers: Sequence[GeniusVerifierSpec | Mapping[str, Any]] = (),
    keyring: TabletKeyring,
    key_id: str,
    signature_scheme: str = "hmac-sha256",
    publisher_id: str | None = None,
    created_utc: str | None = None,
    expiry_utc: str | None = None,
    min_fractalpus_version: str = "0.1.0",
    parent_capsule_ids: Sequence[str] = (),
    forbidden_patterns: Sequence[str] = (),
) -> GeniusCapsuleV1:
    """Build, hygiene-attest, content-address, and sign a ``GeniusCapsuleV1``."""
    if not isinstance(arrival_tablet, DomainPackTablet):
        raise TabletSigningError(
            f"arrival_tablet must be a DomainPackTablet, got {type(arrival_tablet).__name__}"
        )

    scheme = str(signature_scheme).strip().lower()
    if scheme not in SIGNATURE_SCHEMES:
        raise TabletSigningError(f"unsupported signature scheme: {signature_scheme!r}")

    kid = str(key_id).strip()
    if not kid:
        raise TabletSigningError("key_id must be non-empty")

    raw_tablet_bytes = arrival_tablet.canonical_bytes()
    byte_size = validate_tablet_budget(raw_tablet_bytes)

    created = str(created_utc) if created_utc is not None else arrival_tablet.created_utc
    expiry = str(expiry_utc) if expiry_utc is not None else arrival_tablet.expiry_utc
    created_dt = parse_iso_utc(created, "created_utc")
    expiry_dt = parse_iso_utc(expiry, "expiry_utc")
    if expiry_dt <= created_dt:
        raise TabletSigningError("expiry_utc must be strictly after created_utc")

    if not isinstance(executable_portals, Sequence) or isinstance(
        executable_portals, (str, bytes, bytearray)
    ):
        raise TabletSchemaError("executable_portals must be a sequence of mappings")
    normalized_portals = tuple(
        _validate_portal_dict(portal) for portal in executable_portals
    )
    if not normalized_portals:
        raise TabletSchemaError("executable_portals must be non-empty")

    if not isinstance(squad_cartridges, Sequence) or isinstance(
        squad_cartridges, (str, bytes, bytearray)
    ):
        raise TabletSchemaError("squad_cartridges must be a sequence")
    normalized_squads: list[dict[str, Any]] = []
    for item in squad_cartridges:
        spec = (
            item
            if isinstance(item, GeniusSquadCartridgeSpec)
            else GeniusSquadCartridgeSpec.from_dict(item)
        )
        spec.to_squad_topology()
        normalized_squads.append(spec.to_dict())

    if not isinstance(verifiers, Sequence) or isinstance(
        verifiers, (str, bytes, bytearray)
    ):
        raise TabletSchemaError("verifiers must be a sequence")
    normalized_verifiers: list[dict[str, Any]] = []
    for item in verifiers:
        vspec = (
            item
            if isinstance(item, GeniusVerifierSpec)
            else GeniusVerifierSpec.from_dict(item)
        )
        normalized_verifiers.append(vspec.to_dict())

    parent_ids_raw = _require_str_tuple(
        parent_capsule_ids, "parent_capsule_ids", allow_empty=True
    )
    parent_ids = tuple(
        _require_sha256_id(pid, f"parent_capsule_ids[{idx}]")
        for idx, pid in enumerate(parent_ids_raw)
    )
    min_version = _require_non_empty_str(
        str(min_fractalpus_version), "min_fractalpus_version"
    )
    pub_id = (
        _require_non_empty_str(str(publisher_id), "publisher_id")
        if publisher_id is not None
        else arrival_tablet.publisher_id
    )

    tablet_dict = arrival_tablet.to_dict()
    hygiene_report: TabletHygieneReport = assert_tablet_clean(
        tablet_dict,
        forbidden_patterns=forbidden_patterns,
    )

    tablet_sha256 = hashlib.sha256(raw_tablet_bytes).hexdigest()
    portal_hashes = [canonical_hash(portal) for portal in normalized_portals]
    proof_certificate: dict[str, Any] = {
        "capsule_kind": GENIUS_CAPSULE_KIND,
        "tablet_id": arrival_tablet.tablet_id,
        "domain_pack": arrival_tablet.domain_pack,
        "tablet_sha256": tablet_sha256,
        "tablet_byte_size": byte_size,
        "portal_count": len(normalized_portals),
        "portal_hashes": portal_hashes,
        "squad_count": len(normalized_squads),
        "verifier_count": len(normalized_verifiers),
        "schema_version": arrival_tablet.schema_version,
    }

    draft = GeniusCapsuleV1(
        schema_version=GENIUS_CAPSULE_SCHEMA_VERSION,
        capsule_kind=GENIUS_CAPSULE_KIND,
        capsule_id="",
        domain_pack=arrival_tablet.domain_pack,
        title=arrival_tablet.title,
        version=arrival_tablet.version,
        publisher_id=pub_id,
        created_utc=created,
        expiry_utc=expiry,
        min_fractalpus_version=min_version,
        parent_capsule_ids=parent_ids,
        arrival_tablet=tablet_dict,
        executable_portals=normalized_portals,
        squad_cartridges=tuple(normalized_squads),
        verifiers=tuple(normalized_verifiers),
        proof_certificate=proof_certificate,
        leakage_attestation_digest=hygiene_report.digest_sha256,
        signature_scheme=scheme,
        signature=None,
    )

    # Ensure full capsule payload (including portals, squads, verifiers) is clean.
    assert_tablet_clean(draft.canonical_body(), forbidden_patterns=forbidden_patterns)

    capsule_id = compute_capsule_id(draft.canonical_body())
    unsigned = replace(draft, capsule_id=capsule_id)
    sig_hex = keyring.sign(scheme, kid, unsigned.signing_bytes())
    return replace(
        unsigned,
        signature={
            "algorithm": scheme,
            "key_id": kid,
            "sig_hex": sig_hex,
        },
    )


def verify_genius_capsule(
    capsule: GeniusCapsuleV1 | Mapping[str, Any],
    trust_policy: TabletTrustPolicy,
    *,
    keyring: TabletKeyring | None = None,
    now_utc: str | None = None,
) -> TabletVerificationResult:
    """Fail-closed verification of a ``GeniusCapsuleV1`` under *trust_policy*."""
    verified_ts = str(now_utc) if now_utc is not None else utc_now_iso()

    def _reject(
        reason: str,
        *,
        capsule_id: str = "",
        tablet_id: str = "",
        signature_scheme: str = "",
        signature_valid: bool = False,
        hygiene_clean: bool = False,
        budget_bytes: int = 0,
    ) -> TabletVerificationResult:
        return TabletVerificationResult(
            valid=False,
            status="REJECTED",
            reason=reason,
            capsule_id=capsule_id,
            tablet_id=tablet_id,
            signature_scheme=signature_scheme,
            signature_valid=signature_valid,
            hygiene_clean=hygiene_clean,
            budget_bytes=budget_bytes,
            verified_utc=verified_ts,
        )

    # 1. Parse capsule and validate capsule kind.
    try:
        parsed = (
            capsule
            if isinstance(capsule, GeniusCapsuleV1)
            else GeniusCapsuleV1.from_dict(capsule)
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return _reject(f"malformed_capsule:{exc}")

    if parsed.capsule_kind != GENIUS_CAPSULE_KIND:
        return _reject(
            "invalid_capsule_kind",
            capsule_id=parsed.capsule_id,
            signature_scheme=parsed.signature_scheme,
        )

    # 2. Verify content-addressed capsule_id.
    try:
        expected_capsule_id = compute_capsule_id(parsed.canonical_body())
    except TabletSchemaError as exc:
        return _reject(
            f"canonicalization_error:{exc}",
            capsule_id=parsed.capsule_id,
            signature_scheme=parsed.signature_scheme,
        )
    if parsed.capsule_id != expected_capsule_id:
        return _reject(
            "capsule_id_mismatch",
            capsule_id=parsed.capsule_id,
            signature_scheme=parsed.signature_scheme,
        )

    # 3. Re-parse embedded arrival tablet (strict budget, tablet_id, domain_pack).
    try:
        tablet = DomainPackTablet.from_dict(parsed.arrival_tablet)
        budget_bytes = tablet.byte_size()
    except TabletBudgetError as exc:
        return _reject(
            f"tablet_budget_exceeded:{exc}",
            capsule_id=parsed.capsule_id,
            signature_scheme=parsed.signature_scheme,
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return _reject(
            f"invalid_tablet:{exc}",
            capsule_id=parsed.capsule_id,
            signature_scheme=parsed.signature_scheme,
        )

    if parsed.domain_pack != tablet.domain_pack:
        return _reject(
            "domain_pack_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 4. Validate all executable portals via lift_plan + compile_dag.
    if not parsed.executable_portals:
        return _reject(
            "empty_executable_portals",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )
    for idx, portal in enumerate(parsed.executable_portals):
        try:
            _validate_portal_dict(portal)
        except (DagValidationError, ValueError, TypeError, KeyError) as exc:
            return _reject(
                f"invalid_portal:{idx}:{exc}",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )

    # 5. Validate all squad cartridge specs and verify SquadTopology hydration.
    for idx, raw_squad in enumerate(parsed.squad_cartridges):
        try:
            spec = GeniusSquadCartridgeSpec.from_dict(raw_squad)
            spec.to_squad_topology()
        except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
            return _reject(
                f"invalid_squad_cartridge:{idx}:{exc}",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )

    # 6. Validate all verifier specs.
    for idx, raw_verifier in enumerate(parsed.verifiers):
        try:
            GeniusVerifierSpec.from_dict(raw_verifier)
        except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
            return _reject(
                f"invalid_verifier:{idx}:{exc}",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )

    # 7. Revocation checks.
    if parsed.capsule_id in trust_policy.revoked_capsule_ids:
        return _reject(
            "capsule_revoked",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )
    if tablet.tablet_id in trust_policy.revoked_tablet_ids:
        return _reject(
            "tablet_revoked",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 8. Expiry checks (capsule and embedded tablet).
    if not trust_policy.allow_expired:
        try:
            now_dt = parse_iso_utc(verified_ts, "now_utc")
            cap_exp_dt = parse_iso_utc(parsed.expiry_utc, "expiry_utc")
            tab_exp_dt = parse_iso_utc(tablet.expiry_utc, "tablet.expiry_utc")
        except (TabletSchemaError, ValueError, TypeError):
            return _reject(
                "invalid_expiry_timestamp",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if now_dt > cap_exp_dt or now_dt > tab_exp_dt:
            return _reject(
                "capsule_expired",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )

    # 9. Allowed signature scheme check.
    parsed_scheme = str(parsed.signature_scheme).strip().lower()
    allowed_schemes = {str(s).strip().lower() for s in trust_policy.allowed_schemes}
    if parsed_scheme not in allowed_schemes:
        return _reject(
            "disallowed_signature_scheme",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            budget_bytes=budget_bytes,
        )

    # 10. Detached signature & trust-policy checks.
    sig_valid = False
    if parsed.signature is None:
        if trust_policy.require_signature:
            return _reject(
                "missing_signature",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
    else:
        alg = str(parsed.signature.get("algorithm", "")).strip().lower()
        key_id = str(parsed.signature.get("key_id", "")).strip()
        sig_hex = str(parsed.signature.get("sig_hex", ""))
        if alg != parsed_scheme:
            return _reject(
                "signature_scheme_mismatch",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if not key_id:
            return _reject(
                "missing_key_id",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if key_id in trust_policy.revoked_key_ids:
            return _reject(
                "key_revoked",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if trust_policy.trusted_key_ids and key_id not in trust_policy.trusted_key_ids:
            return _reject(
                "untrusted_key",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if keyring is None:
            return _reject(
                "missing_keyring",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        if not keyring.verify(alg, key_id, parsed.signing_bytes(), sig_hex):
            return _reject(
                "invalid_signature",
                capsule_id=parsed.capsule_id,
                tablet_id=tablet.tablet_id,
                signature_scheme=parsed.signature_scheme,
                budget_bytes=budget_bytes,
            )
        sig_valid = True

    # 11. Proof certificate consistency checks.
    cert = parsed.proof_certificate
    if (
        not isinstance(cert, Mapping)
        or cert.get("capsule_kind") != GENIUS_CAPSULE_KIND
        or cert.get("tablet_id") != tablet.tablet_id
    ):
        return _reject(
            "invalid_proof_certificate",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )
    if "domain_pack" in cert and cert.get("domain_pack") != tablet.domain_pack:
        return _reject(
            "invalid_proof_certificate",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )
    expected_tablet_sha = hashlib.sha256(tablet.canonical_bytes()).hexdigest()
    if str(cert.get("tablet_sha256", "")) != expected_tablet_sha:
        return _reject(
            "proof_certificate_digest_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )
    cert_size = cert.get("tablet_byte_size")
    if isinstance(cert_size, bool) or cert_size != budget_bytes:
        return _reject(
            "proof_certificate_size_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )
    expected_portal_hashes = [
        canonical_hash(portal) for portal in parsed.executable_portals
    ]
    if cert.get("portal_hashes") != expected_portal_hashes:
        return _reject(
            "proof_certificate_portal_hashes_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            budget_bytes=budget_bytes,
        )

    # 12. Hygiene scans on both canonical body and embedded arrival tablet.
    body_report = scan_tablet_hygiene(
        parsed.canonical_body(),
        forbidden_patterns=trust_policy.forbidden_patterns,
    )
    if not body_report.clean:
        return _reject(
            "hygiene_violation",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=False,
            budget_bytes=budget_bytes,
        )

    tablet_report = scan_tablet_hygiene(
        tablet.to_dict(),
        forbidden_patterns=trust_policy.forbidden_patterns,
    )
    if not tablet_report.clean:
        return _reject(
            "hygiene_violation",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=False,
            budget_bytes=budget_bytes,
        )

    # 13. Non-circular leakage attestation digest check against embedded tablet.
    if parsed.leakage_attestation_digest != tablet_report.digest_sha256:
        return _reject(
            "leakage_digest_mismatch",
            capsule_id=parsed.capsule_id,
            tablet_id=tablet.tablet_id,
            signature_scheme=parsed.signature_scheme,
            signature_valid=sig_valid,
            hygiene_clean=True,
            budget_bytes=budget_bytes,
        )

    return TabletVerificationResult(
        valid=True,
        status="ACCEPTED",
        reason="ok",
        capsule_id=parsed.capsule_id,
        tablet_id=tablet.tablet_id,
        signature_scheme=parsed.signature_scheme,
        signature_valid=sig_valid,
        hygiene_clean=True,
        budget_bytes=budget_bytes,
        verified_utc=verified_ts,
    )


def export_genius_capsule(
    repo_root: str | Path,
    capsule: GeniusCapsuleV1 | Mapping[str, Any],
    *,
    trust_policy: TabletTrustPolicy | None = None,
    keyring: TabletKeyring | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    target_peer_repo: str | Path | None = None,
    provenance: str = "live_execution",
    record_ledger: bool = True,
    now_utc: str | None = None,
) -> TabletExportReceipt:
    """Gate consent, validate/scrub, and atomically export a ``GeniusCapsuleV1``."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent STRICTLY BEFORE touching federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=target_peer_repo,
    )
    if not allowed:
        return TabletExportReceipt(
            status="BLOCKED",
            reason=gate_reason,
            consent_state=record.consent_state,
            bytes_written=0,
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    try:
        parsed = (
            capsule
            if isinstance(capsule, GeniusCapsuleV1)
            else GeniusCapsuleV1.from_dict(capsule)
        )
    except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
        return TabletExportReceipt(
            status="REJECTED",
            reason=f"malformed_capsule:{exc}",
            consent_state=record.consent_state,
            bytes_written=0,
            violations=(f"malformed_capsule:{exc}",),
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    tablet_id: str | None = None
    if trust_policy is not None:
        vr = verify_genius_capsule(
            parsed,
            trust_policy,
            keyring=keyring,
            now_utc=now_utc,
        )
        if not vr.valid:
            return TabletExportReceipt(
                status="REJECTED",
                reason=vr.reason,
                tablet_id=vr.tablet_id or None,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(vr.reason,),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        tablet_id = vr.tablet_id
    else:
        try:
            expected_cid = compute_capsule_id(parsed.canonical_body())
        except TabletSchemaError as exc:
            return TabletExportReceipt(
                status="REJECTED",
                reason=f"canonicalization_error:{exc}",
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(f"canonicalization_error:{exc}",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        if parsed.capsule_id != expected_cid:
            return TabletExportReceipt(
                status="REJECTED",
                reason="capsule_id_mismatch",
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("capsule_id_mismatch",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        try:
            tablet = DomainPackTablet.from_dict(parsed.arrival_tablet)
        except (TabletBudgetError, TabletSchemaError, ValueError, TypeError, KeyError) as exc:
            return TabletExportReceipt(
                status="REJECTED",
                reason=f"invalid_tablet:{exc}",
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=(f"invalid_tablet:{exc}",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        tablet_id = tablet.tablet_id
        if parsed.domain_pack != tablet.domain_pack:
            return TabletExportReceipt(
                status="REJECTED",
                reason="domain_pack_mismatch",
                tablet_id=tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=parsed.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=("domain_pack_mismatch",),
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )
        for idx, portal in enumerate(parsed.executable_portals):
            try:
                _validate_portal_dict(portal)
            except (DagValidationError, ValueError, TypeError, KeyError) as exc:
                reason = f"invalid_portal:{idx}:{exc}"
                return TabletExportReceipt(
                    status="REJECTED",
                    reason=reason,
                    tablet_id=tablet_id,
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    consent_state=record.consent_state,
                    bytes_written=0,
                    violations=(reason,),
                    provenance=canonical_prov,
                    latency_ms=_elapsed_ms(t0),
                )
        for idx, raw_squad in enumerate(parsed.squad_cartridges):
            try:
                GeniusSquadCartridgeSpec.from_dict(raw_squad).to_squad_topology()
            except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
                reason = f"invalid_squad_cartridge:{idx}:{exc}"
                return TabletExportReceipt(
                    status="REJECTED",
                    reason=reason,
                    tablet_id=tablet_id,
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    consent_state=record.consent_state,
                    bytes_written=0,
                    violations=(reason,),
                    provenance=canonical_prov,
                    latency_ms=_elapsed_ms(t0),
                )
        for idx, raw_verifier in enumerate(parsed.verifiers):
            try:
                GeniusVerifierSpec.from_dict(raw_verifier)
            except (TabletSchemaError, ValueError, TypeError, KeyError) as exc:
                reason = f"invalid_verifier:{idx}:{exc}"
                return TabletExportReceipt(
                    status="REJECTED",
                    reason=reason,
                    tablet_id=tablet_id,
                    capsule_id=parsed.capsule_id,
                    domain_pack=parsed.domain_pack,
                    consent_state=record.consent_state,
                    bytes_written=0,
                    violations=(reason,),
                    provenance=canonical_prov,
                    latency_ms=_elapsed_ms(t0),
                )
        report = scan_tablet_hygiene(parsed.canonical_body())
        if not report.clean:
            codes = tuple(v.code for v in report.violations) or ("hygiene_violation",)
            return TabletExportReceipt(
                status="REJECTED",
                reason="hygiene_violation",
                tablet_id=tablet_id,
                capsule_id=parsed.capsule_id,
                domain_pack=tablet.domain_pack,
                consent_state=record.consent_state,
                bytes_written=0,
                violations=codes,
                provenance=canonical_prov,
                latency_ms=_elapsed_ms(t0),
            )

    match = _SHA256_ID_RE.match(parsed.capsule_id)
    if match is None:
        return TabletExportReceipt(
            status="REJECTED",
            reason="invalid_capsule_id_format",
            tablet_id=tablet_id,
            capsule_id=parsed.capsule_id,
            domain_pack=parsed.domain_pack,
            consent_state=record.consent_state,
            bytes_written=0,
            violations=("invalid_capsule_id_format",),
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    sha256_hex = match.group(1)
    payload_bytes = canonical_json_bytes(parsed.to_dict())

    # Fail-closed GitHub egress airlock check STRICTLY BEFORE touching federation_dir.
    try:
        check_github_egress_airlock(
            payload_bytes.decode("utf-8"),
            field_name="genius_capsule",
            repo_visibility="public",
            source="",
            fail_closed=True,
        )
    except AirlockBlockedError as exc:
        hits = exc.receipt.get("hits") or []
        rule_codes = tuple(
            sorted(
                {
                    f"{h.get('category', 'airlock')}:{h.get('rule_id', 'blocked')}"
                    for h in hits
                    if isinstance(h, Mapping)
                }
            )
        ) or ("airlock_blocked",)
        return TabletExportReceipt(
            status="REJECTED",
            reason=f"airlock_blocked:{','.join(rule_codes)}",
            tablet_id=tablet_id,
            capsule_id=parsed.capsule_id,
            domain_pack=parsed.domain_pack,
            consent_state=record.consent_state,
            bytes_written=0,
            violations=rule_codes,
            provenance=canonical_prov,
            latency_ms=_elapsed_ms(t0),
        )

    fed_dir = _resolve_federation_dir(federation_dir)
    dest = fed_dir / DEFAULT_GENIUS_CAPSULES_SUBDIR / f"{sha256_hex}.json"
    _atomic_write_bytes(dest, payload_bytes)
    bytes_written = len(payload_bytes)
    elapsed = _elapsed_ms(t0)

    if record_ledger:
        _emit_decision_activation(
            repo_root,
            organ_id=GENIUS_CAPSULE_EXPORT_CAPABILITY_ID,
            consumer_id=_EXPORT_CONSUMER_ID,
            activation_mechanism="export_genius_capsule",
            provenance=canonical_prov,
            effective=True,
            latency_ms=elapsed,
            behavioral_delta={
                "changed": True,
                "receipt_id": parsed.capsule_id,
                "bytes_written": bytes_written,
            },
            detail={
                "capsule_id": parsed.capsule_id,
                "tablet_id": tablet_id,
                "domain_pack": parsed.domain_pack,
                "bytes_written": bytes_written,
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    return TabletExportReceipt(
        status="EXPORTED",
        reason="ok",
        tablet_id=tablet_id,
        capsule_id=parsed.capsule_id,
        domain_pack=parsed.domain_pack,
        consent_state=record.consent_state,
        export_path=str(dest),
        bytes_written=bytes_written,
        violations=(),
        provenance=canonical_prov,
        latency_ms=elapsed,
    )


def import_genius_capsules(
    repo_root: str | Path,
    *,
    trust_policy: TabletTrustPolicy,
    keyring: TabletKeyring | None = None,
    federation_dir: str | Path | None = None,
    global_consent_path: str | Path | None = None,
    source_peer_repo: str | Path | None = None,
    domain_pack: str | None = None,
    provenance: str = "live_execution",
    record_ledger: bool = True,
    now_utc: str | None = None,
) -> tuple[list[GeniusCapsuleV1], list[TabletImportReceipt]]:
    """Gate consent, read federation genius capsules directory, and verify each capsule."""
    canonical_prov = _validate_provenance(provenance)
    t0 = time.perf_counter()

    # Check consent STRICTLY BEFORE touching federation_dir.
    allowed, gate_reason, record = check_tablet_federation_consent(
        repo_root,
        global_consent_path=global_consent_path,
        peer_repo=source_peer_repo,
    )
    if not allowed:
        return (
            [],
            [
                TabletImportReceipt(
                    status="BLOCKED",
                    reason=gate_reason,
                    consent_state=record.consent_state,
                    capsules=(),
                    tablets=(),
                    rejected=(),
                    bytes_read=0,
                    provenance=canonical_prov,
                    latency_ms=_elapsed_ms(t0),
                )
            ],
        )

    fed_dir = _resolve_federation_dir(federation_dir)
    capsules_dir = fed_dir / DEFAULT_GENIUS_CAPSULES_SUBDIR
    admitted_capsules: list[GeniusCapsuleV1] = []
    rejected: list[dict[str, Any]] = []
    bytes_read = 0

    if not capsules_dir.is_dir():
        result_reason = "no_capsules"
    else:
        result_reason = "ok"
        for path in sorted(capsules_dir.glob("*.json")):
            if not path.is_file():
                continue
            try:
                raw_bytes = path.read_bytes()
            except OSError as exc:
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": f"read_error:{exc}",
                    }
                )
                continue
            bytes_read += len(raw_bytes)
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": "invalid_json",
                    }
                )
                continue
            if not isinstance(data, Mapping):
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": None,
                        "reason": "invalid_capsule_type",
                    }
                )
                continue

            raw_cid = (
                data.get("capsule_id")
                if isinstance(data.get("capsule_id"), str)
                else None
            )
            vr = verify_genius_capsule(
                data,
                trust_policy,
                keyring=keyring,
                now_utc=now_utc,
            )
            if not vr.valid:
                rejected.append(
                    {
                        "file": path.name,
                        "capsule_id": raw_cid or (vr.capsule_id or None),
                        "reason": vr.reason,
                    }
                )
                continue

            parsed = GeniusCapsuleV1.from_dict(data)
            if domain_pack is not None and parsed.domain_pack != domain_pack:
                continue

            admitted_capsules.append(parsed)

    elapsed = _elapsed_ms(t0)
    admitted_count = len(admitted_capsules)

    if record_ledger:
        changed = admitted_count > 0
        delta: dict[str, Any] = {
            "changed": changed,
            "admitted_count": admitted_count,
            "rejected_count": len(rejected),
            "bytes_read": bytes_read,
        }
        if changed:
            delta["receipt_id"] = admitted_capsules[0].capsule_id
        _emit_decision_activation(
            repo_root,
            organ_id=GENIUS_CAPSULE_IMPORT_CAPABILITY_ID,
            consumer_id=_IMPORT_CONSUMER_ID,
            activation_mechanism="import_genius_capsules",
            provenance=canonical_prov,
            effective=changed,
            latency_ms=elapsed,
            behavioral_delta=delta,
            detail={
                "admitted_count": admitted_count,
                "rejected_count": len(rejected),
                "bytes_read": bytes_read,
                "domain_pack_filter": domain_pack if domain_pack is not None else "all",
                "consent_state": record.consent_state,
                "scope": record.scope,
            },
        )

    receipt = TabletImportReceipt(
        status="IMPORTED",
        reason=result_reason,
        consent_state=record.consent_state,
        capsules=tuple(cap.to_dict() for cap in admitted_capsules),
        tablets=tuple(copy.deepcopy(cap.arrival_tablet) for cap in admitted_capsules),
        rejected=tuple(rejected),
        bytes_read=bytes_read,
        provenance=canonical_prov,
        latency_ms=elapsed,
    )
    return admitted_capsules, [receipt]
