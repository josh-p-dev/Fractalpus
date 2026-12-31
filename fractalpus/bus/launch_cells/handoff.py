"""Lossless shift handoff capsule synthesis with bounded timeout and fallbacks."""
from __future__ import annotations

import importlib
import inspect
import json
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
from typing import Any

from fractalpus.bus.launch_cells import launch_facade as _lf

_FAST_DEFAULT_HANDOFF_TIMEOUT_S = 1.9


def _atomic_write_text(path: pathlib.Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    tmp_path = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _try_fast_receipt_handoff(
    cid: str,
    target_dir: pathlib.Path,
    md_path: pathlib.Path,
    json_path: pathlib.Path,
    *,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
) -> dict[str, Any] | None:
    """Fast sub-2s deterministic receipt-based handoff using local cards/DONE receipts."""
    receipt_candidates: list[pathlib.Path] = [target_dir / "DONE.json"]
    if shifts_dir:
        receipt_candidates.append(pathlib.Path(shifts_dir) / f"{cid}.json")
    if repo_root is not None:
        root = pathlib.Path(repo_root)
        receipt_candidates.append(root / ".ops" / "shifts" / f"{cid}.json")

    loaded_receipt: dict[str, Any] | None = None
    source_path: pathlib.Path | None = None
    for candidate in receipt_candidates:
        if not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            continue
        if isinstance(raw, dict):
            loaded_receipt = raw
            source_path = candidate
            break

    if loaded_receipt is None:
        return None

    status = str(loaded_receipt.get("status") or "unknown")
    role = str(loaded_receipt.get("role") or "unknown")
    slot = (
        str(loaded_receipt.get("slot") or "").strip()
        or (source_path.parent.name if source_path is not None else "")
        or f"cid-{cid[:8]}"
    )
    conversation_id = str(loaded_receipt.get("conversation_id") or "").strip() or cid
    deliverable = (
        str(loaded_receipt.get("deliverable_path") or "").strip()
        or (str(source_path.with_name("deliverable.md")) if source_path is not None else "deliverable.md")
    )
    completed_utc = str(
        loaded_receipt.get("completed_utc") or loaded_receipt.get("completed_at_utc") or ""
    ).strip()

    md_lines = [
        f"# Shift Handoff Capsule (Deterministic Receipt — {cid})",
        "",
        f"- **Outgoing CID:** `{cid}`",
        f"- **Source Receipt:** `{source_path}`",
        f"- **Slot / Role:** `{slot or 'n/a'}` / `{role}`",
        f"- **Status:** `{status}`",
    ]
    if completed_utc:
        md_lines.append(f"- **Completed UTC:** `{completed_utc}`")
    if deliverable:
        md_lines.append(f"- **Deliverable:** `{deliverable}`")
    md_lines.extend(["", "Resume from verified receipt state and `.ops/CURRENT.md`."])
    markdown = "\n".join(md_lines) + "\n"

    payload = {
        "schema_version": "1.0",
        "outgoing_cid": cid,
        "conversation_id": conversation_id,
        "source": "deterministic_receipt",
        "receipt_path": str(source_path),
        "status": status,
        "role": role,
        "slot": slot,
        "deliverable_path": deliverable,
        "completed_utc": completed_utc,
        "generated_epoch": time.time(),
    }
    _atomic_write_text(md_path, markdown)
    _atomic_write_text(json_path, json.dumps(payload, indent=2, default=str) + "\n")
    return {
        "ok": True,
        "source": "deterministic_receipt",
        "markdown": markdown,
        "handoff_md_path": str(md_path),
        "handoff_json_path": str(json_path),
        "reason": "deterministic_receipt_found",
    }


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
            if live_s1 is not None and ("live_s1" in params or accepts_var_kw):
                call_kwargs["live_s1"] = live_s1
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

        return {
            "ok": bool(markdown),
            "source": "full_session_handoff_organ",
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
            "source": "fallback_missing_transcript",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": f"transcript_not_found_for_{cid}",
        }

    # Fast bounded tail read for large transcripts (> 256 KB) + structured extraction
    _MAX_TAIL_BYTES = 200_000
    try:
        file_size = transcript_path.stat().st_size
    except OSError:
        file_size = 0
    if file_size > 262_144:
        with open(transcript_path, "rb") as _tfh:
            _tfh.seek(max(0, file_size - _MAX_TAIL_BYTES))
            raw_text = _tfh.read().decode("utf-8", errors="replace")
    else:
        raw_text = transcript_path.read_text(encoding="utf-8", errors="replace")

    issue_refs = sorted(set(re.findall(r"#\d{2,6}", raw_text)))[:40]
    pr_refs = sorted(set(re.findall(r"pull/\d{2,6}", raw_text)))[:20]
    branch_refs = sorted(set(re.findall(r"(?:fix|feat|chore|refactor)/[A-Za-z0-9._/-]+", raw_text)))[:15]

    compressed_md = ""
    compressor_meta: dict[str, Any] = {
        "transcript_bytes": file_size,
        "tail_bounded": file_size > 262_144,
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
    except Exception as exc:
        compressor_meta = {"compressor_error": f"{type(exc).__name__}: {exc}"}

    if not compressed_md or len(compressed_md.splitlines()) < 6:
        sections = [
            f"# Shift Handoff Capsule ({cid})",
            "",
            "## Extracted Milestones & References",
            f"- Issues referenced: {', '.join(issue_refs) if issue_refs else 'none'}",
            f"- PRs referenced: {', '.join(pr_refs) if pr_refs else 'none'}",
            f"- Branches referenced: {', '.join(branch_refs) if branch_refs else 'none'}",
            "",
            "## Recent Transcript Tail",
            raw_text[-12000:],
        ]
        compressed_md = "\n".join(sections) + "\n"

    md_path.write_text(compressed_md, encoding="utf-8")
    payload = {
        "schema_version": "1.0",
        "outgoing_cid": cid,
        "source": "lossless_handoff_compressor",
        "transcript_path": str(transcript_path),
        "raw_bytes": len(raw_text.encode("utf-8")),
        "markdown_bytes": len(compressed_md.encode("utf-8")),
        **compressor_meta,
    }
    json_path.write_text(json.dumps(payload, indent=2, default=str) + "\n", encoding="utf-8")
    return {
        "ok": True,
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
            "source": "none",
            "markdown": "",
            "handoff_md_path": "",
            "handoff_json_path": "",
            "reason": "empty_outgoing_cid",
        }

    if live_s2 is not True and live_s1 is not True:
        fast_receipt = _try_fast_receipt_handoff(
            cid,
            target_dir,
            md_path,
            json_path,
            repo_root=repo_root,
            shifts_dir=shifts_dir,
        )
        if fast_receipt is not None:
            return fast_receipt

    if timeout_s is None and not str(os.environ.get("FRACTALPUS_HANDOFF_TIMEOUT_S", "") or "").strip():
        eff_timeout_s = _FAST_DEFAULT_HANDOFF_TIMEOUT_S
    else:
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
        except Exception as exc:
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
            "using minimal local fallback summary",
            file=sys.stderr,
            flush=True,
        )
        fallback_md = (
            f"# Minimal Shift Handoff (Timeout Fallback)\n\n"
            f"- Outgoing CID: `{cid}`\n"
            f"- Reason: handoff synthesis exceeded {eff_timeout_s:.1f}s timeout\n\n"
            f"Resume from live workspace state, `.ops/CURRENT.md`, and `.ops/MISSION.json`.\n"
        )
        fallback_payload = {
            "schema_version": "1.0",
            "outgoing_cid": cid,
            "source": "timeout_fallback",
            "timed_out": True,
            "timeout_s": eff_timeout_s,
            "reason": f"timeout_after_{eff_timeout_s:.1f}s",
        }
        try:
            md_path.write_text(fallback_md, encoding="utf-8")
            json_path.write_text(json.dumps(fallback_payload, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {
            "ok": True,
            "source": "timeout_fallback",
            "markdown": fallback_md,
            "handoff_md_path": str(md_path) if md_path.is_file() else "",
            "handoff_json_path": str(json_path) if json_path.is_file() else "",
            "reason": f"timeout_after_{eff_timeout_s:.1f}s",
            "timed_out": True,
            "timeout_s": eff_timeout_s,
        }

    if "error" in result_box:
        err = result_box["error"]
        print(
            f"[handoff] warn: synthesis for {cid} failed ({type(err).__name__}: {err}); "
            "using minimal local fallback summary",
            file=sys.stderr,
            flush=True,
        )
        fallback_md = (
            f"# Minimal Shift Handoff (Error Fallback)\n\n"
            f"- Outgoing CID: `{cid}`\n"
            f"- Reason: {type(err).__name__}: {err}\n\n"
            f"Resume from live workspace state, `.ops/CURRENT.md`, and `.ops/MISSION.json`.\n"
        )
        fallback_payload = {
            "schema_version": "1.0",
            "outgoing_cid": cid,
            "source": "error_fallback",
            "error": f"{type(err).__name__}: {err}",
            "reason": f"error:{type(err).__name__}",
        }
        try:
            md_path.write_text(fallback_md, encoding="utf-8")
            json_path.write_text(json.dumps(fallback_payload, indent=2) + "\n", encoding="utf-8")
        except OSError:
            pass
        return {
            "ok": True,
            "source": "error_fallback",
            "markdown": fallback_md,
            "handoff_md_path": str(md_path) if md_path.is_file() else "",
            "handoff_json_path": str(json_path) if json_path.is_file() else "",
            "reason": f"error:{type(err).__name__}",
        }

    return result_box["result"]
