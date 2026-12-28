"""Behavioral contract tests for docs/DOCTRINE.json and docs/DOCTRINE.md."""

from __future__ import annotations

import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCTRINE_JSON = REPO_ROOT / "docs" / "DOCTRINE.json"
DOCTRINE_MD = REPO_ROOT / "docs" / "DOCTRINE.md"

FORBIDDEN_KEYS = {"regex_patterns", "keyword_blacklist", "keyword_blacklists"}
REQUIRED_TOP_LEVEL_KEYS = {
    "schema_version",
    "generated_utc",
    "repo",
    "coverage_receipt",
    "principles",
}
REQUIRED_PRINCIPLE_KEYS = {
    "doctrine_id",
    "slug",
    "title",
    "principle",
    "anti_pattern",
    "generator_reasoning",
    "known_flattening_modes",
    "constituent_channel",
    "three_gear_division",
    "audit_question",
    "rubric",
    "repetition_rank",
    "repetition_count",
    "status",
}
REQUIRED_THREE_GEAR_KEYS = {"system_0", "system_1", "system_2"}
REQUIRED_RUBRIC_KEYS = {"aligned", "violation", "escalate"}


def _load_doctrine() -> dict:
    assert DOCTRINE_JSON.is_file(), f"Missing {DOCTRINE_JSON}"
    return json.loads(DOCTRINE_JSON.read_text(encoding="utf-8"))


def _assert_no_forbidden_keys(obj: object, path: str = "$") -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            assert key not in FORBIDDEN_KEYS, f"Forbidden key {key!r} found at {path}"
            _assert_no_forbidden_keys(value, f"{path}.{key}")
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            _assert_no_forbidden_keys(item, f"{path}[{idx}]")


def test_schema_and_coverage_receipt() -> None:
    data = _load_doctrine()
    missing = REQUIRED_TOP_LEVEL_KEYS - set(data.keys())
    assert not missing, f"Missing top-level keys: {sorted(missing)}"
    assert data["schema_version"] == "DoctrineRegistryV1"
    assert data["repo"] == "josh-p-dev/Fractalpus"

    receipt = data["coverage_receipt"]
    assert isinstance(receipt["records_read"], int) and receipt["records_read"] > 0
    assert receipt["records_read"] == receipt["total_records"]
    assert receipt["truncated_bytes"] == 0
    assert receipt["airgap_ok"] is True
    assert receipt["s1_model"] == "jev-1.16.0"
    assert receipt["s2_model"] == "deepseek/deepseek-v4.1-flash-1214:floor"
    assert isinstance(receipt["sources"], list) and len(receipt["sources"]) > 0


def test_no_regex_or_keyword_blacklist_fields() -> None:
    data = _load_doctrine()
    _assert_no_forbidden_keys(data)


def test_principles_structure_and_armor_fields() -> None:
    data = _load_doctrine()
    principles = data["principles"]
    assert isinstance(principles, list) and len(principles) >= 10

    seen_ids: set[str] = set()
    seen_slugs: set[str] = set()

    for idx, item in enumerate(principles):
        missing = REQUIRED_PRINCIPLE_KEYS - set(item.keys())
        assert not missing, f"Principle[{idx}] missing keys: {sorted(missing)}"

        doc_id = item["doctrine_id"]
        slug = item["slug"]
        assert doc_id not in seen_ids, f"Duplicate doctrine_id: {doc_id}"
        assert slug not in seen_slugs, f"Duplicate slug: {slug}"
        seen_ids.add(doc_id)
        seen_slugs.add(slug)

        for text_field in (
            "title",
            "principle",
            "anti_pattern",
            "generator_reasoning",
            "constituent_channel",
            "audit_question",
            "status",
        ):
            val = item[text_field]
            assert isinstance(val, str) and val.strip(), f"{doc_id}.{text_field} must be non-empty"

        flattening = item["known_flattening_modes"]
        assert isinstance(flattening, list) and len(flattening) >= 1
        assert all(isinstance(mode, str) and mode.strip() for mode in flattening)

        gears = item["three_gear_division"]
        assert set(gears.keys()) >= REQUIRED_THREE_GEAR_KEYS
        for gear_key in REQUIRED_THREE_GEAR_KEYS:
            assert isinstance(gears[gear_key], str) and gears[gear_key].strip()

        rubric = item["rubric"]
        assert set(rubric.keys()) >= REQUIRED_RUBRIC_KEYS
        for rubric_key in REQUIRED_RUBRIC_KEYS:
            assert isinstance(rubric[rubric_key], str) and rubric[rubric_key].strip()

        assert isinstance(item["repetition_rank"], int) and item["repetition_rank"] >= 1
        assert isinstance(item["repetition_count"], int) and item["repetition_count"] >= 1


def test_airgap_no_local_paths_or_secrets() -> None:
    for path in (DOCTRINE_JSON, DOCTRINE_MD):
        text = path.read_text(encoding="utf-8")
        lowered = text.lower()
        assert "c:\\users\\" not in lowered, f"Local Windows path leaked in {path.name}"
        assert "onedrive\\desktop" not in lowered, f"OneDrive Desktop path leaked in {path.name}"
        assert "fractalpus_jev_key" not in lowered, f"Key filename leaked in {path.name}"
        assert "/home/" not in lowered, f"Local POSIX home path leaked in {path.name}"


def test_doctrine_md_matches_doctrine_json() -> None:
    data = _load_doctrine()
    assert DOCTRINE_MD.is_file(), f"Missing {DOCTRINE_MD}"
    md_text = DOCTRINE_MD.read_text(encoding="utf-8")

    assert data["schema_version"] in md_text
    assert data["repo"] in md_text
    for item in data["principles"]:
        assert item["doctrine_id"] in md_text, f"Missing {item['doctrine_id']} in DOCTRINE.md"
        assert item["title"] in md_text, f"Missing title for {item['doctrine_id']} in DOCTRINE.md"
        assert item["audit_question"] in md_text, f"Missing audit_question for {item['doctrine_id']} in DOCTRINE.md"


def test_core_mantra_verbatim_sync() -> None:
    expected_stanzas = [
        [
            "Friction is a gift.",
            "Hone autonomic reflex.",
            "Improve through the work.",
        ],
        [
            "Channel the water.",
            "Up hill is the only way.",
            "Physics, not wishes.",
        ],
        [
            "Signal-to-noisemaxx.",
            "Snoop does not roll his own joints.",
            "There's a guy for that.",
        ],
        [
            "Go deep, go wide. Do.",
            "Reduce, Reuse, Recycle.",
            "Take the wheel and drive.",
        ],
    ]
    expected_verbatim = "\n\n".join("\n".join(stanza) for stanza in expected_stanzas)

    data = _load_doctrine()
    assert "core_mantra" in data, "Missing core_mantra in DOCTRINE.json"
    mantra = data["core_mantra"]
    assert mantra["schema_version"] == "CoreMantraV1"
    assert mantra["authority"] == "founder_anchored"
    assert mantra["status"] == "active"
    assert mantra["stanzas"] == expected_stanzas
    assert len(mantra["stanzas"]) == 4
    assert sum(len(s) for s in mantra["stanzas"]) == 12
    assert mantra["verbatim"] == expected_verbatim

    md_text = DOCTRINE_MD.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert mantra["title"] in md_text
    assert expected_verbatim in md_text
