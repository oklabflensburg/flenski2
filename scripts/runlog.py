#!/usr/bin/env python3
"""
Run log helper for the pipeline scripts (scrape.py, scrape_recherche.py,
scripts/ingest.py).

setup(name) mirrors stdout and stderr of the script into
log/<name>_<timestamp>.log (one file per run) in addition to the normal
console output, so manual and cron runs both leave a trace in the
project's log/ folder. Logging is strictly best effort: if the log
directory cannot be created or written, the pipeline runs unchanged.

Old run logs of the same script are pruned (newest KEEP kept) so the
folder cannot grow unbounded across nightly cron runs.

Import: `import runlog` from scripts/*.py (their directory is on
sys.path), `import scripts.runlog` from the project root scripts.
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

DEFAULT_DIR = "log"          # relative to the project root (WORKDIR in the container)
KEEP = 30                    # run logs to keep per script


class _Tee:
    """Write-through proxy: console stream first, log file second."""

    def __init__(self, stream, log):
        self._stream = stream
        self._log = log

    def write(self, text):
        self._stream.write(text)
        try:
            self._log.write(text)
        except OSError:
            pass
        return len(text)

    def flush(self):
        self._stream.flush()
        try:
            self._log.flush()
        except OSError:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def _prune(log_dir: Path, name: str, keep: int) -> None:
    """Delete the oldest run logs of this script beyond `keep`."""
    try:
        runs = sorted(log_dir.glob(f"{name}_*.log"), key=lambda p: p.name)
        for old in runs[:max(len(runs) - keep, 0)]:
            old.unlink()
    except OSError:
        pass


def setup(name: str, keep: int = KEEP):
    """Mirror stdout/stderr into log/<name>_<timestamp>.log.

    Returns the log path, or None if logging could not be set up (the
    caller may then just continue without a run log).
    """
    log_dir = Path(os.environ.get("LOG_DIR", DEFAULT_DIR))
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")
        path = log_dir / f"{name}_{stamp}.log"
        log = path.open("w", encoding="utf-8")
    except OSError:
        return None

    sys.stdout = _Tee(sys.stdout, log)
    sys.stderr = _Tee(sys.stderr, log)
    log.write(f"=== {name} started {stamp} (pid {os.getpid()}), "
              f"args: {' '.join(sys.argv[1:]) or '(none)'} ===\n")
    _prune(log_dir, name, keep)
    return path
