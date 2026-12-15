"""Transport guard + payload accounting for tool results.

Two problems this solves, both about context cost rather than correctness:

1. **A handler can emit an unbounded string.** One `search_elements` with no
   filter used to return ~24 KB, and a tool result is re-sent in the transcript
   for the rest of the session. `cap_text()` is the seatbelt: anything above
   `MAX_PAYLOAD_BYTES` is cut at a line boundary and gets a footer that tells
   the caller how to page.

2. **Nobody could see the sizes.** `record()` keeps a per-session counter, so
   `device_status` can report what this session has actually spent, and
   `ANDROID_AUTOMATION_LOG_PAYLOADS=1` logs one line per call for before/after
   comparisons.

Recording is always on (a dict update per call); only the log line is gated by
the env var.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from . import config

# Tool results are permanent context. 12 KB is ~3k tokens — already oversized
# for a single tool call, and comfortably below opencode's own 50 KB clip.
DEFAULT_MAX_BYTES = 12_000


@dataclass
class CapResult:
    text: str
    original_bytes: int
    kept_bytes: int
    truncated: bool


def cap_text(text: str, limit: int | None = None, tool: str = "") -> CapResult:
    """Truncate ``text`` to ``limit`` bytes at a line boundary.

    ``limit <= 0`` disables the cap. Truncation never splits a UTF-8 sequence:
    the cut is made on the encoded bytes and decoded with ``errors="ignore"``.
    """
    if limit is None:
        limit = config.MAX_PAYLOAD_BYTES
    original = len(text.encode("utf-8"))
    if limit <= 0 or original <= limit:
        return CapResult(text=text, original_bytes=original, kept_bytes=original, truncated=False)

    json_cut = _cap_flow_json(text, limit)
    if json_cut is not None:
        return CapResult(text=json_cut, original_bytes=original,
                         kept_bytes=len(json_cut.encode("utf-8")), truncated=True)

    # Keep a slice for the footer itself so the result honours the limit.
    reserve = 220
    budget = max(1, limit - reserve)
    head = text.encode("utf-8")[:budget].decode("utf-8", errors="ignore")

    # Prefer cutting at the last newline / JSON boundary so the remainder stays
    # parseable-ish instead of ending mid-token.
    cut = max(head.rfind("\n"), head.rfind("},"), head.rfind('",'))
    if cut > budget // 2:
        head = head[: cut + 1]

    dropped = original - len(head.encode("utf-8"))
    hint = f" Re-run {tool} with a narrower filter" if tool else " Narrow the query"
    if tool in ("get_ui_tree", "view_tree_xml"):
        hint += " or a smaller max_scrolls/max_bytes"
    elif tool == "search_logcat":
        hint += " or a smaller lines"
    footer = (
        f"\n… truncated {dropped} of {original} bytes (limit {limit} B)."
        f"{hint} to see the rest."
    )
    new_text = head + footer
    return CapResult(
        text=new_text,
        original_bytes=original,
        kept_bytes=len(new_text.encode("utf-8")),
        truncated=True,
    )


def _cap_flow_json(text: str, limit: int) -> str | None:
    """Cap a JSON object that carries a ``steps`` list, keeping it valid JSON.

    Trailing ``steps`` entries are dropped until the object fits ``limit``;
    every other key (``status``, ``ok``, ``failure``, ``recovery_context``...)
    is kept. Returns None when ``text`` is not such an object, or when it still
    does not fit with no steps at all, so the caller falls back to the text cut.
    """
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("steps"), list):
        return None

    steps = data["steps"]

    def render(keep: int) -> str:
        obj = dict(data)
        obj["steps"] = steps[:keep]
        obj["truncated"] = True
        obj["steps_omitted"] = len(steps) - keep
        return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))

    def fits(s: str) -> bool:
        return len(s.encode("utf-8")) <= limit

    if not fits(render(0)):
        return None
    lo, hi = 0, len(steps)  # largest kept count that still fits
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if fits(render(mid)):
            lo = mid
        else:
            hi = mid - 1
    return render(lo)


@dataclass
class _ToolStat:
    calls: int = 0
    bytes: int = 0
    truncated: int = 0
    max_bytes: int = 0


@dataclass
class Stats:
    calls: int = 0
    bytes: int = 0
    truncated: int = 0
    tools: dict[str, _ToolStat] = field(default_factory=dict)

    def summary(self, top: int = 8) -> dict:
        """Compact per-session summary, biggest payloads first."""
        rows = sorted(self.tools.items(), key=lambda kv: kv[1].bytes, reverse=True)
        return {
            "calls": self.calls,
            "total_bytes": self.bytes,
            "truncated_calls": self.truncated,
            "top": [
                {"tool": n, "calls": s.calls, "bytes": s.bytes,
                 "max_bytes": s.max_bytes, "truncated": s.truncated}
                for n, s in rows[:top]
            ],
        }

    def reset(self) -> None:
        self.calls = 0
        self.bytes = 0
        self.truncated = 0
        self.tools.clear()


_stats = Stats()


def record(tool: str, nbytes: int, truncated: bool) -> None:
    """Account for one tool result. Cheap enough to always run."""
    st = _stats
    st.calls += 1
    st.bytes += nbytes
    if truncated:
        st.truncated += 1
    entry = st.tools.setdefault(tool or "?", _ToolStat())
    entry.calls += 1
    entry.bytes += nbytes
    entry.max_bytes = max(entry.max_bytes, nbytes)
    if truncated:
        entry.truncated += 1


def stats() -> Stats:
    return _stats


def reset_stats() -> None:
    _stats.reset()
