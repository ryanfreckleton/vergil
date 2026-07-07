"""Tests for vergil CLI argument parsing and pure helpers."""

import os

import pytest

from vergil import client
from vergil.cli import _build_window_rows, _capture_state, parse_args


class _FakeNvim:
    def __init__(self, value):
        self._value = value

    def eval(self, _expr):
        return self._value

    def exec_lua(self, _src, *_args):
        return self._value


def test_no_args_errors():
    with pytest.raises(SystemExit):
        parse_args([])


def test_open_defaults():
    args = parse_args(["open", "foo.py"])
    assert args.cmd == "open"
    assert args.file == "foo.py"
    assert args.line == 1
    assert args.col == 1
    assert args.socket is None


def test_open_with_position():
    args = parse_args(["open", "foo.py", "-l", "42", "-c", "5", "--socket", "/tmp/n.sock"])
    assert args.line == 42
    assert args.col == 5
    assert args.socket == "/tmp/n.sock"


def test_goto():
    args = parse_args(["goto", "foo.py:10:3"])
    assert args.cmd == "goto"
    assert args.location == "foo.py:10:3"


def test_point_with_message():
    args = parse_args(["point", "foo.py:10", "-m", "look here"])
    assert args.message == "look here"
    assert args.transient is False
    assert args.ttl is None


def test_point_transient_and_ttl_flags():
    args = parse_args(["point", "foo.py:10", "-m", "x", "--transient", "--ttl", "3"])
    assert args.transient is True
    assert args.ttl == 3.0


def test_highlight_transient_and_ttl_flags():
    args = parse_args(
        ["highlight", "foo.py", "1", "5", "-m", "x", "--transient", "--ttl", "0.5"]
    )
    assert args.transient is True
    assert args.ttl == 0.5


def test_scratch_content_arg():
    args = parse_args(["scratch", "hello world"])
    assert args.cmd == "scratch"
    assert args.content == "hello world"
    assert args.title is None
    assert args.ft is None
    assert args.horizontal is False


def test_scratch_with_options():
    args = parse_args(["scratch", "x", "-t", "notes", "--ft", "markdown", "-H"])
    assert args.title == "notes"
    assert args.ft == "markdown"
    assert args.horizontal is True


def test_qf_default():
    args = parse_args(["qf"])
    assert args.cmd == "qf"
    assert args.title == "vergil"
    assert args.append is False


def test_qf_append_and_title():
    args = parse_args(["qf", "-a", "--title", "TODOs"])
    assert args.append is True
    assert args.title == "TODOs"


def test_tour_defaults():
    args = parse_args(["tour"])
    assert args.cmd == "tour"
    assert args.title == "vergil tour"
    assert args.group == "VergilTourStop"


def test_tour_flags():
    args = parse_args(["tour", "--title", "auth refactor", "-g", "DiffAdd", "--json"])
    assert args.title == "auth refactor"
    assert args.group == "DiffAdd"
    assert args.as_json is True


def test_highlight():
    args = parse_args(["highlight", "foo.py", "10", "20", "-g", "DiffAdd"])
    assert args.start == 10
    assert args.end == 20
    assert args.group == "DiffAdd"


def test_message_levels():
    args = parse_args(["message", "hi", "-l", "warn"])
    assert args.level == "warn"
    with pytest.raises(SystemExit):
        parse_args(["message", "hi", "-l", "bogus"])


def test_status_and_where_take_common_flags():
    args = parse_args(["status", "--json", "--quiet"])
    assert args.cmd == "status"
    assert args.as_json is True
    assert args.quiet is True
    args = parse_args(["where", "--full"])
    assert args.cmd == "where"
    assert args.full is True


def test_common_flags_accepted_before_subcommand():
    """`vergil --json where` should work the same as `vergil where --json`."""
    args = parse_args(["--json", "where"])
    assert args.cmd == "where"
    assert args.as_json is True
    args = parse_args(["--quiet", "--socket", "/tmp/n.sock", "open", "foo.py"])
    assert args.cmd == "open"
    assert args.quiet is True
    assert args.socket == "/tmp/n.sock"


def test_common_flag_defaults_when_unset():
    args = parse_args(["where"])
    assert args.as_json is False
    assert args.quiet is False
    assert args.full is False
    assert args.socket is None


def test_capture_state_named_buffer():
    state = _capture_state(_FakeNvim(["/tmp/foo.py", 12, 5, 0]), target=1)
    assert state["buffer"].endswith("foo.py")
    assert state["position"] == "12:5"
    assert state["highlights"] == 0


