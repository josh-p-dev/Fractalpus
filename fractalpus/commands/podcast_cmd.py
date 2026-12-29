"""Cellular CLI command: ``fractalpus podcast`` (Kokoro GPU podcast pipeline)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from fractalpus.commands import CommandSpec


def _read_text(input_arg: str | None) -> str:
    if input_arg == "-" or (input_arg is None and not sys.stdin.isatty()):
        return sys.stdin.read()
    if input_arg:
        return Path(input_arg).read_text(encoding="utf-8")
    return ""


def cmd_podcast(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "podcast_cmd", None) or "probe-tts"

    if subcmd == "probe-tts":
        from fractalpus.podcast.kokoro_driver import discover_kokoro_runtime

        info = discover_kokoro_runtime(deep_import=True)
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0 if info.get("available") else 1

    if subcmd == "plan":
        from fractalpus.podcast.pipeline import plan_episode

        plan = plan_episode(
            min_minutes=int(getattr(args, "min_minutes", 45)),
            wpm=int(getattr(args, "wpm", 148)),
            chapters=int(getattr(args, "chapters", 9)),
            buffer_minutes=int(getattr(args, "buffer_minutes", 5)),
        )
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    if subcmd == "compile-cues":
        from fractalpus.podcast.pipeline import compile_cues

        raw = _read_text(getattr(args, "input", None))
        voices_raw = str(getattr(args, "voices", "af_heart,am_michael") or "af_heart,am_michael")
        voices = tuple(v.strip() for v in voices_raw.split(",") if v.strip())
        cues = compile_cues(
            raw,
            min_minutes=int(getattr(args, "min_minutes", 45)),
            voices=voices,
            max_chunk_chars=int(getattr(args, "max_chunk_chars", 420)),
        )
        out_path = getattr(args, "output", None)
        if out_path:
            Path(out_path).write_text(json.dumps(cues, indent=2, sort_keys=True), encoding="utf-8")
        print(json.dumps(cues, indent=2, sort_keys=True))
        return 0

    if subcmd == "render":
        from fractalpus.podcast.pipeline import render_episode

        voices_raw = str(getattr(args, "voices", "af_heart,am_michael") or "af_heart,am_michael")
        voices = tuple(v.strip() for v in voices_raw.split(",") if v.strip())
        receipt = render_episode(
            script_path=str(getattr(args, "script")),
            out_dir=str(getattr(args, "out_dir")),
            min_minutes=int(getattr(args, "min_minutes", 45)),
            voices=voices,
            speed=float(getattr(args, "speed", 1.0)),
            workers=int(getattr(args, "workers", 3)),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "produce":
        from fractalpus.smartscripts.humanizer_portal_pack import (
            run_podcast_longform_portal,
        )

        inline_text = getattr(args, "text", None)
        source_arg = getattr(args, "source", None)
        if inline_text is not None:
            source_text = str(inline_text)
        elif source_arg:
            source_text = _read_text(source_arg)
        else:
            source_text = ""
        voices_raw = str(getattr(args, "voices", "af_heart,am_michael") or "af_heart,am_michael")
        voices = (
            tuple(v.strip() for v in voices_raw.split(",") if v.strip())
            or ("af_heart", "am_michael")
        )
        hosts_raw = str(getattr(args, "hosts", "Maya,Leo") or "Maya,Leo")
        hosts = tuple(h.strip() for h in hosts_raw.split(",") if h.strip()) or ("Maya", "Leo")
        receipt = run_podcast_longform_portal(
            topic=str(getattr(args, "topic")),
            out_dir=str(getattr(args, "out_dir")),
            source_text=source_text,
            repo_root=str(getattr(args, "repo_root", ".") or "."),
            min_minutes=int(getattr(args, "min_minutes", 45)),
            chapters=int(getattr(args, "chapters", 9)),
            wpm=int(getattr(args, "wpm", 148)),
            hosts=hosts,
            voices=voices,
            speed=float(getattr(args, "speed", 1.0)),
            workers=int(getattr(args, "workers", 3)),
            render=not bool(getattr(args, "no_render", False)),
            deterministic=bool(getattr(args, "deterministic", False)),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "verify":
        from fractalpus.podcast.pipeline import verify_manifest

        raw = _read_text(getattr(args, "input", None))
        manifest = json.loads(raw) if raw.strip() else {}
        verdict = verify_manifest(
            manifest,
            min_minutes=int(getattr(args, "min_minutes", 45)),
            expected_voices=getattr(args, "expected_voices", None),
            audio_path=getattr(args, "audio", None),
        )
        print(json.dumps(verdict, indent=2, sort_keys=True))
        return 0 if verdict.get("ok") else 1

    print(json.dumps({"error": f"Unknown podcast subcommand: {subcmd}"}), file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_pod = subparsers.add_parser(
        "podcast",
        help="Plan, compile cues, render via Kokoro GPU, and verify podcast episodes.",
    )
    pod_sub = p_pod.add_subparsers(dest="podcast_cmd")

    p_probe = pod_sub.add_parser("probe-tts", help="Discover Kokoro GPU runtime and ffmpeg/ffprobe.")
    p_probe.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_probe.set_defaults(func=cmd_podcast)

    p_plan = pod_sub.add_parser("plan", help="Plan chapter word budgets for target episode duration.")
    p_plan.add_argument("--min-minutes", type=int, default=45)
    p_plan.add_argument("--wpm", type=int, default=148)
    p_plan.add_argument("--chapters", type=int, default=9)
    p_plan.add_argument("--buffer-minutes", type=int, default=5)
    p_plan.add_argument("--json", action="store_true")
    p_plan.set_defaults(func=cmd_podcast)

    p_cues = pod_sub.add_parser("compile-cues", help="Compile markdown script into CueSheetV1 JSON.")
    p_cues.add_argument("--input", required=True, help="Script file path or '-' for stdin.")
    p_cues.add_argument("--min-minutes", type=int, default=45)
    p_cues.add_argument("--voices", default="af_heart,am_michael")
    p_cues.add_argument("--max-chunk-chars", type=int, default=420)
    p_cues.add_argument("--output", default=None, help="Optional output path for CueSheetV1 JSON.")
    p_cues.add_argument("--json", action="store_true")
    p_cues.set_defaults(func=cmd_podcast)

    p_render = pod_sub.add_parser("render", help="Render podcast audio via Kokoro GPU + ffmpeg.")
    p_render.add_argument("--script", required=True, help="Markdown podcast script path.")
    p_render.add_argument("--out-dir", required=True, help="Output directory for chapters and audio.")
    p_render.add_argument("--min-minutes", type=int, default=45)
    p_render.add_argument("--voices", default="af_heart,am_michael")
    p_render.add_argument("--speed", type=float, default=1.0)
    p_render.add_argument("--workers", type=int, default=3, help="Parallel synthesis worker count.")
    p_render.add_argument("--json", action="store_true")
    p_render.set_defaults(func=cmd_podcast)

    p_produce = pod_sub.add_parser(
        "produce",
        help="Produce a long-form anti-slop podcast episode via podcast-longform-portal.",
    )
    p_produce.add_argument("--topic", required=True, help="Episode topic or headline.")
    p_produce.add_argument("--out-dir", required=True, help="Output directory for script, receipts, and audio.")
    p_produce.add_argument(
        "--source",
        "--input",
        dest="source",
        default=None,
        help="Optional source file path or '-' for stdin.",
    )
    p_produce.add_argument("--text", default=None, help="Optional inline source text.")
    p_produce.add_argument("--repo-root", default=".", help="Repository root for read-only investigation.")
    p_produce.add_argument("--min-minutes", type=int, default=45)
    p_produce.add_argument("--chapters", type=int, default=9)
    p_produce.add_argument("--wpm", type=int, default=148)
    p_produce.add_argument("--voices", default="af_heart,am_michael")
    p_produce.add_argument("--hosts", default="Maya,Leo")
    p_produce.add_argument("--speed", type=float, default=1.0)
    p_produce.add_argument("--workers", type=int, default=3, help="Parallel synthesis worker count.")
    p_produce.add_argument("--no-render", action="store_true", help="Skip audio rendering.")
    p_produce.add_argument("--deterministic", action="store_true", help="Force deterministic S0 fallback.")
    p_produce.add_argument("--json", action="store_true")
    p_produce.set_defaults(func=cmd_podcast)

    p_verify = pod_sub.add_parser("verify", help="Fail-closed verification of a synthesis manifest.")
    p_verify.add_argument("--input", required=True, help="Manifest JSON path or '-' for stdin.")
    p_verify.add_argument("--min-minutes", type=int, default=45)
    p_verify.add_argument(
        "--expected-voices",
        type=int,
        default=None,
        help="Expected number of distinct active voices.",
    )
    p_verify.add_argument(
        "--audio",
        default=None,
        help="Optional mastered audio file path to verify exists and is non-empty.",
    )
    p_verify.add_argument("--json", action="store_true")
    p_verify.set_defaults(func=cmd_podcast)

    p_pod.set_defaults(func=cmd_podcast)
    return p_pod


COMMAND_SPEC = CommandSpec(
    name="podcast",
    help="Plan, compile cues, render via Kokoro GPU, and verify podcast episodes.",
    register_parser=register_parser,
    handler=cmd_podcast,
    group="ops",
)
