"""Live tests for `vergil tour` / `vergil clear` against a sandbox nvim.

Each test drives the real CLI via `vergil.cli.main` (stdin monkeypatched,
--socket always explicit) and asserts through a separate pynvim
attachment (`nv` fixture).
"""

from __future__ import annotations

import io
import json
import sys

from vergil.cli import main


def _run_tour(monkeypatch, sock, stops, *extra):
    raw = "\n".join(json.dumps(s) for s in stops) + "\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(raw))
    return main(["--socket", sock, "-q", "tour", *extra])


def _three_stops(sample_files):
    return [
        {"file": sample_files["py"], "line": 4, "end": 6, "text": "first stop\nmore detail"},
        {"file": sample_files["md"], "line": 10, "end": 12, "text": "second stop"},
        {"file": sample_files["py"], "line": 30, "end": 32},
    ]


def _marks(nv, path, details=False):
    buf = nv.eval(f"bufnr('{path}')")
    ns = nv.api.create_namespace("vergil")
    return nv.api.buf_get_extmarks(buf, ns, 0, -1, {"details": details})


def test_tour_populates_quickfix(monkeypatch, nvim_sandbox, nv, sample_files):
    before = nv.eval("[win_getid(), bufnr('%'), line('.'), col('.')]")
    rc = _run_tour(monkeypatch, nvim_sandbox, _three_stops(sample_files), "--title", "vergil demo")
    assert rc == 0
    qf = nv.eval("getqflist({'title':1,'size':1,'items':1})")
    assert qf["title"] == "vergil demo"
    assert qf["size"] == 3
    texts = [i["text"] for i in qf["items"]]
    assert texts[0] == "first stop"  # first comment line only
    assert texts[1] == "second stop"
    assert texts[2] == f"{sample_files['py']}:30"  # no text -> file:line fallback
    assert [i["lnum"] for i in qf["items"]] == [4, 10, 30]
    # staging must not move the user's cursor or steal focus
    assert nv.eval("[win_getid(), bufnr('%'), line('.'), col('.')]") == before


def test_tour_marks_exist_in_undisplayed_buffers(monkeypatch, nvim_sandbox, nv, sample_files):
    assert _run_tour(monkeypatch, nvim_sandbox, _three_stops(sample_files)) == 0
    for key, path in sample_files.items():
        buf = nv.eval(f"bufnr('{path}')")
        assert nv.eval(f"win_findbuf({buf})") == []  # never displayed
        marks = _marks(nv, path, details=True)
        assert marks, f"no extmarks in {key} buffer"
        virts = [m[3]["virt_lines"] for m in marks if "virt_lines" in m[3]]
        assert virts, f"no virt_lines in {key} buffer"
    # stop 1: lines 4..6 highlighted (3 marks) + 1 virt_lines mark pinned
    # ABOVE line 4 — the comment reads first, then the code it annotates
    py_marks = _marks(nv, sample_files["py"], details=True)
    virts = {m[1]: m[3]["virt_lines"] for m in py_marks if "virt_lines" in m[3]}
    above = {m[1]: m[3]["virt_lines_above"] for m in py_marks if "virt_lines" in m[3]}
    # each virtual line is two chunks: a color-coded gutter cell + the text
    assert virts[3][0][0] == ["┃ ", "VergilTourStop"]
    assert virts[3][0][1] == ["[1/3] first stop", "VergilTourComment"]
    assert virts[3][1][0] == ["┃ ", "VergilTourStop"]
    assert virts[3][1][1] == ["more detail", "VergilTourComment"]
    assert above[3] is True
    hl_rows = sorted(m[1] for m in py_marks if "line_hl_group" in m[3])
    assert hl_rows == [3, 4, 5, 29, 30, 31]



def test_clear_removes_tour(monkeypatch, nvim_sandbox, nv, sample_files):
    assert _run_tour(monkeypatch, nvim_sandbox, _three_stops(sample_files)) == 0
    assert main(["--socket", nvim_sandbox, "-q", "clear"]) == 0
    for path in sample_files.values():
        assert _marks(nv, path) == []
    qf = nv.eval("getqflist({'title':1,'size':1})")
    assert qf["title"] == ""
    assert qf["size"] == 0
    assert [w for w in nv.eval("getwininfo()") if w["quickfix"]] == []


