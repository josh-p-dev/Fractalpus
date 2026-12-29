"""Behavioral and live HTTP/CLI tests for commute voice memos, local RSS feed, and /btw inbox."""

from __future__ import annotations

import argparse
import json
import subprocess
import urllib.error
import urllib.request
import wave
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from fractalpus.bandwidth.btw_inbox import (
    ack_btw_note,
    add_btw_note,
    clear_btw_notes,
    collect_pending_decisions,
    drain_pending_btw_notes,
    format_btw_checkpoint_banner,
    list_btw_notes,
    resolve_btw_note,
)
from fractalpus.commands import get_command_spec
from fractalpus.commands.btw_cmd import dispatch_btw
from fractalpus.commands.podcast_cmd import register_parser as register_podcast_parser
from fractalpus.podcast.rss_feed_server import (
    ITUNES_NS,
    discover_episodes,
    render_terminal_qr,
    start_server,
)
from fractalpus.smartscripts.library.media_packs import (
    build_commute_digest,
    is_spoken_clean,
    run_media_voice_memo,
)


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        check=True,
        capture_output=True,
        text=True,
    )


def _init_git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "dev@example.com")
    _git(repo, "config", "user.name", "Dev User")

    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Add initial service bootstrap (#1230)")

    (repo / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(
        repo,
        "commit",
        "-m",
        "Ship retry fix (#1234) 1a2b3c4d https://example.com/pr/1234 --strict-retry src/core.py",
    )
    return repo


def _write_pcm_wav(path: Path, *, duration_seconds: float = 1.0, sample_rate: int = 8000) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = max(1, int(duration_seconds * sample_rate))
    # Simple non-empty 16-bit mono PCM silence/tone pattern
    frame_bytes = b"\x00\x00" * n_frames
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frame_bytes)
    return path.read_bytes()


def _http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, resp_headers, resp.read()
    except urllib.error.HTTPError as exc:
        resp_headers = {k.lower(): v for k, v in exc.headers.items()}
        body = exc.read()
        return exc.code, resp_headers, body


class _UnavailableProvider:
    kind = "local"

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": "fake_missing",
            "kind": "local",
            "available": False,
            "cost_tier": "local_free",
            "reason": "missing_binary",
        }

    def synthesize_cues(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("Unavailable provider must not be called")


class _RealWavWriterProvider:
    kind = "local"

    def probe(self) -> dict[str, Any]:
        return {
            "provider_id": "wav_writer",
            "kind": "local",
            "available": True,
            "cost_tier": "local_free",
            "reason": "ready",
        }

    def synthesize_cues(
        self,
        cues: dict[str, Any],
        out_dir: str | Path,
        voice_map: dict[str, str],
        *,
        speed: float = 1.0,
    ) -> dict[str, Any]:
        del voice_map, speed
        target_dir = Path(out_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        wav_path = target_dir / "memo.wav"
        _write_pcm_wav(wav_path, duration_seconds=0.5, sample_rate=8000)
        chapter_id = str(cues["chapters"][0]["id"])
        return {
            "ok": True,
            "provider_id": "wav_writer",
            "provider_kind": "local",
            "actual_duration_seconds": 0.5,
            "chapters": [{"id": chapter_id, "wav_path": str(wav_path)}],
        }


# ---------------------------------------------------------------------------
# 1. media-voice-memo & commute digest
# ---------------------------------------------------------------------------


def test_voice_memo_no_filler_and_spoken_clean(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)
    res = run_media_voice_memo(repo, topic="Commute rollout", commit_limit=10)
    assert res["ok"] is True
    assert "filler_reflections" not in res["metrics"]
    assert "filler_reflections" not in res["markdown"]

    spoken = res["markdown"].split("## Spoken Script", 1)[1].strip()
    assert "In practical terms, this change strengthens" not in spoken
    assert is_spoken_clean(spoken) is True
    assert "https://example.com" not in spoken
    assert "1a2b3c4d" not in spoken
    assert "--strict-retry" not in spoken
    assert "src/core.py" not in spoken


def test_voice_memo_audio_fails_closed_when_provider_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path)
    out_dir = tmp_path / "audio_fail"

    import fractalpus.podcast.tts_providers.router as tts_router

    monkeypatch.setattr(
        tts_router,
        "build_default_providers",
        lambda: {"fake_missing": _UnavailableProvider()},
    )
    res = run_media_voice_memo(
        repo,
        topic="Fail closed check",
        synthesize_audio=True,
        audio_out_dir=out_dir,
        tts_provider="fake_missing",
    )
    assert res["ok"] is False
    assert res["metrics"]["audio_requested"] is True
    assert res["metrics"]["audio_ok"] is False
    assert res["metrics"]["audio_bytes"] == 0
    assert res["metrics"]["audio_path"] is None
    assert not list(out_dir.glob("*.wav"))


def test_voice_memo_audio_succeeds_with_real_wav_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_git_repo(tmp_path)
    out_dir = tmp_path / "audio_ok"

    import fractalpus.podcast.tts_providers.router as tts_router

    monkeypatch.setattr(
        tts_router,
        "build_default_providers",
        lambda: {"wav_writer": _RealWavWriterProvider()},
    )
    res = run_media_voice_memo(
        repo,
        topic="Real wav check",
        synthesize_audio=True,
        audio_out_dir=out_dir,
        tts_provider="wav_writer",
    )
    assert res["ok"] is True
    assert res["metrics"]["audio_ok"] is True
    assert res["metrics"]["audio_bytes"] > 44
    assert res["metrics"]["audio_duration_seconds"] > 0
    assert res["metrics"]["audio_path"].endswith("memo.wav")
    wav_path = out_dir / "memo.wav"
    assert wav_path.is_file()
    assert wav_path.stat().st_size == res["metrics"]["audio_bytes"]


def test_build_commute_digest_clean_and_with_real_btw_blocker(tmp_path: Path) -> None:
    repo = _init_git_repo(tmp_path)

    clean = build_commute_digest(repo, days=7)
    assert clean["ok"] is True
    finding = clean["findings"][0]
    assert clean["metrics"]["commit_count"] == 2
    assert "#1234" in finding["merged_prs"]
    assert "#1230" in finding["merged_prs"]
    assert finding["blockers"] == []
    assert clean["metrics"]["blocker_count"] == 0
    assert finding["spoken_clean_verified"] is True

    # Add a real high-priority / needs_reply blocker via add_btw_note
    add_btw_note(
        "Approve DNS cutover before Friday?",
        repo_root=repo,
        priority="high",
        needs_reply=True,
    )
    with_blocker = build_commute_digest(repo, days=7)
    b_finding = with_blocker["findings"][0]
    assert with_blocker["metrics"]["blocker_count"] == 1
    assert "Approve DNS cutover before Friday?" in b_finding["blockers"]


# ---------------------------------------------------------------------------
# 2. Private Local/LAN RSS 2.0 + iTunes Feed Server
# ---------------------------------------------------------------------------


def test_rss_feed_discovery_http_ranges_security_and_qr(tmp_path: Path) -> None:
    ep_dir = tmp_path / "episodes"
    wav_path = ep_dir / "commute_ep1.wav"
    wav_bytes = _write_pcm_wav(wav_path, duration_seconds=1.0, sample_rate=8000)
    wav_path.with_suffix(".json").write_text(
        json.dumps(
            {
                "title": "Morning Commute Briefing",
                "description": "Concise update from disk.",
            }
        ),
        encoding="utf-8",
    )
    _write_pcm_wav(ep_dir / ".hidden.wav", duration_seconds=0.5, sample_rate=8000)

    discovered = discover_episodes(ep_dir)
    assert len(discovered) == 1
    ep = discovered[0]
    assert ep.title == "Morning Commute Briefing"
    assert ep.description == "Concise update from disk."
    assert ep.length == len(wav_bytes)
    assert ep.duration_seconds == pytest.approx(1.0, abs=0.01)
    assert ep.rel_path == "commute_ep1.wav"

    server, feed_url = start_server(ep_dir, host="127.0.0.1", port=0)
    try:
        base_url = feed_url.rsplit("/feed.xml", 1)[0]

        # GET /feed.xml
        status, headers, body = _http_request(feed_url)
        assert status == 200
        assert "rss+xml" in headers.get("content-type", "")
        xml_text = body.decode("utf-8")
        assert "itunes" in xml_text
        root = ET.fromstring(xml_text)
        enclosure = root.find("./channel/item/enclosure")
        assert enclosure is not None
        assert enclosure.attrib["length"] == str(len(wav_bytes))
        assert enclosure.attrib["type"] == "audio/wav"
        enclosure_url = enclosure.attrib["url"]
        duration_el = root.find(f"./channel/item/{{{ITUNES_NS}}}duration")
        assert duration_el is not None and duration_el.text == "00:01"

        # GET /health
        h_status, _, h_body = _http_request(f"{base_url}/health")
        assert h_status == 200
        h_json = json.loads(h_body.decode("utf-8"))
        assert h_json["ok"] is True
        assert h_json["episodes"] == 1
        assert h_json["local_only"] is True

        # Full GET enclosure
        f_status, f_headers, f_body = _http_request(enclosure_url)
        assert f_status == 200
        assert int(f_headers["content-length"]) == len(wav_bytes)
        assert f_body == wav_bytes

        # Range: bytes=0-63
        r_status, r_headers, r_body = _http_request(
            enclosure_url,
            headers={"Range": "bytes=0-63"},
        )
        assert r_status == 206
        assert r_headers["content-range"] == f"bytes 0-63/{len(wav_bytes)}"
        assert int(r_headers["content-length"]) == 64
        assert r_body == wav_bytes[:64]

        # Suffix range: bytes=-32
        s_status, s_headers, s_body = _http_request(
            enclosure_url,
            headers={"Range": "bytes=-32"},
        )
        assert s_status == 206
        assert int(s_headers["content-length"]) == 32
        assert s_body == wav_bytes[-32:]

        # Out-of-bounds range -> 416
        oob_status, _, _ = _http_request(
            enclosure_url,
            headers={"Range": f"bytes={len(wav_bytes) + 100}-{len(wav_bytes) + 200}"},
        )
        assert oob_status == 416

        # HEAD enclosure
        hd_status, hd_headers, hd_body = _http_request(enclosure_url, method="HEAD")
        assert hd_status == 200
        assert int(hd_headers["content-length"]) == len(wav_bytes)
        assert hd_body == b""

        # Path traversal & hidden file protection
        for bad_path in (
            "/episodes/../../etc/passwd",
            "/episodes/%2e%2e/%2e%2e/etc/passwd",
            "/episodes/.hidden.wav",
        ):
            b_status, _, _ = _http_request(f"{base_url}{bad_path}")
            assert b_status in {403, 404}

        # QR / ASCII card rendering (scannable matrix when `qrcode` is installed, URL card fallback otherwise)
        qr_text = render_terminal_qr("http://127.0.0.1:8787/feed.xml")
        assert qr_text.strip() != ""
        assert (
            "http://127.0.0.1:8787/feed.xml" in qr_text
            or "█" in qr_text
            or "▀" in qr_text
        )
    finally:
        server.stop()


def test_podcast_cmd_parser_registers_serve_feed_and_commute_briefing() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_podcast_parser(sub)

    args_feed = parser.parse_args(["podcast", "serve-feed", "--port", "9001", "--lan", "--qr"])
    assert args_feed.podcast_cmd == "serve-feed"
    assert args_feed.port == 9001
    assert args_feed.lan is True
    assert args_feed.qr is True

    args_commute = parser.parse_args(
        ["podcast", "commute-briefing", "--days", "3", "--no-render", "--topic", "Morning"]
    )
    assert args_commute.podcast_cmd == "commute-briefing"
    assert args_commute.days == 3
    assert args_commute.no_render is True
    assert args_commute.topic == "Morning"


# ---------------------------------------------------------------------------
# 3. /btw Non-Blocking Side-Channel & Human Decision Inbox
# ---------------------------------------------------------------------------


def test_btw_inbox_lifecycle_and_malformed_jsonl_resilience(tmp_path: Path) -> None:
    inbox_file = tmp_path / ".ops" / "btw_inbox.jsonl"
    inbox_file.parent.mkdir(parents=True, exist_ok=True)
    inbox_file.write_text("{not valid json\n\n42\n", encoding="utf-8")

    n1 = add_btw_note("Keep logs concise", repo_root=tmp_path, target="l2-api")
    n2 = add_btw_note(
        "Ship dark mode today?",
        repo_root=tmp_path,
        priority="high",
        needs_reply=True,
    )
    assert n1["status"] == "pending"
    assert n2["needs_reply"] is True

    pending = list_btw_notes(repo_root=tmp_path)
    assert len(pending) == 2

    banner = format_btw_checkpoint_banner(pending)
    assert n1["id"] in banner
    assert "Keep logs concise" in banner
    assert "l2-api" in banner

    acked = ack_btw_note(n1["id"], repo_root=tmp_path)
    assert acked is not None and acked["status"] == "acked"

    resolved = resolve_btw_note(n2["id"], "Ship tomorrow", repo_root=tmp_path)
    assert resolved["status"] == "resolved"
    assert resolved["reply"] == "Ship tomorrow"

    assert list_btw_notes(repo_root=tmp_path) == []
    assert len(list_btw_notes(repo_root=tmp_path, include_all=True)) == 2

    n3 = add_btw_note("Run smoke check", repo_root=tmp_path, target="qa")
    drained = drain_pending_btw_notes(repo_root=tmp_path, target="qa", mark_acked=True)
    assert [d["id"] for d in drained] == [n3["id"]]
    assert list_btw_notes(repo_root=tmp_path) == []

    removed = clear_btw_notes(repo_root=tmp_path)
    assert removed == 3
    assert list_btw_notes(repo_root=tmp_path, include_all=True) == []


def test_collect_pending_decisions_aggregates_and_resolves_external_ids(tmp_path: Path) -> None:
    empty = collect_pending_decisions(repo_root=tmp_path)
    assert empty["count"] == 0
    assert empty["headline"] == "0 Decisions Waiting on You"

    # 1. Pending needs_reply /btw note
    add_btw_note(
        "Approve schema bump?",
        repo_root=tmp_path,
        priority="high",
        needs_reply=True,
    )

    # 2. Tier-B Ghost Hands pause JSON
    ops_dir = tmp_path / ".ops"
    (ops_dir / "cul_pauses.json").write_text(
        json.dumps(
            {
                "pauses": [
                    {
                        "id": "pay-1",
                        "status": "paused",
                        "title": "Confirm checkout payment",
                        "detail": "Waiting for human approval",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    # 3. Blocked SHIFT_HANDOFF.json
    shift_dir = ops_dir / "shifts" / "shift-alpha"
    shift_dir.mkdir(parents=True, exist_ok=True)
    (shift_dir / "SHIFT_HANDOFF.json").write_text(
        json.dumps(
            {
                "status": "blocked",
                "summary": "Need prod token rotation",
                "blocker": "Expired credential",
            }
        ),
        encoding="utf-8",
    )

    # 4. Urgent inbox item
    urgent_dir = ops_dir / "urgent_inbox"
    urgent_dir.mkdir(parents=True, exist_ok=True)
    (urgent_dir / "alert1.json").write_text(
        json.dumps(
            {
                "id": "alert1",
                "title": "Disk usage at 95%",
                "detail": "Cleanup needed",
            }
        ),
        encoding="utf-8",
    )

    payload = collect_pending_decisions(repo_root=tmp_path)
    assert payload["count"] == 4
    assert payload["headline"] == "4 Decisions Waiting on You"
    for item in payload["decisions"]:
        assert item["resolve_command"].startswith("fractalpus btw resolve ")

    # Resolving an external shift decision removes it from subsequent checks
    resolve_btw_note("shift:shift-alpha", "Rotated", repo_root=tmp_path)
    after = collect_pending_decisions(repo_root=tmp_path)
    assert after["count"] == 3
    assert after["headline"] == "3 Decisions Waiting on You"
    assert all(d["id"] != "shift:shift-alpha" for d in after["decisions"])


def test_btw_cli_autodiscovery_and_dispatch_e2e(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = get_command_spec("btw")
    assert spec is not None
    assert spec.name == "btw"
    assert spec.dispatch is dispatch_btw

    # Shorthand add
    rc_add = dispatch_btw(["prioritize mobile layout", "--repo", str(tmp_path), "--json"])
    assert rc_add == 0
    added = json.loads(capsys.readouterr().out)
    assert added["ok"] is True
    assert (tmp_path / ".ops" / "btw_inbox.jsonl").is_file()

    # List returns the pending note
    rc_list = dispatch_btw(["list", "--repo", str(tmp_path), "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert listed["ok"] is True
    assert listed["count"] == 1
    assert listed["notes"][0]["note"] == "prioritize mobile layout"

    # Decisions is 0 when no reply is needed
    rc_dec0 = dispatch_btw(["decisions", "--repo", str(tmp_path), "--json"])
    assert rc_dec0 == 0
    dec0 = json.loads(capsys.readouterr().out)
    assert dec0["count"] == 0
    assert dec0["headline"] == "0 Decisions Waiting on You"

    # Add a needs-reply note -> 1 Decision Waiting on You
    rc_add_r = dispatch_btw(
        ["Deploy tonight?", "--needs-reply", "--repo", str(tmp_path), "--json"]
    )
    assert rc_add_r == 0
    added_r = json.loads(capsys.readouterr().out)
    decision_id = added_r["note"]["id"]

    rc_dec1 = dispatch_btw(["decisions", "--repo", str(tmp_path), "--json"])
    assert rc_dec1 == 0
    dec1 = json.loads(capsys.readouterr().out)
    assert dec1["count"] == 1
    assert dec1["headline"] == "1 Decision Waiting on You"

    # Resolve -> back to 0 Decisions Waiting on You
    rc_res = dispatch_btw(
        ["resolve", decision_id, "--reply", "Wait until morning", "--repo", str(tmp_path), "--json"]
    )
    assert rc_res == 0
    _ = json.loads(capsys.readouterr().out)

    rc_dec2 = dispatch_btw(["decisions", "--repo", str(tmp_path), "--json"])
    assert rc_dec2 == 0
    dec2 = json.loads(capsys.readouterr().out)
    assert dec2["count"] == 0
    assert dec2["headline"] == "0 Decisions Waiting on You"
