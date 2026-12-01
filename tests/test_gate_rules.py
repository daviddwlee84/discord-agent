"""Runs the gate's TypeScript rule tests (tests/ts) under Node's test runner."""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_gate_rules():
    result = subprocess.run(["node", "--test", "tests/ts/*.test.ts"], cwd=REPO,
                            capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stdout[-4000:] + result.stderr[-2000:]