def test_clear_ends_tour_when_quickfix_is_the_last_window(
    monkeypatch, nvim_sandbox, nv, sample_files
):
    """nvim refuses to close its last window (E444). clear must still end
    the tour and exit 0. Found by the tear model."""
    stops = [{"file": sample_files["py"], "line": 3, "text": "x"}]
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    nv.command("close")  # the user closes the file window; quickfix is alone
    assert nv.eval("&buftype") == "quickfix"
    assert main(["--socket", nvim_sandbox, "-q", "clear"]) == 0
    assert nv.eval("getqflist({'size':1,'title':1})") == {"size": 0, "title": ""}
    assert nv.eval("getqflist({'context':1}).context") != {"vergil": True}


def test_clear_leaves_user_quickfix_alone(monkeypatch, nvim_sandbox, nv, sample_files):
    assert _run_tour(monkeypatch, nvim_sandbox, _three_stops(sample_files)) == 0
    # A user list is a *new* stack entry (what :grep etc. create) — it has
    # no vergil context tag, so clear must not touch it.
    nv.eval(
        "setqflist([], ' ', {'items': [{'filename': '%s', 'lnum': 1}], 'title': 'mylist'})"
        % sample_files["py"]
    )
    assert main(["--socket", nvim_sandbox, "-q", "clear"]) == 0
    qf = nv.eval("getqflist({'title':1,'size':1})")
    assert qf["title"] == "mylist"
    assert qf["size"] == 1
    assert _marks(nv, sample_files["py"]) == []


def test_clear_ends_tour_with_custom_title(monkeypatch, nvim_sandbox, nv, sample_files):
    """The README example uses --title "auth refactor"; clear must still end it."""
    rc = _run_tour(
        monkeypatch, nvim_sandbox, _three_stops(sample_files), "--title", "auth refactor"
    )
    assert rc == 0
    assert nv.eval("getqflist({'title':1})")["title"] == "auth refactor"
    assert main(["--socket", nvim_sandbox, "-q", "clear"]) == 0
    for path in sample_files.values():
        assert _marks(nv, path) == []
    qf = nv.eval("getqflist({'title':1,'size':1})")
    assert qf["title"] == ""
    assert qf["size"] == 0
    assert [w for w in nv.eval("getwininfo()") if w["quickfix"]] == []


def test_clear_file_keeps_tour_navigation(monkeypatch, nvim_sandbox, nv, sample_files):
    """A --file-scoped clear removes that file's marks only — the tour's
    quickfix list and other buffers' marks stay alive."""
    assert _run_tour(monkeypatch, nvim_sandbox, _three_stops(sample_files)) == 0
    rc = main(["--socket", nvim_sandbox, "-q", "clear", "--file", sample_files["py"]])
    assert rc == 0
    assert _marks(nv, sample_files["py"]) == []
    assert _marks(nv, sample_files["md"]) != []
    qf = nv.eval("getqflist({'size':1})")
    assert qf["size"] == 3
    assert [w for w in nv.eval("getwininfo()") if w["quickfix"]] != []
    # a full clear afterwards tears everything down
    assert main(["--socket", nvim_sandbox, "-q", "clear"]) == 0
    assert _marks(nv, sample_files["md"]) == []
    assert nv.eval("getqflist({'size':1})")["size"] == 0


def test_missing_file_exits_2_and_stages_nothing(monkeypatch, nvim_sandbox, nv, sample_files):
    stops = [
        {"file": sample_files["py"], "line": 2, "text": "valid"},
        {"file": "/nope/missing.py", "line": 1},
    ]
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 2
    assert nv.eval("getqflist({'size':1})")["size"] == 0
    assert nv.eval(f"bufnr('{sample_files['py']}')") == -1  # not even loaded


def test_empty_stdin_exits_2(monkeypatch, nvim_sandbox, nv):
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert main(["--socket", nvim_sandbox, "-q", "tour"]) == 2
    assert nv.eval("getqflist({'size':1})")["size"] == 0


