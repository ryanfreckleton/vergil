"""Tests for the AXI-style output formatter."""

from vergil import fmt


def test_kv_basic():
    assert fmt.kv({"a": 1, "b": "two"}) == "a: 1\nb: two"


def test_kv_drops_empty_and_none():
    assert fmt.kv({"a": "", "b": None, "c": 3}) == "c: 3"


def test_kv_multiline_value():
    out = fmt.kv({"msg": "line1\nline2"})
    assert out == "msg:\n  line1\n  line2"


def test_table_empty_state_is_explicit():
    out = fmt.table("stops", [], ["file"])
    assert out.endswith("(0 items)")


def test_table_marks_current_with_star():
    rows = [{"file": "a.py", "line": 1}, {"file": "b.py", "line": 2}]
    out = fmt.table("stops", rows, ["file", "line"], current_idx=1)
    assert "stops[2]{file,line}:" in out
    lines = out.splitlines()
    assert lines[1].startswith("   0,")  # not current
    assert lines[2].startswith("  *1,")  # current


def test_table_csv_quotes_fields_with_commas_and_newlines():
    rows = [{"x": "a,b\nc"}]
    out = fmt.table("t", rows, ["x"])
    assert '"a,b c"' in out


def test_truncate_short_passthrough():
    assert fmt.truncate("hello", 10) == "hello"


def test_truncate_cuts_with_size_hint():
    out = fmt.truncate("a" * 50, max_chars=10)
    assert out.startswith("a" * 10)
    assert "+40 chars" in out
    assert "--full" in out


def test_summary_first_line_only():
    assert fmt.summary("first\nsecond\nthird", 100) == "first"


def test_hint_joins_commands():
    assert fmt.hint("a", "b") == "hint: a  ·  b"


def test_hint_filters_empty():
    assert fmt.hint("a", "", "b") == "hint: a  ·  b"
    assert fmt.hint() == ""
    assert fmt.hint("") == ""


def test_join_skips_empty_blocks():
    assert fmt.join("a", "", "b", "") == "a\nb"
