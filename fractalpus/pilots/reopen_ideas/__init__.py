"""Reopen Ideas intake pilot — mines deferred ADRs, blocked TODOs, and graveyard notes.

Reuses ``fractalpus.reopen_radar`` storage and schema directly.
"""

from __future__ import annotations

from fractalpus.pilots.reopen_ideas.intake_engine import (
    DEFAULT_S2_MODEL,
    IntakeReport,
    ReopenIdeaV1,
    compute_intake_fingerprint,
    extract_predicates_s0,
    ingest_reopen_ideas,
    mine_adr_files,
    mine_graveyard_notes,
    mine_repo_ideas,
    mine_todo_blocked,
    scan_and_ingest,
    status_summary,
)

__all__ = [
    "DEFAULT_S2_MODEL",
    "IntakeReport",
    "ReopenIdeaV1",
    "compute_intake_fingerprint",
    "extract_predicates_s0",
    "ingest_reopen_ideas",
    "mine_adr_files",
    "mine_graveyard_notes",
    "mine_repo_ideas",
    "mine_todo_blocked",
    "scan_and_ingest",
    "status_summary",
]
