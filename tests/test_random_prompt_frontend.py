"""Exercise the actual random prompt manager JavaScript cache and stale-response guards."""

import shutil
import subprocess
from pathlib import Path

import pytest


def test_random_prompt_frontend_regression():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required for JavaScript behavior verification")
    root = Path(__file__).resolve().parents[1]
    subprocess.run(
        [node, "scripts/dashboard_random_prompt_regression.js"], cwd=root, check=True,
        timeout=30, capture_output=True, text=True,
    )
