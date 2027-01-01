"""Conflict-free importer, composer, and lister for portable Fractalpus domain cartridges."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
import warnings

from fractalpus.specialization._storage import (
    _locked_append_jsonl,
    _locked_read_jsonl,
    _locked_rewrite_jsonl,
)
from fractalpus.specialization.models import SquadBlueprintV1
from fractalpus.specialization.store import SpecializationStore
from fractalpus.topology_ledger import canonical_json_sha256

from .packager import attach_cartridge_merkle_proofs, scrub_structure, sign_cartridge
from .schema import (
    CARTRIDGE_FILE_SUFFIX,
    CARTRIDGE_SCHEMA_VERSION,
    CartridgeImportReport,
    CartridgeV1,
    atomic_write_json,
)
from .verifier import verify_cartridge

__all__ = [
    "import_cartridge",
    "compose_cartridges",
    "list_cartridges",
]

_VALID_STRATEGIES: tuple[str, ...] = (
    "union",
    "prefer_imported",
    "prefer_existing",
    "prefer_higher_score",
)

_SCORE_KEYS: tuple[str, ...] = (
    "score",
    "combined_score",
    "causal_synergy_score",
    "squad_pass_rate",
    "success_rate",
    "pass_rate",
    "confidence",
    "dylan_importance",
    "wilson_ci_low",
)

_EVIDENCE_KEYS: tuple[str, ...] = (
    "evidence_count",
    "n_attempts",
    "n_observations",
    "samples",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_cartridge_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.cartridges.composer"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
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
            phase=f"cartridges:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _validate_strategy(strategy: str) -> str:
    norm = str(strategy or "").strip().lower()
    if norm not in _VALID_STRATEGIES:
        raise ValueError(
            f"Unsupported merge strategy {strategy!r}; expected one of {_VALID_STRATEGIES}"
        )
    return norm


def _fallback_key(rec: Mapping[str, Any]) -> str:
    return canonical_json_sha256(dict(rec))


def _overlay_key(rec: Mapping[str, Any]) -> str:
    for field in ("overlay_id", "id", "name"):
        val = rec.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return _fallback_key(rec)


def _squad_key(rec: Mapping[str, Any]) -> str:
    for field in ("squad_id", "id"):
        val = rec.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return _fallback_key(rec)


def _smartscript_key(rec: Mapping[str, Any]) -> str:
    for field in ("template_id", "script_id", "id", "name"):
        val = rec.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return _fallback_key(rec)


def _probe_key(rec: Mapping[str, Any]) -> str:
    for field in ("probe_id", "id", "name"):
        val = rec.get(field)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return _fallback_key(rec)


def _extract_score(rec: Mapping[str, Any]) -> tuple[float, float]:
    score = 0.0
    for key in _SCORE_KEYS:
        val = rec.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)):
            score = float(val)
            break
    evidence = 0.0
    for key in _EVIDENCE_KEYS:
        val = rec.get(key)
        if not isinstance(val, bool) and isinstance(val, (int, float)):
            evidence = float(val)
            break
    return (score, evidence)


def _merge_records(
    existing: Sequence[Mapping[str, Any]],
    incoming: Sequence[Mapping[str, Any]],
    *,
    key_fn: Callable[[Mapping[str, Any]], str],
    strategy: str,
    stamp_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], int, int, int]:
    """Merge incoming records into existing records according to strategy."""
    merged: list[dict[str, Any]] = [dict(r) for r in existing]
    index_by_key: dict[str, int] = {}
    for idx, rec in enumerate(merged):
        index_by_key[key_fn(rec)] = idx

    added = 0
    updated = 0
    skipped = 0

    for raw in incoming:
        rec = dict(raw)
        if stamp_fn is not None:
            rec = stamp_fn(rec)
        key = key_fn(rec)
        if key not in index_by_key:
            index_by_key[key] = len(merged)
            merged.append(rec)
            added += 1
            continue

        existing_idx = index_by_key[key]
        existing_rec = merged[existing_idx]
        if strategy == "prefer_imported":
            if rec != existing_rec:
                merged[existing_idx] = rec
                updated += 1
            else:
                skipped += 1
        elif strategy == "prefer_higher_score":
            if _extract_score(rec) > _extract_score(existing_rec):
                merged[existing_idx] = rec
                updated += 1
            else:
                skipped += 1
        else:
            # "union" and "prefer_existing" keep the existing record
            skipped += 1

    return (merged, added, updated, skipped)


def _load_smartscripts_file(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"Failed to read existing smartscripts at {path}: {exc}") from exc
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    if isinstance(raw, Mapping):
        for list_key in ("templates", "items", "smartscripts"):
            candidate = raw.get(list_key)
            if isinstance(candidate, list):
                return [dict(item) for item in candidate if isinstance(item, Mapping)]
        return [dict(raw)]
    return []


def _load_cartridge_file(path: Path | str) -> CartridgeV1:
    p = Path(path)
    raw = json.loads(p.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, Mapping):
        raise ValueError(f"Cartridge at {p} must be a JSON object")
    return CartridgeV1.from_dict(raw)


def _format_violations(violations: Sequence[Any]) -> str:
    parts: list[str] = []
    for v in violations:
        if isinstance(v, Mapping):
            parts.append(f"{v.get('code')}:{v.get('path')}:{v.get('detail')}")
        else:
            parts.append(
                f"{getattr(v, 'code', '')}:{getattr(v, 'path', '')}:{getattr(v, 'detail', '')}"
            )
    return "; ".join(parts)


def import_cartridge(
    bundle_path: Path | str,
    target_repo_root: Path | str,
    *,
    strategy: str = "union",
    verify_first: bool = True,
    config: Mapping[str, Any] | None = None,
    keyring: Any = None,
    require_signature: bool = False,
    require_merkle_proof: bool = False,
    max_verification_ms: float | None = None,
    max_replay_steps: int = 250,
) -> CartridgeImportReport:
    """Import a verified portable domain cartridge into a target repository."""
    norm_strategy = _validate_strategy(strategy)
    bpath = Path(bundle_path)
    target = Path(target_repo_root).resolve()

    if verify_first:
        result = verify_cartridge(
            bpath,
            config=config,
            keyring=keyring,
            require_signature=require_signature,
            require_merkle_proof=require_merkle_proof,
            max_verification_ms=max_verification_ms,
            max_replay_steps=max_replay_steps,
        )
        if not result.ok:
            _emit_cartridge_decision_effect(
                action="import_cartridge",
                consumer_id="fractalpus.specialization.store",
                activation_mechanism="fractalpus.cartridges.composer:import_cartridge",
                before="unimported_cartridge",
                after=f"rejected:violations={len(result.violations)}",
                receipt_id=result.bundle_sha256 or str(bpath.name),
                effective=False,
                crashed=False,
                detail={
                    "strategy": norm_strategy,
                    "violations_count": len(result.violations),
                },
            )
            raise ValueError(
                f"Cartridge verification failed for {bpath}: "
                f"{_format_violations(result.violations)}"
            )

    cartridge = _load_cartridge_file(bpath)
    imported_utc = _utc_now_iso()

    def _stamp(rec: dict[str, Any]) -> dict[str, Any]:
        stamped = dict(rec)
        stamped["imported_from_cartridge_sha256"] = cartridge.bundle_sha256
        stamped["imported_from_cartridge_id"] = cartridge.cartridge_id
        stamped["imported_utc"] = imported_utc
        return stamped

    store_dir = target / ".ops" / "specialization"
    store = SpecializationStore(
        store_dir,
        resolve_worktree=False,
        auto_evolve=False,
        repo_root=target,
    )

    # 1. Overlays
    existing_overlays = store.load_overlays_jsonl()
    merged_overlays, ov_added, ov_updated, ov_skipped = _merge_records(
        existing_overlays,
        cartridge.overlays,
        key_fn=_overlay_key,
        strategy=norm_strategy,
        stamp_fn=_stamp,
    )

    # 2. Squads (read raw JSONL rows so provenance keys survive round-trips)
    existing_squads = _locked_read_jsonl(store.squads_path)
    merged_squads, sq_added, sq_updated, sq_skipped = _merge_records(
        existing_squads,
        cartridge.squads,
        key_fn=_squad_key,
        strategy=norm_strategy,
        stamp_fn=_stamp,
    )
    # Validate every squad row against SquadBlueprintV1 before writing anything
    for idx, row in enumerate(merged_squads):
        try:
            SquadBlueprintV1.from_dict(row)
        except Exception as exc:
            raise ValueError(
                f"Invalid squad blueprint at index {idx} during import: {exc}"
            ) from exc

    # 3. Smartscripts
    smartscripts_path = target / ".ops" / "smartscripts" / "imported_templates.json"
    existing_scripts = _load_smartscripts_file(smartscripts_path)
    merged_scripts, ss_added, ss_updated, ss_skipped = _merge_records(
        existing_scripts,
        cartridge.smartscripts,
        key_fn=_smartscript_key,
        strategy=norm_strategy,
        stamp_fn=_stamp,
    )

    # 4. Invariant probes
    probes_path = store_dir / "probes.jsonl"
    existing_probes = _locked_read_jsonl(probes_path)
    merged_probes, pr_added, pr_updated, pr_skipped = _merge_records(
        existing_probes,
        cartridge.invariant_probes,
        key_fn=_probe_key,
        strategy=norm_strategy,
        stamp_fn=_stamp,
    )

    total_added = ov_added + sq_added + ss_added + pr_added
    total_updated = ov_updated + sq_updated + ss_updated + pr_updated
    did_change = (
        merged_overlays != existing_overlays
        or merged_squads != existing_squads
        or merged_scripts != existing_scripts
        or merged_probes != existing_probes
    )
    effective_change = bool((total_added + total_updated) > 0 and did_change)

    # Persist all targets
    store.save_overlays_jsonl(merged_overlays)
    _locked_rewrite_jsonl(store.squads_path, merged_squads)
    atomic_write_json(
        smartscripts_path,
        {
            "schema_version": CARTRIDGE_SCHEMA_VERSION,
            "templates": merged_scripts,
        },
    )
    _locked_rewrite_jsonl(probes_path, merged_probes)

    receipt_path = store_dir / "cartridge_imports.jsonl"
    report = CartridgeImportReport(
        ok=True,
        cartridge_id=cartridge.cartridge_id,
        bundle_sha256=cartridge.bundle_sha256,
        target_repo_root=str(target),
        strategy=norm_strategy,
        overlays_added=ov_added,
        overlays_updated=ov_updated,
        overlays_skipped=ov_skipped,
        squads_added=sq_added,
        squads_updated=sq_updated,
        squads_skipped=sq_skipped,
        smartscripts_added=ss_added,
        smartscripts_updated=ss_updated,
        smartscripts_skipped=ss_skipped,
        probes_added=pr_added,
        probes_updated=pr_updated,
        probes_skipped=pr_skipped,
        receipt_path=str(receipt_path),
        imported_utc=imported_utc,
        violations=(),
    )
    _locked_append_jsonl(receipt_path, report.to_dict())
    _emit_cartridge_decision_effect(
        action="import_cartridge",
        consumer_id="fractalpus.specialization.store",
        activation_mechanism="fractalpus.cartridges.composer:import_cartridge",
        before="unimported_cartridge",
        after=(
            f"imported:overlays=+{ov_added}/~{ov_updated},"
            f"squads=+{sq_added}/~{sq_updated},"
            f"smartscripts=+{ss_added}/~{ss_updated},"
            f"probes=+{pr_added}/~{pr_updated}"
        ),
        receipt_id=cartridge.bundle_sha256,
        effective=effective_change,
        crashed=False,
        detail={
            "cartridge_id": cartridge.cartridge_id,
            "strategy": norm_strategy,
            "overlays_added": ov_added,
            "overlays_updated": ov_updated,
            "overlays_skipped": ov_skipped,
            "squads_added": sq_added,
            "squads_updated": sq_updated,
            "squads_skipped": sq_skipped,
            "smartscripts_added": ss_added,
            "smartscripts_updated": ss_updated,
            "smartscripts_skipped": ss_skipped,
            "probes_added": pr_added,
            "probes_updated": pr_updated,
            "probes_skipped": pr_skipped,
        },
    )
    return report


def _union_strs(sequences: Sequence[Sequence[str]]) -> tuple[str, ...]:
    seen: list[str] = []
    for seq in sequences:
        for item in seq:
            s = str(item).strip()
            if s and s not in seen:
                seen.append(s)
    return tuple(seen)


def compose_cartridges(
    bundle_paths: Sequence[Path | str],
    output_path: Path | str,
    *,
    name: str = "",
    version: str = "1.0.0",
    strategy: str = "prefer_higher_score",
    config: Mapping[str, Any] | None = None,
    keyring: Any = None,
    key_id: str | None = None,
    algorithm: str = "hmac-sha256",
    ed25519_signer: Callable[[bytes], bytes] | None = None,
    pqc_signer: Callable[[bytes], bytes] | None = None,
    pqc_strict: bool = False,
    attach_merkle: bool = False,
    ast_witnesses: Sequence[Mapping[str, Any]] = (),
) -> CartridgeV1:
    """Verify and compose multiple portable cartridges into a single signed cartridge."""
    norm_strategy = _validate_strategy(strategy)
    paths = [Path(p) for p in bundle_paths]
    if not paths:
        raise ValueError("compose_cartridges requires at least one input bundle path")

    # Verify ALL input bundles fail-closed first
    for p in paths:
        result = verify_cartridge(p, config=config, keyring=keyring)
        if not result.ok:
            _emit_cartridge_decision_effect(
                action="compose_cartridges",
                consumer_id="fractalpus.cartridges.bundle_consumer",
                activation_mechanism="fractalpus.cartridges.composer:compose_cartridges",
                before=f"input_bundles:{len(paths)}",
                after=f"rejected:violations={len(result.violations)}",
                receipt_id=str(Path(output_path).name),
                effective=False,
                crashed=False,
                detail={
                    "strategy": norm_strategy,
                    "input_count": len(paths),
                    "violations_count": len(result.violations),
                },
            )
            raise ValueError(
                f"Input cartridge verification failed for {p}: "
                f"{_format_violations(result.violations)}"
            )

    cartridges = [_load_cartridge_file(p) for p in paths]

    overlays: list[dict[str, Any]] = []
    squads: list[dict[str, Any]] = []
    smartscripts: list[dict[str, Any]] = []
    probes: list[dict[str, Any]] = []

    for c in cartridges:
        overlays, _, _, _ = _merge_records(
            overlays, c.overlays, key_fn=_overlay_key, strategy=norm_strategy
        )
        squads, _, _, _ = _merge_records(
            squads, c.squads, key_fn=_squad_key, strategy=norm_strategy
        )
        smartscripts, _, _, _ = _merge_records(
            smartscripts, c.smartscripts, key_fn=_smartscript_key, strategy=norm_strategy
        )
        probes, _, _, _ = _merge_records(
            probes, c.invariant_probes, key_fn=_probe_key, strategy=norm_strategy
        )

    source_stack = _union_strs([c.source_stack for c in cartridges])
    domain_tags = _union_strs([c.domain_tags for c in cartridges])
    composed_utc = _utc_now_iso()

    raw_name = name.strip() or (
        "-".join(domain_tags[:3]) if domain_tags else "composed-cartridge"
    )
    raw_id = raw_name.lower().replace(" ", "-")
    raw_provenance: dict[str, Any] = {
        "parent_cartridge_sha256s": [c.bundle_sha256 for c in cartridges],
        "parent_cartridge_ids": [c.cartridge_id for c in cartridges],
        "compose_strategy": norm_strategy,
        "composed_utc": composed_utc,
    }

    scrubbed_payload, scrub_report = scrub_structure(
        {
            "name": raw_name,
            "cartridge_id": raw_id,
            "source_stack": list(source_stack),
            "domain_tags": list(domain_tags),
            "overlays": overlays,
            "squads": squads,
            "smartscripts": smartscripts,
            "invariant_probes": probes,
            "ast_witnesses": [dict(w) for w in ast_witnesses],
            "provenance": raw_provenance,
        }
    )

    unsigned = CartridgeV1(
        schema_version=CARTRIDGE_SCHEMA_VERSION,
        cartridge_id=str(scrubbed_payload["cartridge_id"]),
        name=str(scrubbed_payload["name"]),
        version=str(version or "1.0.0"),
        created_utc=composed_utc,
        source_stack=tuple(scrubbed_payload["source_stack"]),
        domain_tags=tuple(scrubbed_payload["domain_tags"]),
        overlays=tuple(scrubbed_payload["overlays"]),
        squads=tuple(scrubbed_payload["squads"]),
        smartscripts=tuple(scrubbed_payload["smartscripts"]),
        invariant_probes=tuple(scrubbed_payload["invariant_probes"]),
        privacy_scrub_report=scrub_report,
        provenance=dict(scrubbed_payload["provenance"]),
        bundle_sha256="",
        ast_witnesses=tuple(scrubbed_payload["ast_witnesses"]),
    )
    if attach_merkle:
        sealed = attach_cartridge_merkle_proofs(unsigned)
    else:
        sealed = replace(unsigned, bundle_sha256=unsigned.compute_bundle_sha256())

    if key_id is not None and str(key_id).strip():
        signed = sign_cartridge(
            sealed,
            keyring,
            str(key_id),
            algorithm=algorithm,
            ed25519_signer=ed25519_signer,
            pqc_signer=pqc_signer,
            pqc_strict=pqc_strict,
        )
    else:
        if ed25519_signer is not None:
            if pqc_strict:
                raise ValueError(
                    "Legacy ed25519_signer is blocked under pqc_strict=True; "
                    "use pqc_signer (SLH-DSA + SHA-384)."
                )
            warnings.warn(
                "ed25519_signer is deprecated; migrate to pqc_signer (SLH-DSA + SHA-384).",
                DeprecationWarning,
                stacklevel=2,
            )
        signed = sealed

    out_path = Path(output_path)
    atomic_write_json(out_path, signed.to_dict())

    self_check = verify_cartridge(
        out_path,
        config=config,
        keyring=keyring,
        require_signature=bool(key_id and str(key_id).strip()),
        require_merkle_proof=bool(attach_merkle),
    )
    if not self_check.ok:
        try:
            out_path.unlink(missing_ok=True)
        except OSError:
            pass
        _emit_cartridge_decision_effect(
            action="compose_cartridges",
            consumer_id="fractalpus.cartridges.bundle_consumer",
            activation_mechanism="fractalpus.cartridges.composer:compose_cartridges",
            before=f"input_bundles:{len(paths)}",
            after=f"rejected:violations={len(self_check.violations)}",
            receipt_id=str(Path(output_path).name),
            effective=False,
            crashed=False,
            detail={
                "strategy": norm_strategy,
                "input_count": len(paths),
                "violations_count": len(self_check.violations),
            },
        )
        raise ValueError(
            f"Composed cartridge failed self-verification: "
            f"{_format_violations(self_check.violations)}"
        )

    _emit_cartridge_decision_effect(
        action="compose_cartridges",
        consumer_id="fractalpus.cartridges.bundle_consumer",
        activation_mechanism="fractalpus.cartridges.composer:compose_cartridges",
        before=f"input_bundles:{len(paths)}",
        after=(
            f"composed:{signed.cartridge_id},"
            f"overlays={len(signed.overlays)},"
            f"squads={len(signed.squads)},"
            f"smartscripts={len(signed.smartscripts)},"
            f"probes={len(signed.invariant_probes)}"
        ),
        receipt_id=signed.bundle_sha256,
        effective=True,
        detail={
            "cartridge_id": signed.cartridge_id,
            "strategy": norm_strategy,
            "input_count": len(paths),
            "signed": bool(signed.signature),
            "merkle": bool(signed.merkle_root),
        },
    )
    return signed


def list_cartridges(
    *,
    repo_root: Path | str | None = None,
    search_dir: Path | str | None = None,
) -> dict[str, Any]:
    """List imported cartridge receipts and discovered cartridge bundle files."""
    imported: list[dict[str, Any]] = []
    if repo_root is not None:
        receipts_path = Path(repo_root) / ".ops" / "specialization" / "cartridge_imports.jsonl"
        if receipts_path.is_file():
            imported = _locked_read_jsonl(receipts_path)

    search_roots: list[Path] = []
    if search_dir is not None:
        search_roots.append(Path(search_dir))
    if repo_root is not None:
        rr = Path(repo_root)
        if rr not in search_roots:
            search_roots.append(rr)

    seen_paths: set[str] = set()
    discovered: list[dict[str, Any]] = []
    for root in search_roots:
        if not root.is_dir():
            continue
        for match in sorted(root.rglob(f"*{CARTRIDGE_FILE_SUFFIX}")):
            resolved = str(match.resolve())
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            entry: dict[str, Any] = {"path": str(match)}
            try:
                data = json.loads(match.read_text(encoding="utf-8-sig"))
                if isinstance(data, Mapping):
                    entry.update(
                        {
                            "schema_version": data.get("schema_version", ""),
                            "cartridge_id": data.get("cartridge_id", ""),
                            "name": data.get("name", ""),
                            "version": data.get("version", ""),
                            "bundle_sha256": data.get("bundle_sha256", ""),
                        }
                    )
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                entry["error"] = str(exc)
            discovered.append(entry)

    _emit_cartridge_decision_effect(
        action="list_cartridges",
        consumer_id="fractalpus.cartridges.discovery_consumer",
        activation_mechanism="fractalpus.cartridges.composer:list_cartridges",
        before="unlisted_cartridges",
        after=f"listed:imported={len(imported)},discovered={len(discovered)}",
        receipt_id=f"list:{len(imported)}:{len(discovered)}",
        effective=True,
        crashed=False,
        detail={
            "imported_count": len(imported),
            "discovered_count": len(discovered),
        },
    )
    return {
        "imported": imported,
        "discovered": discovered,
    }