def test_capture_state_unnamed_buffer_renders_none():
    """Empty buf_path (e.g. fresh `:split`) must render as `(none)`, not be dropped."""
    state = _capture_state(_FakeNvim(["", 1, 1, 0]), target=1)
    assert state["buffer"] == "(none)"
    assert state["position"] == "(none)"
    assert state["highlights"] == 0


def test_common_flag_at_either_position_doesnt_clobber():
    """A top-level flag must not be reset by the subparser's default."""
    args = parse_args(["--json", "where"])
    assert args.as_json is True
    args = parse_args(["where", "--json"])
    assert args.as_json is True
    args = parse_args(["--json", "highlight", "foo.py", "1", "5", "--quiet"])
    assert args.as_json is True
    assert args.quiet is True


def test_highlight_with_message():
    args = parse_args(["highlight", "foo.py", "1", "5", "-m", "the bug"])
    assert args.message == "the bug"


def test_parse_location_file_only():
    loc = client.parse_location("foo.py")
    assert loc == client.Location("foo.py", 1, 1)


def test_parse_location_line():
    loc = client.parse_location("foo.py:42")
    assert loc == client.Location("foo.py", 42, 1)


def test_parse_location_line_col():
    loc = client.parse_location("foo.py:42:7")
    assert loc == client.Location("foo.py", 42, 7)


def test_parse_location_trailing_colon():
    """`foo.py:` should be tolerated as just the file."""
    loc = client.parse_location("foo.py:")
    assert loc == client.Location("foo.py", 1, 1)


# ---------------------------------------------------------------------------
# parse_stops (tour input validation — pure, no nvim)
# ---------------------------------------------------------------------------


def _stop_line(path, **extra):
    import json

    return json.dumps({"file": str(path), "line": 1, **extra})


