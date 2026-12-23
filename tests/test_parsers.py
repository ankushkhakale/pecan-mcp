"""Consumer-focused STATUS parsing and bounded text tail behavior."""

import pytest

from pecan_mcp.parsers import MAX_TAIL_CHARACTERS, parse_status_lines, tail_text

START = "2026-12-11 17:00:00"
END = "2026-12-11 17:10:28"


@pytest.mark.parametrize("separator", ["\t", "  ", "     "])
def test_normal_stage_start_end_and_done(separator):
    result = parse_status_lines([separator.join(["MODEL", START, END, "DONE"])])
    assert result == {
        "stages": [{"stage": "MODEL", "started_at": START, "finished_at": END, "state": "DONE"}],
        "overall_state": "RUNNING",
    }


def test_mixed_tabs_and_whitespace():
    result = parse_status_lines([f"  MODEL\t {START}   \t{END}\t DONE   "])
    assert result["stages"][0] == {
        "stage": "MODEL", "started_at": START, "finished_at": END, "state": "DONE",
    }


def test_single_timestamp_is_active():
    assert parse_status_lines([f"ENSEMBLE\t{START}"]) == {
        "stages": [{"stage": "ENSEMBLE", "started_at": START, "finished_at": None, "state": "RUNNING"}],
        "overall_state": "RUNNING",
    }


def test_blank_stage_error_is_retained():
    assert parse_status_lines([f"  {END}  ERROR  "]) == {
        "stages": [{"stage": None, "started_at": None, "finished_at": END, "state": "ERROR"}],
        "overall_state": "ERROR",
    }


@pytest.mark.parametrize("error_first", [True, False])
def test_error_overrides_successful_finished_regardless_of_order(error_first):
    error = f"\t{END}\tERROR"
    finished = f"FINISHED\t{START}\t{END}\tDONE"
    lines = [error, finished] if error_first else [finished, error]
    result = parse_status_lines(lines)
    assert result["overall_state"] == "ERROR"
    assert any(stage["stage"] == "FINISHED" for stage in result["stages"])


def test_finished_done_is_success():
    result = parse_status_lines([
        f"MODEL\t{START}\t{END}\tDONE",
        f"FINISHED\t{START}\t{END}\tDONE",
    ])
    assert result["overall_state"] == "FINISHED"
    assert len(result["stages"]) == 2


@pytest.mark.parametrize("line", [f"FINISHED {START}", f"MODEL {START} {END} SKIPPED"])
def test_nonterminal_activity_is_running(line):
    assert parse_status_lines([line])["overall_state"] == "RUNNING"


@pytest.mark.parametrize("lines", [[], [""], ["  ", "\t"], ["garbage"], [f"MODEL {START} UNKNOWN"], ["FINISHED DONE"]])
def test_empty_unknown_and_garbage_do_not_look_active(lines):
    result = parse_status_lines(lines)
    assert result["overall_state"] == "UNKNOWN"
    assert all(stage["state"] == "UNKNOWN" for stage in result["stages"])


def test_unknown_rows_are_explicit_not_silently_discarded():
    assert parse_status_lines(["not a valid status row"]) == {
        "stages": [{"stage": None, "started_at": None, "finished_at": None, "state": "UNKNOWN"}],
        "overall_state": "UNKNOWN",
    }


@pytest.mark.parametrize("line", [
    f"MODEL {START} {END} GARBAGE", f"MODEL {START} intervening garbage {END} DONE",
    f"MODEL {START} {END} {END} DONE",
])
def test_malformed_rows_stay_unknown(line):
    result = parse_status_lines([line])
    assert result["stages"][0]["state"] == "UNKNOWN"
    assert result["overall_state"] == "UNKNOWN"


def test_timestamp_whitespace_is_normalized():
    result = parse_status_lines(["MODEL\t2026-12-11   17:00:00\t2026-12-11\t17:10:28\tDONE"])
    assert result["stages"][0]["started_at"] == START
    assert result["stages"][0]["finished_at"] == END


def test_unknown_row_does_not_override_success_or_error():
    assert parse_status_lines(["garbage", f"FINISHED {END} DONE"])["overall_state"] == "FINISHED"
    assert parse_status_lines(["garbage", f"MODEL {END} ERROR"])["overall_state"] == "ERROR"


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_raw_status_string_splits_rows_and_preserves_blank_stage_error(newline):
    rows = [
        f"MODEL\t{START}\t{END}\tDONE",
        f"FINISHED\t{END}\tDONE",
        f"\t{END}\tERROR",
    ]
    result = parse_status_lines(newline.join(["", *rows, ""]))
    assert result == parse_status_lines(rows)
    assert result["overall_state"] == "ERROR"
    assert len(result["stages"]) == 3
    assert result["stages"][-1] == {
        "stage": None, "started_at": None, "finished_at": END, "state": "ERROR",
    }


@pytest.mark.parametrize("text", ["", " \n\t\r\n", f"MODEL {START}", f"FINISHED {END} DONE"])
def test_raw_status_string_matches_equivalent_list(text):
    assert parse_status_lines(text) == parse_status_lines(text.splitlines())


@pytest.mark.parametrize("value", [
    None, True, 42, 1.5, b"status", {}, {"status": []}, (), (f"MODEL {START}",),
    [None], [42], [True], [{}], [f"MODEL {START}", None],
])
def test_status_rejects_invalid_containers_and_elements(value):
    with pytest.raises(ValueError):
        parse_status_lines(value)


@pytest.mark.parametrize("tail_lines,expected", [(0, ""), (1, "third"), (2, "second\nthird"), (10, "first\nsecond\nthird")])
def test_tail_selects_last_lines(tail_lines, expected):
    assert tail_text("first\nsecond\nthird\n", tail_lines) == expected


def test_tail_normalizes_crlf_and_preserves_blank_lines():
    assert tail_text("first\r\n\r\nthird\r\n", 2) == "\nthird"


@pytest.mark.parametrize("tail_lines", [-1, True, 1.5, "3", None])
def test_tail_rejects_invalid_line_counts(tail_lines):
    with pytest.raises(ValueError, match="nonnegative integer"):
        tail_text("log", tail_lines)


def test_tail_caps_one_extremely_long_line():
    result = tail_text("prefix" + "x" * MAX_TAIL_CHARACTERS + "newest", 1)
    assert len(result) == MAX_TAIL_CHARACTERS
    assert result.startswith("[Log excerpt truncated")
    assert result.endswith("newest")
    assert "prefix" not in result


def test_tail_caps_many_lines_and_keeps_newest():
    result = tail_text(("line\n" * MAX_TAIL_CHARACTERS) + "newest", MAX_TAIL_CHARACTERS)
    assert len(result) == MAX_TAIL_CHARACTERS
    assert result.startswith("[Log excerpt truncated")
    assert result.endswith("newest")


def test_tail_at_cap_is_not_truncated():
    text = "x" * MAX_TAIL_CHARACTERS
    assert tail_text(text, 1) == text


def test_tail_empty_text_and_zero_do_not_create_notice():
    assert tail_text("", 5) == ""
    assert tail_text("x" * (2 * MAX_TAIL_CHARACTERS), 0) == ""
