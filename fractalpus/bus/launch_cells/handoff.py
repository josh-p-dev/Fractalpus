"""Lossless shift handoff capsule synthesis with bounded timeout and fallbacks."""
from __future__ import annotations

import importlib
import inspect
import json
import os
import pathlib
import re
import sys
import threading
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf


def _build_deterministic_s0_fallback(
    cid: str,
    target_dir: pathlib.Path,
    md_path: pathlib.Path,
    json_path: pathlib.Path,
    *,
    repo_root: pathlib.Path | None = None,
    transcript_dir: pathlib.Path | str | None = None,
    reason: str,
    timed_out: bool = False,
    timeout_s: float | None = None,
    error_text: str = "",
) -> dict[str, Any]:
    """Build a rich deterministic S0 lossless handoff instead of a hollow minimal stub."""
    fallback_mode = "deterministic_s0_lossless"
    s0: dict[str, Any] = {}
    markdown = ""
    s2: dict[str, Any] = {}
    verbatim_preserved = 0
    verbatim_total = 0

    try:
        organ = importlib.import_module("fractalpus.consolidation.full_session_handoff_organ")
        extra_ctx: dict[str, Any] = {}
        if repo_root is not None:
            current_md = organ._collect_current_md_snapshot(repo_root)
            if current_md:
                extra_ctx["current_md"] = current_md
        s0 = organ.harvest_session_s0(
            cid,
            transcript_dir=transcript_dir,
            extra_context=extra_ctx or None,
        )
        s2 = organ._deterministic_s2_fallback(s0, reason, force_deterministic_mode=True)
        markdown = organ._render_handoff_markdown(s0, s2)
        verbatim_preserved, verbatim_total = organ._count_verbatim_preserved(s0, markdown)
    except (ImportError, AttributeError, OSError, RuntimeError, TypeError, ValueError):
        current_md_text = ""
        if repo_root is not None:
            cur_path = pathlib.Path(repo_root) / ".ops" / "CURRENT.md"
            if cur_path.is_file():
                try:
                    current_md_text = cur_path.read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    current_md_text = ""
        md_lines = [
            f"# Deterministic S0 Lossless Shift Handoff — `{cid}`",
            "",
            f"- **Fallback Mode:** `{fallback_mode}`",
            f"- **Fallback Reason:** `{reason}`",
        ]
        if current_md_text:
            md_lines.extend(["", "## Operational Snapshot (`.ops/CURRENT.md`)", "", current_md_text])
        markdown = "\n".join(md_lines) + "\n"

    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "outgoing_cid": cid,
        "source": "deterministic_s0_lossless_fallback",
        "fallback_mode": fallback_mode,
        "fallback_reason": reason,
        "degraded": True,
        "timed_out": timed_out,
        "reason": reason,
        "verbatim_user_turns_preserved": int(verbatim_preserved),
        "verbatim_user_turns_total": int(verbatim_total),
        "s0": s0,
        "s2": s2,
    }
    if timeout_s is not None:
        payload["timeout_s"] = timeout_s
    if error_text:
        payload["error"] = error_text
    try:
        md_path.write_text(markdown, encoding="utf-8")
        json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    except OSError:
        pass
    out: dict[str, Any] = {
        "ok": False,
        "degraded": True,
        "source": "deterministic_s0_lossless_fallback",
        "fallback_mode": fallback_mode,
        "fallback_reason": reason,
        "markdown": markdown,
        "handoff_md_path": str(md_path) if md_path.is_file() else "",
        "handoff_json_path": str(json_path) if json_path.is_file() else "",
        "reason": reason,
        "verbatim_user_turns_preserved": int(verbatim_preserved),
        "verbatim_user_turns_total": int(verbatim_total),
    }
    if timed_out:
        out["timed_out"] = True
    if timeout_s is not None:
        out["timeout_s"] = timeout_s
    return out