def test_parse_stops_normalizes(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("one\ntwo\nthree\n")
    raw = "\n".join(
        [
            _stop_line(f, line=2, text="hi\nthere"),
            "",  # blank lines tolerated
            _stop_line(f, line=3, end=1),  # reversed range swaps
        ]
    )
    stops = client.parse_stops(raw)
    assert stops[0] == {"file": str(f), "line": 2, "end": 2, "text": "hi\nthere", "type": ""}
    assert stops[1] == {"file": str(f), "line": 1, "end": 3, "text": "", "type": ""}


def test_parse_stops_empty_stdin():
    with pytest.raises(ValueError, match="no stops on stdin"):
        client.parse_stops("")
    with pytest.raises(ValueError, match="no stops on stdin"):
        client.parse_stops("\n  \n")


def test_parse_stops_bad_json_names_line(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x\n")
    raw = _stop_line(f) + "\nnot json"
    with pytest.raises(ValueError, match="stop line 2: invalid JSON"):
        client.parse_stops(raw)


def test_parse_stops_missing_fields_name_line(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x\n")
    with pytest.raises(ValueError, match="stop line 1: 'file'"):
        client.parse_stops('{"line": 1}')
    with pytest.raises(ValueError, match="stop line 1: 'line'"):
        client.parse_stops('{"file": "%s"}' % f)
    with pytest.raises(ValueError, match="stop line 1: 'line'"):
        client.parse_stops('{"file": "%s", "line": 0}' % f)
    with pytest.raises(ValueError, match="stop line 1: 'end'"):
        client.parse_stops('{"file": "%s", "line": 1, "end": "x"}' % f)
    with pytest.raises(ValueError, match="stop line 1: expected a JSON object"):
        client.parse_stops("[1, 2]")


def test_parse_stops_rejects_booleans(tmp_path):
    """bool is an int subclass in Python — `true` must not pass as line 1."""
    f = tmp_path / "a.py"
    f.write_text("x\n")
    with pytest.raises(ValueError, match="stop line 1: 'line'"):
        client.parse_stops('{"file": "%s", "line": true}' % f)
    with pytest.raises(ValueError, match="stop line 1: 'end'"):
        client.parse_stops('{"file": "%s", "line": 1, "end": false}' % f)


def test_parse_stops_missing_file_on_disk():
    with pytest.raises(FileNotFoundError, match="file not found: /nope/missing.py"):
        client.parse_stops('{"file": "/nope/missing.py", "line": 1}')


def test_parse_stops_accepts_known_types(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x\n")
    for typ in ("new", "refactor", "bug"):
        raw = '{"file": "%s", "line": 1, "type": "%s"}' % (f, typ)
        assert client.parse_stops(raw)[0]["type"] == typ


def test_parse_stops_rejects_unknown_type(tmp_path):
    f = tmp_path / "a.py"
    f.write_text("x\n")
    with pytest.raises(ValueError, match="stop line 1: 'type'"):
        client.parse_stops('{"file": "%s", "line": 1, "type": "delete"}' % f)
    with pytest.raises(ValueError, match="stop line 1: 'type'"):
        client.parse_stops('{"file": "%s", "line": 1, "type": 3}' % f)


# ---------------------------------------------------------------------------
# _wrap_text (tour commentary prose wrapping — pure, no nvim)
# ---------------------------------------------------------------------------


def test_wrap_text_reflows_long_lines_within_72_rendered_columns():
    wrapped = client._wrap_text("word " * 40, 1, 3)
    rendered = [len(ln) + 2 for ln in wrapped.split("\n")]  # +2 for the ┃ gutter
    rendered[0] += len("[1/3] ")  # header lands on the first line
    assert all(w <= 72 for w in rendered)
    assert len(rendered) > 1


def test_wrap_text_header_width_scales_with_stop_count():
    first = client._wrap_text("x " * 60, 10, 12).split("\n")[0]
    assert len(first) + 2 + len("[10/12] ") <= 72


def test_wrap_text_short_lines_pass_through_verbatim():
    text = "short one\n\nspaced   out two"
    assert client._wrap_text(text, 2, 9) == text


def test_wrap_text_empty_text_unchanged():
    assert client._wrap_text("", 1, 1) == ""


def test_snapshot_takes_common_flags():
    args = parse_args(["snapshot", "--json"])
    assert args.cmd == "snapshot"
    assert args.as_json is True


def test_get_buffer_required_args():
    args = parse_args(["get-buffer", "10", "20"])
    assert args.cmd == "get-buffer"
    assert args.start == 10
    assert args.end == 20
    assert args.bufnr == 0


def test_get_buffer_with_bufnr():
    args = parse_args(["get-buffer", "1", "5", "-b", "3"])
    assert args.bufnr == 3


def test_get_buffer_missing_args():
    with pytest.raises(SystemExit):
        parse_args(["get-buffer", "10"])


def test_bootstrap_lua_packaged():
    """The Lua resource must ship with the package and be loadable."""
    text = client._bootstrap_lua()
    assert "_G.vergil" in text
    assert "function _G.vergil.snapshot" in text
    assert "function _G.vergil.get_buffer" in text
    assert "function _G.vergil.tour" in text
    assert "function _G.vergil.tour_clear" in text


def test_find_socket_explicit():
    assert client.find_socket("/explicit/path") == "/explicit/path"


def test_find_socket_env(monkeypatch):
    monkeypatch.setenv("NVIM", "/from/env")
    assert client.find_socket() == "/from/env"


def test_find_socket_env_listen_address(monkeypatch):
    monkeypatch.delenv("NVIM", raising=False)
    monkeypatch.setenv("NVIM_LISTEN_ADDRESS", "/listen/addr")
    assert client.find_socket() == "/listen/addr"


def test_terminal_pid_from_bufname_normalized_form():
    """nvim's normalized term:/CWD/PID:/CMD form (what we see in snapshots)."""
    name = "term:/~/src/workshop/575330:/home/ryan/.local/bin/claude"
    assert client._terminal_pid_from_bufname(name) == 575330


def test_terminal_pid_from_bufname_raw_form():
    """nvim's raw term://CWD//PID:CMD form."""
    name = "term:///home/u//12345:/bin/zsh"
    assert client._terminal_pid_from_bufname(name) == 12345


def test_terminal_pid_from_bufname_non_terminal():
    assert client._terminal_pid_from_bufname("/home/u/src/foo.py") is None


def test_terminal_pid_from_bufname_no_pid():
    assert client._terminal_pid_from_bufname("term:/some/path") is None


def test_ancestor_pids_includes_self_and_parent():
    pids = client._ancestor_pids()
    assert os.getpid() in pids
    assert os.getppid() in pids


# ---------------------------------------------------------------------------
# --win override flag
# ---------------------------------------------------------------------------


def test_open_win_default_is_none():
    args = parse_args(["open", "foo.py"])
    assert args.win is None


def test_open_win_override():
    args = parse_args(["open", "foo.py", "--win", "1001"])
    assert args.win == 1001


def test_split_win_override():
    args = parse_args(["split", "foo.py", "--win", "1001"])
    assert args.win == 1001


def test_scratch_win_override():
    args = parse_args(["scratch", "hi", "--win", "1001"])
    assert args.win == 1001


def test_goto_win_override():
    args = parse_args(["goto", "foo.py:5", "--win", "1001"])
    assert args.win == 1001


def test_point_win_override():
    args = parse_args(["point", "foo.py:5", "-m", "x", "--win", "1001"])
    assert args.win == 1001


def test_highlight_win_override():
    args = parse_args(["highlight", "foo.py", "1", "5", "--win", "1001"])
    assert args.win == 1001


def test_resolve_target_honors_override():
    """An explicit override should bypass the heuristic entirely."""
    assert client._resolve_target(_FakeNvim(None), override=42) == 42


# ---------------------------------------------------------------------------
# _annotate_caller / windows-table role column
# ---------------------------------------------------------------------------


def _state_with(*windows: dict, tab_current: bool = True) -> dict:
    return {
        "tabs": [
            {
                "tabnr": 1,
                "is_current": tab_current,
                "windows": list(windows),
            }
        ]
    }


def test_annotate_caller_marks_terminal_with_ancestor_pid(monkeypatch):
    monkeypatch.setattr(client, "_ancestor_pids", lambda: {99999})
    state = _state_with(
        {"winid": 1000, "bufname": "foo.py"},
        {"winid": 1001, "bufname": "term:/cwd/99999:/bin/zsh"},
    )
    client._annotate_caller(state)
    wins = state["tabs"][0]["windows"]
    assert wins[0]["is_caller"] is False
    assert wins[1]["is_caller"] is True


def test_annotate_caller_sets_auto_target_when_caller_present(monkeypatch):
    """First non-caller window in the current tab gets is_auto_target."""
    monkeypatch.setattr(client, "_ancestor_pids", lambda: {99999})
    state = _state_with(
        {"winid": 1000, "bufname": "foo.py"},
        {"winid": 1001, "bufname": "bar.py"},
        {"winid": 1002, "bufname": "term:/cwd/99999:/bin/zsh"},
    )
    client._annotate_caller(state)
    wins = state["tabs"][0]["windows"]
    assert wins[0].get("is_auto_target") is True
    assert "is_auto_target" not in wins[1]
    assert "is_auto_target" not in wins[2]


def test_annotate_caller_skips_auto_target_without_caller(monkeypatch):
    """No caller -> no `auto` advertisement; default is just `current window`."""
    monkeypatch.setattr(client, "_ancestor_pids", lambda: {99999})
    state = _state_with(
        {"winid": 1000, "bufname": "foo.py"},
        {"winid": 1001, "bufname": "bar.py"},
    )
    client._annotate_caller(state)
    for w in state["tabs"][0]["windows"]:
        assert "is_auto_target" not in w


def test_annotate_caller_only_marks_auto_in_current_tab(monkeypatch):
    """Auto-target is a current-tab concept; other tabs shouldn't be flagged."""
    monkeypatch.setattr(client, "_ancestor_pids", lambda: {99999})
    state = {
        "tabs": [
            {
                "tabnr": 1,
                "is_current": False,
                "windows": [
                    {"winid": 1000, "bufname": "foo.py"},
                    {"winid": 1001, "bufname": "term:/cwd/99999:/bin/zsh"},
                ],
            },
            {
                "tabnr": 2,
                "is_current": True,
                "windows": [
                    {"winid": 2000, "bufname": "baz.py"},
                    {"winid": 2001, "bufname": "term:/cwd/99999:/bin/zsh"},
                ],
            },
        ]
    }
    client._annotate_caller(state)
    assert "is_auto_target" not in state["tabs"][0]["windows"][0]
    assert state["tabs"][1]["windows"][0]["is_auto_target"] is True


def test_build_window_rows_emits_role_column():
    state = {
        "tabs": [
            {
                "tabnr": 1,
                "is_current": True,
                "windows": [
                    {
                        "winid": 1000,
                        "bufnr": 5,
                        "bufname": "/abs/foo.py",
                        "filetype": "python",
                        "width": 80,
                        "height": 40,
                        "row": 0,
                        "col": 0,
                        "cursor_line": 1,
                        "cursor_col": 1,
                        "diagnostics": 0,
                        "is_current": True,
                        "is_auto_target": True,
                    },
                    {
                        "winid": 1001,
                        "bufnr": 6,
                        "bufname": "term:/cwd/99999:/bin/zsh",
                        "filetype": "",
                        "width": 80,
                        "height": 40,
                        "row": 0,
                        "col": 80,
                        "cursor_line": 1,
                        "cursor_col": 1,
                        "diagnostics": 0,
                        "is_caller": True,
                    },
                ],
            }
        ]
    }
    rows, current_idx = _build_window_rows(state)
    assert current_idx == 0
    assert rows[0]["role"] == "auto"
    assert rows[0]["win"] == 1000
    assert rows[1]["role"] == "caller"
    assert rows[1]["win"] == 1001
