"""Pure parsers for PEcAn status files and bounded log excerpts."""

from __future__ import annotations

import csv
import io
import re
from typing import Any

MAX_TAIL_CHARACTERS = 65_536
MAX_MANIFEST_BYTES = 1_048_576
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}")
_STATES = frozenset({"DONE", "ERROR", "SKIPPED", "RUNNING", "UNKNOWN"})
_TRUNCATION_NOTICE = "[Log excerpt truncated to 65,536 characters.]\n"


def parse_status_lines(lines: list[str] | str) -> dict[str, Any]:
    """Parse tab- or whitespace-separated STATUS rows, retaining unknown rows.

    Plumber auto-unboxes a single row to a string. PEcAn normally writes a
    stage and start timestamp, then appends a finish timestamp and result on
    the same line. Interrupted writes may leave only a start timestamp, or
    a blank-stage completion/error row.
    """
    if isinstance(lines, str):
        lines = lines.splitlines()
    if not isinstance(lines, list) or any(not isinstance(line, str) for line in lines):
        raise ValueError("status lines must be a string or a list of strings")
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


def _check_manifest_quotes(text: str) -> None:
    """Reject quotes inside unquoted fields, which csv strict mode permits."""
    state = "start"
    for character in text:
        if state == "quoted":
            if character == '"':
                state = "closed"
        elif state == "closed":
            if character == '"':
                state = "quoted"
            elif character == "," or character in "\r\n":
                state = "start"
            else:
                raise csv.Error("Invalid character after a quoted field")
        elif character == '"':
            if state != "start":
                raise csv.Error("Quote inside an unquoted field")
            state = "quoted"
        elif character == "," or character in "\r\n":
            state = "start"
        elif character != " " or state != "start":
            state = "unquoted"
    if state == "quoted":
        raise csv.Error("Unclosed quoted field")


def parse_runs_manifest(text: str) -> dict[str, Any]:
    """Parse a complete, bounded runs_manifest.csv without interpreting values.

    IDs and all other values remain strings. Invalid input discards every row,
    so a partial parse never masquerades as an accurate manifest run count.
    Notes contain no source values, paths, or parser exception details.
    """
    def empty(note: str) -> dict[str, Any]:
        return {"manifest_runs": [], "manifest_run_count": 0, "notes": [note]}

    if not isinstance(text, str):
        return empty("The runs manifest must be UTF-8 CSV text.")
    try:
        if len(text) > MAX_MANIFEST_BYTES or len(text.encode("utf-8")) > MAX_MANIFEST_BYTES:
            return empty("The runs manifest exceeds the 1 MiB size limit; no rows were counted.")
    except UnicodeError:
        return empty("The runs manifest must be UTF-8 CSV text.")

    text = text.lstrip(" \t\r\n").removeprefix("\ufeff").lstrip(" \t\r\n")
    if not text:
        return empty("The runs manifest is empty; no rows were found.")
    try:
        _check_manifest_quotes(text)
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True, skipinitialspace=True)
        headers = reader.fieldnames
        if not headers:
            return empty("The runs manifest is missing its CSV header.")
        headers = [header.strip() for header in headers]
        if any(not header for header in headers) or len(set(headers)) != len(headers):
            return empty("The runs manifest has blank or duplicate CSV headers; no rows were counted.")
        if "run_id" not in headers:
            return empty("The runs manifest is missing the run_id header; no rows were counted.")
        reader.fieldnames = headers
        runs: list[dict[str, str]] = []
        for row in reader:
            # DictReader already skips empty physical lines. Also ignore rows
            # containing only whitespace or empty cells, including short rows.
            values = [
                item
                for value in row.values()
                for item in (value if isinstance(value, list) else [value])
            ]
            if not any(value is not None and value.strip() for value in values):
                continue
            if None in row or any(value is None for value in row.values()):
                return empty("The runs manifest has inconsistent CSV row widths; no rows were counted.")
            if not row["run_id"].strip():
                return empty("The runs manifest has a blank run_id; no rows were counted.")
            runs.append(row)
    except csv.Error:
        return empty("The runs manifest contains malformed CSV or an oversized field; no rows were counted.")
    return {
        "manifest_runs": runs,
        "manifest_run_count": len(runs),
        "notes": [] if runs else ["The runs manifest contains a header but no run rows."],
    }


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
