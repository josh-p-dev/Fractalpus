"""Behavioral tests for podcast glossary normalization & RSS feed server hygiene."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest

from fractalpus.podcast.glossary import (
    DEFAULT_PRONUNCIATION_GLOSSARY,
    apply_glossary_to_cuesheet,
    apply_pronunciation_glossary,
    load_pronunciation_glossary,
)
from fractalpus.podcast.rss_feed_server import (
    Episode,
    PodcastFeedServer,
    _coerce_pub_date,
    build_rss_feed_xml,
    start_server,
)


class TestGlossaryNormalization:
    def test_default_glossary_and_overrides(self, tmp_path: Path) -> None:
        glossary_file = tmp_path / "glossary.json"
        glossary_file.write_text('{"TTS": "text to speech", "  ": "skip"}', encoding="utf-8")

        loaded = load_pronunciation_glossary(
            overrides={"CLI": "command line"},
            glossary_path=glossary_file,
        )
        assert loaded["TTS"] == "text to speech"
        assert loaded["CLI"] == "command line"
        assert loaded["Fractalpus"] == DEFAULT_PRONUNCIATION_GLOSSARY["Fractalpus"]

    def test_unicode_nfc_smart_quotes_and_special_spaces(self) -> None:
        # Decomposed e + combining acute accent, smart quotes, NBSP, zero-width space.
        raw = "Use \u201cEBU\u00a0R128\u201d with A\u200bPI & caf\u0065\u0301 \u2019s CLI."
        result = apply_pronunciation_glossary(raw)
        assert "E-B-U R one-twenty-eight" in result
        assert "A-P-I" in result
        assert "C-L-I" in result
        assert "caf\u00e9" in result
        assert "\u201c" not in result
        assert "\u201d" not in result
        assert "\u2019" not in result
        assert "\u200b" not in result
        assert "\u00a0" not in result

    def test_multi_word_longest_match_and_no_rescan(self) -> None:
        glossary = {
            "Smart": "SMART-SHORT",
            "Smart Scripts": "Smart-Scripts-Long",
            "foo": "bar foo",
        }
        result = apply_pronunciation_glossary("Smart   Scripts and foo!", glossary)
        assert result == "Smart-Scripts-Long and bar foo!"

    def test_punctuation_and_empty_inputs(self) -> None:
        assert apply_pronunciation_glossary("") == ""
        assert apply_pronunciation_glossary("Run (CLI), API; TTS.") == (
            "Run (C-L-I), A-P-I; T-T-S."
        )
        assert apply_pronunciation_glossary("Fractalpus", {}) == "Fractalpus"

    def test_cuesheet_application(self) -> None:
        cuesheet = {
            "chapters": [
                {"segments": [{"text": "Hello\u00a0Fractalpus CLI"}]},
            ],
            "segments": [{"text": "EBU   R128 check"}],
        }
        updated = apply_glossary_to_cuesheet(cuesheet)
        assert updated["glossary_applied"] is True
        assert updated["glossary_replacements_count"] == 3
        assert updated["chapters"][0]["segments"][0]["text"] == "Hello Fractal-pus C-L-I"
        assert updated["chapters"][0]["segments"][0]["original_text"] == "Hello\u00a0Fractalpus CLI"
        assert updated["segments"][0]["text"] == "E-B-U R one-twenty-eight check"


class TestRssFeedHygiene:
    def _make_episode(
        self,
        *,
        title: str = "Episode 1",
        description: str = "Desc",
        pub_date: str = "2026-01-01T12:00:00Z",
        mtime: float = 1700000000.0,
    ) -> Episode:
        return Episode(
            rel_path="ep1.mp3",
            file_path=Path("ep1.mp3"),
            title=title,
            description=description,
            mime_type="audio/mpeg",
            length=1234,
            guid="abc123",
            pub_date=pub_date,
            mtime=mtime,
        )

    def test_xml_control_char_stripping_and_escaping(self) -> None:
        ep = self._make_episode(
            title="Bad\x00Title\x0bWith\x1fCtrl & <tags>",
            description="Line\x07one\x0c <script>alert(1)</script> & more",
        )
        xml_text = build_rss_feed_xml(
            [ep],
            "http://127.0.0.1:8787",
            title="Feed\x08Title",
            description="Feed\x7fDesc",
        )
        for ch in ("\x00", "\x07", "\x08", "\x0b", "\x0c", "\x1f", "\x7f"):
            assert ch not in xml_text
        root = ET.fromstring(xml_text)
        item = root.find("./channel/item")
        assert item is not None
        assert item.findtext("title") == "BadTitleWithCtrl & <tags>"
        assert item.findtext("description") == "Lineone <script>alert(1)</script> & more"

    def test_rfc2822_pub_date_sanitization(self) -> None:
        fallback = 1700000000.0
        # Valid ISO
        assert parsedate_to_datetime(_coerce_pub_date("2026-05-01T10:30:00Z", fallback))
        # Valid RFC-2822
        assert parsedate_to_datetime(
            _coerce_pub_date("Fri, 01 May 2026 10:30:00 GMT", fallback)
        )
        # Malformed/injected string must never leak through
        sanitized = _coerce_pub_date("<script>bad</script>", fallback)
        assert "<script>" not in sanitized
        assert parsedate_to_datetime(sanitized)
        # Booleans must fall back safely
        assert parsedate_to_datetime(_coerce_pub_date(True, fallback))

        ep = self._make_episode(pub_date="not-a-date</pubDate><evil/>", mtime=fallback)
        xml_text = build_rss_feed_xml([ep], "http://127.0.0.1:8787")
        root = ET.fromstring(xml_text)
        pub_date_text = root.findtext("./channel/item/pubDate")
        assert pub_date_text is not None
        assert "<evil" not in pub_date_text
        assert parsedate_to_datetime(pub_date_text)

    def test_no_machine_local_path_leakage_in_rss(self) -> None:
        win_path = "C:" + "\\Users\\" + "alice" + "\\secret\\notes.txt"
        win_slash_path = "D:" + "/work/" + "repo" + "/audio.mp3"
        mac_path = "/Users" + "/bob/" + "podcasts/ep1.mp3"
        linux_path = "/home" + "/carol/" + "recordings/ep1.mp3"

        ep = self._make_episode(
            title=f"From {win_path}",
            description=f"See {win_slash_path}, {mac_path}, and {linux_path}.",
        )
        xml_text = build_rss_feed_xml(
            [ep],
            "http://127.0.0.1:8787",
            description=f"Root {mac_path}",
        )
        for leaked in (win_path, win_slash_path, mac_path, linux_path):
            assert leaked not in xml_text
        assert "[local-path]" in xml_text

    @pytest.mark.parametrize("bad_host", ["0.0.0.0", "192." + "168.1.5", "example.com", ""])
    def test_rejects_non_loopback_bind_hosts(self, tmp_path: Path, bad_host: str) -> None:
        with pytest.raises(ValueError, match="Non-loopback"):
            PodcastFeedServer((bad_host, 0), tmp_path)
        with pytest.raises(ValueError, match="Non-loopback"):
            start_server(tmp_path, host=bad_host, port=0)

    def test_rejects_lan_flag(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError, match="LAN binding is disabled"):
            start_server(tmp_path, lan=True, port=0)

    def test_allows_loopback_server_lifecycle(self, tmp_path: Path) -> None:
        server, feed_url = start_server(tmp_path, host="127.0.0.1", port=0)
        try:
            assert feed_url.startswith("http://127.0.0.1:")
            assert server.server_address[0] == "127.0.0.1"
        finally:
            server.stop()
