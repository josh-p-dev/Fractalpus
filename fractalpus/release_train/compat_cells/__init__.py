"""Cohesive strangler-fig cell modules backing ``fractalpus.release_train.compat_shim``.

Zero circular imports: modules in this package never import
``fractalpus.release_train.compat_shim``. Facade-level monkeypatches are honored
at call time via explicit callback parameters.
"""

from __future__ import annotations

__all__ = [
    "canary_and_gates",
    "controller_phases",
    "controller_runner",
    "lock_and_fs",
    "status_collector",
]