def _synthesize_handoff_from_cid_inner(
    cid: str,
    target_dir: pathlib.Path,
    md_path: pathlib.Path,
    json_path: pathlib.Path,
    *,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    transcript_dir: pathlib.Path | str | None = None,
    live_s2: bool | None = None,
    live_s1: bool | None = None,
) -> dict[str, Any]:

    # 1. Primary path: full_session_handoff_organ
    # Use importlib.import_module so sys.modules overrides/monkeypatches are honored
    # even when the module was already imported earlier in the same Python process.
    try:
        _organ = importlib.import_module("fractalpus.consolidation.full_session_handoff_organ")

        fn = _organ.synthesize_lossless_shift_handoff
        call_kwargs: dict[str, Any] = {"outgoing_cid": cid}
        try:
            params = inspect.signature(fn).parameters
            accepts_var_kw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            )
            if "output_dir" in params:
                call_kwargs["output_dir"] = target_dir
            elif "out_dir" in params or accepts_var_kw:
                call_kwargs["out_dir"] = target_dir
            if "repo_root" in params or accepts_var_kw:
                call_kwargs["repo_root"] = repo_root
            if transcript_dir is not None and ("transcript_dir" in params or accepts_var_kw):
                call_kwargs["transcript_dir"] = transcript_dir
            if live_s2 is not None and ("live_s2" in params or accepts_var_kw):
                call_kwargs["live_s2"] = live_s2
            if "live_s1" in params or accepts_var_kw:
                call_kwargs["live_s1"] = bool(live_s1) if live_s1 is not None else False
        except (TypeError, ValueError):
            call_kwargs = {"outgoing_cid": cid}

        try:
            res = fn(**call_kwargs)
        except TypeError:
            res = fn(outgoing_cid=cid)

        markdown = ""
        payload: dict[str, Any] = {}
        if isinstance(res, dict):
            markdown = str(
                res.get("handoff_markdown")
                or res.get("markdown")
                or res.get("handoff_md")
                or res.get("SHIFT_HANDOFF_MD")
                or ""
            )
            if not markdown:
                res_md_path = str(res.get("handoff_md_path") or "").strip()
                if res_md_path and pathlib.Path(res_md_path).is_file():
                    markdown = pathlib.Path(res_md_path).read_text(encoding="utf-8")
            raw_json = res.get("handoff_payload") or res.get("handoff_json") or res.get("capsule")
            if isinstance(raw_json, dict):
                payload = raw_json
            else:
                payload = dict(res)
            if not res.get("handoff_md_path") and not md_path.is_file() and markdown:
                md_path.write_text(markdown, encoding="utf-8")
            if not res.get("handoff_json_path") and not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
            eff_md = pathlib.Path(str(res.get("handoff_md_path") or md_path))
            eff_json = pathlib.Path(str(res.get("handoff_json_path") or json_path))
        elif isinstance(res, str):
            markdown = res
            payload = {"outgoing_cid": cid, "source": "full_session_handoff_organ", "markdown_bytes": len(markdown.encode("utf-8"))}
            if not md_path.is_file():
                md_path.write_text(markdown, encoding="utf-8")
            if not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            eff_md = md_path
            eff_json = json_path
        else:
            markdown = str(res or "")
            payload = {"outgoing_cid": cid, "source": "full_session_handoff_organ", "raw_type": type(res).__name__}
            if not md_path.is_file() and markdown:
                md_path.write_text(markdown, encoding="utf-8")
            if not json_path.is_file():
                json_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
            eff_md = md_path
            eff_json = json_path

        receipt = res.get("receipt") if isinstance(res, dict) and isinstance(res.get("receipt"), dict) else {}
        return {
            "ok": bool(markdown),
            "source": "full_session_handoff_organ",
            "fallback_mode": receipt.get("fallback_mode"),
            "fallback_reason": receipt.get("fallback_reason", ""),
            "verbatim_user_turns_preserved": receipt.get("verbatim_user_turns_preserved"),
            "verbatim_user_turns_total": receipt.get("verbatim_user_turns_total"),
            "markdown": markdown,
            "handoff_md_path": str(eff_md) if eff_md.is_file() else "",
            "handoff_json_path": str(eff_json) if eff_json.is_file() else "",
            "reason": "synthesized" if markdown else "empty_organ_output",
        }
    except (ImportError, AttributeError):
        pass

    # 2. Fallback path: locate transcript and run lossless_handoff_compressor.compress_handoff
    candidate_roots: list[pathlib.Path] = []
    env_brain = str(os.environ.get("FRACTALPUS_BRAIN_DIR", "") or "").strip()
    if env_brain:
        candidate_roots.append(pathlib.Path(env_brain))
    candidate_roots.append(pathlib.Path.home() / ".gemini" / "antigravity" / "brain")
    if shifts_dir:
        candidate_roots.append(pathlib.Path(shifts_dir))

    transcript_path: pathlib.Path | None = None
    for root in candidate_roots:
        p = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
        if p.is_file():
            transcript_path = p
            break

    if transcript_path is None:
        return {
            "ok": False,
            "degraded": True,
            "source": "fallback_missing_transcript",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": f"transcript_not_found_for_{cid}",
        }

    # Read full transcript losslessly (no 200 KB seek chop).
    try:
        file_size = transcript_path.stat().st_size
    except OSError:
        file_size = 0
    raw_text = transcript_path.read_text(encoding="utf-8", errors="replace")

    issue_refs = sorted(set(re.findall(r"#\d{2,6}", raw_text)))[:40]
    pr_refs = sorted(set(re.findall(r"pull/\d{2,6}", raw_text)))[:20]
    branch_refs = sorted(set(re.findall(r"(?:fix|feat|chore|refactor)/[A-Za-z0-9._/-]+", raw_text)))[:15]

    compressed_md = ""
    compressor_meta: dict[str, Any] = {
        "transcript_bytes": file_size,
        "tail_bounded": False,
        "issue_refs": issue_refs,
        "pr_refs": pr_refs,
        "branch_refs": branch_refs,
    }
    try:
        from fractalpus.consolidation.lossless_handoff_compressor import (
            compress_handoff,
        )

        max_bytes = max(65536, len(raw_text.encode("utf-8")) + 4096)
        comp_res = compress_handoff(raw_text, strict=False, max_bytes=max_bytes)
        if isinstance(comp_res, str):
            compressed_md = comp_res
        elif isinstance(comp_res, dict):
            compressed_md = str(
                comp_res.get("markdown")
                or comp_res.get("compressed")
                or comp_res.get("text")
                or ""
            )
            compressor_meta = {k: v for k, v in comp_res.items() if k not in ("markdown", "compressed", "text")}
        else:
            compressed_md = str(comp_res or "")
    except (ImportError, OSError, RuntimeError, TypeError, ValueError) as exc:
        compressor_meta["compressor_error"] = f"{type(exc).__name__}: {exc}"

    if not compressed_md or len(compressed_md.splitlines()) < 6:
        sections = [
            f"# Shift Handoff Capsule ({cid})",
            "",
            "## Extracted Milestones & References",
            f"- Issues referenced: {', '.join(issue_refs) if issue_refs else 'none'}",
            f"- PRs referenced: {', '.join(pr_refs) if pr_refs else 'none'}",
            f"- Branches referenced: {', '.join(branch_refs) if branch_refs else 'none'}",
            "",
            "## Full Transcript",
            raw_text,
        ]
        compressed_md = "\n".join(sections) + "\n"

    md_path.write_text(compressed_md, encoding="utf-8")
    payload = {
        "schema_version": "1.0",
        "outgoing_cid": cid,
        "source": "lossless_handoff_compressor",
        "degraded": True,
        "transcript_path": str(transcript_path),
        "raw_bytes": len(raw_text.encode("utf-8")),
        "markdown_bytes": len(compressed_md.encode("utf-8")),
        **compressor_meta,
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return {
        "ok": True,
        "degraded": True,
        "source": "lossless_handoff_compressor",
        "markdown": compressed_md,
        "handoff_md_path": str(md_path),
        "handoff_json_path": str(json_path),
        "reason": "synthesized_from_transcript",
    }


def synthesize_and_attach_handoff_from_cid(
    outgoing_cid: str,
    *,
    out_dir: pathlib.Path,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    transcript_dir: pathlib.Path | str | None = None,
    live_s2: bool | None = None,
    live_s1: bool | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """Synthesize a lossless shift handoff capsule from an outgoing conversation ID.

    Tries ``fractalpus.consolidation.full_session_handoff_organ.synthesize_lossless_shift_handoff``
    first, and falls back to ``fractalpus.consolidation.lossless_handoff_compressor.compress_handoff``
    on the outgoing CID's transcript when the full organ is not yet installed.
    Executes synthesis in a daemon thread with a strict bounded timeout (default 15.0s,
    configurable via ``FRACTALPUS_HANDOFF_TIMEOUT_S`` or ``timeout_s``) so L0/L1 shift
    rotations never hang waiting on a stalled subprocess or RPC.
    """
    cid = str(outgoing_cid or "").strip()
    target_dir = pathlib.Path(out_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    md_path = target_dir / "SHIFT_HANDOFF.md"
    json_path = target_dir / "SHIFT_HANDOFF.json"

    if not cid:
        return {
            "ok": False,
            "degraded": True,
            "source": "none",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": "empty_outgoing_cid",
        }

    eff_timeout_s = _lf()._resolve_handoff_timeout_s(timeout_s)
    result_box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            result_box["result"] = _lf()._synthesize_handoff_from_cid_inner(
                cid,
                target_dir,
                md_path,
                json_path,
                repo_root=repo_root,
                shifts_dir=shifts_dir,
                transcript_dir=transcript_dir,
                live_s2=live_s2,
                live_s1=live_s1,
            )
        except Exception as exc:  # noqa: BLE001
            result_box["error"] = exc

    worker = threading.Thread(
        target=_worker,
        name=f"handoff-synth-{cid[:8]}",
        daemon=True,
    )
    worker.start()
    worker.join(timeout=eff_timeout_s)

    if worker.is_alive():
        print(
            f"[handoff] warn: synthesis for {cid} timed out after {eff_timeout_s:.1f}s; "
            "returning deterministic_s0_lossless fallback",
            file=sys.stderr,
            flush=True,
        )
        return _build_deterministic_s0_fallback(
            cid,
            target_dir,
            md_path,
            json_path,
            repo_root=repo_root,
            transcript_dir=transcript_dir,
            reason=f"timeout_after_{eff_timeout_s:.1f}s",
            timed_out=True,
            timeout_s=eff_timeout_s,
        )

    if "error" in result_box:
        err = result_box["error"]
        print(
            f"[handoff] warn: synthesis for {cid} failed ({type(err).__name__}: {err}); "
            "returning deterministic_s0_lossless fallback",
            file=sys.stderr,
            flush=True,
        )
        return _build_deterministic_s0_fallback(
            cid,
            target_dir,
            md_path,
            json_path,
            repo_root=repo_root,
            transcript_dir=transcript_dir,
            reason=f"error:{type(err).__name__}",
            error_text=f"{type(err).__name__}: {err}",
        )

    return result_box["result"]
