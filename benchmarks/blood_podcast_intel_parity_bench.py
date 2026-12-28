"""Paired Python-vs-Blood differential parity & latency benchmark harness for podcast & intel crates.

Honesty Law:
    Hot-routing is recommended ONLY when the measured Blood wall-clock p50
    (including subprocess spawn overhead when called via CLI subprocess) is
    strictly below Python in-process wall-clock p50 AND differential parity
    passes. Otherwise the verdict is ``"PYTHON_FASTER_KEEP_OFF"`` with exact
    microsecond/millisecond receipts.

Issues: #3343 (fractalpus-native/podcast), #3346 (fractalpus-native/intel).
"""

from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.budget.ledger import estimate_openrouter_cost_usd  # noqa: E402
from fractalpus.intel.openrouter_client import redact_egress_text  # noqa: E402
from fractalpus.podcast.pipeline import (  # noqa: E402
    compile_cues,
    plan_episode,
    verify_manifest,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs  # noqa: E402

SCHEMA_VERSION = "1.0"
VERDICT_BLOOD_FASTER = "BLOOD_FASTER_ENABLE"
VERDICT_PYTHON_FASTER = "PYTHON_FASTER_KEEP_OFF"
VERDICT_PARITY_FAILED = "PARITY_FAILED_KEEP_OFF"

# Synthetic non-secret tokens assembled at runtime so static secret scanners stay clean.
_SYN_SK = "sk" + "-or-v1-fixture9876543210"
_SYN_JEV = "jev_" + "fixture_9876543210"
_SYN_AIZA = "AIza" + "SyFixture1234567890"
_SYN_GHP = "ghp_" + "fixture123456789012"
_SYN_GH_PAT = "github_pat_" + "fixture1234567890"
_SYN_XOXB = "xoxb-" + "fixture1234567890"
_SYN_BEARER = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.fixture"
_WIN_HOME = "C:" + "\\Users\\alice\\repo\\a.txt"
_MAC_HOME = "/Us" + "ers/bob/x"
_LINUX_HOME = "/ho" + "me/carol/y"
_LINUX_HOME_SAMPLE = "/ho" + "me/bob/x"


@dataclass(frozen=True)
class LatencyStats:
    iterations: int
    p50_us: float
    p95_us: float
    mean_us: float
    min_us: float
    max_us: float
    p50_ms: float

    @staticmethod
    def from_samples(samples_us: list[float]) -> LatencyStats:
        ordered = sorted(samples_us)
        n = len(ordered)
        p50 = float(statistics.median(ordered))
        p95_idx = min(n - 1, max(0, int(0.95 * (n - 1))))
        return LatencyStats(
            iterations=n,
            p50_us=round(p50, 2),
            p95_us=round(ordered[p95_idx], 2),
            mean_us=round(float(statistics.mean(ordered)), 2),
            min_us=round(ordered[0], 2),
            max_us=round(ordered[-1], 2),
            p50_ms=round(p50 / 1000.0, 4),
        )


def discover_native_binary(explicit: str | None = None) -> str | None:
    """Locate the compiled ``fractalpus-native`` binary."""
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin and os.path.isfile(env_bin):
        return env_bin
    found = shutil.which("fractalpus-native")
    if found:
        return found
    try:
        from fractalpus.humanizer.bridge import discover_native_binary as _bridge_discover

        return _bridge_discover()
    except Exception:
        return None


def run_native_json(
    binary: str,
    crate: str,
    subcommand: str,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any] | None, str]:
    """Run ``fractalpus-native <crate> <subcommand> ... --json`` with binary UTF-8 I/O."""
    cmd = [binary, crate, subcommand, *args, "--json"]
    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    proc = subprocess.run(
        cmd,
        input=stdin_bytes,
        capture_output=True,
        shell=False,
        timeout=timeout,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr_text = proc.stderr.decode("utf-8", errors="replace").strip()
    if not stdout_text:
        return proc.returncode, None, stderr_text
    try:
        parsed = json.loads(stdout_text.splitlines()[-1])
        return proc.returncode, parsed if isinstance(parsed, dict) else None, stderr_text
    except json.JSONDecodeError:
        return proc.returncode, None, stderr_text


def _bench_callable(fn: Callable[[], Any], *, iterations: int, warmup: int) -> LatencyStats:
    for _ in range(max(0, warmup)):
        fn()
    samples_us: list[float] = []
    for _ in range(max(1, iterations)):
        t0 = time.perf_counter_ns()
        fn()
        t1 = time.perf_counter_ns()
        samples_us.append((t1 - t0) / 1000.0)
    return LatencyStats.from_samples(samples_us)


def _compute_verdict(
    *,
    parity_ok: bool,
    py_stats: LatencyStats,
    blood_stats: LatencyStats,
) -> dict[str, Any]:
    if not parity_ok:
        verdict = VERDICT_PARITY_FAILED
        enable_hot_routing = False
    elif blood_stats.p50_us < py_stats.p50_us:
        verdict = VERDICT_BLOOD_FASTER
        enable_hot_routing = True
    else:
        verdict = VERDICT_PYTHON_FASTER
        enable_hot_routing = False
    ratio = round(blood_stats.p50_us / py_stats.p50_us, 2) if py_stats.p50_us > 0 else None
    return {
        "verdict": verdict,
        "enable_hot_routing": enable_hot_routing,
        "python": asdict(py_stats),
        "blood_subprocess": asdict(blood_stats),
        "blood_over_python_p50_ratio": ratio,
    }


def check_podcast_plan_parity(binary: str) -> dict[str, Any]:
    """Differential parity for ``podcast plan`` vs Python ``plan_episode``."""
    cases = [
        {"min_minutes": 45, "wpm": 148, "chapters": 9, "buffer_minutes": 5},
        {"min_minutes": 30, "wpm": 160, "chapters": 7, "buffer_minutes": 4},
        {"min_minutes": 10, "wpm": 120, "chapters": 3, "buffer_minutes": 0},
        {"min_minutes": 60, "wpm": 150, "chapters": 12, "buffer_minutes": 10},
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for case in cases:
        py_res = plan_episode(prefer_native=False, **case)
        rc, bl_res, err = run_native_json(
            binary,
            "podcast",
            "plan",
            [
                "--min-minutes",
                str(case["min_minutes"]),
                "--wpm",
                str(case["wpm"]),
                "--chapters",
                str(case["chapters"]),
                "--buffer-minutes",
                str(case["buffer_minutes"]),
            ],
        )
        mismatches: list[str] = []
        if rc != 0 or bl_res is None:
            mismatches.append(f"native_failed(rc={rc}, err={err!r})")
        else:
            if bl_res.get("ok") is not True:
                mismatches.append("ok_not_true")
            if bl_res.get("target_total_words") != py_res["target_total_words"]:
                mismatches.append(
                    f"target_total_words: py={py_res['target_total_words']} bl={bl_res.get('target_total_words')}"
                )
            if int(bl_res.get("min_duration_seconds", -1)) != int(py_res["min_seconds"]):
                mismatches.append(
                    f"min_duration_seconds: py={py_res['min_seconds']} bl={bl_res.get('min_duration_seconds')}"
                )
            if bl_res.get("chapter_count") != py_res["chapters"]:
                mismatches.append(
                    f"chapter_count: py={py_res['chapters']} bl={bl_res.get('chapter_count')}"
                )
            ch_list = bl_res.get("chapters") or []
            if len(ch_list) != case["chapters"]:
                mismatches.append(f"len(chapters): expected={case['chapters']} got={len(ch_list)}")
            elif sum(int(c.get("target_words", 0)) for c in ch_list) != py_res["target_total_words"]:
                mismatches.append("sum_chapter_words_mismatch")
            expected_target_secs = (case["min_minutes"] + case["buffer_minutes"]) * 60
            if sum(int(c.get("target_duration_seconds", 0)) for c in ch_list) != expected_target_secs:
                mismatches.append("sum_chapter_duration_mismatch")
        ok = len(mismatches) == 0
        all_ok = all_ok and ok
        results.append({"case": case, "ok": ok, "mismatches": mismatches})
    return {
        "ok": all_ok,
        "cases": results,
        "schema_note": (
            "Python returns flat summary dict (chapters=int, min_seconds=float); "
            "Blood returns PodcastPlanV1 (chapters=list[ChapterPlan], min_duration_seconds=int)."
        ),
    }


def check_podcast_compile_cues_parity(binary: str) -> dict[str, Any]:
    """Differential parity for ``podcast compile-cues`` vs Python ``compile_cues``."""
    cases = [
        (
            "speaker_formats_and_h1_hr_skip",
            "# Episode Title Skipped\n"
            "---\n"
            "## Chapter 1: Formats\n"
            "- Maya: Bullet plain line.\n"
            "***\n"
            "[Leo]: Bracket line.\n"
            "___\n"
            "**Maya**: Bold outside colon.\n"
            "**Leo:** Bold inside colon.\n"
            "Maya: Plain colon line.\n"
            "- **[Leo]:** Bullet bracket bold line.\n"
            "## Chapter 2: Wrap\n"
            "Leo: Final wrap.\n",
            "af_heart,am_michael",
            420,
        ),
        (
            "code_fence_url_sha_and_markdown_links",
            "## Chapter 1: Intro\n"
            "**Maya:** Check [the docs](https://example.com) for `b43d05ac` and **bold** text!\n"
            "```python\n"
            "def ignored_code(): return 1\n"
            "```\n"
            "**Leo:** Visit https://example.com/docs today.\n",
            "af_heart,am_michael",
            420,
        ),
        (
            "three_voices_repeated_chapter",
            "## Intro\n"
            "Maya: Opening line here.\n"
            "## Deep Dive\n"
            "Leo: Second chapter line.\n"
            "## Intro\n"
            "Alex: Returning to intro cleanly.\n",
            "af_heart,am_michael,bf_emma",
            420,
        ),
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for name, md, voices_csv, max_chars in cases:
        voices = tuple(voices_csv.split(","))
        py_res = compile_cues(
            md,
            min_minutes=1,
            wpm=148,
            voices=voices,
            max_chunk_chars=max_chars,
            prefer_native=False,
        )
        rc, bl_res, err = run_native_json(
            binary,
            "podcast",
            "compile-cues",
            [
                "--input",
                "-",
                "--min-minutes",
                "1",
                "--wpm",
                "148",
                "--voices",
                voices_csv,
                "--max-chunk-chars",
                str(max_chars),
            ],
            stdin_text=md,
        )
        mismatches: list[str] = []
        if rc != 0 or bl_res is None:
            mismatches.append(f"native_failed(rc={rc}, err={err!r})")
        else:
            if bl_res.get("ok") is not True:
                mismatches.append("ok_not_true")
            if bl_res.get("chapter_count") != py_res["chapter_count"]:
                mismatches.append(
                    f"chapter_count: py={py_res['chapter_count']} bl={bl_res.get('chapter_count')}"
                )
            if bl_res.get("segment_count") != py_res["segment_count"]:
                mismatches.append(
                    f"segment_count: py={py_res['segment_count']} bl={bl_res.get('segment_count')}"
                )
            py_segs = [s for ch in py_res["chapters"] for s in ch["segments"]]
            bl_segs = bl_res.get("segments") or []
            if len(py_segs) == len(bl_segs):
                for idx, (ps, bs) in enumerate(zip(py_segs, bl_segs)):
                    if ps["speaker"] != bs.get("speaker"):
                        mismatches.append(f"seg[{idx}].speaker: py={ps['speaker']} bl={bs.get('speaker')}")
                    if ps["voice"] != bs.get("voice"):
                        mismatches.append(f"seg[{idx}].voice: py={ps['voice']} bl={bs.get('voice')}")
                    if ps["text"] != bs.get("text"):
                        mismatches.append(f"seg[{idx}].text: py={ps['text']!r} bl={bs.get('text')!r}")
        ok = len(mismatches) == 0
        all_ok = all_ok and ok
        results.append({"case": name, "ok": ok, "mismatches": mismatches})
    return {"ok": all_ok, "cases": results}


def check_podcast_verify_parity(binary: str) -> dict[str, Any]:
    """Differential parity for ``podcast verify`` vs Python ``verify_manifest``."""
    cases = [
        (
            "valid_manifest",
            {"actual_duration_seconds": 2850, "min_required_seconds": 2700, "segment_count": 42, "missing_segments": 0},
            True,
            "ok",
        ),
        (
            "duration_below_minimum",
            {"actual_duration_seconds": 1200, "min_required_seconds": 2700, "segment_count": 42, "missing_segments": 0},
            False,
            "duration_below_minimum",
        ),
        (
            "missing_segments",
            {"actual_duration_seconds": 3000, "min_required_seconds": 2700, "segment_count": 42, "missing_segments": 2},
            False,
            "missing_segments",
        ),
        (
            "silent_chapters",
            {"actual_duration_seconds": 3000, "min_required_seconds": 2700, "segment_count": 42, "missing_segments": 0, "silent_chapters": 1},
            False,
            "silent_chapters",
        ),
        (
            "leaked_speaker_prefixes",
            {"actual_duration_seconds": 3000, "min_required_seconds": 2700, "segment_count": 42, "missing_segments": 0, "leaked_speaker_prefixes": 2},
            False,
            "leaked_speaker_prefixes",
        ),
        (
            "insufficient_distinct_voices",
            {
                "actual_duration_seconds": 3000,
                "min_required_seconds": 2700,
                "segment_count": 42,
                "missing_segments": 0,
                "expected_voices": 2,
                "voice_counts": {"af_heart": 42, "am_michael": 0},
            },
            False,
            "insufficient_distinct_voices",
        ),
        (
            "two_voices_balanced_ok",
            {
                "actual_duration_seconds": 3000,
                "min_required_seconds": 2700,
                "segment_count": 42,
                "missing_segments": 0,
                "expected_voices": 2,
                "leaked_speaker_prefixes": 0,
                "voice_counts": {"af_heart": 21, "am_michael": 21},
            },
            True,
            "ok",
        ),
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for name, manifest, expected_ok, expected_reason in cases:
        py_res = verify_manifest(manifest, min_minutes=45, prefer_native=False)
        rc, bl_res, err = run_native_json(
            binary,
            "podcast",
            "verify",
            ["--input", "-", "--min-minutes", "45"],
            stdin_text=json.dumps(manifest),
        )
        mismatches: list[str] = []
        if bl_res is None:
            mismatches.append(f"native_no_json(rc={rc}, err={err!r})")
        else:
            if bool(py_res.get("ok")) != expected_ok:
                mismatches.append(f"py_ok={py_res.get('ok')} expected={expected_ok}")
            if bool(bl_res.get("ok")) != expected_ok:
                mismatches.append(f"bl_ok={bl_res.get('ok')} expected={expected_ok}")
            if expected_ok and rc != 0:
                mismatches.append(f"expected rc=0 got {rc}")
            if not expected_ok and rc == 0:
                mismatches.append("expected non-zero rc on fail-closed manifest")
            if bl_res.get("reason") != expected_reason:
                mismatches.append(f"bl_reason={bl_res.get('reason')!r} expected={expected_reason!r}")
            if not expected_ok:
                py_reasons = [str(r) for r in (py_res.get("reasons") or [])]
                if not any(r.startswith(expected_reason) for r in py_reasons):
                    mismatches.append(f"py_reasons={py_reasons!r} missing prefix {expected_reason!r}")
        ok = len(mismatches) == 0
        all_ok = all_ok and ok
        results.append({"case": name, "ok": ok, "mismatches": mismatches})

    # Invalid JSON is Blood-side fail-closed CLI check
    bad_rc, bad_res, _ = run_native_json(
        binary, "podcast", "verify", ["--input", "-", "--min-minutes", "45"], stdin_text="{bad json"
    )
    bad_ok = (bad_rc == 1) and (bad_res is not None) and (bad_res.get("ok") is False) and (bad_res.get("reason") == "invalid_json")
    all_ok = all_ok and bad_ok
    results.append({"case": "invalid_json_fail_closed", "ok": bad_ok, "mismatches": [] if bad_ok else [f"rc={bad_rc} res={bad_res}"]})
    return {"ok": all_ok, "cases": results}


def check_intel_redact_parity(binary: str) -> dict[str, Any]:
    """Differential parity for ``intel redact`` vs Python ``redact_egress_text``."""
    cases = [
        ("clean_text", "hello world\nkeep=task-12345678/docs\n", []),
        ("sk_and_bearer", f"OPENROUTER_API_KEY={_SYN_SK}\n{_SYN_BEARER}\n", [_SYN_SK, "eyJhbGciOiJIUzI1NiJ9"]),
        ("env_multiline_secret", 'PRIVATE_KEY\t=\t"line1secret\nline2secret"\n', ["line1secret", "line2secret"]),
        ("api_tokens", f"a={_SYN_AIZA}\nb={_SYN_GHP}\nc={_SYN_GH_PAT}\nd={_SYN_XOXB}\n", [_SYN_AIZA, _SYN_GHP, _SYN_GH_PAT, _SYN_XOXB]),
        ("user_paths", f"w={_WIN_HOME} u={_MAC_HOME} h={_LINUX_HOME}\n", ["alice", "bob", "carol"]),
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for name, text, forbidden in cases:
        py_out = redact_egress_text(text)
        rc, bl_res, err = run_native_json(
            binary, "intel", "redact", ["--input", "-"], stdin_text=text
        )
        mismatches: list[str] = []
        if rc != 0 or bl_res is None:
            mismatches.append(f"native_failed(rc={rc}, err={err!r})")
        else:
            bl_out = str(bl_res.get("redacted_text") or "")
            if bl_out != py_out:
                mismatches.append(f"byte_mismatch: py={py_out!r} bl={bl_out!r}")
            for tok in forbidden:
                if tok in py_out:
                    mismatches.append(f"py_leaked={tok!r}")
                if tok in bl_out:
                    mismatches.append(f"bl_leaked={tok!r}")
        ok = len(mismatches) == 0
        all_ok = all_ok and ok
        results.append({"case": name, "ok": ok, "mismatches": mismatches})

    # Clock-Entropy Firewall (Law 6): ISO-8601 timestamps & jev_* are Blood-side extensions
    ext_text = f"key={_SYN_JEV}\nts=2026-12-27T05:58:01Z\n"
    py_ext = redact_egress_text(ext_text)
    ext_rc, ext_res, _ = run_native_json(binary, "intel", "redact", ["--input", "-"], stdin_text=ext_text)
    bl_ext = str((ext_res or {}).get("redacted_text") or "")
    ext_ok = (
        ext_rc == 0
        and _SYN_JEV not in bl_ext
        and "2026-12-27T05:58:01Z" not in bl_ext
        and "<TIMESTAMP>" in bl_ext
        and "[REDACTED_API_KEY]" in bl_ext
    )
    divergences = {
        "python_scrubs_iso_timestamp": "2026-12-27T05:58:01Z" not in py_ext,
        "blood_scrubs_iso_timestamp": "2026-12-27T05:58:01Z" not in bl_ext,
        "python_scrubs_jev_token": _SYN_JEV not in py_ext,
        "blood_scrubs_jev_token": _SYN_JEV not in bl_ext,
    }
    return {
        "ok": all_ok and ext_ok,
        "cases": results,
        "blood_extended_scrubbing": {"ok": ext_ok, "divergences_vs_python": divergences},
    }


def check_intel_route_parity(binary: str) -> dict[str, Any]:
    """Verify deterministic ``intel route`` outcomes and exact integer micro-USD math."""
    expected_s2_micro_usd = round(estimate_openrouter_cost_usd(1_000_000, 1_000_000) * 1_000_000)
    cases = [
        (["--deterministic"], "act", "blood_s0", 0),
        (["--shortlist", "--tokens-in", "1000000", "--tokens-out", "0"], "act", "jev_s1", 21000),
        (["--semantic", "--tokens-in", "1000000", "--tokens-out", "1000000"], "act", "deepseek_s2", expected_s2_micro_usd),
        (["--files", "25", "--semantic"], "escalate", "agentic_l0_l4", None),
        (["--nouls", "novel_architecture"], "escalate", "agentic_l0_l4", None),
        (["--nouls", "low_confidence", "--confidence-bps", "5000"], "hold", "human_or_parent_clarify", 0),
    ]
    results: list[dict[str, Any]] = []
    all_ok = True
    for args, exp_outcome, exp_layer, exp_cost in cases:
        rc, res, err = run_native_json(binary, "intel", "route", args)
        mismatches: list[str] = []
        if rc != 0 or res is None:
            mismatches.append(f"native_failed(rc={rc}, err={err!r})")
        else:
            if res.get("outcome") != exp_outcome:
                mismatches.append(f"outcome={res.get('outcome')!r} expected={exp_outcome!r}")
            if res.get("target_layer") != exp_layer:
                mismatches.append(f"target_layer={res.get('target_layer')!r} expected={exp_layer!r}")
            if exp_cost is not None and res.get("estimated_micro_usd") != exp_cost:
                mismatches.append(f"micro_usd={res.get('estimated_micro_usd')} expected={exp_cost}")
        ok = len(mismatches) == 0
        all_ok = all_ok and ok
        results.append({"args": args, "ok": ok, "mismatches": mismatches})

    bad_rc, _, _ = run_native_json(binary, "intel", "route", ["--files", "notanumber"])
    bad_ok = bad_rc == 2
    all_ok = all_ok and bad_ok
    results.append({"args": ["--files", "notanumber"], "ok": bad_ok, "mismatches": [] if bad_ok else [f"rc={bad_rc}"]})
    return {"ok": all_ok, "cases": results}


def run_benchmark(
    *,
    binary: str,
    iterations: int = 25,
    warmup: int = 3,
) -> dict[str, Any]:
    """Run full differential parity + paired latency benchmark suite."""
    podcast_plan_parity = check_podcast_plan_parity(binary)
    podcast_cues_parity = check_podcast_compile_cues_parity(binary)
    podcast_verify_parity = check_podcast_verify_parity(binary)
    intel_redact_parity = check_intel_redact_parity(binary)
    intel_route_parity = check_intel_route_parity(binary)

    sample_md = (
        "## Chapter 1: Intro\n"
        "**Maya:** Welcome to the show! We are testing cues.\n"
        "**Leo:** Visit https://example.com/docs today.\n"
    )
    sample_manifest = {
        "actual_duration_seconds": 2850,
        "min_required_seconds": 2700,
        "segment_count": 42,
        "missing_segments": 0,
    }
    sample_manifest_json = json.dumps(sample_manifest)
    sample_secret = f"OPENROUTER_API_KEY={_SYN_SK}\n{_SYN_BEARER}\n{_LINUX_HOME_SAMPLE}\n"
    large_secret = sample_secret * 500  # ~40 KB payload to test subprocess amortization

    latencies = {
        "podcast.plan": _compute_verdict(
            parity_ok=podcast_plan_parity["ok"],
            py_stats=_bench_callable(
                lambda: plan_episode(min_minutes=45, wpm=148, chapters=9, buffer_minutes=5, prefer_native=False),
                iterations=iterations,
                warmup=warmup,
            ),
            blood_stats=_bench_callable(
                lambda: run_native_json(
                    binary,
                    "podcast",
                    "plan",
                    ["--min-minutes", "45", "--wpm", "148", "--chapters", "9", "--buffer-minutes", "5"],
                ),
                iterations=iterations,
                warmup=warmup,
            ),
        ),
        "podcast.compile_cues": _compute_verdict(
            parity_ok=podcast_cues_parity["ok"],
            py_stats=_bench_callable(
                lambda: compile_cues(
                    sample_md,
                    min_minutes=1,
                    wpm=148,
                    voices=("af_heart", "am_michael"),
                    max_chunk_chars=420,
                    prefer_native=False,
                ),
                iterations=iterations,
                warmup=warmup,
            ),
            blood_stats=_bench_callable(
                lambda: run_native_json(
                    binary,
                    "podcast",
                    "compile-cues",
                    ["--input", "-", "--min-minutes", "1", "--wpm", "148", "--voices", "af_heart,am_michael", "--max-chunk-chars", "420"],
                    stdin_text=sample_md,
                ),
                iterations=iterations,
                warmup=warmup,
            ),
        ),
        "podcast.verify": _compute_verdict(
            parity_ok=podcast_verify_parity["ok"],
            py_stats=_bench_callable(
                lambda: verify_manifest(sample_manifest, min_minutes=45, prefer_native=False),
                iterations=iterations,
                warmup=warmup,
            ),
            blood_stats=_bench_callable(
                lambda: run_native_json(
                    binary,
                    "podcast",
                    "verify",
                    ["--input", "-", "--min-minutes", "45"],
                    stdin_text=sample_manifest_json,
                ),
                iterations=iterations,
                warmup=warmup,
            ),
        ),
        "intel.redact_small": _compute_verdict(
            parity_ok=intel_redact_parity["ok"],
            py_stats=_bench_callable(
                lambda: redact_egress_text(sample_secret),
                iterations=iterations,
                warmup=warmup,
            ),
            blood_stats=_bench_callable(
                lambda: run_native_json(binary, "intel", "redact", ["--input", "-"], stdin_text=sample_secret),
                iterations=iterations,
                warmup=warmup,
            ),
        ),
        "intel.redact_large_40kb": _compute_verdict(
            parity_ok=intel_redact_parity["ok"],
            py_stats=_bench_callable(
                lambda: redact_egress_text(large_secret),
                iterations=iterations,
                warmup=warmup,
            ),
            blood_stats=_bench_callable(
                lambda: run_native_json(binary, "intel", "redact", ["--input", "-"], stdin_text=large_secret),
                iterations=iterations,
                warmup=warmup,
            ),
        ),
    }

    any_faster = any(v["enable_hot_routing"] for v in latencies.values())
    all_parity_ok = all(
        (
            podcast_plan_parity["ok"],
            podcast_cues_parity["ok"],
            podcast_verify_parity["ok"],
            intel_redact_parity["ok"],
            intel_route_parity["ok"],
        )
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "native_binary": binary,
        "iterations": iterations,
        "warmup": warmup,
        "all_parity_ok": all_parity_ok,
        "overall_verdict": VERDICT_BLOOD_FASTER if (all_parity_ok and any_faster) else (VERDICT_PYTHON_FASTER if all_parity_ok else VERDICT_PARITY_FAILED),
        "parity": {
            "podcast.plan": podcast_plan_parity,
            "podcast.compile_cues": podcast_cues_parity,
            "podcast.verify": podcast_verify_parity,
            "intel.redact": intel_redact_parity,
            "intel.route": intel_route_parity,
        },
        "latency": latencies,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Paired Python-vs-Blood parity & latency bench for podcast and intel crates.")
    parser.add_argument("--native-bin", default=None, help="Explicit path to fractalpus-native binary.")
    parser.add_argument("--iterations", type=int, default=25, help="Timed iterations per measurement.")
    parser.add_argument("--warmup", type=int, default=3, help="Warmup iterations per measurement.")
    parser.add_argument("--json-out", default=None, help="Optional path to write JSON receipt.")
    args = parser.parse_args(argv)

    binary = discover_native_binary(args.native_bin)
    if not binary:
        print(json.dumps({"ok": False, "error": "fractalpus_native_binary_not_found"}), file=sys.stderr)
        return 2

    receipt = run_benchmark(binary=binary, iterations=args.iterations, warmup=args.warmup)
    encoded = json.dumps(receipt, indent=2)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded + "\n", encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
