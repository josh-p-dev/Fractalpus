# ruff: noqa: BLE001, SIM103, TRY004
"""Envelope, serialization, validation, hashing, and formatting helpers.

Extracted from ``fractalpus.bridges.ssdepot_client`` (SING-11A / #9768).
Must NOT import ``ssdepot_client`` to keep the dependency graph strictly acyclic.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import hmac
import ipaddress
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

PQC_ENVELOPE_INDICATORS: frozenset[str] = frozenset(
    {
        "envelope",
        "pqc_envelope",
        "signature_envelope",
        "alg",
        "sig_b64",
        "signature_b64",
        "signature",
        "sha384",
        "payload_digest",
        "digest_alg",
        "key_id",
        "public_key",
        "public_key_b64",
        "pubkey",
        "pubkey_b64",
    }
)

ENVELOPE_META_KEYS: frozenset[str] = frozenset(
    {
        "alg",
        "sig_b64",
        "signature_b64",
        "signature",
        "sha384",
        "payload_digest",
        "digest_alg",
        "key_id",
        "created_utc",
        "public_key",
        "public_key_b64",
        "pubkey",
        "pubkey_b64",
    }
)

DEFAULT_STUDIO_TITLE = "SmartScript Depot — Cognitive Algebra Studio"
SKIP_PARTS = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})
SECRET_NAME_TOKENS = (
    "secret",
    "token",
    "credential",
    "password",
    "passwd",
    "apikey",
    "api_key",
    "private_key",
    "id_rsa",
    ".env",
    ".pem",
    ".key",
    ".pfx",
)
SCRIPT_SUFFIXES = frozenset({".json", ".yaml", ".yml", ".toml", ".ss", ".smartscript"})


def to_plain(value: Any) -> Any:
    """Convert dataclasses and common containers into JSON-serializable values."""
    if is_dataclass(value) and not isinstance(value, type):
        return to_plain(asdict(value))
    if isinstance(value, Mapping):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(item) for item in value]
    if isinstance(value, (frozenset, set)):
        return sorted(to_plain(item) for item in value)
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.hex()
    return value


def parse_protocol_major(version: str | None) -> int | None:
    """Extract major integer from protocol strings like ``'v1'``, ``'1.0'``, ``'v99.2'``."""
    if not version:
        return None
    cleaned = str(version).strip().lower().removeprefix("v")
    head = cleaned.split(".", 1)[0].strip()
    if not head.isdigit():
        return None
    return int(head)


def parse_semver_tuple(version: str | None) -> tuple[int, int, int] | None:
    """Parse ``'0.8.0'``-style version string into a 3-int tuple."""
    if not version:
        return None
    cleaned = str(version).strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split(".")[:3]:
        digits = ""
        for ch in piece:
            if ch.isdigit():
                digits += ch
            else:
                break
        if not digits:
            break
        parts.append(int(digits))
    if not parts:
        return None
    while len(parts) < 3:
        parts.append(0)
    return (parts[0], parts[1], parts[2])


def error_envelope(
    *,
    error_kind: str,
    error: str,
    transport: str,
    protocol_version: str | None = None,
    supported_verbs: Sequence[str] = (),
    compatible: bool = False,
) -> dict[str, Any]:
    """Build a structured Protocol v1 error envelope."""
    return {
        "ok": False,
        "compatible": compatible,
        "protocol_version": protocol_version,
        "supported_verbs": list(supported_verbs),
        "transport": transport,
        "error_kind": error_kind,
        "error": error,
    }


def v021_fail_open(missing_hint: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build a fail-open v0.2.x capability/result envelope."""
    payload: dict[str, Any] = {
        "installed": False,
        "version": None,
        "ok": False,
        "missing_hint": missing_hint,
    }
    if extra:
        payload.update(extra)
    return payload


