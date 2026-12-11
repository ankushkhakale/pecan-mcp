"""Pure parsers for PEcAn status files and bounded log excerpts."""

from __future__ import annotations

import re
from typing import Any

MAX_TAIL_CHARACTERS = 65_536
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}")
_STATES = frozenset({"DONE", "ERROR", "SKIPPED", "RUNNING", "UNKNOWN"})
_TRUNCATION_NOTICE = "[Log excerpt truncated to 65,536 characters.]\n"


def parse_status_lines(lines: list[str]) -> dict[str, Any]:
    """Parse tab- or whitespace-separated STATUS rows, retaining unknown rows.

    PEcAn normally writes a stage and start timestamp, then appends a finish
    timestamp and result on the same line. An interrupted write may have only
    a start timestamp, or a blank-stage completion/error row.
    """
    stages: list[dict[str, str | None]] = []
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        timestamps = list(_TIMESTAMP.finditer(line))
        stage: str | None = None
        started_at: str | None = None
        finished_at: str | None = None
        state = "UNKNOWN"
        if timestamps:
            stage = line[:timestamps[0].start()].strip() or None
            suffix = line[timestamps[-1].end():].strip()
            normalized = [re.sub(r"\s+", " ", match.group()) for match in timestamps]
            middle = line[timestamps[0].end():timestamps[-1].start()].strip() if len(timestamps) > 1 else ""
            if len(timestamps) <= 2 and not middle and (not suffix or suffix in _STATES):
                if len(timestamps) == 2:
                    started_at, finished_at = normalized
                    state = suffix or "UNKNOWN"
                elif suffix:
                    finished_at = normalized[0]
                    state = suffix
                else:
                    started_at = normalized[0]
                    state = "RUNNING"
        stages.append({
            "stage": stage,
            "started_at": started_at,
            "finished_at": finished_at,
            "state": state,
        })
    if any(stage["state"] == "ERROR" for stage in stages):
        overall = "ERROR"
    elif any(stage["stage"] == "FINISHED" and stage["state"] == "DONE" for stage in stages):
        overall = "FINISHED"
    elif any(stage["state"] in {"RUNNING", "DONE", "SKIPPED"} for stage in stages):
        overall = "RUNNING"
    else:
        overall = "UNKNOWN"
    return {"stages": stages, "overall_state": overall}


def tail_text(text: str, tail_lines: int) -> str:
    """Return the last lines, capped at 65,536 characters including the notice.

    The cap also applies to individual lines, so an unbroken log line cannot
    exhaust the downstream model's context. On truncation the newest text wins.
    """
    if type(tail_lines) is not int or tail_lines < 0:
        raise ValueError("tail_lines must be a nonnegative integer")
    if tail_lines == 0:
        return ""
    result = "\n".join(text.splitlines()[-tail_lines:])
    if len(result) > MAX_TAIL_CHARACTERS:
        result = _TRUNCATION_NOTICE + result[-(MAX_TAIL_CHARACTERS - len(_TRUNCATION_NOTICE)):]
    return result
