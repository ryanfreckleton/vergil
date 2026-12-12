"""Live tests for the one-off primitives against a sandbox nvim.

Covers the failure modes seen in real sessions: lines past EOF, a stale
swap file, and an agent driving vergil from a :terminal window.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time

from vergil.cli import main


def _run(sock, *argv):
    return main(["--socket", sock, "-q", *argv])


def _qf_state(nv):
    return nv.eval("getqflist({'title':1,'size':1})")


def test_open_past_eof_clamps(nvim_sandbox, nv, sample_files):
    assert _run(nvim_sandbox, "open", sample_files["py"], "-l", "9999") == 0
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 40]


def test_open_col_past_eol_clamps(nvim_sandbox, nv, sample_files):
    assert _run(nvim_sandbox, "goto", f"{sample_files['md']}:3:999") == 0
    assert nv.eval("line('.')") == 3
    assert nv.eval("col('.')") == len("line 3 of markdown")


def test_open_missing_file_exits_2(nvim_sandbox, nv):
    assert _run(nvim_sandbox, "open", "/nope/missing.py") == 2
    assert nv.eval("bufnr('/nope/missing.py')") == -1


def test_open_invalid_window_is_an_nvim_error(nvim_sandbox, nv, sample_files, capsys):
    assert _run(nvim_sandbox, "open", sample_files["py"], "--win", "424242") == 1
    assert "error: nvim: " in capsys.readouterr().err


def test_open_with_stale_swap_file_does_not_raise(nvim_sandbox, nv, sample_files, tmp_path):
    """A swap file left by a dead nvim must not raise E325 or prompt."""
    swapdir = tmp_path / "swap"
    swapdir.mkdir()
    # A second nvim edits the file (swap created), then dies hard.
    other = subprocess.Popen(
        [
            "nvim",
            "--clean",
            "--headless",
            "--cmd",
            f"set directory={swapdir}//",
            "-c",
            "normal! ihello",
            sample_files["py"],
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(100):
        if list(swapdir.iterdir()):
            break
        time.sleep(0.05)
    os.kill(other.pid, signal.SIGKILL)
    other.wait()
    assert list(swapdir.iterdir()), "no swap file was created"
    nv.command(f"set directory={swapdir}//")

    assert _run(nvim_sandbox, "open", sample_files["py"], "-l", "2") == 0
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 2]
    assert nv.eval("getbufinfo('%')[0].loaded") == 1


def test_open_from_terminal_uses_file_window(nvim_sandbox, nv, sample_files):
    """With focus in a :terminal, the file lands in the other window and the
    terminal keeps its buffer, no matter who called."""
    nv.command(f"edit {sample_files['md']}")
    nv.command("botright split | terminal")
    term_win = nv.eval("win_getid()")
    term_buf = nv.eval("bufnr('%')")
    assert nv.eval("&buftype") == "terminal"
    assert _run(nvim_sandbox, "open", sample_files["py"], "-l", "3") == 0
    assert nv.eval("win_getid()") == term_win  # focus untouched
    assert nv.eval(f"winbufnr({term_win})") == term_buf  # terminal not displaced
    other = [w for w in nv.eval("getwininfo()") if w["winid"] != term_win]
    assert len(other) == 1
    assert nv.eval(f"bufname({other[0]['bufnr']})") == sample_files["py"]


def test_open_from_sole_terminal_splits(nvim_sandbox, nv, sample_files):
    """With no file window at all, the file gets its own split: the
    terminal keeps its view and focus. Found by the tear model test."""
    nv.command("terminal")
    term_win = nv.eval("win_getid()")
    term_buf = nv.eval("bufnr('%')")
    assert _run(nvim_sandbox, "open", sample_files["py"], "-l", "3") == 0
    assert nv.eval("win_getid()") == term_win
    assert nv.eval(f"winbufnr({term_win})") == term_buf
    other = [w for w in nv.eval("getwininfo()") if w["winid"] != term_win]
    assert len(other) == 1
    assert nv.eval(f"bufname({other[0]['bufnr']})") == sample_files["py"]
    # The next command reuses that split instead of adding another.
    assert _run(nvim_sandbox, "open", sample_files["md"]) == 0
    assert len(nv.eval("getwininfo()")) == 2


def test_open_win_on_a_terminal_is_rejected(nvim_sandbox, nv, sample_files, capsys):
    """--win must name a file window: an agent that passes its own
    terminal by mistake keeps its view."""
    nv.command(f"edit {sample_files['md']}")
    nv.command("botright split | terminal")
    term_win = nv.eval("win_getid()")
    term_buf = nv.eval("bufnr('%')")
    assert _run(nvim_sandbox, "open", sample_files["py"], "--win", str(term_win)) == 1
    assert "is not a file window" in capsys.readouterr().err
    assert nv.eval(f"winbufnr({term_win})") == term_buf
    # split may still carve a window out of any window.
    assert _run(nvim_sandbox, "split", sample_files["py"], "--win", str(term_win)) == 0
    assert nv.eval(f"winbufnr({term_win})") == term_buf


def test_highlight_bands_lines_and_float_then_clear(nvim_sandbox, nv, sample_files):
    assert _run(nvim_sandbox, "highlight", sample_files["py"], "6", "4", "-m", "note") == 0
    buf = nv.eval(f"bufnr('{sample_files['py']}')")
    ns = nv.api.create_namespace("vergil")
    marks = nv.api.buf_get_extmarks(buf, ns, 0, -1, {"details": True})
    assert sorted(m[1] for m in marks) == [3, 4, 5]  # reversed range swapped
    assert all(m[3]["line_hl_group"] == "Search" for m in marks)
    floats = [w for w in nv.api.list_wins() if nv.api.win_get_config(w)["relative"]]
    assert len(floats) == 1
    assert _run(nvim_sandbox, "clear") == 0
    assert nv.api.buf_get_extmarks(buf, ns, 0, -1, {}) == []
    assert [w for w in nv.api.list_wins() if nv.api.win_get_config(w)["relative"]] == []


def test_point_with_ttl_closes_float(nvim_sandbox, nv, sample_files):
    assert _run(nvim_sandbox, "point", f"{sample_files['py']}:5", "-m", "x", "--ttl", "0.2") == 0
    assert [w for w in nv.api.list_wins() if nv.api.win_get_config(w)["relative"]]
    time.sleep(0.5)
    assert [w for w in nv.api.list_wins() if nv.api.win_get_config(w)["relative"]] == []


def _floats(nv):
    return nv.eval(
        "len(filter(nvim_list_wins(), {_, w -> nvim_win_get_config(w).relative != ''}))"
    )


def test_transient_float_survives_terminal_output(nvim_sandbox, nv, sample_files):
    """Output in a focused terminal moves its cursor (CursorMoved) with no
    user action; a transient float must outlive it. Found by the tear model."""
    nv.command(f"edit {sample_files['md']}")
    nv.command("botright split | terminal sh -c 'while :; do date; sleep 0.05; done'")
    time.sleep(0.3)
    loc = f"{sample_files['py']}:3"
    assert _run(nvim_sandbox, "point", loc, "-m", "note", "--transient") == 0
    time.sleep(0.5)
    assert _floats(nv) == 1


def test_transient_float_closes_on_key_press(nvim_sandbox, nv, sample_files):
    loc = f"{sample_files['py']}:3"
    assert _run(nvim_sandbox, "point", loc, "-m", "note", "--transient") == 0
    assert _floats(nv) == 1
    nv.input("j")
    nv.command("sleep 20m")
    assert _floats(nv) == 0
    # A later key press finds no watcher and no float: nothing to do.
    nv.input("j")
    assert _floats(nv) == 0


def test_transient_float_closes_on_key_press_in_terminal_mode(nvim_sandbox, nv, sample_files):
    nv.command(f"edit {sample_files['md']}")
    nv.command("botright split | terminal cat")
    nv.input("i")
    assert nv.eval("mode()") == "t"
    loc = f"{sample_files['py']}:3"
    assert _run(nvim_sandbox, "point", loc, "-m", "note", "--transient") == 0
    assert nv.eval("mode()") == "t"  # vergil left the user in terminal mode
    assert _floats(nv) == 1
    nv.input("x")
    time.sleep(0.1)
    assert _floats(nv) == 0


def test_split_adds_window(nvim_sandbox, nv, sample_files):
    nv.command(f"edit {sample_files['md']}")
    assert _run(nvim_sandbox, "split", sample_files["py"], "-l", "7", "-H") == 0
    names = sorted(nv.eval("map(getwininfo(), 'bufname(v:val.bufnr)')"))
    assert names == sorted([sample_files["md"], sample_files["py"]])


def test_scratch_outline_and_jump_link(nvim_sandbox, nv, sample_files):
    nv.command(f"edit {sample_files['md']}")
    assert _run(nvim_sandbox, "scratch", f"{sample_files['py']}:9", "-t", "outline") == 0
    scratch_win = next(
        w["winid"]
        for w in nv.eval("getwininfo()")
        if "[vergil:outline]" in nv.eval(f"bufname({w['bufnr']})")
    )
    nv.api.set_current_win(scratch_win)
    nv.command("normal! gg0")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 9]
    # the outline window is still there, showing the outline
    assert nv.eval(f"bufname(winbufnr({scratch_win}))").endswith("[vergil:outline]")


def _outline(nvim_sandbox, nv, content):
    """Stage a scratch outline, focus it, and return its window id."""
    before = {w["winid"] for w in nv.eval("getwininfo()")}
    assert _run(nvim_sandbox, "scratch", content, "-t", "outline") == 0
    (win,) = {w["winid"] for w in nv.eval("getwininfo()")} - before
    nv.api.set_current_win(win)
    return win


def test_jump_link_ignores_a_word_that_is_no_file(nvim_sandbox, nv, sample_files):
    """<CR> on prose must not open an empty buffer named after the word.
    Found by the tear model."""
    nv.command(f"edit {sample_files['md']}")
    win = _outline(nvim_sandbox, nv, f"see {sample_files['py']}:9")
    bufs = nv.eval("len(getbufinfo())")
    nv.command("normal! gg0")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("win_getid()") == win
    assert nv.eval("len(getbufinfo())") == bufs
    assert nv.eval("v:errmsg") == ""


def test_jump_link_accepts_punctuation_and_column(nvim_sandbox, nv, sample_files):
    nv.command(f"edit {sample_files['md']}")
    win = _outline(nvim_sandbox, nv, f"({sample_files['py']}:9:2), then `{sample_files['md']}`.")
    nv.command("normal! gg0")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 9]
    nv.api.set_current_win(win)
    nv.command("normal! gg$")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["md"], 1]


def test_jump_link_lands_on_the_line_with_splitkeep_screen(nvim_sandbox, nv, sample_files):
    """With splitkeep=screen and a large scrolloff, nvim moved the cursor
    when the jump entered the file window. Found by the tear model with a
    real config."""
    nv.command("set splitkeep=screen scrolloff=8")
    nv.command("split | terminal cat")
    _outline(nvim_sandbox, nv, f"{sample_files['py']}:7")
    nv.command("normal! gg0")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 7]


def test_jump_link_without_a_file_window_splits(nvim_sandbox, nv, sample_files):
    win = _outline(nvim_sandbox, nv, f"{sample_files['py']}:999")
    nv.command("only")
    nv.command("normal! gg0")
    nv.command("lua vergil.jump_link()")
    assert nv.eval("[expand('%:p'), line('.')]") == [sample_files["py"], 40]  # clamped
    assert len(nv.eval("getwininfo()")) == 2
    assert nv.eval(f"bufname(winbufnr({win}))").endswith("[vergil:outline]")


def test_get_buffer_slice(nvim_sandbox, nv, sample_files, capsys):
    nv.command(f"edit {sample_files['md']}")
    assert main(["--socket", nvim_sandbox, "get-buffer", "2", "3"]) == 0
    assert capsys.readouterr().out == "line 2 of markdown\nline 3 of markdown\n"


def test_where_and_status_print_layout(nvim_sandbox, nv, sample_files, capsys):
    nv.command(f"edit {sample_files['md']}")
    assert main(["--socket", nvim_sandbox, "where"]) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"socket: {nvim_sandbox}")
    assert "windows[1]{" in out
    assert "role" not in out
    assert main(["--socket", nvim_sandbox, "--json", "status"]) == 0
    assert '"nvim_v_version"' in capsys.readouterr().out
