"""Cohesive sibling cells for 3-Gear CI Failure Triage (SING-44C).

Module dependency DAG (strictly acyclic):
    constants
      <- s0_parser
      <- graveyard_store (depends on constants, s0_parser)
      <- s1_jev          (depends on constants)
      <- s2_explorer     (depends on constants)
      <- pipeline        (depends on constants, s0_parser, graveyard_store, s1_jev, s2_explorer)
      <- cli             (depends on pipeline, graveyard_store)
"""

from __future__ import annotations
