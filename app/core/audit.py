"""
Audit logs: one CSV row per thing the service did, for quality control.

    from app.core import audit
    audit.record("nurse-dayoff", NURSE_COLUMNS, {"sender": ..., "outcome": ...})

Rows go to <AUDIT_LOG_DIR>/<log>-<YYYY-MM>.csv (a new file each month),
with a header row when the file is new and the time in Eastern time first.
deploy.sh mounts the host's tsapi/audit folder at /app/audit, so the files
survive redeploys; they hold staff phone numbers, so they stay out of git
and out of the image. Download them with GET /reports/audit/<log>.

Writing a row never fails the request: a problem is logged and the
request carries on.
"""

import csv
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TIMEZONE = ZoneInfo("America/New_York")
TIME_COLUMN = "time"

# Log names are used in file names and URLs.
_NAME = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_MONTH = re.compile(r"^\d{4}-\d{2}$")

_lock = threading.Lock()


def log_dir() -> Path:
    return Path(get_settings().audit_log_dir)


def log_path(log: str, month: str) -> Path:
    if not _NAME.match(log) or not _MONTH.match(month):
        raise ValueError(f"bad audit log name or month: {log!r} {month!r}")
    return log_dir() / f"{log}-{month}.csv"


def now() -> datetime:
    return datetime.now(TIMEZONE)


def record(log: str, columns: list[str], row: dict) -> None:
    """
    Append `row` to this month's `log` file. Columns are written in the
    order given, after the time; keys not in `columns` are ignored and
    missing ones are left empty.
    """

    stamp = now()

    try:
        path = log_path(log, stamp.strftime("%Y-%m"))
        values = {TIME_COLUMN: stamp.strftime("%Y-%m-%d %H:%M:%S"), **row}

        with _lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            new = not path.exists() or path.stat().st_size == 0

            # utf-8-sig so Excel shows names with accents correctly.
            with path.open("a", newline="", encoding="utf-8-sig" if new else "utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=[TIME_COLUMN, *columns], extrasaction="ignore")
                if new:
                    writer.writeheader()
                writer.writerow({k: _cell(v) for k, v in values.items()})
    except Exception:
        logger.exception("Could not write the %s audit log row: %s", log, row)


def _cell(value) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def months(log: str) -> list[str]:
    """Months that have a `log` file, newest first."""

    if not _NAME.match(log) or not log_dir().is_dir():
        return []

    found = []
    for path in log_dir().glob(f"{log}-*.csv"):
        month = path.stem[len(log) + 1:]
        if _MONTH.match(month):
            found.append(month)

    return sorted(found, reverse=True)


def read(log: str, month: str) -> bytes | None:
    """The month's file as it is on disk, or None if there is none."""

    path = log_path(log, month)
    return path.read_bytes() if path.is_file() else None