def frontier_fail_open(
    missing_hint: str,
    *,
    installed: bool = False,
    version: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a fail-open frontier pillar envelope."""
    payload: dict[str, Any] = {
        "installed": installed,
        "available": False,
        "ok": False,
        "version": version,
        "missing_hint": missing_hint,
    }
    if extra:
        payload.update(extra)
    return payload


def matches_pattern(value: str, pattern: str | None) -> bool:
    """Case-insensitive substring or glob pattern check."""
    if not pattern:
        return True
    pat = str(pattern).strip().lower()
    if not pat:
        return True
    candidate = value.lower()
    return pat in candidate or fnmatch.fnmatch(candidate, pat)


def decode_key_material(raw: bytes | str | Path | None) -> tuple[bytes | None, str | None]:
    """Decode public key material from bytes, file path, base64, or hex."""
    if raw is None:
        return None, None
    if isinstance(raw, bytes):
        return (raw, None) if raw else (None, "Empty public key bytes.")
    if isinstance(raw, Path):
        try:
            data = raw.read_bytes()
        except OSError as exc:
            return None, f"Failed to read public key file: {exc}"
        if not data:
            return None, "Empty public key file."
        try:
            text = data.decode("ascii").strip()
        except UnicodeDecodeError:
            return data, None
        return decode_key_material(text)
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return None, "Empty public key string."
        candidate_path = Path(cleaned)
        try:
            if candidate_path.is_file():
                return decode_key_material(candidate_path)
        except OSError:
            pass
        try:
            decoded = base64.b64decode(cleaned.encode("ascii"), validate=True)
            if decoded:
                return decoded, None
        except (ValueError, binascii.Error, UnicodeEncodeError):
            pass
        try:
            decoded_hex = bytes.fromhex(cleaned)
            if decoded_hex:
                return decoded_hex, None
        except ValueError:
            pass
        return None, "Malformed public key encoding (expected file path, base64, or hex)."
    return None, f"Unsupported public key type: {type(raw).__name__}"


def extract_pqc_fields(
    manifest: Mapping[str, Any],
) -> tuple[bool, dict[str, Any] | None, Any, str | None]:
    """Detect whether ``manifest`` carries PQC/signature fields.

    Returns ``(has_pqc_fields, envelope_dict, payload, error)``.
    """
    has_indicator = any(k in manifest for k in PQC_ENVELOPE_INDICATORS)
    schema_ver = str(manifest.get("schema_version") or "").strip().lower()
    if schema_ver.startswith("pack_envelope"):
        has_indicator = True
    if not has_indicator:
        return False, None, manifest, None

    for nested_key in ("envelope", "pqc_envelope", "signature_envelope"):
        if nested_key in manifest:
            raw_env = manifest[nested_key]
            if not isinstance(raw_env, Mapping):
                return True, None, None, f"Field '{nested_key}' must be a JSON object."
            env_dict = dict(raw_env)
            if "payload" in manifest:
                payload: Any = manifest["payload"]
            else:
                payload = {
                    k: v
                    for k, v in manifest.items()
                    if k not in {nested_key, "public_key", "public_key_b64", "pubkey", "pubkey_b64"}
                }
            return True, env_dict, payload, None

    env_dict = {
        "schema_version": str(manifest.get("schema_version") or "pack_envelope.v2"),
        "alg": str(manifest.get("alg") or ""),
        "digest_alg": str(manifest.get("digest_alg") or "sha384"),
        "payload_digest": str(manifest.get("payload_digest") or manifest.get("sha384") or ""),
        "key_id": str(manifest.get("key_id") or ""),
        "signature_b64": str(
            manifest.get("signature_b64")
            or manifest.get("sig_b64")
            or manifest.get("signature")
            or ""
        ),
        "created_utc": str(manifest.get("created_utc") or ""),
    }
    if "payload" in manifest:
        payload = manifest["payload"]
    else:
        payload = {k: v for k, v in manifest.items() if k not in ENVELOPE_META_KEYS}
    return True, env_dict, payload, None


def verify_pqc_manifest(
    manifest: Mapping[str, Any],
    *,
    source_label: str,
    public_key: bytes | str | Path | None = None,
    safe_import_fn: Callable[[str], Any | None],
    is_available_fn: Callable[[], bool],
    missing_hint: str,
) -> dict[str, Any]:
    """Fail-closed FIPS 205 SLH-DSA + SHA-384 verification for signed manifests."""

    def _fail(verdict: str, error: str, **extra: Any) -> dict[str, Any]:
        return {
            "ok": False,
            "target": source_label,
            "installed": is_available_fn(),
            "calls_ssdepot": True,
            "verified": False,
            "signature_verified": False,
            "verdict": verdict,
            "error": error,
            **extra,
        }

    _, env_dict, payload, extract_err = extract_pqc_fields(manifest)
    if extract_err is not None or env_dict is None:
        return _fail("INVALID_ENVELOPE", extract_err or "Malformed PQC envelope.")

    pqc_env_mod = safe_import_fn("verification.pqc_envelope")
    if pqc_env_mod is None:
        return _fail(
            "PQC_VERIFIER_UNAVAILABLE",
            f"smartscript_depot.verification.pqc_envelope is unavailable. {missing_hint}",
            installed=False,
            calls_ssdepot=False,
            missing_hint=missing_hint,
        )

    verify_fn = getattr(pqc_env_mod, "verify_pack_envelope", None)
    compute_digest_fn = getattr(pqc_env_mod, "compute_payload_digest", None)
    approved_sigs = getattr(pqc_env_mod, "APPROVED_SIGNATURE_ALGS", frozenset())
    approved_digests = getattr(pqc_env_mod, "APPROVED_DIGEST_ALGS", frozenset())
    deprecated_algs = getattr(pqc_env_mod, "DEPRECATED_ALGS", frozenset())

    if not callable(verify_fn) or not callable(compute_digest_fn):
        return _fail(
            "PQC_VERIFIER_UNAVAILABLE",
            "smartscript_depot.verification.pqc_envelope is missing verify_pack_envelope/compute_payload_digest.",
        )

    norm_alg = str(env_dict.get("alg") or "").strip().lower()
    norm_digest = str(env_dict.get("digest_alg") or "sha384").strip().lower()
    sig_b64 = str(
        env_dict.get("signature_b64")
        or env_dict.get("sig_b64")
        or env_dict.get("signature")
        or ""
    ).strip()
    claimed_digest = str(
        env_dict.get("payload_digest") or env_dict.get("sha384") or ""
    ).strip()

    if not norm_alg:
        return _fail("MISSING_ALG", "PQC envelope is missing required 'alg' field.")
    if norm_alg in deprecated_algs:
        return _fail("DEPRECATED_ALG_BLOCKED", f"Deprecated signature algorithm blocked: {norm_alg!r}.")
    if approved_sigs and norm_alg not in {str(a).lower() for a in approved_sigs}:
        return _fail("UNSUPPORTED_ALG", f"Unsupported signature algorithm: {norm_alg!r}.")
    if approved_digests and norm_digest not in {str(a).lower() for a in approved_digests}:
        return _fail("UNSUPPORTED_DIGEST_ALG", f"Unsupported digest algorithm: {norm_digest!r}.")
    if not sig_b64:
        return _fail("MISSING_SIGNATURE", "PQC envelope is missing required signature.")
    if not claimed_digest:
        return _fail("MISSING_DIGEST", "PQC envelope is missing required payload digest.")

    try:
        sig_bytes = base64.b64decode(sig_b64.encode("ascii"), validate=True)
        if not sig_bytes:
            return _fail("SIGNATURE_INVALID", "Signature decoded to empty bytes.")
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        return _fail("SIGNATURE_INVALID", f"Malformed base64 signature: {exc}")

    try:
        computed_digest = str(compute_digest_fn(payload, digest_alg=norm_digest))
    except Exception as exc:
        return _fail("DIGEST_ERROR", f"Failed to compute payload digest: {exc}")

    if not hmac.compare_digest(computed_digest.lower(), claimed_digest.lower()):
        return _fail(
            "DIGEST_MISMATCH",
            f"Payload {norm_digest} digest mismatch (expected {claimed_digest!r}, got {computed_digest!r}).",
            alg=norm_alg,
            digest_alg=norm_digest,
            payload_digest=computed_digest,
        )

    raw_pk: bytes | str | Path | None = public_key
    if raw_pk is None:
        for container in (manifest, env_dict):
            for pk_key in ("public_key_b64", "pubkey_b64", "public_key", "pubkey"):
                val = container.get(pk_key)
                if val is not None and val != "":
                    raw_pk = val
                    break
            if raw_pk is not None:
                break

    pk_bytes, pk_err = decode_key_material(raw_pk)
    if pk_err is not None:
        return _fail("INVALID_PUBLIC_KEY", pk_err, alg=norm_alg, digest_alg=norm_digest)
    if pk_bytes is None:
        return _fail(
            "MISSING_PUBLIC_KEY",
            "Public key is required to verify FIPS 205 SLH-DSA signature (pass --public-key or embed public_key_b64).",
            alg=norm_alg,
            digest_alg=norm_digest,
        )

    normalized_env = {
        "schema_version": str(env_dict.get("schema_version") or "pack_envelope.v2"),
        "alg": norm_alg,
        "digest_alg": norm_digest,
        "payload_digest": claimed_digest,
        "key_id": str(env_dict.get("key_id") or ""),
        "signature_b64": sig_b64,
        "created_utc": str(env_dict.get("created_utc") or ""),
    }

    try:
        env_res = verify_fn(payload, normalized_env, public_key=pk_bytes, pqc_strict=True)
    except Exception as exc:
        return _fail("SIGNATURE_INVALID", f"PQC verification raised {type(exc).__name__}: {exc}")

    res_dict = env_res.to_dict() if callable(getattr(env_res, "to_dict", None)) else to_plain(env_res)
    if not bool(getattr(env_res, "ok", False)):
        err_code = str(getattr(env_res, "error", None) or "SIGNATURE_INVALID")
        return _fail(
            err_code,
            f"FIPS 205 PQC signature verification failed: {err_code}",
            alg=norm_alg,
            digest_alg=norm_digest,
            pqc_verification=res_dict,
        )

    return {
        "ok": True,
        "target": source_label,
        "installed": True,
        "calls_ssdepot": True,
        "verified": True,
        "signature_verified": True,
        "verdict": "VERIFIED",
        "alg": norm_alg,
        "digest_alg": norm_digest,
        "key_id": normalized_env["key_id"],
        "payload_digest": computed_digest,
        "pqc_verification": res_dict,
    }


def default_demo_manifest(context_descend_uri: str) -> dict[str, Any]:
    """Return the default demo SmartScript v2 manifest."""
    return {
        "schema_version": "smartscript.v2",
        "id": "fractalpus.depot.demo",
        "name": "Fractalpus Depot Bridge Demo",
        "version": "1.0.0",
        "ability": "Demonstrate Pipe, FanOut, Context Descend, and Race/Speculate",
        "steps": [
            {
                "id": "descend",
                "kind": "det",
                "ref": context_descend_uri,
                "params": {"query": "architecture invariants"},
                "depends_on": [],
            },
            {
                "id": "fanout_checks",
                "kind": "det",
                "ref": "smartscript_depot.core.algebra.FanOut",
                "params": {"branches": ["fast_s0", "verified_s0"]},
                "depends_on": ["descend"],
            },
            {
                "id": "race_gate",
                "kind": "det",
                "ref": "smartscript_depot.frontier.speculative.Race",
                "params": {"quorum": 1, "cancel_losers": True},
                "depends_on": ["fanout_checks"],
            },
        ],
    }


def load_manifest_spec(
    spec: str | Path | Mapping[str, Any] | None,
    *,
    context_descend_uri: str,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """Parse a manifest spec into ``(manifest_dict, pack_ref, source_label)``."""
    if spec is None:
        return default_demo_manifest(context_descend_uri), None, "default_demo"
    if isinstance(spec, Mapping):
        return dict(spec), None, "inline_dict"
    raw = str(spec).strip()
    if not raw:
        return default_demo_manifest(context_descend_uri), None, "default_demo"
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed), None, "inline_json"
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            return dict(parsed), None, "file"
    return None, raw, "pack_ref"


def parse_race_spec(spec: str | Path | Mapping[str, Any] | None) -> dict[str, Any]:
    """Parse a Race/Speculate config from dict, JSON string, file, or mode name."""
    if spec is None:
        return {}
    if isinstance(spec, Mapping):
        return dict(spec)
    raw = str(spec).strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if isinstance(parsed, Mapping):
            return dict(parsed)
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8"))
        if isinstance(parsed, Mapping):
            return dict(parsed)
    return {"mode": raw.lower()}


def load_json_mapping(source: Path | str | Mapping[str, Any]) -> dict[str, Any]:
    """Load a mapping from a dict, JSON string, or file path."""
    if isinstance(source, Mapping):
        return dict(source)
    if isinstance(source, Path):
        parsed = json.loads(source.read_text(encoding="utf-8-sig"))
        if not isinstance(parsed, Mapping):
            raise ValueError(f"Expected JSON object in {source}")
        return dict(parsed)
    raw = str(source).strip()
    if raw.startswith("{"):
        parsed = json.loads(raw)
        if not isinstance(parsed, Mapping):
            raise ValueError("Expected JSON object string")
        return dict(parsed)
    candidate = Path(raw)
    if candidate.is_file():
        parsed = json.loads(candidate.read_text(encoding="utf-8-sig"))
        if not isinstance(parsed, Mapping):
            raise ValueError(f"Expected JSON object in {candidate}")
        return dict(parsed)
    raise FileNotFoundError(f"Source is neither a JSON object nor an existing file: {raw}")


def manifest_to_expr(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a SmartScript DAG manifest into an algebraic expression tree for E-Graph optimization."""
    steps = manifest.get("steps")
    if not isinstance(steps, Sequence) or isinstance(steps, (str, bytes)) or not steps:
        return {"op": "identity"}
    nodes: list[dict[str, Any]] = []
    for idx, step in enumerate(steps):
        if isinstance(step, Mapping):
            step_id = str(step.get("id", f"step_{idx}"))
            ref = str(step.get("ref", step_id))
            kind = str(step.get("kind", "det"))
            nodes.append({"op": "step", "id": step_id, "ref": ref, "kind": kind})
        else:
            nodes.append({"op": "step", "id": f"step_{idx}", "ref": str(step), "kind": "det"})
    expr = nodes[0]
    for nxt in nodes[1:]:
        expr = {"op": "pipe", "left": expr, "right": nxt}
    return expr


def expr_to_manifest(expr: Mapping[str, Any], *, manifest_id: str = "expr.inline") -> dict[str, Any]:
    """Convert an algebraic expression tree into a minimal SmartScript manifest dict."""
    steps: list[dict[str, Any]] = []

    def _walk(node: Any, prev_id: str | None) -> str | None:
        if not isinstance(node, Mapping):
            return prev_id
        op = str(node.get("op") or node.get("kind") or "node")
        if op == "pipe" and "left" in node and "right" in node:
            left_last = _walk(node["left"], prev_id)
            return _walk(node["right"], left_last)
        if op in ("fanout", "comb") and isinstance(node.get("branches"), Sequence):
            last_id = prev_id
            for branch in node["branches"]:
                last_id = _walk(branch, prev_id)
            return last_id
        if "expr" in node and isinstance(node["expr"], Mapping):
            return _walk(node["expr"], prev_id)
        step_id = str(node.get("id") or f"step_{len(steps)}")
        ref = str(node.get("ref") or node.get("name") or f"expr.{op}")
        steps.append(
            {
                "id": step_id,
                "kind": str(node.get("kind") or "det"),
                "ref": ref,
                "depends_on": [prev_id] if prev_id else [],
            }
        )
        return step_id

    _walk(expr, None)
    if not steps:
        steps.append({"id": "step_0", "kind": "det", "ref": "expr.identity", "depends_on": []})
    return {
        "schema_version": "smartscript.v2",
        "id": manifest_id,
        "name": manifest_id,
        "version": "1.0.0",
        "steps": steps,
    }


def extract_leaf_hashes(dag_obj: Any) -> list[str]:
    """Best-effort extraction of Merkle leaf hashes from an ``ExecutionMerkleDAG``."""
    val = getattr(dag_obj, "leaf_hashes", None)
    if isinstance(val, Sequence) and not isinstance(val, (str, bytes)) and val:
        return [str(h) for h in val]
    nodes = getattr(dag_obj, "nodes", None)
    if isinstance(nodes, Mapping):
        hashes = []
        for node in nodes.values():
            h = getattr(node, "node_hash", None) or getattr(node, "leaf_hash", None) or getattr(node, "digest", None)
            if h:
                hashes.append(str(h))
        if hashes:
            return hashes
    if isinstance(nodes, Sequence) and not isinstance(nodes, (str, bytes)):
        hashes = []
        for node in nodes:
            h = getattr(node, "node_hash", None) or getattr(node, "leaf_hash", None) or getattr(node, "digest", None)
            if h:
                hashes.append(str(h))
        if hashes:
            return hashes
    leaves = getattr(dag_obj, "leaves", None)
    if isinstance(leaves, Sequence) and not isinstance(leaves, (str, bytes)) and leaves:
        out: list[str] = []
        for leaf in leaves:
            if isinstance(leaf, str):
                out.append(leaf)
            else:
                h = getattr(leaf, "node_hash", None) or getattr(leaf, "leaf_hash", None) or getattr(leaf, "digest", None)
                if h:
                    out.append(str(h))
        if out:
            return out
    return []


def build_causal_dag_from_spec(causal_mod: Any, spec: Mapping[str, Any]) -> Any:
    """Build a ``CausalDag`` from a JSON observation/DAG specification dict."""
    dag_id = str(spec.get("dag_id") or spec.get("id") or "causal.observation")
    raw_steps = spec.get("steps") or spec.get("step_outcomes") or []

    nodes: list[Any] = []
    if isinstance(raw_steps, Mapping):
        items = [{"id": k, **(dict(v) if isinstance(v, Mapping) else {"value": v})} for k, v in raw_steps.items()]
    elif isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        items = [dict(s) if isinstance(s, Mapping) else {"id": str(s)} for s in raw_steps]
    else:
        items = []

    for idx, step in enumerate(items):
        node_id = str(step.get("id") or step.get("node_id") or step.get("step_id") or f"step_{idx}")
        raw_deps = step.get("depends_on") or ()
        deps = (
            tuple(str(d) for d in raw_deps)
            if isinstance(raw_deps, Sequence) and not isinstance(raw_deps, (str, bytes))
            else ()
        )
        ok_flag = bool(step.get("ok", not bool(step.get("error"))))
        value = step.get("value")
        error = str(step["error"]) if step.get("error") is not None else None
        cost_usd = float(step.get("cost_usd", 0.0))
        latency_ms = float(step.get("latency_ms", 0.0))
        verdict = str(step.get("verdict", "ALIGNED" if ok_flag else "FAILED"))
        kind = str(step.get("kind", "det"))

        def _make_fn(
            _nid: str = node_id,
            _ok: bool = ok_flag,
            _val: Any = value,
            _err: str | None = error,
            _cost: float = cost_usd,
            _lat: float = latency_ms,
            _verdict: str = verdict,
        ) -> Any:
            def _step_fn(_parents: dict[str, Any], _ctx: dict[str, Any]) -> Any:
                return causal_mod.StepOutcome(
                    node_id=_nid,
                    ok=_ok,
                    value=_val,
                    cost_usd=_cost,
                    latency_ms=_lat,
                    verdict=_verdict,
                    error=_err,
                )

            return _step_fn

        baseline = causal_mod.StepOutcome(
            node_id=node_id,
            ok=True,
            value=step.get("baseline_value", value),
            cost_usd=0.0,
            latency_ms=0.0,
            verdict="ALIGNED",
            error=None,
            intervened=True,
        )
        nodes.append(
            causal_mod.CausalStepNode(
                id=node_id,
                fn=_make_fn(),
                depends_on=deps,
                healthy_baseline=baseline,
                kind=kind,
                metadata=dict(step.get("metadata") or {}),
            )
        )

    return causal_mod.CausalDag(dag_id=dag_id, steps=nodes)


def is_secret_like(path: Path) -> bool:
    """Return True if filename looks like a secret/credential file."""
    name_lower = path.name.lower()
    if any(tok in name_lower for tok in SECRET_NAME_TOKENS):
        return True
    if name_lower.endswith((".env", ".pem", ".key", ".pfx", ".p12")):
        return True
    return False


def relative_posix(path: Path, root: Path) -> str:
    """Return POSIX path relative to ``root``, falling back to basename."""
    try:
        return path.resolve().relative_to(root).as_posix()
    except Exception:
        return path.name


def scrub_payload_if_available(studio_mod: Any | None, obj: Any) -> Any:
    """Apply ``studio_mod.scrub_payload`` if present, else pass through."""
    if studio_mod is None:
        return obj
    scrub_fn = getattr(studio_mod, "scrub_payload", None)
    if callable(scrub_fn):
        try:
            return scrub_fn(obj)
        except Exception:
            return obj
    return obj


def scrub_text_if_available(studio_mod: Any | None, text: str) -> str:
    """Apply ``studio_mod.scrub_text`` if present, else pass through."""
    if studio_mod is None:
        return text
    scrub_fn = getattr(studio_mod, "scrub_text", None)
    if callable(scrub_fn):
        try:
            return str(scrub_fn(text))
        except Exception:
            return text
    return text


def is_loopback_host(host: str) -> bool:
    """Return True iff ``host`` is a loopback address or ``localhost``."""
    normalized = host.strip()
    if normalized.startswith("[") and normalized.endswith("]"):
        normalized = normalized[1:-1].strip()
    if normalized.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


__all__ = [
    "DEFAULT_STUDIO_TITLE",
    "ENVELOPE_META_KEYS",
    "PQC_ENVELOPE_INDICATORS",
    "SCRIPT_SUFFIXES",
    "SECRET_NAME_TOKENS",
    "SKIP_PARTS",
    "build_causal_dag_from_spec",
    "decode_key_material",
    "default_demo_manifest",
    "error_envelope",
    "expr_to_manifest",
    "extract_leaf_hashes",
    "extract_pqc_fields",
    "frontier_fail_open",
    "is_loopback_host",
    "is_secret_like",
    "load_json_mapping",
    "load_manifest_spec",
    "manifest_to_expr",
    "matches_pattern",
    "parse_protocol_major",
    "parse_race_spec",
    "parse_semver_tuple",
    "relative_posix",
    "scrub_payload_if_available",
    "scrub_text_if_available",
    "to_plain",
    "v021_fail_open",
    "verify_pqc_manifest",
]
