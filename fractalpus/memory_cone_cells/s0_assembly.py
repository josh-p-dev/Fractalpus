"""Native Blood S0 cone assembly, PPR dispatch, and cone-block rendering."""

from __future__ import annotations

import json
import math
import os
import subprocess
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.memory_cells.cone_and_tablet_helpers import (
    ScarTrustTier,
    _extract_max_chars_from_config,
    _normalize_single_glob,
    _parse_positive_int,
    _trim_word_boundary,
)
from fractalpus.memory_cone_cells.cache_and_queries import _get_facade, _PprCandidate
from fractalpus.stigmergic_board.privacy import sanitize_public_text

if TYPE_CHECKING:
    from fractalpus.memory_cone_cells.cone_matching import _ConeProfile

MAX_CONE_INJECTION_CHARS: int = 8192
TIER0_CONE_MAX_CHARS: int = 600
TARGET_LATENCY_MS: float = 10.0
CONE_HEADER: str = "[Cone Memory & Pheromones]"
CAPABILITY_ID: str = "memory_cone_injector"
_CONE_INJECTION_MAX_CHARS_ENV: str = "FRACTALPUS_CONE_INJECTION_MAX_CHARS"

_NATIVE_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_NATIVE_MAX_BUDGET_CHARS: int = 8192
_WIN32_NO_WINDOW: int = (
    getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
)
_PLUGIN_ROOT: Path = Path(__file__).resolve().parent.parent.parent
_MEMORY_CONE_S0_BIN_ENV: str = "FRACTALPUS_MEMORY_CONE_S0_BIN"
_MEMORY_CONE_S0_REL_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/memory_cone_s0/target/release",
    "fractalpus-native/memory_cone_s0/target/debug",
    "fractalpus-native/target/release",
    ".ops/native",
)


