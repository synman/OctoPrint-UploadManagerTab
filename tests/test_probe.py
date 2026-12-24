"""Runs the live Upload Manager Tab probe under pytest, one test per check.

Skipped without UMT_BASE and UMT_RIG, or without Playwright. The probe runs as a script, never imported.
"""
import ast
import importlib.util
import os
import re
import subprocess
import sys
import warnings
from pathlib import Path

import pytest

PROBE = Path(__file__).with_name("uploadmanagertab-probe.py")
CHECK_NAMES = next(ast.literal_eval(n.value) for n in ast.parse(PROBE.read_text()).body
                   if isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "CHECK_NAMES" for t in n.targets))
pytestmark = [
    pytest.mark.skipif(not (os.environ.get("UMT_BASE") and os.environ.get("UMT_RIG")),
                       reason="set both UMT_BASE and UMT_RIG to run the live probe"),
    pytest.mark.skipif(importlib.util.find_spec("playwright") is None, reason="Playwright is not installed"),
]


@pytest.fixture(scope="module")
def probe():
    env = {k: v for k, v in os.environ.items() if k != "UMT_ONLY"}
    proc = subprocess.run([sys.executable, str(PROBE)], env=env, capture_output=True, text=True, timeout=180)
    return proc.returncode, proc.stdout.splitlines(), proc.stderr


@pytest.mark.parametrize("num", sorted(CHECK_NAMES))
def test_check(probe, num):
    name = CHECK_NAMES[num]
    found = {}
    for line in probe[1]:
        status, _, rest = line.partition(" ")
        if status in ("PASS", "FAIL", "SKIP") and status not in found and re.match(rf"{re.escape(name)}(\s|:|$)", rest):
            found[status] = line
    if "FAIL" in found:
        pytest.fail(found["FAIL"])
    if "PASS" not in found:
        pytest.skip(found["SKIP"]) if "SKIP" in found else pytest.fail(f"no PASS, FAIL or SKIP line for {name}")


def test_exit_code_and_no_fail_lines(probe):
    code, lines, stderr = probe
    for line in lines:
        if line.startswith("SKIP"):
            warnings.warn(line)
    fails = [line for line in lines if line.startswith("FAIL")]
    assert code == 0 and not fails, f"exit code {code}; FAIL lines: {fails}; stderr tail: {stderr[-500:]}"
