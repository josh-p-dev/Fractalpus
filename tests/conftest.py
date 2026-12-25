"""Shared pytest fixtures for test isolation."""

from __future__ import annotations

import pytest

_AMBIENT_CI_ENV_VARS = (
    "GITHUB_EVENT_NAME",
    "GITHUB_REF",
    "PR_TITLE",
    "PR_BODY",
    "HEAD_COMMIT_MSG",
    "PR_LABELS",
    "FRACTALPUS_CI_FULL",
)


@pytest.fixture(autouse=True)
def _clear_ambient_ci_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent GitHub Actions ambient env vars from leaking into unit tests."""
    for name in _AMBIENT_CI_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