def resolve_cone_injection_max_chars(
    repo_root: str | Path | None = None,
    *,
    ops_dir: str | Path | None = None,
    config: Mapping[str, Any] | None = None,
) -> int:
    """Resolve the cone injection character budget from env, config, or default."""
    env_val = _parse_positive_int(os.environ.get(_CONE_INJECTION_MAX_CHARS_ENV))
    if env_val is not None:
        return env_val

    if config is not None and isinstance(config, Mapping):
        cfg_val = _extract_max_chars_from_config(config)
        if cfg_val is not None:
            return cfg_val

    resolved_ops: Path | None = None
    if ops_dir is not None:
        resolved_ops = Path(ops_dir)
    elif repo_root is not None:
        resolved_ops = Path(repo_root) / ".ops"

    if resolved_ops is not None:
        for filename in ("fractalpus.local.json", "fractalpus.json"):
            cfg_path = resolved_ops / filename
            if not cfg_path.is_file():
                continue
            try:
                raw_cfg = json.loads(cfg_path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(raw_cfg, Mapping):
                cfg_val = _extract_max_chars_from_config(raw_cfg)
                if cfg_val is not None:
                    return cfg_val

    return MAX_CONE_INJECTION_CHARS


def _memory_cone_s0_filenames() -> tuple[str, ...]:
    if os.name == "nt":
        return ("memory_cone_s0.exe", "memory_cone_s0")
    return ("memory_cone_s0", "memory_cone_s0.exe")


def resolve_memory_cone_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the Pure-Blood S0 ``memory_cone_s0`` binary, or return ``None``."""
    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return None

    env_override = os.environ.get(_MEMORY_CONE_S0_BIN_ENV)
    if env_override is not None and env_override.strip():
        candidate = Path(env_override.strip()).expanduser()
        if candidate.is_file():
            try:
                return candidate.resolve()
            except OSError:
                return candidate
        return None

    facade = _get_facade()
    plugin_root = getattr(facade, "_PLUGIN_ROOT", _PLUGIN_ROOT)
    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    if plugin_root not in roots:
        roots.append(plugin_root)

    for root in roots:
        for rel_dir in _MEMORY_CONE_S0_REL_CANDIDATES:
            for filename in _memory_cone_s0_filenames():
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    return None


def _assemble_cone_block_python(
    header: str,
    globs: list[str],
    items: list[str],
    max_chars: int,
    fallback_reason: str,
) -> dict[str, Any]:
    lines: list[str] = [header]
    if globs:
        lines.append(f"globs: {', '.join(globs)}")
    for item in items:
        lines.append(f"- {item}")
    raw_block = "\n".join(lines)
    if max_chars <= 0:
        block = ""
        truncated = bool(raw_block)
    elif len(raw_block) > max_chars:
        block = raw_block[:max_chars]
        truncated = True
    else:
        block = raw_block
        truncated = False
    return {
        "ok": True,
        "engine": "python_fallback",
        "native_used": False,
        "globs": list(globs),
        "block": block,
        "truncated": truncated,
        "char_count": len(block),
        "fallback_reason": fallback_reason,
    }


def assemble_cone_block_s0(
    header: str,
    globs: Sequence[str],
    items: Sequence[str],
    *,
    max_chars: int = MAX_CONE_INJECTION_CHARS,
    repo_root: str | Path | None = None,
    timeout_s: float = 1.0,
) -> dict[str, Any]:
    """Assemble a cone block via Pure-Blood S0 ``memory_cone_s0``, falling back to Python."""
    header_str = str(header)
    budget = max(0, int(max_chars))
    seen_globs: set[str] = set()
    glob_list: list[str] = []
    for raw_g in globs:
        norm_g = _normalize_single_glob(str(raw_g))
        if norm_g is not None and norm_g not in seen_globs:
            seen_globs.add(norm_g)
            glob_list.append(norm_g)
    item_list = [str(i).strip() for i in items if str(i).strip()]

    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_blood_disabled"
        )

    facade = _get_facade()
    resolver = getattr(facade, "resolve_memory_cone_s0_binary", resolve_memory_cone_s0_binary)
    bin_path = resolver(repo_root=repo_root)
    if bin_path is None:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "memory_cone_s0_not_found"
        )

    cmd = [
        str(bin_path),
        "assemble-cone",
        header_str,
        str(budget),
        ",".join(glob_list),
        "|".join(item_list),
    ]
    sp = getattr(facade, "subprocess", subprocess)
    try:
        proc = sp.run(
            cmd,
            capture_output=True,
            text=True,
            shell=False,
            check=False,
            timeout=timeout_s,
            creationflags=_WIN32_NO_WINDOW,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed fallback to Python
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_error:{type(exc).__name__}:{exc}",
        )

    if proc.returncode != 0:
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_exit:{proc.returncode}",
        )

    stdout = (proc.stdout or "").strip()
    if not stdout:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_empty_stdout"
        )

    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError as exc:
        return _assemble_cone_block_python(
            header_str,
            glob_list,
            item_list,
            budget,
            f"native_invalid_json:{exc.msg}",
        )

    if not isinstance(parsed, dict) or "block" not in parsed:
        return _assemble_cone_block_python(
            header_str, glob_list, item_list, budget, "native_invalid_payload"
        )

    block = str(parsed.get("block", ""))
    out_globs = (
        [str(g) for g in parsed["globs"]]
        if isinstance(parsed.get("globs"), list)
        else list(glob_list)
    )
    truncated = bool(parsed.get("truncated", False))
    char_count = (
        int(parsed["char_count"])
        if isinstance(parsed.get("char_count"), int) and not isinstance(parsed.get("char_count"), bool)
        else len(block)
    )
    return {
        "ok": True,
        "engine": "blood_s0",
        "native_used": True,
        "globs": out_globs,
        "block": block,
        "truncated": truncated,
        "char_count": char_count,
    }


def _try_native_memory_ppr(
    root: Path,
    ops_dir: Path,
    profile: _ConeProfile,
    *,
    as_of: str | float | None,
    as_of_given: bool,
    eval_ts: float,
    hops: int,
    recall_k: int,
    max_chars: int,
    timeout_s: float,
    record_ledger: bool,
    ledger_path: Path,
    native_dispatcher: Any = None,
) -> tuple[list[_PprCandidate] | None, bool, str, str | None, str | None]:
    """Query verified ``fractalpus-native memory query`` with fail-closed fallback."""
    if os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower() in _NATIVE_OPT_OUT_TRUTHY:
        return None, False, "python_fallback", "env_opt_out", None

    try:
        from fractalpus.native_cutover.circuit_breaker import CircuitState
        from fractalpus.native_cutover.dispatcher import (
            NativeHotPathDispatcher,
            emit_native_dispatch_ledger,
        )
        from fractalpus.native_cutover.manifest import UNIFIED_BINARY_TARGET
        from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
    except Exception:  # noqa: BLE001 - fail-closed fallback to Python
        return None, False, "python_fallback", "native_dispatcher_unavailable", None

    t0 = time.perf_counter()
    dispatcher = native_dispatcher or NativeHotPathDispatcher(root, timeout_s=timeout_s)
    sha = ""

    def _fallback(
        reason: str,
        *,
        trip: bool = False,
        record_failure: bool = False,
        sha_hex: str = "",
    ) -> tuple[None, bool, str, str, str | None]:
        elapsed = (time.perf_counter() - t0) * 1000.0
        try:
            if trip:
                dispatcher.breaker.trip_open("memory", reason)
            elif record_failure:
                dispatcher.breaker.record_failure("memory", reason)
        except Exception:  # noqa: BLE001, S110 - best-effort breaker update
            pass
        if record_ledger:
            try:
                emit_native_dispatch_ledger(
                    ledger_path,
                    domain="memory",
                    phase="cone_injector",
                    used_native=False,
                    elapsed_ms=elapsed,
                    binary_sha256=sha_hex,
                    fallback_reason=reason,
                )
            except Exception:  # noqa: BLE001, S110 - best-effort telemetry/breaker update
                pass
        return None, False, "python_fallback", reason, (sha_hex or None)

    probe_acquired = False
    probe_completed = False
    try:
        try:
            if not dispatcher.breaker.allow_native("memory"):
                st = dispatcher.breaker.get_state("memory")
                probe_completed = True
                return _fallback(f"circuit_breaker_{st.state.value.lower()}")
            probe_acquired = dispatcher.breaker.get_state("memory").state == CircuitState.HALF_OPEN
            exe, vr, _src = dispatcher.resolve_verified_unified_binary()
        except Exception as exc:  # noqa: BLE001 - fail-closed fallback on resolver error
            probe_completed = True
            return _fallback(f"resolver_error:{type(exc).__name__}", record_failure=probe_acquired)

        if exe is None or not vr.verified:
            probe_completed = True
            return _fallback(
                f"tampered:{vr.reason}" if vr.tampered else f"binary_unavailable:{vr.reason}",
                trip=bool(vr.tampered),
                record_failure=probe_acquired,
                sha_hex=vr.actual_sha256 or "",
            )
        sha = (vr.actual_sha256 or "").strip().lower()
        try:
            v_ok, v_reason, v_trip, _ = dispatcher._validate_verdict_report(
                domain="memory",
                resolved_target=UNIFIED_BINARY_TARGET,
                actual_sha256=sha,
                require_verdict=True,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed fallback on verdict error
            probe_completed = True
            return _fallback(f"verdict_check_error:{type(exc).__name__}", record_failure=probe_acquired, sha_hex=sha)
        if not v_ok:
            probe_completed = True
            return _fallback(v_reason, trip=v_trip, record_failure=probe_acquired, sha_hex=sha)

        budget_chars = max(1, min(_NATIVE_MAX_BUDGET_CHARS, int(max_chars) if max_chars > 0 else 1))
        sub_argv: list[str] = [
            "query", "--json", "--hops", str(hops), "--top-k", str(recall_k),
            "--budget-chars", str(budget_chars),
        ]
        pyramid_path = (ops_dir / "research" / "prior_art_pyramid.jsonl").resolve()
        graveyard_path = (ops_dir / "graveyard.jsonl").resolve()
        causal_path = (ops_dir / "causal_graveyard.json").resolve()
        if pyramid_path.is_file():
            sub_argv.extend(["--pyramid", str(pyramid_path)])
        if graveyard_path.is_file():
            sub_argv.extend(["--graveyard", str(graveyard_path)])
        if causal_path.is_file():
            sub_argv.extend(["--causal-graveyard", str(causal_path)])
        if profile.globs:
            sub_argv.extend(["--globs", ",".join(profile.globs)])
        if as_of_given and as_of is not None:
            sub_argv.extend(["--as-of", str(as_of)])
        sub_argv.append(profile.query_text)

        facade = _get_facade()
        sp = getattr(facade, "subprocess", subprocess)
        try:
            argv = dispatcher._build_argv_for_domain(exe, "memory", sub_argv)
            proc = sp.run(
                argv,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                cwd=str(root),
                **windows_silent_subprocess_kwargs(),
            )
        except subprocess.TimeoutExpired:
            probe_completed = True
            return _fallback("native_timeout", record_failure=True, sha_hex=sha)
        except OSError as exc:
            probe_completed = True
            return _fallback(f"native_os_error:{type(exc).__name__}", record_failure=True, sha_hex=sha)
        if proc.returncode != 0:
            probe_completed = True
            return _fallback(f"native_nonzero_exit:{proc.returncode}", record_failure=True, sha_hex=sha)

        try:
            payload = json.loads(proc.stdout.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            probe_completed = True
            return _fallback("native_invalid_json", record_failure=True, sha_hex=sha)
        if not isinstance(payload, Mapping) or payload.get("ok") is not True:
            probe_completed = True
            return _fallback("native_error_payload", record_failure=True, sha_hex=sha)
        raw_results = payload.get("results")
        if not isinstance(raw_results, list):
            probe_completed = True
            return _fallback("native_missing_results", record_failure=True, sha_hex=sha)

        candidates: list[_PprCandidate] = []
        for item in raw_results:
            if not isinstance(item, Mapping):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            rid = str(item.get("record_id") or "").strip()
            raw_score = item.get("score", 0.0)
            raw_hop = item.get("hop_distance", 1)
            if not rid or isinstance(raw_score, bool) or isinstance(raw_hop, bool) or not isinstance(raw_hop, int) or raw_hop < 0:
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            try:
                score = float(raw_score)
            except (TypeError, ValueError, OverflowError):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            if not math.isfinite(score):
                probe_completed = True
                return _fallback("native_malformed_result", record_failure=True, sha_hex=sha)
            candidates.append(_PprCandidate(record_id=rid, score=score, hop_distance=raw_hop))

        elapsed = (time.perf_counter() - t0) * 1000.0
        probe_completed = True
        try:
            dispatcher.breaker.record_success("memory")
        except Exception:  # noqa: BLE001, S110 - best-effort breaker update
            pass
        if record_ledger:
            try:
                emit_native_dispatch_ledger(
                    ledger_path,
                    domain="memory",
                    phase="cone_injector",
                    used_native=True,
                    elapsed_ms=elapsed,
                    binary_sha256=sha,
                )
            except Exception:  # noqa: BLE001, S110 - best-effort telemetry/breaker update
                pass
        return candidates, True, "native", None, sha
    finally:
        if probe_acquired and not probe_completed:
            try:
                dispatcher.breaker.record_failure("memory", "probe_aborted")
            except Exception:  # noqa: BLE001, S110 - best-effort telemetry/breaker update
                pass


def _render_cone_block(
    *,
    repel_hits: Sequence[dict[str, Any]],
    scar_hits: Sequence[dict[str, Any]],
    ppr_hits: Sequence[dict[str, Any]],
    other_ph_hits: Sequence[dict[str, Any]],
    max_chars: int,
) -> str:
    if max_chars <= 0:
        return ""
    if not (repel_hits or scar_hits or ppr_hits or other_ph_hits):
        return ""

    if max_chars < len(CONE_HEADER):
        return CONE_HEADER[:max_chars]

    candidates: list[str] = []
    for h in repel_hits:
        scope = sanitize_public_text(str(h.get("scope", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[repel:{scope}] {summary}")
    for h in scar_hits:
        rid = sanitize_public_text(str(h.get("record_id", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[scar:{rid}] {summary}")
    for h in ppr_hits:
        rid = sanitize_public_text(str(h.get("record_id", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[ppr:{rid}] {summary}")
    for h in other_ph_hits:
        kind = sanitize_public_text(str(h.get("kind", "attract")))
        scope = sanitize_public_text(str(h.get("scope", "")))
        summary = sanitize_public_text(str(h.get("summary", "")))
        candidates.append(f"[{kind}:{scope}] {summary}")

    lines: list[str] = [CONE_HEADER]
    used = len(CONE_HEADER)
    for line in candidates:
        remaining = max_chars - used - 1
        if remaining <= 4:
            break
        clean_line = " ".join(line.split())
        if len(clean_line) > remaining:
            bracket_end = clean_line.find("] ")
            if bracket_end != -1 and remaining > bracket_end + 6:
                prefix = clean_line[: bracket_end + 2]
                body = clean_line[bracket_end + 2 :]
                clean_line = prefix + _trim_word_boundary(body, remaining - len(prefix))
            else:
                clean_line = _trim_word_boundary(clean_line, remaining)
        lines.append(clean_line)
        used += 1 + len(clean_line)

    rendered = sanitize_public_text("\n".join(lines))
    if len(rendered) > max_chars:
        rendered = _trim_word_boundary(rendered, max_chars)
    return rendered


def _try_native_cone_assembly(
    *,
    repo_root: Path,
    scar_hits: Sequence[dict[str, Any]],
    pheromone_hits: Sequence[dict[str, Any]],
    eval_ts: float,
    max_chars: int,
    top_k: int,
    timeout_s: float,
) -> tuple[str | None, bool, str | None, str | None, str | None]:
    """Attempt native Blood S0 cone-block assembly via ``fractalpus.memory.native_cone_bridge``."""
    if max_chars <= 0 or not (scar_hits or pheromone_hits):
        return None, False, None, None, None
    try:
        from fractalpus.memory.native_cone_bridge import (
            assemble_memory_cone,
            resolve_memory_cone_native_bin,
        )
    except (ImportError, OSError, ValueError, TypeError) as exc:
        return None, False, None, f"bridge_import_error:{type(exc).__name__}", None

    native_bin = resolve_memory_cone_native_bin(repo_root=repo_root)
    if native_bin is None:
        return None, False, None, None, None

    bridge_scars = [
        {
            "record_id": str(h.get("record_id", "")),
            "summary": str(h.get("summary", "")),
            "score": float(h.get("score", 0.0)),
            "trust_tier": ScarTrustTier.RECEIPT_VERIFIED.value,
            "active": True,
        }
        for h in scar_hits
    ]
    bridge_pheromones = [
        {
            "key": str(h.get("pheromone_id") or h.get("scope") or ""),
            "scope": str(h.get("scope", "")),
            "kind": str(h.get("kind", "attract")),
            "summary": str(h.get("summary", "")),
            "strength": float(h.get("effective_strength", 0.0)),
            "deposited_at": float(eval_ts),
        }
        for h in pheromone_hits
    ]

    try:
        res = assemble_memory_cone(
            owned_globs=(),
            scars=bridge_scars,
            pheromones=bridge_pheromones,
            now_ts=eval_ts,
            decay_rate=0.0,
            max_chars=max_chars,
            top_k=max(1, int(top_k)),
            repo_root=repo_root,
            native_bin=native_bin,
            timeout_s=timeout_s,
            prefer_native=True,
        )
    except (OSError, ValueError, TypeError, RuntimeError) as exc:
        return None, False, None, f"bridge_error:{type(exc).__name__}", None

    if res.get("used_native") is True and isinstance(res.get("block"), str) and res["block"].strip():
        rendered = sanitize_public_text(res["block"])
        if len(rendered) > max_chars:
            rendered = _trim_word_boundary(rendered, max_chars)
        return (
            rendered,
            True,
            str(res.get("backend") or "native_blood_s0"),
            None,
            res.get("binary_sha256"),
        )
    return (
        None,
        False,
        None,
        str(res.get("fallback_reason")) if res.get("fallback_reason") is not None else None,
        res.get("binary_sha256"),
    )
