"""The volunteer's route is worked out in the page, so its tests are JavaScript. This runs them.

On their own:  node --test tests/route.test.js
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent / "route.test.js"


def test_the_route_in_the_page():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is not installed, so the route tests did not run. With Node 20 or newer: node --test tests/route.test.js")
    version = subprocess.run([node, "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    major = re.match(r"v(\d+)", version)
    if not major:
        pytest.skip(f"The Node.js at {node} did not start, so the route tests did not run.")
    if int(major.group(1)) < 20:
        pytest.skip(f"Node.js {version} is too old for the route tests. They need 20 or newer.")

    # The report is asked for by name. Left to itself, Node.js 22 and Node.js 24 write it differently
    # when nobody is watching, and the count below has to be read from it.
    command = [node, "--test", "--test-reporter=tap", str(TESTS)]
    result = subprocess.run(command, capture_output=True, encoding="utf-8", errors="replace", timeout=300)
    report = result.stdout + result.stderr
    assert result.returncode == 0, report[-6000:]
    # No failures is not enough: a runner that found no tests also exits cleanly.
    passed = re.search(r"^# pass (\d+)\s*$", report, re.MULTILINE)
    assert passed, "Node.js " + version + " gave no count of passed tests:\n" + report[-2000:]
    assert int(passed.group(1)) >= 40, report[-2000:]
