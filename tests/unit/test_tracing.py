"""Unit tests for OpenTelemetry setup."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

CHECK = """
import logging
import src.observability.tracing
print([type(h).__name__ for h in logging.getLogger().handlers])
"""


def test_log_export_can_be_turned_on():
    """It used to stay off silently, because the handler was imported from the wrong package."""
    env = {
        **os.environ,
        "OBSERVABILITY_ENABLED": "true",
        "OTEL_LOGS_EXPORTER_ENABLED": "true",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://localhost:9",
    }

    result = subprocess.run(
        [sys.executable, "-c", CHECK],
        cwd=Path(__file__).parents[2],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )

    assert "LoggingHandler" in result.stdout
