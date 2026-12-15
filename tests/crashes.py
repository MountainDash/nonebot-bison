"""Run crash-matrix operations in a separate Python process."""

import subprocess
import sys
from pathlib import Path
from typing import Final

from sqlalchemy import URL

__all__ = ["CRASH_EXIT", "crash_at"]

CRASH_EXIT: Final = 73


def crash_at(point: str, url: URL, *, profiled: bool = False) -> None:
    """Only an immediate exit at the requested injection point counts as a crash."""
    finished = subprocess.run(
        [sys.executable, "-m", "tests.crash_child", point, url.render_as_string(), *(["profile"] if profiled else [])],
        check=False,
        cwd=Path(__file__).resolve().parents[1],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert finished.returncode == CRASH_EXIT, (
        f"{point}: child exited with code {finished.returncode}, expected {CRASH_EXIT}\n{finished.stderr}"
    )
