"""Rotating logger with automatic credential redaction."""

from __future__ import annotations

import logging
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from .vault import get_app_data_dir

_REDACT_PATTERNS = [
    (re.compile(r"(user_password|upass|password|passwd|pwd|token|authorization)=([^&\s\"']+)", re.I), r"\1=***"),
    (re.compile(r'("(?:password|upass|user_password|token|cookie)"\s*:\s*")([^"]*)(")', re.I), r"\1***\3"),
]


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        for pat, repl in _REDACT_PATTERNS:
            msg = pat.sub(repl, msg)
        record.msg = msg
        record.args = ()
        return True


def setup_logger(name: str = "campus_guard", data_dir: Optional[Path] = None) -> logging.Logger:
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    log_dir = (data_dir or get_app_data_dir()) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "campus_guard.log"

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    redactor = RedactingFilter()

    fh = RotatingFileHandler(log_file, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    fh.addFilter(redactor)
    logger.addHandler(fh)

    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(redactor)
    logger.addHandler(sh)
    return logger
