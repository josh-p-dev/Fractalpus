"""Constants, JS snippets, and dataclass contracts for A/B diff."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from typing import Any

SCHEMA_VERSION = "fractalpus.ghost_hands.ab_diff.v1"


_ALLOWED_TOP_LEVEL_KEYS = frozenset({"assertions"})


_ALLOWED_ASSERTION_KEYS = frozenset(
    {"id", "expected_verdict", "expected", "description", "check", "notes"}
)


_ALLOWED_CHECK_NAMES = frozenset(
    {
        "visibility",
        "dom_state",
        "screenshot",
        "console_errors",
        "network_errors",
        "focus_preservation",
    }
)


_SUPPORTED_JOURNEY_ACTIONS = frozenset({"wait_ready", "click", "type", "eval", "wait"})


DEFAULT_JOURNEY: list[dict[str, Any]] = [{"action": "wait_ready"}]


_VISIBILITY_JS = r"""(() => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    let cur = el;
    while (cur && cur.nodeType === 1) {
      const style = window.getComputedStyle(cur);
      if (style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse') {
        return false;
      }
      if (parseFloat(style.opacity || '1') === 0) {
        return false;
      }
      cur = cur.parentElement;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0;
  };
  const body = document.body;
  const bodyRect = body ? body.getBoundingClientRect() : { width: 0, height: 0 };
  const bodyVisible = isVisible(body);
  const candidates = Array.from(document.querySelectorAll('button, a, input, select, textarea, [role="button"], h1, h2, h3, main'));
  const visibleCount = candidates.filter(isVisible).length;
  const hiddenCount = candidates.length - visibleCount;
  return {
    body_visible: bodyVisible,
    body_width: bodyRect.width,
    body_height: bodyRect.height,
    interactive_total: candidates.length,
    interactive_visible: visibleCount,
    interactive_hidden: hiddenCount,
  };
})()"""


_DOM_STATE_JS = r"""(() => {
  const body = document.body;
  const text = body ? (body.innerText || '') : '';
  return {
    ready_state: document.readyState || '',
    title: document.title || '',
    url: window.location.href || '',
    text_length: text.length,
    text_preview: text.slice(0, 200),
    element_count: document.querySelectorAll('*').length,
  };
})()"""


@dataclass
class TabSnapshot:
    """Captured visual, DOM, console, network, and focus state for one tab."""

    url: str
    role: str
    visibility: dict[str, Any] = field(default_factory=dict)
    dom_state: dict[str, Any] = field(default_factory=dict)
    screenshot_sha256: str = ""
    screenshot_bytes: int = 0
    screenshot_dhash: str = ""
    screenshot_png_bytes: bytes | None = None
    console_errors: list[str] = field(default_factory=list)
    network_errors: list[str] = field(default_factory=list)
    focus_stolen: int = 0
    duration_s: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data.pop("screenshot_png_bytes", None)
        return data


@dataclass
class ABDiffReceipt:
    """Structured A/B diff verification receipt."""

    schema_version: str
    verdict: str
    ok: bool
    baseline_url: str
    candidate_url: str
    focus_stolen: int
    checks: dict[str, dict[str, Any]]
    regressions: list[dict[str, Any]]
    assertions_applied: int
    assertions_path: str | None
    assertion_results: list[dict[str, Any]]
    baseline_snapshot: TabSnapshot
    candidate_snapshot: TabSnapshot

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "verdict": self.verdict,
            "ok": self.ok,
            "baseline_url": self.baseline_url,
            "candidate_url": self.candidate_url,
            "focus_stolen": self.focus_stolen,
            "checks": self.checks,
            "regressions": self.regressions,
            "assertions_applied": self.assertions_applied,
            "assertions_path": self.assertions_path,
            "assertion_results": self.assertion_results,
            "baseline_snapshot": self.baseline_snapshot.to_dict(),
            "candidate_snapshot": self.candidate_snapshot.to_dict(),
        }


RunnerCallback = Callable[..., Any]
