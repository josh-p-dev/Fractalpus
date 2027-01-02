"""Airgap-gated export, proof capsule transport, and Merkle inclusion helpers."""
from __future__ import annotations

import hmac
import importlib
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.federated_tablets_cells.bundle_and_registry import (
    FederatedBundle,
    PublisherKeyring,
)
from fractalpus.federated_tablets_cells.hygiene_and_integrity import (
    HygieneViolationError,
    scan_bundle_hygiene,
    verify_bundle_integrity,
)
from fractalpus.memory_cells.cone_and_tablet_helpers import (
    _HEX64_RE,
    IntegrityError,
    canonical_json_bytes,
)


class AirgapExportBlockedError(RuntimeError):
    """Raised when tablet export is attempted while airgap_mode is active or export_enabled is not True."""


def _load_tablet_export_cfg(repo_root: Path | str | None = None) -> dict[str, Any]:
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    merged: dict[str, Any] = {}
    for rel in (".ops/fractalpus.json", ".ops/fractalpus.local.json"):
        p = root / rel
        if p.is_file():
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    merged.update(data)
            except (OSError, ValueError):
                pass
    return merged


def _get_facade() -> Any:
    mod = sys.modules.get("fractalpus.federated_tablets")
    if mod is not None:
        return mod
    try:
        return importlib.import_module("fractalpus.federated_tablets")
    except ImportError:
        return None


def assert_tablet_export_allowed(
    cfg: dict[str, Any] | None = None,
    *,
    repo_root: Path | str | None = None,
) -> None:
    """Fail closed unless federated_tablets.export_enabled is True and privacy.airgap_mode is not True."""
    facade = _get_facade()
    loader = getattr(facade, "_load_tablet_export_cfg", _load_tablet_export_cfg) if facade is not None else _load_tablet_export_cfg
    effective = cfg if cfg is not None else loader(repo_root)
    privacy = effective.get("privacy") if isinstance(effective.get("privacy"), dict) else {}
    if privacy.get("airgap_mode") is True:
        raise AirgapExportBlockedError(
            "Tablet export blocked: privacy.airgap_mode is enabled."
        )
    ft = effective.get("federated_tablets") if isinstance(effective.get("federated_tablets"), dict) else {}
    if ft.get("export_enabled") is not True:
        raise AirgapExportBlockedError(
            "Tablet export blocked: federated_tablets.export_enabled is not True (default-off)."
        )


