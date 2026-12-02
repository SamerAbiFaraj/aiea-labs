"""
Helpers for the "client brief" milestone tests: check a learner's BRIEF.md against
their own logged LLM runs (llm_calls.jsonl, written by llm.py). Stdlib only.
"""

from __future__ import annotations

import json
import re
import statistics
from pathlib import Path


class BriefError(AssertionError):
    """Raised with a learner-facing message when the brief doesn't check out."""


NO_RUNS_MSG = "No live runs logged yet — run `python failure_report.py --live` first"


def parse_sections(md: str) -> dict[str, str]:
    """Map '## Heading' (lower-cased) -> stripped body text."""
    sections: dict[str, str] = {}
    name: str | None = None
    buf: list[str] = []
    for line in md.splitlines():
        m = re.match(r"^##\s+(.*?)\s*#*\s*$", line)
        if m and not line.startswith("###"):
            if name is not None:
                sections[name] = "\n".join(buf).strip()
            name, buf = m.group(1).strip().lower(), []
        elif name is not None:
            buf.append(line)
    if name is not None:
        sections[name] = "\n".join(buf).strip()
    return sections


def is_placeholder(text: str) -> bool:
    t = (text or "").strip()
    if not t:
        return True
    if t.upper() in {"TODO", "TBD"}:
        return True
    if re.fullmatch(r"<[^>]*>", t, re.DOTALL):
        return True
    if re.fullmatch(r"_Write\b[^_]*_", t, re.DOTALL):
        return True
    return False


_NUM = re.compile(r"-?\d[\d,]*\.?\d*|-?\.\d+")


def _to_float(cell: str) -> float | None:
    m = _NUM.search(cell.replace("$", ""))
    if not m:
        return None
    try:
        return float(m.group(0).replace(",", ""))
    except ValueError:
        return None


def metrics_table(section: str) -> dict[str, float]:
    """Parse '| Metric | Value |' rows into {metric_lower: float}."""
    out: dict[str, float] = {}
    for line in section.splitlines():
        line = line.strip()
        if not line.startswith("|"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        if len(cells) < 2 or set("".join(cells)) <= set("-: "):
            continue
        val = _to_float(cells[1])
        if val is None:
            continue
        out[cells[0].lower()] = val
    return out


def llm_log_summary(path: Path, tag: str | None = None) -> dict:
    path = Path(path)
    rows: list[dict] = []
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(row, dict) and (tag is None or row.get("tag") == tag):
                rows.append(row)
    if not rows:
        raise BriefError(NO_RUNS_MSG)
    costs = [float(r.get("cost_usd", 0) or 0) for r in rows]
    lat_ms = [float(r.get("latency_s", 0) or 0) * 1000 for r in rows]
    return {
        "calls": len(rows),
        "total_cost_usd": sum(costs),
        "avg_cost_usd": sum(costs) / len(rows),
        "median_latency_ms": statistics.median(lat_ms),
        "input_tokens": sum(int(r.get("input_tokens", 0) or 0) for r in rows),
        "output_tokens": sum(int(r.get("output_tokens", 0) or 0) for r in rows),
    }


def figure_matches(claimed: float, actual: float, abs_floor: float = 0.01) -> bool:
    """Within 2% of `actual`, or within `abs_floor` (default 0.01) for values near zero.
    Pass a smaller abs_floor for figures that are themselves fractions of a cent."""
    return abs(claimed - actual) <= max(abs_floor, 0.02 * abs(actual))
