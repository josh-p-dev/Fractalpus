"""Behavioral and regression tests for ES-3 #8833 memory monolith strangler extraction."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus import federated_tablets as ft
from fractalpus import memory_cone_injector as mci
from fractalpus.memory_cells import cone_and_tablet_helpers as helpers

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# Import-order isolation (zero circular imports)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "import_stmt",
    [
        "import fractalpus.memory_cells.cone_and_tablet_helpers",
        "import fractalpus.memory_cone_injector, fractalpus.federated_tablets",
        "import fractalpus.federated_tablets, fractalpus.memory_cone_injector",
        (
            "import fractalpus.memory_cells.cone_and_tablet_helpers, "
            "fractalpus.memory_cone_injector, fractalpus.federated_tablets"
        ),
    ],
)
def test_import_orders_have_no_circular_errors(import_stmt: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-c", import_stmt],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr: {proc.stderr}"


def test_helper_cell_has_no_monolith_imports_or_py311_utc() -> None:
    src_path = REPO_ROOT / "fractalpus" / "memory_cells" / "cone_and_tablet_helpers.py"
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert "memory_cone_injector" not in alias.name
                assert "federated_tablets" not in alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert "memory_cone_injector" not in mod
            assert "federated_tablets" not in mod
            if mod == "datetime":
                for alias in node.names:
                    assert alias.name != "UTC"

    line_count = len(source.splitlines())
    assert line_count >= 200


# ---------------------------------------------------------------------------
# Backward-compatible re-exports identity
# ---------------------------------------------------------------------------


def test_reexports_identity_memory_cone_injector() -> None:
    names = [
        "ScarTrustTier",
        "CANONICAL_UNVERIFIED_TRUST_TIER",
        "UNVERIFIED_TRUST_TIERS",
        "normalize_scar_trust_tier",
        "is_unverified_trust_tier",
        "_parse_positive_int",
        "_extract_max_chars_from_config",
        "_normalize_single_glob",
        "_split_inline_globs",
        "_extract_globs_from_markdown",
        "_safe_cid",
        "_glob_static_prefix",
        "_ancestor_scopes",
        "_paths_overlap",
        "_extract_declared_scopes",
        "_trim_word_boundary",
        "_scar_display_summary",
        "_extract_noul_probability",
        "_percentile",
    ]
    for name in names:
        assert getattr(mci, name) is getattr(helpers, name), f"mismatch for {name}"


def test_reexports_identity_federated_tablets() -> None:
    names = [
        "IntegrityError",
        "canonical_json_bytes",
        "compute_bundle_id",
        "_utc_now_iso",
        "_parse_iso_utc",
        "_require_non_empty_str",
        "_require_str_list",
        "_validate_signature_shape",
        "_is_placeholder_user",
        "_is_valid_ipv4_octets",
        "_signature_message_bytes",
    ]
    for name in names:
        assert getattr(ft, name) is getattr(helpers, name), f"mismatch for {name}"


# ---------------------------------------------------------------------------
# Memory Cone Injector helper behavior
# ---------------------------------------------------------------------------


def test_scar_trust_tier_normalization() -> None:
    assert helpers.normalize_scar_trust_tier(None) == ""
    assert helpers.normalize_scar_trust_tier("  UNVERIFIED ") == "unverified_note"
    assert helpers.normalize_scar_trust_tier("unverified_note") == "unverified_note"
    assert helpers.normalize_scar_trust_tier("Receipt_Verified") == "receipt_verified"
    assert helpers.is_unverified_trust_tier("unverified") is True
    assert helpers.is_unverified_trust_tier("unverified_note") is True
    assert helpers.is_unverified_trust_tier("receipt_verified") is False


def test_parse_positive_int_and_config_budget() -> None:
    assert helpers._parse_positive_int(True) is None
    assert helpers._parse_positive_int(0) is None
    assert helpers._parse_positive_int(-5) is None
    assert helpers._parse_positive_int("42") == 42
    assert helpers._parse_positive_int("abc") is None
    assert helpers._parse_positive_int("  ") is None
    assert helpers._extract_max_chars_from_config({"memory": {"max_cone_injection_chars": 2048}}) == 2048
    assert helpers._extract_max_chars_from_config({"memory_cone_injector": {"max_chars": "1024"}}) == 1024
    assert helpers._extract_max_chars_from_config({"cone_injection_max_chars": 512}) == 512
    assert helpers._extract_max_chars_from_config({}) is None


def test_glob_normalization_and_safety_rejection() -> None:
    assert helpers._normalize_single_glob("./src//pkg/file.py") == "src/pkg/file.py"
    assert helpers._normalize_single_glob("`fractalpus/a.py`") == "fractalpus/a.py"
    assert helpers._normalize_single_glob("/abs/path.py") is None
    assert helpers._normalize_single_glob("../escape.py") is None
    win_abs = "C" + ":\\temp\\x.py"
    assert helpers._normalize_single_glob(win_abs) is None
    assert helpers._normalize_single_glob("has space.py") is None
    assert helpers._normalize_single_glob("") is None


def test_split_inline_and_markdown_globs() -> None:
    assert helpers._split_inline_globs("`a.py, b.py` `c/*.py`") == ["a.py", "b.py", "c/*.py"]
    assert helpers._split_inline_globs('["x/a.py", "y/b.py"]') == ["x/a.py", "y/b.py"]
    assert helpers._split_inline_globs("p.py, q.py; r.py") == ["p.py", "q.py", "r.py"]

    md = (
        "# Brief\n"
        "owned_globs: `src/a.py`, `src/b.py`\n"
        "## Owned Globs\n"
        "- `tests/test_a.py`\n"
        "- docs/guide.md extra note\n"
        "## Other Section\n"
        "- `ignored.py`\n"
    )
    assert helpers._extract_globs_from_markdown(md) == [
        "src/a.py",
        "src/b.py",
        "tests/test_a.py",
        "docs/guide.md",
    ]


def test_safe_cid_and_scope_overlap() -> None:
    assert helpers._safe_cid("..abc/def:123..") == "abc_def_123"
    assert helpers._glob_static_prefix("fractalpus/memory_cells/*.py") == "fractalpus/memory_cells"
    assert helpers._ancestor_scopes("a/b/c") == ["a", "a/b"]

    profile = SimpleNamespace(globs=("fractalpus/memory_cells/*.py",), prefixes=("fractalpus/memory_cells",))
    assert helpers._paths_overlap("fractalpus/memory_cells/foo.py:12:4", profile) is True
    assert helpers._paths_overlap("fractalpus/other/bar.py", profile) is False
    assert helpers._extract_declared_scopes({"globs": ["a.py"], "file": "b.py"}) == ["a.py", "b.py"]


def test_formatting_scoring_and_percentile() -> None:
    assert helpers._trim_word_boundary("short text", 20) == "short text"
    trimmed = helpers._trim_word_boundary("alpha beta gamma delta epsilon", 15)
    assert len(trimmed) <= 15
    assert trimmed.endswith("...")

    rec = SimpleNamespace(payload={"antibody_advice": "  use fallback  "}, summary="orig")
    assert helpers._scar_display_summary(rec) == "use fallback"
    rec2 = SimpleNamespace(payload={}, summary="orig")
    assert helpers._scar_display_summary(rec2) == "orig"

    assert helpers._extract_noul_probability({"probability": 1.4}) == 1.0
    assert helpers._extract_noul_probability({"prob": -0.2}) == 0.0
    assert helpers._extract_noul_probability(0.75) == 0.75
    assert helpers._extract_noul_probability(True) is None
    assert helpers._extract_noul_probability(float("nan")) is None

    assert helpers._percentile([], 50) == 0.0
    assert helpers._percentile([7.0], 95) == 7.0
    assert helpers._percentile([0.0, 10.0, 20.0], 50) == 10.0
    assert helpers._percentile([0.0, 10.0], 25) == 2.5


# ---------------------------------------------------------------------------
# Federated Tablets helper behavior
# ---------------------------------------------------------------------------


def test_canonical_json_and_bundle_id() -> None:
    body = {"b": 1, "a": 2}
    raw = helpers.canonical_json_bytes(body)
    assert raw == b'{"a":2,"b":1}'
    expected = "sha256:" + hashlib.sha256(raw).hexdigest()
    assert helpers.compute_bundle_id(body) == expected

    with pytest.raises(helpers.IntegrityError):
        helpers.canonical_json_bytes({"bad": float("nan")})
    with pytest.raises(helpers.IntegrityError):
        helpers.compute_bundle_id("not-a-mapping")  # type: ignore[arg-type]


def test_utc_and_validators() -> None:
    now_str = helpers._utc_now_iso()
    dt = helpers._parse_iso_utc(now_str, "now")
    assert dt.tzinfo == timezone.utc
    assert isinstance(dt, datetime)

    with pytest.raises(helpers.IntegrityError):
        helpers._parse_iso_utc("2026-01-01T00:00:00+00:00", "ts")
    with pytest.raises(helpers.IntegrityError):
        helpers._require_non_empty_str("   ", "field")
    assert helpers._require_str_list(["a", "b"], "tags", allow_empty=False) == ["a", "b"]
    with pytest.raises(helpers.IntegrityError):
        helpers._require_str_list([], "tags", allow_empty=False)

    valid_hex = "a" * 64
    sig = helpers._validate_signature_shape(
        {"algorithm": "hmac-sha256", "key_id": "k1", "digest": valid_hex}
    )
    assert sig["key_id"] == "k1"
    with pytest.raises(helpers.IntegrityError):
        helpers._validate_signature_shape(
            {"algorithm": "md5", "key_id": "k1", "digest": valid_hex}
        )


def test_hygiene_and_signature_message_helpers() -> None:
    assert helpers._is_placeholder_user("<your-name>") is True
    assert helpers._is_placeholder_user("runner") is True
    assert helpers._is_placeholder_user("alice_prod") is False

    assert helpers._is_valid_ipv4_octets("192.168." + "1.1") is True
    assert helpers._is_valid_ipv4_octets("256.0.0.1") is False
    assert helpers._is_valid_ipv4_octets("1.2.3") is False

    fake_bundle = SimpleNamespace(bundle_id="sha256:" + "0" * 64, unsigned_body=lambda: {"x": 1})
    msg = helpers._signature_message_bytes(fake_bundle)
    assert json.loads(msg.decode("utf-8")) == {
        "bundle_id": "sha256:" + "0" * 64,
        "unsigned_body": {"x": 1},
    }
