"""Cellular CLI command: ``fractalpus podcast`` (Modular Multi-Host Podcast Studio)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec


def _read_text(input_arg: str | None) -> str:
    if input_arg == "-" or (input_arg is None and not sys.stdin.isatty()):
        return sys.stdin.read()
    if input_arg:
        return Path(input_arg).read_text(encoding="utf-8")
    return ""


def _parse_csv(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(item.strip() for item in str(raw).split(",") if item.strip())


def cmd_podcast(args: argparse.Namespace) -> int:
    subcmd = getattr(args, "podcast_cmd", None) or "probe-tts"

    if subcmd == "probe-tts":
        from fractalpus.podcast.tts_providers.router import probe_all_providers

        info = probe_all_providers(deep_import=not bool(getattr(args, "fast", False)))
        print(json.dumps(info, indent=2, sort_keys=True))
        return 0 if info.get("available") else 1

    if subcmd == "plan":
        from fractalpus.podcast.pipeline import plan_episode

        hosts = _parse_csv(getattr(args, "hosts", None)) or None
        max_min = getattr(args, "max_minutes", None)
        plan = plan_episode(
            min_minutes=int(getattr(args, "min_minutes", 10)),
            max_minutes=int(max_min) if max_min is not None else None,
            wpm=int(getattr(args, "wpm", 148)),
            chapters=int(getattr(args, "chapters", 4)),
            buffer_minutes=int(getattr(args, "buffer_minutes", 2)),
            host_count=int(getattr(args, "host_count", 2)),
            hosts=hosts,
            tone=str(getattr(args, "tone", "analytical")),
            technical_level=str(getattr(args, "technical_level", "senior")),
            scope=str(getattr(args, "scope", "deep_dive")),
        )
        print(json.dumps(plan, indent=2, sort_keys=True))
        return 0

    if subcmd == "compile-cues":
        from fractalpus.podcast.pipeline import compile_cues

        raw = _read_text(getattr(args, "input", None))
        voices = _parse_csv(getattr(args, "voices", None)) or ("af_heart", "am_michael")
        cues = compile_cues(
            raw,
            min_minutes=int(getattr(args, "min_minutes", 10)),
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

        voices = _parse_csv(getattr(args, "voices", None)) or ("af_heart", "am_michael")
        receipt = render_episode(
            script_path=str(args.script),
            out_dir=str(args.out_dir),
            min_minutes=int(getattr(args, "min_minutes", 10)),
            voices=voices,
            speed=float(getattr(args, "speed", 1.0)),
            workers=int(getattr(args, "workers", 3)),
            tts_provider=str(getattr(args, "tts_provider", "auto")),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "verify":
        from fractalpus.podcast.pipeline import verify_manifest

        manifest_path = Path(str(args.input))
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        res = verify_manifest(
            manifest,
            min_minutes=int(getattr(args, "min_minutes", 1)),
        )
        print(json.dumps(res, indent=2, sort_keys=True))
        return 0 if res.get("ok") else 1

    if subcmd == "smartscript":
        from fractalpus.podcast.smartscript_runner import (
            resolve_stage_plan,
            run_podcast_studio,
        )
        from fractalpus.smartscripts.pack_loader import load_declarative_pack

        if getattr(args, "dry_run", False):
            res = run_podcast_studio(
                topic="SmartScript Dry Run",
                out_dir=".ops/podcast-dry-run",
                dry_run=True,
            )
            print(json.dumps(res, indent=2, sort_keys=True))
            return 0
        pack = load_declarative_pack("podcast-studio")
        payload = {
            "pack": pack,
            "resolved_stages": resolve_stage_plan(),
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0

    if subcmd == "produce":
        from fractalpus.podcast.smartscript_runner import run_podcast_studio

        inline_text = getattr(args, "text", None)
        source_arg = getattr(args, "source", None)
        if inline_text is not None:
            source_text = str(inline_text)
        elif source_arg:
            source_text = _read_text(source_arg)
        else:
            source_text = ""

        voices = _parse_csv(getattr(args, "voices", None)) or None
        hosts = _parse_csv(getattr(args, "hosts", None)) or None
        skip_stages = _parse_csv(getattr(args, "skip_stage", None))
        receipt = run_podcast_studio(
            topic=str(args.topic),
            out_dir=str(args.out_dir),
            source_text=source_text,
            repo_root=str(getattr(args, "repo_root", ".")),
            hosts=hosts,
            host_count=getattr(args, "host_count", None),
            min_minutes=getattr(args, "min_minutes", None),
            max_minutes=getattr(args, "max_minutes", None),
            chapters=getattr(args, "chapters", None),
            tone=getattr(args, "tone", None),
            technical_level=getattr(args, "technical_level", None),
            scope=getattr(args, "scope", None),
            metaphor=getattr(args, "metaphor", None),
            tts_provider=getattr(args, "tts_provider", None),
            voices=voices,
            speed=float(getattr(args, "speed", 1.0)),
            render=not bool(getattr(args, "no_render", False)),
            deterministic=bool(getattr(args, "deterministic", False)),
            from_stage=getattr(args, "from_stage", None),
            stop_after=getattr(args, "stop_after", None),
            skip_stages=skip_stages,
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "serve-feed":
        from fractalpus.podcast.rss_feed_server import (
            DEFAULT_FEED_DESCRIPTION,
            DEFAULT_FEED_TITLE,
            serve_feed_cli,
        )

        return serve_feed_cli(
            episodes_dir=str(getattr(args, "dir", ".ops/podcasts")),
            host=str(getattr(args, "host", "127.0.0.1")),
            lan=bool(getattr(args, "lan", False)),
            port=int(getattr(args, "port", 8787)),
            title=str(getattr(args, "title", None) or DEFAULT_FEED_TITLE),
            description=str(getattr(args, "description", None) or DEFAULT_FEED_DESCRIPTION),
            qr=bool(getattr(args, "qr", False)),
            print_url_only=bool(getattr(args, "print_url_only", False)),
            as_json=bool(getattr(args, "json", False)),
        )

    if subcmd == "commute-briefing":
        from fractalpus.smartscripts.library.media_packs import run_commute_briefing

        receipt = run_commute_briefing(
            repo_root=str(getattr(args, "repo_root", ".")),
            topic=getattr(args, "topic", None),
            commit_limit=int(getattr(args, "commit_limit", 10)),
            days=int(getattr(args, "days", 2)),
            target_wpm=int(getattr(args, "target_wpm", 150)),
            audio_out_dir=getattr(args, "audio_out_dir", None),
            tts_provider=str(getattr(args, "tts_provider", "auto")),
            synthesize_audio=not bool(getattr(args, "no_render", False)),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "wave-wrap":
        from fractalpus.podcast.wave_wrap import generate_wave_wrap_briefing

        receipt = generate_wave_wrap_briefing(
            repo_root=str(getattr(args, "repo_root", ".")),
            out_dir=getattr(args, "out_dir", None),
            since_ref=getattr(args, "since_ref", None),
            tts_provider=str(getattr(args, "tts_provider", "auto")),
            dry_run=bool(getattr(args, "dry_run", False)),
        )
        print(json.dumps(receipt, indent=2, sort_keys=True))
        return 0 if receipt.get("ok") else 1

    if subcmd == "verify-pipeline":
        from fractalpus.humanizer.podcast_pipeline_verifier import (
            verify_podcast_pipeline,
            write_pipeline_receipt,
        )

        script_text = Path(str(args.script)).read_text(encoding="utf-8")
        source_arg = getattr(args, "source", None)
        source_text = _read_text(source_arg) if source_arg else ""
        audio_arg = getattr(args, "audio", None)
        audio_paths = [str(audio_arg)] if audio_arg else None
        manifest_arg = getattr(args, "manifest", None)
        manifest = (
            json.loads(Path(str(manifest_arg)).read_text(encoding="utf-8"))
            if manifest_arg
            else None
        )
        cost_receipt_arg = getattr(args, "cost_receipt", None)
        cost_receipt = (
            json.loads(Path(str(cost_receipt_arg)).read_text(encoding="utf-8"))
            if cost_receipt_arg
            else None
        )
        verdict = verify_podcast_pipeline(
            script_text=script_text,
            source_text=source_text,
            audio_paths=audio_paths,
            manifest=manifest,
            tts_provider=getattr(args, "tts_provider", None),
            reported_cost_usd=getattr(args, "reported_cost_usd", None),
            cost_receipt=cost_receipt,
            min_duration_seconds=float(getattr(args, "min_duration_seconds", 0.1)),
            max_speaker_share=float(getattr(args, "max_speaker_share", 0.8)),
        )
        out_arg = getattr(args, "out", None)
        if out_arg:
            write_pipeline_receipt(verdict, str(out_arg))
        print(json.dumps(verdict, indent=2, sort_keys=True))
        return 0 if verdict.get("ok") else 1

    print(json.dumps({"ok": False, "error": f"unknown podcast subcommand: {subcmd}"}))
    return 2


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "podcast",
        help="Modular Multi-Host Podcast Studio (SmartScripts + Local/Cloud TTS)",
    )
    sub = p.add_subparsers(dest="podcast_cmd")

    p_probe = sub.add_parser("probe-tts", help="Probe all local and cloud TTS providers")
    p_probe.add_argument(
        "--fast",
        action="store_true",
        help="Use fast find_spec probe instead of deep import verification",
    )
    p_probe.add_argument("--json", action="store_true", help="Emit JSON output")

    p_plan = sub.add_parser("plan", help="Plan a 1..N host podcast episode")
    p_plan.add_argument("--host-count", type=int, default=2)
    p_plan.add_argument("--hosts", default=None)
    p_plan.add_argument("--min-minutes", type=int, default=10)
    p_plan.add_argument("--max-minutes", type=int, default=None)
    p_plan.add_argument("--wpm", type=int, default=148)
    p_plan.add_argument("--chapters", type=int, default=4)
    p_plan.add_argument("--buffer-minutes", type=int, default=2)
    p_plan.add_argument("--tone", default="analytical")
    p_plan.add_argument("--technical-level", default="senior")
    p_plan.add_argument("--scope", default="deep_dive")
    p_plan.add_argument("--json", action="store_true")

    p_cues = sub.add_parser("compile-cues", help="Compile markdown script into CueSheetV1")
    p_cues.add_argument("--input", required=True)
    p_cues.add_argument("--voices", default="af_heart,am_michael")
    p_cues.add_argument("--min-minutes", type=int, default=10)
    p_cues.add_argument("--max-chunk-chars", type=int, default=420)
    p_cues.add_argument("--output", default=None)

    p_render = sub.add_parser("render", help="Render a markdown script via modular TTS router")
    p_render.add_argument("--script", required=True)
    p_render.add_argument("--out-dir", required=True)
    p_render.add_argument("--tts-provider", default="auto")
    p_render.add_argument("--voices", default="af_heart,am_michael")
    p_render.add_argument("--min-minutes", type=int, default=10)
    p_render.add_argument("--speed", type=float, default=1.0)
    p_render.add_argument("--workers", type=int, default=3)

    p_verify = sub.add_parser("verify", help="Verify a synth_manifest.json fail-closed")
    p_verify.add_argument("--input", required=True)
    p_verify.add_argument("--min-minutes", type=int, default=1)

    p_ss = sub.add_parser("smartscript", help="Inspect or dry-run the podcast-studio SmartScript")
    p_ss.add_argument("--show", action="store_true")
    p_ss.add_argument("--dry-run", action="store_true")
    p_ss.add_argument("--json", action="store_true")

    p_prod = sub.add_parser("produce", help="Produce a podcast via the modular podcast-studio SmartScript")
    p_prod.add_argument("--topic", required=True)
    p_prod.add_argument("--out-dir", required=True)
    p_prod.add_argument("--source", default=None)
    p_prod.add_argument("--text", default=None)
    p_prod.add_argument("--repo-root", default=".")
    p_prod.add_argument("--hosts", default=None)
    p_prod.add_argument("--host-count", type=int, default=None)
    p_prod.add_argument("--min-minutes", type=int, default=None)
    p_prod.add_argument("--max-minutes", type=int, default=None)
    p_prod.add_argument("--chapters", type=int, default=None)
    p_prod.add_argument("--tone", default=None)
    p_prod.add_argument("--technical-level", default=None)
    p_prod.add_argument("--scope", default=None)
    p_prod.add_argument("--metaphor", default=None)
    p_prod.add_argument("--tts-provider", default=None)
    p_prod.add_argument("--voices", default=None)
    p_prod.add_argument("--speed", type=float, default=1.0)
    p_prod.add_argument("--no-render", action="store_true")
    p_prod.add_argument("--deterministic", action="store_true")
    p_prod.add_argument("--from-stage", default=None)
    p_prod.add_argument("--stop-after", default=None)
    p_prod.add_argument("--skip-stage", default=None)
    p_prod.add_argument("--dry-run", action="store_true")
    p_prod.add_argument("--json", action="store_true")

    p_feed = sub.add_parser("serve-feed", help="Serve private local/LAN RSS 2.0 + iTunes podcast feed")
    p_feed.add_argument("--dir", default=".ops/podcasts")
    p_feed.add_argument("--host", default="127.0.0.1")
    p_feed.add_argument("--lan", action="store_true")
    p_feed.add_argument("--port", type=int, default=8787)
    p_feed.add_argument("--title", default=None)
    p_feed.add_argument("--description", default=None)
    p_feed.add_argument("--qr", action="store_true")
    p_feed.add_argument("--print-url-only", action="store_true")
    p_feed.add_argument("--json", action="store_true")

    p_commute = sub.add_parser("commute-briefing", help="Generate a commute briefing script and optional audio")
    p_commute.add_argument("--repo-root", default=".")
    p_commute.add_argument("--topic", default=None)
    p_commute.add_argument("--commit-limit", type=int, default=10)
    p_commute.add_argument("--days", type=int, default=2)
    p_commute.add_argument("--target-wpm", type=int, default=150)
    p_commute.add_argument("--audio-out-dir", default=None)
    p_commute.add_argument("--tts-provider", default="auto")
    p_commute.add_argument("--no-render", action="store_true")

    p_wrap = sub.add_parser(
        "wave-wrap",
        help="Generate an executive wave-wrap briefing grounded in real wave receipts",
    )
    p_wrap.add_argument("--repo-root", default=".")
    p_wrap.add_argument("--out-dir", default=None)
    p_wrap.add_argument("--since-ref", default=None)
    p_wrap.add_argument("--tts-provider", default="auto")
    p_wrap.add_argument("--dry-run", action="store_true")
    p_wrap.add_argument("--json", action="store_true")

    p_vp = sub.add_parser(
        "verify-pipeline",
        help="Run the 6-stage podcast pipeline verifier and emit a verdict receipt",
    )
    p_vp.add_argument("--script", required=True)
    p_vp.add_argument("--source", default=None)
    p_vp.add_argument("--audio", default=None)
    p_vp.add_argument("--manifest", default=None)
    p_vp.add_argument("--tts-provider", default=None)
    p_vp.add_argument("--reported-cost-usd", type=float, default=None)
    p_vp.add_argument("--cost-receipt", default=None)
    p_vp.add_argument("--min-duration-seconds", type=float, default=0.1)
    p_vp.add_argument("--max-speaker-share", type=float, default=0.8)
    p_vp.add_argument("--out", default=None)
    p_vp.add_argument("--json", action="store_true")

    p.set_defaults(func=cmd_podcast)
    return p


COMMAND_SPEC = CommandSpec(
    name="podcast",
    help="Modular Multi-Host Podcast Studio (SmartScripts + Local/Cloud TTS)",
    register_parser=register_parser,
    handler=cmd_podcast,
    group="media",
)
