"""Exercise ownership at the squad boundary using concrete path witnesses."""

from fnmatch import fnmatchcase

import pytest

from fractalpus.specialization import SquadBlueprintV1, validate_squad_blueprint_disjointness
from fractalpus.squads.speciation_engine import SpeciationEngine


def _birth(*patterns: str) -> SquadBlueprintV1:
    return SpeciationEngine().birth_squad(
        "docs-squad", domain_signature="docs", builder_globs=patterns
    )


@pytest.mark.parametrize(
    "patterns",
    [
        ("docs/{archive,live}/**", "docs/archive/**"),
        ("docs/archive/**", "docs/{archive,live}/**"),
        ("docs/**", "docs/{archive,live}/**"),
        ("docs/{archive,live}/**",),
    ],
)
def test_birth_rejects_braces_before_collapsing_ownership(patterns: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="brace"):
        _birth(*patterns)


def test_stored_blueprint_rejects_brace_writers() -> None:
    blueprint = {
        "members": [
            {"slot_suffix": "docs", "owned_globs": ["docs/{archive,live}/**"]},
            {"slot_suffix": "history", "owned_globs": ["docs/archive/**"]},
        ],
    }
    valid, errors = validate_squad_blueprint_disjointness(blueprint)
    assert not valid
    assert "docs/{archive,live}/**" in errors[0]


@pytest.mark.parametrize(
    "patterns",
    [("docs/a*.md", "docs/*b.md"), ("docs/*b.md", "docs/a*.md")],
)
def test_partial_overlap_cannot_drop_unique_files(patterns: tuple[str, str]) -> None:
    # Both patterns claim ab.md. Dropping either loses a.md or b.md.
    with pytest.raises(ValueError, match="overlap") as error:
        _birth(*patterns)
    assert all(pattern in str(error.value) for pattern in patterns)


def test_case_alias_does_not_prove_containment() -> None:
    with pytest.raises(ValueError, match="overlap"):
        _birth("docs/**", "Docs/archive/**")


def test_hidden_directory_ownership_is_distinct() -> None:
    squad = _birth("./.docs/**", "docs/**")
    owners = [m.owned_globs for m in squad.members if m.base_role == "builder"]
    assert sorted(owners) == [(".docs/**",), ("docs/**",)]


@pytest.mark.parametrize(
    "patterns",
    [
        ("docs/**", "docs/archive/**"),
        (r"docs\archive\**", r"docs\**"),
        ("docs/a*.md", "docs/*b.md", "docs/**"),
    ],
)
def test_directory_containment_preserves_one_writer_per_file(patterns: tuple[str, ...]) -> None:
    squad = _birth(*patterns, "src/**")
    owners = [m.owned_globs for m in squad.members if m.base_role == "builder"]
    assert sorted(owners) == [("docs/**",), ("src/**",)]
    for path in ("docs/archive/old.md", "docs/a.md", "docs/b.md", "docs/ab.md", "src/main.py"):
        assert sum(any(fnmatchcase(path, glob) for glob in globs) for globs in owners) == 1