def export_bundle(
    bundle: FederatedBundle,
    dest_path: Path | str,
    *,
    keyring: PublisherKeyring | None = None,
    key_id: str | None = None,
    forbidden_patterns: Sequence[str] = (),
    append_jsonl: bool = False,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Validate, hygiene-scan, optionally sign, and write a bundle safely to disk."""
    facade = _get_facade()
    guard = getattr(facade, "assert_tablet_export_allowed", assert_tablet_export_allowed) if facade is not None else assert_tablet_export_allowed
    guard(cfg, repo_root=repo_root)
    dest = Path(dest_path)
    if dest.is_symlink():
        raise IntegrityError("Refusing to export bundle to a symlink destination")

    to_export = bundle
    if keyring is not None and key_id is not None:
        to_export = keyring.sign_bundle(bundle, key_id)

    verify_bundle_integrity(to_export, keyring=keyring, require_signature=False)

    violations = scan_bundle_hygiene(to_export.to_dict(), forbidden_patterns=forbidden_patterns)
    if violations:
        raise HygieneViolationError(violations)

    canonical_line = to_export.to_canonical_json()
    dest.parent.mkdir(parents=True, exist_ok=True)

    if append_jsonl:
        with dest.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(canonical_line + "\n")
    else:
        fd, tmp_name = tempfile.mkstemp(dir=str(dest.parent), prefix=".tmp_bundle_", suffix=".json")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(canonical_line + "\n")
            os.replace(tmp_path, dest)
        except Exception:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
            raise

    return dest


def _load_capsule_input(capsule_or_path: Any) -> Any:
    if isinstance(capsule_or_path, (str, Path)):
        p = Path(capsule_or_path)
        return json.loads(p.read_text(encoding="utf-8"))
    return capsule_or_path


def export_proof_capsule(
    capsule: Any,
    dest_path: Path | str,
    *,
    keyring: Any = None,
    key_id: str | None = None,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
) -> Path:
    """Sign (optionally) and atomically export a ProofCarryingCapsule to disk."""
    from fractalpus.proof_carrying_capsules import (
        ProofCarryingCapsule,
        sign_proof_capsule,
    )

    facade = _get_facade()
    guard = getattr(facade, "assert_tablet_export_allowed", assert_tablet_export_allowed) if facade is not None else assert_tablet_export_allowed
    guard(cfg, repo_root=repo_root)
    dest = Path(dest_path)
    if dest.is_symlink():
        raise IntegrityError("Refusing to export proof capsule to a symlink destination")

    to_export = (
        ProofCarryingCapsule.from_dict(capsule)
        if isinstance(capsule, Mapping)
        else capsule
    )
    if keyring is not None and key_id is not None:
        to_export = sign_proof_capsule(to_export, keyring, key_id)

    payload_bytes = canonical_json_bytes(to_export.to_dict())
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(dest.parent), prefix=".tmp_capsule_", suffix=".json"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload_bytes + b"\n")
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise
    return dest


def verify_proof_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
) -> Any:
    """Verify a ProofCarryingCapsule (or JSON file path) fail-closed."""
    from fractalpus.proof_carrying_capsules import verify_and_import_capsule

    bundle = _load_capsule_input(capsule_or_path)
    receipt, _ = verify_and_import_capsule(
        bundle,
        trust_policy,
        target_library=None,
        keyring=keyring,
        now_utc=now_utc,
    )
    return receipt


def import_proof_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    target_library: Any = None,
    *,
    keyring: Any = None,
    ledger: Any = None,
    now_utc: str | None = None,
) -> tuple[Any, list[Any]]:
    """Verify and import a ProofCarryingCapsule into target_library and optional ledger."""
    from fractalpus.proof_carrying_capsules import (
        ProofCarryingCapsule,
        verify_and_import_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path)
    receipt, primitives = verify_and_import_capsule(
        bundle,
        trust_policy,
        target_library=target_library,
        keyring=keyring,
        now_utc=now_utc,
    )
    if ledger is not None and getattr(receipt, "status", None) == "ACCEPTED":
        capsule_obj = (
            ProofCarryingCapsule.from_dict(bundle)
            if isinstance(bundle, Mapping)
            else bundle
        )
        ledger.admit_verified(capsule_obj, receipt)
    return receipt, primitives


def export_web_asset_contract_capsule(
    contract_or_capsule: Any,
    dest_path: Path | str,
    *,
    keyring: Any = None,
    key_id: str | None = None,
    cfg: dict[str, Any] | None = None,
    repo_root: Path | str | None = None,
    **build_kwargs: Any,
) -> Path:
    """Build (if needed), sign (optionally), and atomically export a web asset contract capsule."""
    from fractalpus.contracts.web_asset_contract import (
        build_web_asset_contract_capsule,
    )
    from fractalpus.proof_carrying_capsules import ProofCarryingCapsule

    capsule = (
        contract_or_capsule
        if isinstance(contract_or_capsule, ProofCarryingCapsule)
        else build_web_asset_contract_capsule(keyring=keyring, key_id=key_id, **build_kwargs)
    )
    return export_proof_capsule(
        capsule,
        dest_path,
        keyring=keyring,
        key_id=key_id,
        cfg=cfg,
        repo_root=repo_root,
    )


def verify_web_asset_contract_capsule(
    capsule_or_path: Any,
    trust_policy: Any,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
) -> Any:
    """Verify a web asset contract capsule (or JSON file path) fail-closed."""
    from fractalpus.contracts.web_asset_contract import (
        verify_web_asset_contract_capsule as _verify_web_asset_contract_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path)
    if trust_policy is not None:
        verify_proof_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)
    return _verify_web_asset_contract_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)


def run_web_asset_contract_capsule(
    capsule_or_path: Any = None,
    trust_policy: Any = None,
    *,
    keyring: Any = None,
    now_utc: str | None = None,
    **run_kwargs: Any,
) -> Any:
    """Verify (when trust_policy is given) and run a web asset contract capsule."""
    from fractalpus.contracts.web_asset_contract import (
        run_web_asset_contract_capsule as _run_web_asset_contract_capsule,
    )

    bundle = _load_capsule_input(capsule_or_path) if capsule_or_path is not None else None
    if bundle is not None and trust_policy is not None:
        verify_proof_capsule(bundle, trust_policy, keyring=keyring, now_utc=now_utc)
    return _run_web_asset_contract_capsule(bundle, trust_policy=trust_policy, keyring=keyring, **run_kwargs)


def verify_bundle_merkle_inclusion(
    bundle: FederatedBundle | Mapping[str, Any] | str,
    proof: Any,
    *,
    expected_root: str | None = None,
) -> bool:
    """Verify an RFC 6962 Merkle inclusion proof for a bundle, mapping, or 64-hex leaf hash."""
    try:
        from fractalpus.merkle_provenance import (
            InclusionProof,
            hash_leaf,
            verify_inclusion_proof,
        )

        if isinstance(proof, InclusionProof):
            proof_obj = proof
        elif isinstance(proof, Mapping):
            proof_obj = InclusionProof.from_dict(proof)
        else:
            return False

        verification = verify_inclusion_proof(proof_obj)
        if not verification.valid:
            return False

        if expected_root is not None:
            if not isinstance(expected_root, str) or not expected_root.strip():
                return False
            if not hmac.compare_digest(
                proof_obj.merkle_root.lower(), expected_root.strip().lower()
            ):
                return False

        proof_leaf = proof_obj.leaf_hash.lower()
        if isinstance(bundle, FederatedBundle):
            candidates = (
                hash_leaf(bundle.to_dict()).lower(),
                hash_leaf(bundle.unsigned_body()).lower(),
            )
            return any(hmac.compare_digest(proof_leaf, cand) for cand in candidates)
        if isinstance(bundle, Mapping):
            return hmac.compare_digest(proof_leaf, hash_leaf(dict(bundle)).lower())
        if isinstance(bundle, str):
            normalized = bundle.strip().lower()
            if not _HEX64_RE.match(normalized):
                return False
            return hmac.compare_digest(proof_leaf, normalized)
        return False
    except Exception:
        return False
