"""Autonomous Cerebellum Distiller (Gear 0 -> Gear 1 Jev S1 -> Gear 2 OpenRouter S2 -> Gear 0 verify).

Converts recurring, airlock-clean :class:`MotifCandidate` traces into validated,
ephemeral ``smartscript.v2`` packs with semantic deduplication, DAG acyclicity
checking, AST/command safety gating, lifecycle TTL/promotion, and tamper-evident
:class:`EvolutionLedger` recording.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import graphlib
import hashlib
import importlib
import json
import os
from pathlib import Path
import re
import time
from typing import Any
import urllib.error
import urllib.request

from fractalpus.cerebellum.evolution_ledger import EvolutionLedger
from fractalpus.cerebellum.motif_miner import (
    MotifCandidate,
    MotifMiner,
    SECURITY_PROMOTION_DENIED,
)
from fractalpus.smartscripts.constitution_kernel import (
    AirlockViolationError,
    check_airlock,
    detect_prompt_injection,
    fence_untrusted_content,
)
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION
from fractalpus.smartscripts.dag_executor import OPENROUTER_CHAT_COMPLETIONS_URL
from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack
from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    load_declarative_pack,
)

try:
    from smartscript_depot.core.algebra import compile_expr as _depot_compile_expr
    from smartscript_depot.core.dag import DagManifest as _DepotDagManifest
    from smartscript_depot.core.factory import (
        SmartScriptFactory as _DepotSmartScriptFactory,
    )
    from smartscript_depot.frontier.distill import (
        compile_motif_to_manifest as _depot_compile_motif_to_manifest,
        mine_repeated_motifs as _depot_mine_repeated_motifs,
    )

    _HAS_SMARTSCRIPT_DEPOT_DISTILL = True
except ImportError:  # pragma: no cover - optional dependency fallback
    _depot_compile_expr = None  # type: ignore[assignment]
    _DepotDagManifest = None  # type: ignore[assignment,misc]
    _DepotSmartScriptFactory = None  # type: ignore[assignment,misc]
    _depot_compile_motif_to_manifest = None  # type: ignore[assignment]
    _depot_mine_repeated_motifs = None  # type: ignore[assignment]
    _HAS_SMARTSCRIPT_DEPOT_DISTILL = False

__all__ = [
    "CerebellumDistiller",
    "DEFAULT_OPENROUTER_MODEL",
    "DEDUP_SIMILARITY_THRESHOLD",
    "DistillationReceipt",
    "EPHEMERAL_TTL_DAYS",
    "PROMOTE_AFTER_USES",
    "SMARTSCRIPT_V21_SCHEMA_VERSION",
    "build_v21_expr",
    "compile_pack_with_factory",
    "is_depot_distill_available",
    "pack_to_depot_v21_ir",
]

SMARTSCRIPT_V21_SCHEMA_VERSION = "smartscript.v2.1"

DEFAULT_OPENROUTER_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
DEDUP_SIMILARITY_THRESHOLD = 0.88
EPHEMERAL_TTL_DAYS = 7
PROMOTE_AFTER_USES = 3

_SAFE_PACK_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*|\s*```\s*$", re.IGNORECASE)

_FORBIDDEN_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("forbidden_path:.env", re.compile(r"(?:^|[\\/\"\s'])\.env(?:\.[A-Za-z0-9_-]+)?(?:$|[\\/\"\s'])", re.I)),
    ("forbidden_path:.ssh", re.compile(r"(?:^|[\\/\"\s'])\.ssh(?:$|[\\/\"\s'])", re.I)),
    ("forbidden_path:id_rsa", re.compile(r"\bid_rsa\b", re.I)),
    ("forbidden_path:credentials.json", re.compile(r"\bcredentials\.json\b", re.I)),
    ("forbidden_path:.aws", re.compile(r"(?:^|[\\/\"\s'])\.aws(?:$|[\\/\"\s'])", re.I)),
    ("forbidden_path:.netrc", re.compile(r"(?:^|[\\/\"\s'])\.netrc(?:$|[\\/\"\s'])", re.I)),
)

_DESTRUCTIVE_OR_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("shell_injection:eval", re.compile(r"\beval\s*\(", re.I)),
    ("shell_injection:exec", re.compile(r"\bexec\s*\(", re.I)),
    ("shell_injection:curl_pipe_sh", re.compile(r"\b(?:curl|wget)\b[^|;\n]*\|\s*(?:sh|bash|zsh|pwsh|powershell)\b", re.I)),
    ("destructive:rm_rf", re.compile(r"\brm\s+-[a-z]*r[a-z]*f|\brm\s+-[a-z]*f[a-z]*r|\brm\s+-r\s+-f", re.I)),
    ("destructive:no_verify", re.compile(r"--no-verify\b", re.I)),
    ("destructive:git_push_force", re.compile(r"\bgit\s+push\b[^\n]*?(?:--force\b|--force-with-lease\b|\s-f\b)", re.I)),
    ("destructive:remove_item_force", re.compile(r"\bRemove-Item\b[^\n]*?-Recurse[^\n]*?-Force|\bRemove-Item\b[^\n]*?-Force[^\n]*?-Recurse", re.I)),
    ("secret_read:env_dump", re.compile(r"\b(?:printenv|os\.environ\b|env\s*\|\s*grep)\b", re.I)),
)

_DANGEROUS_AST_CALLS: frozenset[str] = frozenset({"eval", "exec", "compile", "__import__"})
_DANGEROUS_AST_ATTR_CALLS: frozenset[tuple[str, str]] = frozenset(
    {
        ("os", "system"),
        ("os", "popen"),
        ("shutil", "rmtree"),
    }
)


@dataclass
class DistillationReceipt:
    """Structured receipt emitted for each motif distillation attempt."""

    status: str  # "distilled" | "parameterized" | "denied" | "skipped" | "error"
    pack_id: str
    version: str
    reason: str | None = None
    motif_id: str | None = None
    tier: str | None = None
    expires_at: str | None = None
    pack_path: str | None = None
    pack_payload: dict[str, Any] | None = None
    jev_call_id: str | None = None
    jev_probability: float | None = None
    dedup_similarity: float | None = None
    openrouter_request_id: str | None = None
    openrouter_model: str | None = None
    openrouter_usage: dict[str, Any] | None = None
    openrouter_latency_ms: float | None = None
    ledger_seq: int | None = None
    depot_v21_ir: dict[str, Any] | None = None


def is_depot_distill_available() -> bool:
    """Return True when ``smartscript_depot`` v2.1 distillation APIs are importable."""
    return _HAS_SMARTSCRIPT_DEPOT_DISTILL


def _extract_node_deps_and_order(
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[Any] | None = None,
) -> tuple[list[str], dict[str, list[str]], dict[str, Mapping[str, Any]]]:
    deps_map: dict[str, set[str]] = {}
    node_by_id: dict[str, Mapping[str, Any]] = {}
    for node in nodes:
        if not isinstance(node, Mapping):
            continue
        nid = str(node.get("id", "")).strip()
        if not nid:
            continue
        node_by_id[nid] = node
        deps_map.setdefault(nid, set())
        for dep_key in ("depends_on", "deps", "after"):
            raw_deps = node.get(dep_key)
            if isinstance(raw_deps, list):
                for d in raw_deps:
                    if isinstance(d, str) and d.strip():
                        deps_map[nid].add(d.strip())
            elif isinstance(raw_deps, str) and raw_deps.strip():
                deps_map[nid].add(raw_deps.strip())

    if edges:
        for edge in edges:
            src: str | None = None
            dst: str | None = None
            if isinstance(edge, Mapping):
                s = edge.get("from") or edge.get("src") or edge.get("source")
                t = edge.get("to") or edge.get("dst") or edge.get("target")
                src = s.strip() if isinstance(s, str) and s.strip() else None
                dst = t.strip() if isinstance(t, str) and t.strip() else None
            elif isinstance(edge, (list, tuple)) and len(edge) == 2:
                if isinstance(edge[0], str) and edge[0].strip():
                    src = edge[0].strip()
                if isinstance(edge[1], str) and edge[1].strip():
                    dst = edge[1].strip()
            if src and dst:
                deps_map.setdefault(dst, set()).add(src)
                deps_map.setdefault(src, set())

    ordered = list(graphlib.TopologicalSorter(deps_map).static_order())
    sorted_deps = {nid: sorted(deps_map.get(nid, set())) for nid in ordered}
    return ordered, sorted_deps, node_by_id


def build_v21_expr(
    nodes: Sequence[Mapping[str, Any]],
    *,
    edges: Sequence[Any] | None = None,
) -> dict[str, Any]:
    """Build a ``smartscript.v2.1`` algebraic ``expr`` dict compatible with ``compile_expr``."""
    ordered, _, _ = _extract_node_deps_and_order(nodes, edges=edges)
    invoke_steps = [
        {
            "op": "invoke",
            "kind": "local",
            "target": nid,
            "effect_row": "read_only",
        }
        for nid in ordered
    ]
    return {
        "op": "pipe",
        "steps": [
            {"op": "fence", "variant": "airlock", "label": "distilled_pack"},
            *invoke_steps,
            {"op": "store", "store_op": "receipt", "key": "receipt"},
        ],
    }


def pack_to_depot_v21_ir(pack: Mapping[str, Any]) -> dict[str, Any]:
    """Convert a validated ``smartscript.v2`` pack into a ``smartscript.v2.1`` IR manifest."""
    raw_nodes = pack.get("nodes")
    nodes = raw_nodes if isinstance(raw_nodes, list) else []
    raw_edges = pack.get("edges")
    edges = raw_edges if isinstance(raw_edges, list) else None

    ordered, sorted_deps, node_by_id = _extract_node_deps_and_order(nodes, edges=edges)
    expr = build_v21_expr(nodes, edges=edges)

    steps: list[dict[str, Any]] = []
    for nid in ordered:
        node = node_by_id.get(nid, {})
        kind = str(node.get("kind") or "local")
        ref = str(node.get("ref") or node.get("command") or node.get("cmd") or nid)
        params = dict(node.get("params")) if isinstance(node.get("params"), Mapping) else {}
        if "args" in node and "args" not in params:
            params["args"] = node["args"]
        steps.append(
            {
                "id": nid,
                "kind": kind,
                "ref": ref,
                "params": params,
                "depends_on": sorted_deps.get(nid, []),
                "on_error": str(node.get("on_error") or "fail"),
            }
        )

    pack_id = str(pack.get("id") or "distilled-pack")
    ir: dict[str, Any] = {
        "schema_version": SMARTSCRIPT_V21_SCHEMA_VERSION,
        "id": pack_id,
        "name": str(pack.get("name") or pack_id),
        "version": str(pack.get("version") or "0.1.0"),
        "description": str(pack.get("description") or ""),
        "expr": expr,
        "steps": steps,
        "effect_row": str(pack.get("effect_row") or "read_only"),
        "maturity": str(pack.get("maturity") or "ephemeral"),
        "metadata": dict(pack.get("metadata")) if isinstance(pack.get("metadata"), Mapping) else {},
    }
    digest_payload = json.dumps(ir, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ir["sha256_digest"] = hashlib.sha256(digest_payload).hexdigest()
    return ir


def compile_pack_with_factory(
    pack: Mapping[str, Any],
    *,
    name: str | None = None,
) -> Any:
    """Compile a pack into a ``SmartScriptFactory`` script using ``smartscript_depot``."""
    if not _HAS_SMARTSCRIPT_DEPOT_DISTILL or _depot_compile_expr is None or _DepotSmartScriptFactory is None:
        raise RuntimeError("smartscript_depot is not installed")
    ir = (
        dict(pack)
        if pack.get("schema_version") == SMARTSCRIPT_V21_SCHEMA_VERSION and "expr" in pack
        else pack_to_depot_v21_ir(pack)
    )
    graph = _depot_compile_expr(ir["expr"])
    script_name = name or str(ir.get("name") or ir.get("id") or "distilled-pack")
    return _DepotSmartScriptFactory.compose(
        script_name,
        graph,
        version=str(ir.get("version", "0.1.0")),
    )


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _iso_utc(dt: datetime) -> str:
    return _utc_now(dt).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _utc_now(dt)


def _sanitize_pack_id(raw: str) -> str:
    cleaned = _SAFE_PACK_ID_RE.sub("-", str(raw).strip()).strip("-._")
    return cleaned or "distilled-pack"


def _resolve_openrouter_api_key() -> str | None:
    env_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if env_key:
        return env_key
    key_file = Path.home() / ".config" / "fractalpus" / "openrouter.key"
    if key_file.is_file():
        try:
            text = key_file.read_text(encoding="utf-8").strip()
            if text:
                return text
        except OSError:
            pass
    try:
        keys_mod = importlib.import_module("fractalpus.keys_setup")
        for attr in ("load_openrouter_key", "get_openrouter_api_key", "resolve_openrouter_key"):
            fn = getattr(keys_mod, attr, None)
            if callable(fn):
                val = fn()
                if isinstance(val, str) and val.strip():
                    return val.strip()
    except Exception:
        pass
    return None


def _pack_text_signature(pack: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in ("id", "name", "description", "intent", "summary"):
        val = pack.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    for list_key in ("nodes", "steps"):
        items = pack.get(list_key)
        if isinstance(items, Sequence) and not isinstance(items, (str, bytes)):
            for item in items:
                if isinstance(item, Mapping):
                    for k in ("id", "kind", "label", "description", "command", "cmd", "action", "tool"):
                        v = item.get(k)
                        if isinstance(v, str) and v.strip():
                            parts.append(v.strip())
                        elif isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
                            parts.append(" ".join(str(x) for x in v if x is not None))
                elif isinstance(item, str) and item.strip():
                    parts.append(item.strip())
    return " ".join(parts).lower()


def _char_trigrams(text: str) -> set[str]:
    compact = re.sub(r"\s+", " ", text.strip().lower())
    if not compact:
        return set()
    if len(compact) < 3:
        return {compact}
    return {compact[i : i + 3] for i in range(len(compact) - 2)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def _hybrid_similarity(text_a: str, text_b: str) -> float:
    norm_a = re.sub(r"\s+", " ", text_a.strip().lower())
    norm_b = re.sub(r"\s+", " ", text_b.strip().lower())
    if not norm_a or not norm_b:
        return 0.0
    if norm_a == norm_b:
        return 1.0
    tok_a = set(_TOKEN_RE.findall(norm_a))
    tok_b = set(_TOKEN_RE.findall(norm_b))
    tok_sim = _jaccard(tok_a, tok_b)
    tri_sim = _jaccard(_char_trigrams(norm_a), _char_trigrams(norm_b))
    return round(0.55 * tok_sim + 0.45 * tri_sim, 4)


def _extract_jev_probability(raw_result: Any) -> tuple[str | None, float]:
    call_id: str | None = None
    prob: float | None = None

    def _from_mapping(m: Mapping[str, Any]) -> None:
        nonlocal call_id, prob
        if call_id is None:
            for k in ("call_id", "jev_call_id", "id", "request_id"):
                v = m.get(k)
                if isinstance(v, str) and v.strip():
                    call_id = v.strip()
                    break
        if prob is None:
            for k in ("noul", "probability", "p", "confidence", "score", "worth_distilling"):
                v = m.get(k)
                if isinstance(v, bool):
                    continue
                if isinstance(v, (int, float)):
                    prob = float(v)
                    break
                if isinstance(v, Mapping):
                    for sub in ("noul", "probability", "p", "confidence", "score", "value", "yes"):
                        sv = v.get(sub)
                        if not isinstance(sv, bool) and isinstance(sv, (int, float)):
                            prob = float(sv)
                            break
                    if prob is not None:
                        break
            answers = m.get("answers")
            if prob is None and isinstance(answers, Mapping):
                wd = answers.get("worth_distilling")
                if isinstance(wd, Mapping):
                    _from_mapping(wd)
                elif not isinstance(wd, bool) and isinstance(wd, (int, float)):
                    prob = float(wd)
                else:
                    for val in answers.values():
                        if isinstance(val, Mapping):
                            _from_mapping(val)
                            if prob is not None:
                                break
            elif prob is None and isinstance(answers, Sequence) and not isinstance(answers, (str, bytes)):
                for item in answers:
                    if isinstance(item, Mapping):
                        _from_mapping(item)
                        if prob is not None:
                            break
        answer = m.get("answer")
        if isinstance(answer, Mapping):
            _from_mapping(answer)
        elif prob is None and not isinstance(answer, bool) and isinstance(answer, (int, float)):
            prob = float(answer)

    if isinstance(raw_result, Mapping):
        _from_mapping(raw_result)
    else:
        call_id = getattr(raw_result, "call_id", None)
        conf = getattr(raw_result, "confidence", None)
        if not isinstance(conf, bool) and isinstance(conf, (int, float)):
            prob = float(conf)
        ans = getattr(raw_result, "answer", None)
        if prob is None and isinstance(ans, Mapping):
            _from_mapping(ans)
        elif prob is None and not isinstance(ans, bool) and isinstance(ans, (int, float)):
            prob = float(ans)
        raw_dec = getattr(raw_result, "raw_decision", None)
        if isinstance(raw_dec, Mapping):
            _from_mapping(raw_dec)

    if prob is None:
        return call_id, 0.0
    return call_id, max(0.0, min(1.0, float(prob)))


def _scan_command_text(text: str, label: str) -> list[str]:
    issues: list[str] = []
    for code, pat in _FORBIDDEN_PATH_PATTERNS:
        if pat.search(text):
            issues.append(f"{label}:{code}")
    for code, pat in _DESTRUCTIVE_OR_INJECTION_PATTERNS:
        if pat.search(text):
            issues.append(f"{label}:{code}")
    return issues


def _scan_python_ast(script: str, label: str) -> list[str]:
    issues: list[str] = []
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return issues
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _DANGEROUS_AST_CALLS:
                issues.append(f"{label}:ast_forbidden_call:{node.func.id}")
            elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
                pair = (node.func.value.id, node.func.attr)
                if pair in _DANGEROUS_AST_ATTR_CALLS:
                    issues.append(f"{label}:ast_forbidden_call:{pair[0]}.{pair[1]}")
    return issues


class CerebellumDistiller:
    """Distills recurring execution motifs into verified ``smartscript.v2`` packs."""

    def __init__(
        self,
        *,
        ledger: EvolutionLedger | None = None,
        miner: MotifMiner | None = None,
        store_dir: str | Path = Path(".ops/cerebellum/packs"),
        existing_packs: Mapping[str, Mapping[str, Any]] | None = None,
        jev_transport: Callable[..., dict[str, Any]] | None = None,
        openrouter_transport: Callable[..., dict[str, Any]] | None = None,
        openrouter_model: str = DEFAULT_OPENROUTER_MODEL,
        dedup_threshold: float = DEDUP_SIMILARITY_THRESHOLD,
        ephemeral_ttl_days: int = EPHEMERAL_TTL_DAYS,
        promote_after_uses: int = PROMOTE_AFTER_USES,
    ) -> None:
        self.ledger = ledger if ledger is not None else EvolutionLedger()
        self.miner = miner if miner is not None else MotifMiner()
        self.store_dir = Path(store_dir)
        self.existing_packs = existing_packs
        self.jev_transport = jev_transport
        self.openrouter_transport = openrouter_transport
        self.openrouter_model = openrouter_model
        self.dedup_threshold = float(dedup_threshold)
        self.ephemeral_ttl_days = int(ephemeral_ttl_days)
        self.promote_after_uses = int(promote_after_uses)

    def _load_candidate_existing_packs(self) -> dict[str, Mapping[str, Any]]:
        if self.existing_packs is not None:
            return dict(self.existing_packs)
        packs: dict[str, Mapping[str, Any]] = {}
        try:
            discovered = discover_declarative_packs()
            for pid in discovered:
                try:
                    packs[pid] = load_declarative_pack(pid)
                except Exception:
                    continue
        except Exception:
            pass
        if self.store_dir.is_dir():
            for path in sorted(self.store_dir.glob("*.smartscript.json")):
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, Mapping):
                        pid = str(data.get("id") or path.name.removesuffix(".smartscript.json"))
                        packs[pid] = data
                except (OSError, ValueError):
                    continue
        return packs

    def _find_best_dedup_match(
        self, motif: MotifCandidate
    ) -> tuple[str | None, float]:
        query = " ".join(motif.sample_steps)
        best_id: str | None = None
        best_sim = 0.0
        for pid, pack in self._load_candidate_existing_packs().items():
            sig = _pack_text_signature(pack)
            sim = _hybrid_similarity(query, sig)
            if sim > best_sim:
                best_sim = sim
                best_id = pid
        return best_id, best_sim

    def _run_jev_gate(self, motif: MotifCandidate) -> tuple[str | None, float]:
        questions = [
            {
                "id": "worth_distilling",
                "type": "noul",
                "instructions": (
                    "Is this recurring execution motif worth distilling into a reusable "
                    "deterministic smartscript.v2 workflow pack?"
                ),
            }
        ]
        if self.jev_transport is not None:
            raw = self.jev_transport(
                state=motif.fenced_trace,
                questions=questions,
                motif=motif,
            )
        else:
            raw = ask_s1_pack(
                motif.fenced_trace,
                questions,
                caller_scope="fractalpus.cerebellum.distiller",
            )
        return _extract_jev_probability(raw)

    def _build_synthesis_messages(
        self,
        motif: MotifCandidate,
        *,
        mode: str,
        target_pack_id: str | None,
    ) -> list[dict[str, str]]:
        system_prompt = (
            "You are the Fractalpus Cerebellum Distiller. Synthesize a single JSON "
            "smartscript.v2 workflow pack. Required top-level keys: schema_version "
            f'("{PLAN_SCHEMA_VERSION}"), id, version, description, nodes (list of objects '
            "with unique id, kind, and command/args/depends_on as needed), and edges "
            "(optional list of {from, to} or [from, to]). "
            "Never include secrets, forbidden paths (.env, .ssh, id_rsa, credentials.json, "
            ".aws, .netrc), shell injection (eval, exec, curl|sh), or destructive commands. "
            "Return JSON only."
        )
        user_payload: dict[str, Any] = {
            "mode": mode,
            "motif_id": motif.motif_id,
            "occurrences": motif.occurrences,
            "failure_rate": motif.failure_rate,
            "avg_latency_ms": motif.avg_latency_ms,
            "target_pack_id": target_pack_id,
            "fenced_trace": motif.fenced_trace,
        }
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, sort_keys=True)},
        ]

    def _call_openrouter(
        self,
        messages: list[dict[str, str]],
    ) -> tuple[dict[str, Any], str | None, str | None, dict[str, Any] | None, float]:
        payload: dict[str, Any] = {
            "model": self.openrouter_model,
            "provider": {"sort": "price"},
            "response_format": {"type": "json_object"},
            "messages": messages,
        }
        # Deliberately zero max_tokens key in payload.
        t0 = time.perf_counter()
        if self.openrouter_transport is not None:
            raw_resp = self.openrouter_transport(payload)
        else:
            api_key = _resolve_openrouter_api_key()
            if not api_key:
                raise RuntimeError("OPENROUTER_API_KEY not found in env or ~/.config/fractalpus/openrouter.key")
            body = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(
                OPENROUTER_CHAT_COMPLETIONS_URL,
                data=body,
                method="POST",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
            )
            with urllib.request.urlopen(req, timeout=60) as resp:
                raw_resp = json.loads(resp.read().decode("utf-8"))
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        if not isinstance(raw_resp, Mapping):
            raise ValueError("OpenRouter transport returned non-mapping response")

        req_id = raw_resp.get("id") or raw_resp.get("request_id")
        model = raw_resp.get("model") or self.openrouter_model
        usage = raw_resp.get("usage")
        usage_dict = dict(usage) if isinstance(usage, Mapping) else None

        pack_obj: Any = None
        if isinstance(raw_resp.get("pack"), Mapping):
            pack_obj = raw_resp["pack"]
        elif "schema_version" in raw_resp and "nodes" in raw_resp:
            pack_obj = raw_resp
        else:
            choices = raw_resp.get("choices")
            if isinstance(choices, Sequence) and choices:
                first = choices[0]
                if isinstance(first, Mapping):
                    msg = first.get("message")
                    content = msg.get("content") if isinstance(msg, Mapping) else first.get("text")
                    if isinstance(content, Mapping):
                        pack_obj = content
                    elif isinstance(content, str):
                        cleaned = _CODE_FENCE_RE.sub("", content.strip())
                        pack_obj = json.loads(cleaned)

        if not isinstance(pack_obj, Mapping):
            raise ValueError("Could not parse synthesized smartscript.v2 JSON object from OpenRouter response")

        return dict(pack_obj), (str(req_id) if req_id is not None else None), (str(model) if model is not None else None), usage_dict, latency_ms

    def validate_synthesized_pack(self, pack: Mapping[str, Any]) -> tuple[bool, list[str]]:
        """Validate schema v2 structure, DAG acyclicity, airlock/injection, and AST/command safety."""
        errors: list[str] = []
        if not isinstance(pack, Mapping):
            return False, ["pack must be a mapping"]

        # 1. Schema v2 check
        schema_version = pack.get("schema_version")
        if schema_version != PLAN_SCHEMA_VERSION:
            errors.append(f"invalid schema_version: expected {PLAN_SCHEMA_VERSION!r}, got {schema_version!r}")

        pack_id = pack.get("id")
        if not isinstance(pack_id, str) or not pack_id.strip():
            errors.append("pack id must be a non-empty string")

        nodes = pack.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            errors.append("pack nodes must be a non-empty list")
            nodes = []

        node_ids: set[str] = set()
        deps: dict[str, set[str]] = {}
        for idx, node in enumerate(nodes):
            if not isinstance(node, Mapping):
                errors.append(f"node[{idx}] must be a mapping")
                continue
            nid = node.get("id")
            if not isinstance(nid, str) or not nid.strip():
                errors.append(f"node[{idx}] id must be a non-empty string")
                continue
            if nid in node_ids:
                errors.append(f"duplicate node id: {nid!r}")
                continue
            node_ids.add(nid)
            deps.setdefault(nid, set())

            for dep_key in ("depends_on", "deps", "after"):
                raw_deps = node.get(dep_key)
                if isinstance(raw_deps, list):
                    for d in raw_deps:
                        if isinstance(d, str) and d.strip():
                            deps[nid].add(d.strip())
                elif isinstance(raw_deps, str) and raw_deps.strip():
                    deps[nid].add(raw_deps.strip())

        edges = pack.get("edges")
        if edges is not None:
            if not isinstance(edges, list):
                errors.append("pack edges must be a list when provided")
            else:
                for idx, edge in enumerate(edges):
                    src: str | None = None
                    dst: str | None = None
                    if isinstance(edge, Mapping):
                        s = edge.get("from") or edge.get("src") or edge.get("source")
                        t = edge.get("to") or edge.get("dst") or edge.get("target")
                        src = str(s).strip() if isinstance(s, str) and s.strip() else None
                        dst = str(t).strip() if isinstance(t, str) and t.strip() else None
                    elif isinstance(edge, (list, tuple)) and len(edge) == 2:
                        if isinstance(edge[0], str) and edge[0].strip():
                            src = edge[0].strip()
                        if isinstance(edge[1], str) and edge[1].strip():
                            dst = edge[1].strip()
                    if not src or not dst:
                        errors.append(f"edge[{idx}] is invalid")
                        continue
                    deps.setdefault(dst, set()).add(src)
                    deps.setdefault(src, set())

        # 2. DAG acyclicity check via graphlib.TopologicalSorter
        if deps:
            sorter: graphlib.TopologicalSorter[str] = graphlib.TopologicalSorter(deps)
            try:
                list(sorter.static_order())
            except graphlib.CycleError as exc:
                errors.append(f"dag_cycle_detected: {exc}")

        # 3. Airlock + prompt injection check on serialized pack
        serialized = json.dumps(pack, sort_keys=True)
        try:
            check_airlock(serialized)
        except AirlockViolationError as exc:
            errors.append(f"airlock_violation: {exc}")
        inj_hits = detect_prompt_injection(serialized)
        if inj_hits:
            errors.append(f"prompt_injection_detected: {','.join(str(h) for h in inj_hits)}")

        # 4. AST / command safety check across nodes
        for idx, node in enumerate(nodes):
            if not isinstance(node, Mapping):
                continue
            label = f"node[{node.get('id', idx)}]"
            for cmd_key in ("command", "cmd", "shell", "script", "code"):
                val = node.get(cmd_key)
                if isinstance(val, str) and val.strip():
                    errors.extend(_scan_command_text(val, f"{label}.{cmd_key}"))
                    if cmd_key in ("script", "code"):
                        errors.extend(_scan_python_ast(val, f"{label}.{cmd_key}"))
                elif isinstance(val, Sequence) and not isinstance(val, (str, bytes)):
                    joined = " ".join(str(x) for x in val if x is not None)
                    errors.extend(_scan_command_text(joined, f"{label}.{cmd_key}"))
            args_val = node.get("args")
            if isinstance(args_val, Sequence) and not isinstance(args_val, (str, bytes)):
                joined_args = " ".join(str(x) for x in args_val if x is not None)
                errors.extend(_scan_command_text(joined_args, f"{label}.args"))
            elif isinstance(args_val, Mapping):
                joined_args = json.dumps(args_val, sort_keys=True)
                errors.extend(_scan_command_text(joined_args, f"{label}.args"))

        return (len(errors) == 0), errors

    def _pack_file_path(self, pack_id: str) -> Path:
        return self.store_dir / f"{_sanitize_pack_id(pack_id)}.smartscript.json"

    def distill(self, motif: MotifCandidate) -> DistillationReceipt:
        """Run the full Gear 0 -> Gear 1 -> Gear 2 -> Gear 0 distillation pipeline for one motif."""
        # Gear 0 (S0 Gate): reject unclean / injected motifs immediately
        if not motif.airlock_clean or motif.injection_detected:
            entry = self.ledger.record(
                "security_denied",
                motif.motif_id,
                "0.0.0",
                {
                    "motif_id": motif.motif_id,
                    "reason": SECURITY_PROMOTION_DENIED,
                    "airlock_clean": motif.airlock_clean,
                    "injection_detected": motif.injection_detected,
                },
            )
            return DistillationReceipt(
                status="denied",
                pack_id=motif.motif_id,
                version="0.0.0",
                reason=SECURITY_PROMOTION_DENIED,
                motif_id=motif.motif_id,
                ledger_seq=entry.seq,
            )

        # Gear 1 (Hosted jev-1.16.0 S1 Gate)
        try:
            jev_call_id, jev_prob = self._run_jev_gate(motif)
        except Exception as exc:
            return DistillationReceipt(
                status="error",
                pack_id=motif.motif_id,
                version="0.0.0",
                reason=f"jev_gate_error: {exc}",
                motif_id=motif.motif_id,
            )

        if jev_prob < 0.5:
            return DistillationReceipt(
                status="skipped",
                pack_id=motif.motif_id,
                version="0.0.0",
                reason="below_jev_worth_distilling_threshold",
                motif_id=motif.motif_id,
                jev_call_id=jev_call_id,
                jev_probability=jev_prob,
            )

        # Semantic deduplication against existing packs
        best_pack_id, best_similarity = self._find_best_dedup_match(motif)
        mode = (
            "parameterize_existing"
            if (best_pack_id is not None and best_similarity >= self.dedup_threshold)
            else "distill_new"
        )

        # Ensure motif trace passed to S2 is fenced
        safe_motif = motif
        if not motif.fenced_trace:
            safe_motif = MotifCandidate(
                **{
                    **motif.__dict__,
                    "fenced_trace": fence_untrusted_content(
                        "\n".join(motif.sample_steps), label="motif_trace"
                    ),
                }
            )

        # Gear 2 (OpenRouter S2 Synthesis)
        try:
            messages = self._build_synthesis_messages(
                safe_motif,
                mode=mode,
                target_pack_id=best_pack_id if mode == "parameterize_existing" else None,
            )
            pack_payload, or_req_id, or_model, or_usage, or_latency_ms = self._call_openrouter(
                messages
            )
        except Exception as exc:
            return DistillationReceipt(
                status="error",
                pack_id=motif.motif_id,
                version="0.0.0",
                reason=f"openrouter_synthesis_error: {exc}",
                motif_id=motif.motif_id,
                jev_call_id=jev_call_id,
                jev_probability=jev_prob,
                dedup_similarity=best_similarity,
            )

        # Gear 0 (S0 Verification)
        ok, validation_errors = self.validate_synthesized_pack(pack_payload)
        pack_id = _sanitize_pack_id(
            str(
                (best_pack_id if mode == "parameterize_existing" and best_pack_id else None)
                or pack_payload.get("id")
                or motif.motif_id
            )
        )
        version = str(pack_payload.get("version") or "0.1.0")

        if not ok:
            entry = self.ledger.record(
                "security_denied",
                pack_id,
                version,
                {
                    "motif_id": motif.motif_id,
                    "reason": SECURITY_PROMOTION_DENIED,
                    "validation_errors": validation_errors,
                },
            )
            return DistillationReceipt(
                status="denied",
                pack_id=pack_id,
                version=version,
                reason=SECURITY_PROMOTION_DENIED,
                motif_id=motif.motif_id,
                jev_call_id=jev_call_id,
                jev_probability=jev_prob,
                dedup_similarity=best_similarity,
                openrouter_request_id=or_req_id,
                openrouter_model=or_model,
                openrouter_usage=or_usage,
                openrouter_latency_ms=or_latency_ms,
                ledger_seq=entry.seq,
            )

        # Ephemeral Registration
        expires_at = _iso_utc(_utc_now() + timedelta(days=self.ephemeral_ttl_days))
        saved_pack = dict(pack_payload)
        saved_pack["id"] = pack_id
        saved_pack["version"] = version
        saved_pack["lifecycle"] = {
            "tier": "ephemeral",
            "expires_at": expires_at,
            "usage_count": 0,
            "promote_after_uses": self.promote_after_uses,
        }
        v21_ir = pack_to_depot_v21_ir(saved_pack)
        saved_pack["expr"] = v21_ir["expr"]
        saved_pack["steps"] = v21_ir["steps"]

        self.store_dir.mkdir(parents=True, exist_ok=True)
        pack_path = self._pack_file_path(pack_id)
        pack_path.write_text(json.dumps(saved_pack, indent=2, sort_keys=True), encoding="utf-8")

        event_type = "parameterized" if mode == "parameterize_existing" else "distilled"
        entry = self.ledger.record(
            event_type,
            pack_id,
            version,
            {
                "motif_id": motif.motif_id,
                "tier": "ephemeral",
                "expires_at": expires_at,
                "jev_call_id": jev_call_id,
                "jev_probability": jev_prob,
                "dedup_similarity": best_similarity,
                "openrouter_request_id": or_req_id,
                "openrouter_model": or_model,
                "pack_path": str(pack_path),
            },
        )
        return DistillationReceipt(
            status=event_type,
            pack_id=pack_id,
            version=version,
            motif_id=motif.motif_id,
            tier="ephemeral",
            expires_at=expires_at,
            pack_path=str(pack_path),
            pack_payload=saved_pack,
            jev_call_id=jev_call_id,
            jev_probability=jev_prob,
            dedup_similarity=best_similarity,
            openrouter_request_id=or_req_id,
            openrouter_model=or_model,
            openrouter_usage=or_usage,
            openrouter_latency_ms=or_latency_ms,
            ledger_seq=entry.seq,
            depot_v21_ir=v21_ir,
        )

    def record_usage(self, pack_id: str) -> dict[str, Any]:
        """Increment usage count for a stored pack and promote ephemeral -> active when threshold is met."""
        path = self._pack_file_path(pack_id)
        if not path.is_file():
            raise FileNotFoundError(f"Pack not found in cerebellum store: {path}")
        pack = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(pack, dict):
            raise ValueError(f"Stored pack is not a JSON object: {path}")

        lifecycle = pack.get("lifecycle")
        if not isinstance(lifecycle, dict):
            lifecycle = {
                "tier": "ephemeral",
                "usage_count": 0,
                "promote_after_uses": self.promote_after_uses,
            }
            pack["lifecycle"] = lifecycle

        usage_count = int(lifecycle.get("usage_count", 0)) + 1
        lifecycle["usage_count"] = usage_count
        promote_after = int(lifecycle.get("promote_after_uses", self.promote_after_uses))
        promoted = False

        if lifecycle.get("tier") == "ephemeral" and usage_count >= promote_after:
            lifecycle["tier"] = "active"
            lifecycle.pop("expires_at", None)
            promoted = True

        path.write_text(json.dumps(pack, indent=2, sort_keys=True), encoding="utf-8")

        if promoted:
            self.ledger.record(
                "promoted",
                str(pack.get("id", pack_id)),
                str(pack.get("version", "0.1.0")),
                {
                    "tier": "active",
                    "usage_count": usage_count,
                    "promote_after_uses": promote_after,
                    "pack_path": str(path),
                },
            )

        return {
            "pack_id": str(pack.get("id", pack_id)),
            "tier": str(lifecycle.get("tier")),
            "usage_count": usage_count,
            "promoted": promoted,
            "expires_at": lifecycle.get("expires_at"),
        }

    def prune_expired(self, *, now_utc: datetime | None = None) -> list[str]:
        """Remove expired ephemeral packs from ``store_dir`` and record ``pruned`` in ledger."""
        if not self.store_dir.is_dir():
            return []
        now = _utc_now(now_utc)
        pruned: list[str] = []
        for path in sorted(self.store_dir.glob("*.smartscript.json")):
            try:
                pack = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(pack, Mapping):
                continue
            lifecycle = pack.get("lifecycle")
            if not isinstance(lifecycle, Mapping):
                continue
            if lifecycle.get("tier") != "ephemeral":
                continue
            expires_at = _parse_iso_utc(str(lifecycle.get("expires_at", "")))
            if expires_at is None or expires_at > now:
                continue
            pack_id = str(pack.get("id") or path.name.removesuffix(".smartscript.json"))
            version = str(pack.get("version") or "0.1.0")
            try:
                path.unlink()
            except OSError:
                continue
            self.ledger.record(
                "pruned",
                pack_id,
                version,
                {
                    "reason": "ephemeral_ttl_expired",
                    "expires_at": lifecycle.get("expires_at"),
                    "pruned_at": _iso_utc(now),
                    "pack_path": str(path),
                },
            )
            pruned.append(pack_id)
        return pruned

    def distill_from_logs(
        self, log_paths: Sequence[str | Path] | None = None
    ) -> list[DistillationReceipt]:
        """Mine recurring motifs from log files and run :meth:`distill` on each."""
        miner = MotifMiner(log_paths=log_paths) if log_paths is not None else self.miner
        motifs = miner.mine()
        return [self.distill(motif) for motif in motifs]

    def emit_v21_ir(self, pack: Mapping[str, Any]) -> dict[str, Any]:
        """Convert a ``smartscript.v2`` pack into a ``smartscript.v2.1`` IR manifest."""
        return pack_to_depot_v21_ir(pack)

    def build_factory_script(
        self,
        pack: Mapping[str, Any],
        *,
        name: str | None = None,
    ) -> Any:
        """Compile a pack into a ``smartscript_depot`` ``SmartScriptFactory`` script."""
        return compile_pack_with_factory(pack, name=name)

    def distill_trace_events(
        self,
        events: Sequence[Mapping[str, Any]],
        *,
        pack_id: str,
        existing_descriptions: Sequence[str] | None = None,
        similarity_threshold: float = DEDUP_SIMILARITY_THRESHOLD,
    ) -> list[dict[str, Any]]:
        """Mine repeated motifs from trace events and compile via ``smartscript_depot``."""
        if (
            not _HAS_SMARTSCRIPT_DEPOT_DISTILL
            or _depot_mine_repeated_motifs is None
            or _depot_compile_motif_to_manifest is None
        ):
            raise RuntimeError("smartscript_depot is not installed")
        motifs = _depot_mine_repeated_motifs(events)
        results: list[dict[str, Any]] = []
        for idx, motif in enumerate(motifs):
            res = _depot_compile_motif_to_manifest(
                motif,
                pack_id=f"{_sanitize_pack_id(pack_id)}_{idx}",
                existing_descriptions=list(existing_descriptions or ()),
                similarity_threshold=similarity_threshold,
            )
            results.append(res.to_dict())
        return results
