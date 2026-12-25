"""Logging setup.

The worker runs unattended under launchd or Task Scheduler, so its log is the only account
of what happened. One line per event, timestamped, no colour codes to confuse a log file.
"""

from __future__ import annotations

import logging
import os
import sys

_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
_DATEFMT = "%Y-%m-%dT%H:%M:%S%z"


def configure(level: str | None = None) -> None:
    """Install the worker's root handler. Safe to call more than once."""
    resolved = (level or os.environ.get("VID2LANG_LOG_LEVEL") or "INFO").upper()
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(_FORMAT, datefmt=_DATEFMT))
    root.addHandler(handler)
    root.setLevel(getattr(logging, resolved, logging.INFO))


def get(name: str) -> logging.Logger:
    return logging.getLogger(f"vid2lang.{name}")
