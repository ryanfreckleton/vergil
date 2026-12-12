"""Live tests against an nvim with a real terminal UI (in a pty).

A headless nvim never shows a hit-enter prompt, so these faults only
appear with a UI attached.
"""

from __future__ import annotations

import os
import pty
import shutil
import subprocess
import tempfile
import threading
import time

import pynvim
import pytest

from vergil.cli import main


@pytest.fixture
def nvim_tui(monkeypatch):
    """Spawn `nvim --clean` with its TUI on a pty; yield the socket path."""
    if not shutil.which("nvim"):
        pytest.skip("nvim not installed")
    monkeypatch.delenv("NVIM", raising=False)
    monkeypatch.delenv("NVIM_LISTEN_ADDRESS", raising=False)
    tmpdir = tempfile.mkdtemp(prefix="vergil-tui-")
    sock = os.path.join(tmpdir, "nvim.sock")
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["nvim", "--clean", "-n", "--listen", sock],
        stdin=slave,
        stdout=slave,
        stderr=slave,
        env={**os.environ, "TERM": "xterm-256color"},
        start_new_session=True,
    )
    os.close(slave)

    def drain():
        try:
            while os.read(master, 65536):
                pass
        except OSError:
            pass

    threading.Thread(target=drain, daemon=True).start()
    try:
        for _ in range(200):
            if os.path.exists(sock):
                break
            time.sleep(0.05)
        else:
            pytest.fail("tui nvim socket never appeared")
        yield sock
    finally:
        proc.kill()
        proc.wait()
        os.close(master)
        shutil.rmtree(tmpdir, ignore_errors=True)


def _mode(sock):
    n = pynvim.attach("socket", path=sock)
    try:
        return n.request("nvim_get_mode")
    finally:
        n.close()


def test_long_message_raises_no_prompt(nvim_tui):
    """A message as wide as the screen reaches the ruler and raised the
    hit-enter prompt. Found with the tear model's screen pass."""
    for text in ["x" * 200, "wide ｗｉｄｅ " * 12, "two\nlines"]:
        assert main(["--socket", nvim_tui, "-q", "message", text, "-l", "warn"]) == 0
        time.sleep(0.1)
        assert not _mode(nvim_tui)["blocking"]


def test_command_at_hit_enter_prompt_fails_fast(nvim_tui, sample_files, capsys):
    """At a hit-enter prompt nvim answers no request; vergil must exit 1
    with the reason, not hang. Found with the tear model's screen pass."""
    n = pynvim.attach("socket", path=nvim_tui)
    n.input(':echo "a\\nb\\nc"<CR>')
    n.close()
    for _ in range(100):
        if _mode(nvim_tui)["blocking"]:
            break
        time.sleep(0.02)
    else:
        pytest.fail("nvim never reached the hit-enter prompt")
    start = time.monotonic()
    assert main(["--socket", nvim_tui, "-q", "open", sample_files["py"]]) == 1
    assert time.monotonic() - start < 2
    assert "hit-enter prompt" in capsys.readouterr().err
    # After the user presses Enter, the same command works.
    n = pynvim.attach("socket", path=nvim_tui)
    n.input("<CR>")
    n.close()
    for _ in range(100):
        if not _mode(nvim_tui)["blocking"]:
            break
        time.sleep(0.02)
    assert main(["--socket", nvim_tui, "-q", "open", sample_files["py"]]) == 0
