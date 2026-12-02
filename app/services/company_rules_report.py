"""
Company custom rules report: every RingCentral company call-handling custom
rule (Phone System > Company > Company Call Handling > Custom rules) with
the numbers it's linked to and where it sends calls. The Admin Portal has
no export for these.

One CSV row per rule and called number (a rule with no numbers still gets
one row). Reading ~400 rules takes several minutes under RingCentral's rate
limits, so it runs as a background job: start() kicks it off, status()
says how far along it is, and the finished rows stay in memory until the
next run or a redeploy. Read-only.
"""

import logging
import threading

from app.clients.ringcentral import company_rules
from app.clients.ringcentral.auth import get_platform
from app.core import audit

logger = logging.getLogger(__name__)

COLUMNS = [
    "Rule",
    "Enabled",
    "Number",
    "Action",
    "Sends To Extension",
    "Sends To Name",
    "Sends To Type",
    "Schedule",
    "Callers",
    "Rule ID",
    "Error",
]

ACTIONS = {
    "Bypass": "Send to extension",
    "Operator": "Send to operator",
    "Disconnect": "Disconnect",
}

_DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _fmt_number(number: str | None) -> str:
    digits = "".join(ch for ch in str(number or "") if ch.isdigit())[-10:]
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else str(number or "")


def schedule_text(schedule: dict | None) -> str:
    """'Mon 08:00-17:00; Tue ...', date ranges, or Business/After hours; '' = always."""

    if not schedule:
        return ""

    parts = []
    for day in _DAYS:
        for r in (schedule.get("weeklyRanges") or {}).get(day) or []:
            parts.append(f"{day[:3].title()} {r.get('from', '')}-{r.get('to', '')}")
    for r in schedule.get("ranges") or []:
        parts.append(f"{r.get('from', '')} to {r.get('to', '')}")
    if schedule.get("ref"):
        parts.append({"BusinessHours": "Business hours", "AfterHours": "After hours"}.get(schedule["ref"], schedule["ref"]))

    return "; ".join(parts)


def build_rows(rules: list[dict], extensions: list[dict]) -> list[dict]:
    """Pure: rules (as read) + every extension -> CSV rows, sorted by rule name then number."""

    by_id = {str(e.get("id")): e for e in extensions}
    rows = []

    for rule in rules:
        target = rule.get("extension") or {}
        ext = by_id.get(str(target.get("id") or ""), {})
        base = {
            "Rule": rule.get("name") or "",
            "Enabled": "yes" if rule.get("enabled") else "no",
            "Action": ACTIONS.get(rule.get("callHandlingAction"), rule.get("callHandlingAction") or ""),
            "Sends To Extension": str(ext.get("extensionNumber") or target.get("extensionNumber") or ""),
            "Sends To Name": ext.get("name") or target.get("name") or "",
            "Sends To Type": ext.get("type") or "",
            "Schedule": schedule_text(rule.get("schedule")),
            "Callers": ", ".join(
                c.get("callerId") or c.get("name") or "" for c in rule.get("callers") or []
            ),
            "Rule ID": str(rule.get("id") or ""),
            "Error": rule.get("error") or "",
        }
        numbers = [c.get("phoneNumber") for c in rule.get("calledNumbers") or []] or [None]
        for number in numbers:
            rows.append({**base, "Number": _fmt_number(number) if number else ""})

    rows.sort(key=lambda r: (r["Rule"].lower(), r["Number"]))
    return rows


# ---- background job --------------------------------------------------------

_lock = threading.Lock()
_state: dict = {"status": "never run"}


_HIDDEN = ("rows", "previous_rows")


def status() -> dict:
    """{"status": "never run" | "running" | "done" | "failed", ...} (no rows)."""

    with _lock:
        return {k: v for k, v in _state.items() if k not in _HIDDEN}


def _set(**values) -> None:
    with _lock:
        _state.update(values)


def run() -> list[dict]:
    """Read every custom rule now (blocking) and keep the rows."""

    platform = get_platform()

    def progress(done, total):
        _set(rules_read=done, rules_total=total)

    rules = company_rules.read_custom_rules(platform, progress=progress)
    extensions = company_rules.list_all_extensions(platform)
    result = build_rows(rules, extensions)

    logger.info(
        "Company custom rules: %d rules, %d rows, %d unreadable",
        len(rules),
        len(result),
        sum(1 for r in rules if r.get("error")),
    )
    return result


def _job() -> None:
    try:
        result = run()
        _set(status="done", finished=audit.now().strftime("%Y-%m-%d %H:%M:%S"), rows=result, row_count=len(result))
    except Exception as exc:  # reported through status(), never raised into the server
        logger.exception("Company custom rules report failed")
        _set(status="failed", finished=audit.now().strftime("%Y-%m-%d %H:%M:%S"), error=f"{type(exc).__name__}: {exc}")


def start() -> dict:
    """Start a run in the background unless one is already running."""

    with _lock:
        if _state.get("status") == "running":
            return {k: v for k, v in _state.items() if k not in _HIDDEN}
        previous = {k: _state[k] for k in ("rows", "row_count", "finished") if k in _state}
        _state.clear()
        _state.update(status="running", started=audit.now().strftime("%Y-%m-%d %H:%M:%S"), rules_read=0)
        # Keep the last finished result downloadable while a new run goes.
        if previous.get("rows") is not None:
            _state.update(previous_rows=previous["rows"], previous_finished=previous.get("finished"))
        started = {k: v for k, v in _state.items() if k not in _HIDDEN}

    threading.Thread(target=_job, name="company-rules-report", daemon=True).start()
    return started


def latest_rows() -> tuple[list[dict] | None, str | None]:
    """The newest finished rows and when they finished (a previous run's while one is running)."""

    with _lock:
        if _state.get("status") == "done":
            return _state.get("rows"), _state.get("finished")
        return _state.get("previous_rows"), _state.get("previous_finished")
