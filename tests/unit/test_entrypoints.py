"""Load every cloud entry point from inside src/, which is how it is deployed."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).parents[2] / "src"

# Runs in a fresh interpreter: the entry points register modules globally.
# Prints every source file that was loaded as more than one module.
PROBE = """
import importlib, json, os, sys
importlib.import_module(sys.argv[1])
modules_by_file = {}
for module in list(sys.modules.values()):
    file = getattr(module, "__file__", None) or ""
    if file.startswith(os.getcwd() + os.sep):
        modules_by_file.setdefault(file, set()).add(id(module))
print(json.dumps([f for f, ids in modules_by_file.items() if len(ids) > 1]))
"""


@pytest.mark.parametrize(
    ("entrypoint", "target"),
    [
        ("lambda_entrypoint", ""),
        ("lambda_feedback_entrypoint", ""),
        ("main", ""),
        ("function_app", "classifier"),
        ("function_app", "feedback"),
    ],
)
def test_entrypoint_loads_each_module_once(entrypoint, target):
    """Two copies of a module mean two EmailMessage classes, which Pydantic rejects."""
    env = {
        **os.environ,
        "PYTHONPATH": "",
        "OBSERVABILITY_ENABLED": "false",
        "GOOGLE_CLOUD_PROJECT": "test",
        "FUNCTION_TARGET": target,
    }

    result = subprocess.run(
        [sys.executable, "-c", PROBE, entrypoint],
        cwd=SRC,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
