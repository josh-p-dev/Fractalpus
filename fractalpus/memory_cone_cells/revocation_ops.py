"""ProofCarryingCapsule revocation checking (pure-stdlib, cached, fail-closed)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.memory_cone_cells.cache_and_queries import (
    _CACHE_LOCK,
    _REVOCATION_CACHE,
    _REVOCATION_REL_PATHS,
    _get_facade,
    _stat_sig,
)
from fractalpus.research.bitemporal_pyramid import BiTemporalRecord


def _extract_signer_key_id(cap_obj: Mapping[str, Any]) -> str | None:
    sig = cap_obj.get("signature")
    if isinstance(sig, Mapping) and isinstance(sig.get("key_id"), str) and sig["key_id"].strip():
        return sig["key_id"].strip()
    kid = cap_obj.get("key_id")
    if isinstance(kid, str) and kid.strip():
        return kid.strip()
    return None


def _load_disk_revocations(
    ops_dir: Path,
) -> tuple[frozenset[str], frozenset[str], dict[str, str], bool, tuple[tuple[str, int, int], ...]]:
    """Read revoked capsule/key IDs & signer map from ``.ops`` ledger files (fail-closed)."""
    sigs: list[tuple[str, int, int]] = []
    present: list[Path] = []
    for rel in _REVOCATION_REL_PATHS:
        cand = ops_dir / rel
        sig = _stat_sig(cand)
        if sig is not None:
            sigs.append(sig)
            present.append(cand)
    sig_tuple = tuple(sorted(sigs, key=lambda item: item[0]))
    cache_key = str(ops_dir.resolve())
    facade = _get_facade()
    cache_lock = getattr(facade, "_CACHE_LOCK", _CACHE_LOCK)
    rev_cache = getattr(facade, "_REVOCATION_CACHE", _REVOCATION_CACHE)
    with cache_lock:
        cached = rev_cache.get(cache_key)
        if cached is not None and cached[0] == sig_tuple:
            return cached[1], cached[2], cached[3], cached[4], sig_tuple

    revoked_cids: set[str] = set()
    revoked_kids: set[str] = set()
    signer_map: dict[str, str] = {}
    corrupt = False
    for path in present:
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            corrupt = True
            continue
        if not text:
            corrupt = True
            continue
        if path.suffix.lower() == ".jsonl":
            for raw_line in text.splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    corrupt = True
                    continue
                if not isinstance(row, Mapping):
                    corrupt = True
                    continue
                cap_obj = row.get("capsule")
                cid_val = ""
                if isinstance(cap_obj, Mapping):
                    cid_val = str(cap_obj.get("capsule_id") or "").strip()
                    kid = _extract_signer_key_id(cap_obj)
                    if cid_val and kid:
                        signer_map[cid_val] = kid
                elif row.get("capsule_id"):
                    cid_val = str(row["capsule_id"]).strip()
                if "revoked" in row and not isinstance(row["revoked"], bool):
                    corrupt = True
                elif row.get("revoked") is True and cid_val:
                    revoked_cids.add(cid_val)
                if "revoked_key_ids" in row:
                    raw_rk = row.get("revoked_key_ids")
                    if isinstance(raw_rk, (list, tuple)) and all(isinstance(k, str) for k in raw_rk):
                        revoked_kids.update(k for k in raw_rk if k)
                    else:
                        corrupt = True
        else:
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                corrupt = True
                continue
            if isinstance(data, list):
                if all(isinstance(cid, str) for cid in data):
                    revoked_cids.update(cid for cid in data if cid)
                else:
                    corrupt = True
            elif isinstance(data, Mapping):
                for field in ("revoked", "revoked_capsule_ids"):
                    if field in data:
                        vals = data[field]
                        if isinstance(vals, (list, tuple)) and all(isinstance(cid, str) for cid in vals):
                            revoked_cids.update(cid for cid in vals if cid)
                        else:
                            corrupt = True
                if "revoked_key_ids" in data:
                    rk_vals = data["revoked_key_ids"]
                    if isinstance(rk_vals, (list, tuple)) and all(isinstance(k, str) for k in rk_vals):
                        revoked_kids.update(k for k in rk_vals if k)
                    else:
                        corrupt = True
                capsules_map = data.get("capsules")
                if isinstance(capsules_map, Mapping):
                    for cid, cap_obj in capsules_map.items():
                        if isinstance(cap_obj, Mapping):
                            kid = _extract_signer_key_id(cap_obj)
                            if kid:
                                signer_map[str(cid)] = kid
            else:
                corrupt = True

    cids_f = frozenset(revoked_cids)
    kids_f = frozenset(revoked_kids)
    with cache_lock:
        rev_cache[cache_key] = (sig_tuple, cids_f, kids_f, signer_map, corrupt)
    return cids_f, kids_f, signer_map, corrupt, sig_tuple


def _merge_revocation_state(
    ops_dir: Path,
    *,
    trust_policy: Any = None,
    capsule_ledger: Any = None,
    revoked_capsule_ids: Sequence[str] | frozenset[str] | None = None,
    revoked_key_ids: Sequence[str] | frozenset[str] | None = None,
) -> tuple[frozenset[str], frozenset[str], dict[str, str], bool, tuple[Any, ...]]:
    disk_cids, disk_kids, disk_signers, corrupt, disk_sig = _load_disk_revocations(ops_dir)
    cids = set(disk_cids)
    kids = set(disk_kids)
    signer_map = dict(disk_signers)
    if revoked_capsule_ids:
        cids.update(str(x) for x in revoked_capsule_ids if x)
    if revoked_key_ids:
        kids.update(str(x) for x in revoked_key_ids if x)
    if trust_policy is not None:
        tp_cids = getattr(trust_policy, "revoked_capsule_ids", ())
        tp_kids = getattr(trust_policy, "revoked_key_ids", ())
        if isinstance(tp_cids, Sequence) and not isinstance(tp_cids, (str, bytes)):
            cids.update(str(x) for x in tp_cids if x)
        if isinstance(tp_kids, Sequence) and not isinstance(tp_kids, (str, bytes)):
            kids.update(str(x) for x in tp_kids if x)
    ledger_revoked_attr = getattr(capsule_ledger, "_revoked", None)
    if isinstance(ledger_revoked_attr, (set, frozenset, list, tuple)):
        cids.update(str(x) for x in ledger_revoked_attr if x)
    ledger_caps_attr = getattr(capsule_ledger, "_capsules", None)
    if isinstance(ledger_caps_attr, Mapping):
        for cid, cap in ledger_caps_attr.items():
            sig = getattr(cap, "signature", None)
            if isinstance(sig, Mapping) and isinstance(sig.get("key_id"), str) and sig["key_id"].strip():
                signer_map[str(cid)] = sig["key_id"].strip()
    cids_f = frozenset(cids)
    kids_f = frozenset(kids)
    rev_key: tuple[Any, ...] = (
        disk_sig,
        corrupt,
        tuple(sorted(cids_f)),
        tuple(sorted(kids_f)),
        tuple(sorted(signer_map.items())),
        id(capsule_ledger) if capsule_ledger is not None else 0,
    )
    return cids_f, kids_f, signer_map, corrupt, rev_key


def _extract_capsule_and_key_ids(rec: BiTemporalRecord) -> tuple[list[str], list[str], bool]:
    payload = rec.payload
    cap_ids: list[str] = []
    key_ids: list[str] = []
    has_capsule_meta = False
    if rec.record_id:
        cap_ids.append(rec.record_id)
    for k in ("capsule_id", "source_capsule_id", "proof_capsule_id"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            cap_ids.append(v.strip())
            has_capsule_meta = True
    for k in ("parent_capsule_ids", "capsule_ids"):
        v = payload.get(k)
        if isinstance(v, (list, tuple)):
            for item in v:
                if item and str(item).strip():
                    cap_ids.append(str(item).strip())
                    has_capsule_meta = True
    for k in ("key_id", "signing_key_id"):
        v = payload.get(k)
        if isinstance(v, str) and v.strip():
            key_ids.append(v.strip())
            has_capsule_meta = True
    for nested_key in ("signature", "proof_certificate"):
        nested = payload.get(nested_key)
        if isinstance(nested, Mapping):
            has_capsule_meta = True
            kid = nested.get("key_id")
            if isinstance(kid, str) and kid.strip():
                key_ids.append(kid.strip())
    cap_obj = payload.get("capsule")
    if isinstance(cap_obj, Mapping):
        has_capsule_meta = True
        cid = cap_obj.get("capsule_id")
        if isinstance(cid, str) and cid.strip():
            cap_ids.append(cid.strip())
        sig = cap_obj.get("signature")
        if isinstance(sig, Mapping) and sig.get("key_id"):
            key_ids.append(str(sig["key_id"]).strip())
    return cap_ids, key_ids, has_capsule_meta


def _is_record_revoked(
    rec: BiTemporalRecord,
    revoked_capsule_ids: frozenset[str],
    revoked_key_ids: frozenset[str],
    *,
    signer_map: Mapping[str, str] | None = None,
    revoked_record_ids: frozenset[str] = frozenset(),
    capsule_ledger: Any = None,
    revocation_store_corrupt: bool = False,
) -> bool:
    payload = rec.payload
    if rec.record_id in revoked_record_ids or payload.get("revoked") is True:
        return True
    for status_key in ("status", "state", "capsule_status"):
        val = payload.get(status_key)
        if val is not None and str(val).strip().lower() == "revoked":
            return True
    cap_ids, key_ids, has_meta = _extract_capsule_and_key_ids(rec)
    if signer_map:
        for cid in cap_ids:
            mapped_kid = signer_map.get(cid)
            if mapped_kid:
                key_ids.append(mapped_kid)
    if revocation_store_corrupt and has_meta:
        return True
    if revoked_capsule_ids and any(cid in revoked_capsule_ids for cid in cap_ids):
        return True
    if revoked_key_ids and any(kid in revoked_key_ids for kid in key_ids):
        return True
    is_revoked_fn = getattr(capsule_ledger, "is_revoked", None)
    if callable(is_revoked_fn):
        for cid in cap_ids:
            try:
                if bool(is_revoked_fn(cid)):
                    return True
            except Exception:  # noqa: BLE001 - fail-closed on ledger error
                return True
    return False
