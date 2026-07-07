"""Shared fixtures: a disposable sandbox nvim for live RPC tests.

The sandbox never touches a real editing session: it is spawned fresh
per test with `--clean` on a private socket, $NVIM / $NVIM_LISTEN_ADDRESS
are deleted so vergil cannot auto-discover anything, and every vergil
invocation in the live tests passes --socket explicitly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time

import pytest


@pytest.fixture
def nvim_sandbox(monkeypatch):
    """Spawn a headless `nvim --clean` on a private socket; yield the path.

    Uses a short mkdtemp dir (not pytest's tmp_path) — unix socket paths
    are capped at ~107 bytes on Linux and deep tmp_path trees can exceed
    that. Teardown terminates the process so nothing is orphaned.
    """
    if not shutil.which("nvim"):
        pytest.skip("nvim not installed")
    monkeypatch.delenv("NVIM", raising=False)
    monkeypatch.delenv("NVIM_LISTEN_ADDRESS", raising=False)
    tmpdir = tempfile.mkdtemp(prefix="vergil-test-")
    sock = os.path.join(tmpdir, "nvim.sock")
    proc = subprocess.Popen(
        ["nvim", "--clean", "--headless", "-n", "--listen", sock],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(200):
            if os.path.exists(sock):
                break
            time.sleep(0.05)
        else:
            pytest.fail("sandbox nvim socket never appeared")
        yield sock
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        shutil.rmtree(tmpdir, ignore_errors=True)


@pytest.fixture
def nv(nvim_sandbox):
    """Separate pynvim attachment for asserting on sandbox state."""
    import pynvim

    n = pynvim.attach("socket", path=nvim_sandbox)
    yield n
    n.close()


@pytest.fixture
def sample_files(tmp_path):
    """A 40-line python file and a 30-line markdown file to tour."""
    py = tmp_path / "sample.py"
    py.write_text("".join(f"def f{i}():\n    return {i}\n" for i in range(20)))
    md = tmp_path / "notes.md"
    md.write_text("".join(f"line {i} of markdown\n" for i in range(1, 31)))
    return {"py": str(py), "md": str(md)}