def test_rerun_replaces_previous_tour(monkeypatch, nvim_sandbox, nv, sample_files):
    stops = _three_stops(sample_files)
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    single = {p: len(_marks(nv, p)) for p in sample_files.values()}
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    assert {p: len(_marks(nv, p)) for p in sample_files.values()} == single
    assert nv.eval("getqflist({'size':1})")["size"] == 3
    # a narrower re-run must clear the *old* tour's buffers too, not just
    # the buffers the new stop list touches — no ghost annotations
    py_only = [{"file": sample_files["py"], "line": 4, "end": 6, "text": "solo"}]
    assert _run_tour(monkeypatch, nvim_sandbox, py_only) == 0
    assert _marks(nv, sample_files["md"]) == []
    assert len(_marks(nv, sample_files["py"])) == 4  # 3 line_hl + 1 virt_lines
    assert nv.eval("getqflist({'size':1})")["size"] == 1


def test_rerun_replaces_marks_in_unloaded_buffers(monkeypatch, nvim_sandbox, nv, sample_files):
    """Extmarks survive :bunload; the replace pass must clear unloaded
    buffers too, or a re-run doubles every mark."""
    stops = [{"file": sample_files["py"], "line": 4, "end": 6, "text": "first stop"}]
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    buf = nv.eval(f"bufnr('{sample_files['py']}')")
    n_marks = len(_marks(nv, sample_files["py"]))
    nv.command(f"bunload! {buf}")
    assert nv.eval(f"bufloaded({buf})") == 0
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    assert len(_marks(nv, sample_files["py"])) == n_marks


def test_typed_stops_color_code_bands_and_gutters(monkeypatch, nvim_sandbox, nv, sample_files):
    """new/refactor/bug stops carry their own highlight groups on both the
    line bands and the comment gutter cells; untyped stops keep the -g
    default. Groups must resolve to real colors (diff-group links)."""
    stops = [
        {"file": sample_files["py"], "line": 4, "type": "new", "text": "added"},
        {"file": sample_files["py"], "line": 10, "type": "refactor", "text": "reshaped"},
        {"file": sample_files["py"], "line": 20, "type": "bug", "text": "broken"},
        {"file": sample_files["py"], "line": 30, "text": "other change"},
    ]
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    marks = _marks(nv, sample_files["py"], details=True)
    bands = {m[1]: m[3]["line_hl_group"] for m in marks if "line_hl_group" in m[3]}
    assert bands[3] == "VergilTourNew"
    assert bands[9] == "VergilTourRefactor"
    assert bands[19] == "VergilTourBug"
    assert bands[29] == "VergilTourStop"
    gutters = {m[1]: m[3]["virt_lines"][0][0] for m in marks if "virt_lines" in m[3]}
    assert gutters[3] == ["┃ ", "VergilTourNew"]
    assert gutters[9] == ["┃ ", "VergilTourRefactor"]
    assert gutters[19] == ["┃ ", "VergilTourBug"]
    assert gutters[29] == ["┃ ", "VergilTourStop"]
    for group in ("VergilTourNew", "VergilTourRefactor", "VergilTourBug"):
        assert nv.exec_lua(
            f"return vim.api.nvim_get_hl(0, {{name = '{group}', link = false}})"
        ), f"{group} resolves to nothing"


def test_stop_past_eof_is_clamped(monkeypatch, nvim_sandbox, nv, sample_files):
    """A stop beyond EOF (stale line numbers) clamps to the last line
    instead of blowing up mid-staging."""
    stops = [{"file": sample_files["py"], "line": 999, "end": 999, "text": "tail"}]
    assert _run_tour(monkeypatch, nvim_sandbox, stops) == 0
    last_row = 39  # 40-line file, 0-indexed
    marks = _marks(nv, sample_files["py"], details=True)
    assert sorted(m[1] for m in marks if "line_hl_group" in m[3]) == [last_row]
    assert [m[1] for m in marks if "virt_lines" in m[3]] == [last_row]
    qf = nv.eval("getqflist({'items':1})")
    assert [i["lnum"] for i in qf["items"]] == [40]



def test_message_fits_one_row(nvim_sandbox, nv):
    nv.command("set columns=30")
    nv.command("messages clear")
    assert main(["--socket", nvim_sandbox, "-q", "message", "x" * 100, "-l", "warn"]) == 0
    msgs = nv.exec_lua("return vim.api.nvim_exec2('messages', {output=true}).output")
    line = msgs.strip().splitlines()[-1]
    assert line.endswith("…")
    assert nv.eval(f"strdisplaywidth('{line}')") <= nv.eval("v:echospace") < 30
