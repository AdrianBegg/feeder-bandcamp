"""Process logging with rotation and secret redaction.

The container runs ``python -m feeder``, so both the terminal/container log
and a rotating file under the data directory receive the same records. The
management console tails that file through ``/api/v1/logs``.
"""

from __future__ import annotations

import logging
import os
import re
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3

_REDACTION_PATTERNS = (
    (re.compile(r'(identity_token\s*=\s*")[^"]*(")'), r"\1<redacted>\2"),
    (re.compile(r'(password\s*=\s*")[^"]*(")'), r"\1<redacted>\2"),
    (re.compile(r"(BANDCAMP_IDENTITY_TOKEN[=:]\s*)[^\s]+"), r"\1<redacted>"),
    (re.compile(r"(SUBSONIC_PASSWORD[=:]\s*)[^\s]+"), r"\1<redacted>"),
    (re.compile(r"(Cookie:\s*identity=)[^\s]+"), r"\1<redacted>"),
)
_ACCESS_SKIP = ("/api/v1/logs", "/healthz")


class RedactingFormatter(logging.Formatter):
    def __init__(self, *args, secrets: Iterable[str] = (), **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.secrets = [secret for secret in secrets if len(secret) >= 4]

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self.secrets:
            text = text.replace(secret, "<redacted>")
        for pattern, replacement in _REDACTION_PATTERNS:
            text = pattern.sub(replacement, text)
        return text


class PrivateRotatingFileHandler(RotatingFileHandler):
    """Keep the transcript mode 600, including after rotation."""

    def _open(self):
        stream = super()._open()
        try:
            os.chmod(self.baseFilename, 0o600)
        except OSError:
            pass
        return stream


class SkipInternalAccessFilter(logging.Filter):
    """Keep the log viewer's own polling out of the transcript."""

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not any(path in message for path in _ACCESS_SKIP)


def default_log_path(database_path: str) -> Path:
    return Path(database_path).with_name("bandcamp-feeder.log")


def configure_logging(
    log_path: str | Path,
    *,
    secrets: Iterable[str] = (),
    level: int = logging.INFO,
) -> Path:
    """Configure root logging once and return the active log file path."""
    path = Path(log_path)
    formatter = RedactingFormatter(LOG_FORMAT, secrets=secrets)

    root = logging.getLogger()
    root.setLevel(level)
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    stream = logging.StreamHandler()
    stream.setFormatter(formatter)
    root.addHandler(stream)

    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = PrivateRotatingFileHandler(
            path,
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
    except OSError:
        logging.getLogger(__name__).exception(
            "Could not open log file %s; continuing with terminal logging", path
        )
        return path

    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)

    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, SkipInternalAccessFilter) for item in access.filters):
        access.addFilter(SkipInternalAccessFilter())
    return path
