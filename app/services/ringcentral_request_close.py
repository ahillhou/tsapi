"""
Close the TDX ticket when its RingCentral request's Service Order is complete.

The RingCentral Request form (sandbox TDX) creates a Service Request in
PCR360 **test** (ringcentral_request.py). Staff convert it to a Service
Order when the work is approved: PCR360 converts in place, so SR-000100
becomes SO000100 and keeps its description, which holds "(TDX <ticket id>)".
Once the Service Order is marked Complete (or later Finalized), this sets
its **sandbox** TDX ticket to Resolved with a private comment. Converting
alone closes nothing.

Same safety rules as access_request_close: closed tickets are never
touched, a ticket that was closed before and reopened is left for a person,
and PCR360 is never written to.
"""

import asyncio
import logging
import re
import threading
from datetime import datetime, timedelta

from fastapi.concurrency import run_in_threadpool

from app.clients import pcr360, tdx
from app.core.config import get_settings
from app.services.access_request_close import CLOSED_STATUS_CLASSES, _tdx, _why, closed_before

logger = logging.getLogger(__name__)

# Sandbox TDX "Resolved" (same ID as production; GET /api/2278/tickets/statuses
# on the sandbox, 2026-11-30).
RESOLVED_STATUS_ID = 98857

DEFAULT_DAYS = 14

# Tickets seen closed or found reopened since the app started; not read again.
_known_closed: set[int] = set()
_left_open: set[int] = set()
_lock = threading.Lock()

# "RingCentral New Request - Pat Doe, Dept 115017 (TDX 24614819)"
_TICKET_ID = re.compile(r"\(TDX (\d+)\)\s*$")


def ticket_id(description: str | None) -> int | None:
    """The TDX ticket number at the end of the SR/SO description."""

    match = _TICKET_ID.search(description or "")
    return int(match.group(1)) if match else None


def comment(so_number: str) -> str:
    return f"Service Order {so_number} completed in PCR360 (test). Closed automatically by TS API."


def close_completed(days: int = DEFAULT_DAYS, dry_run: bool = True, only: str | None = None) -> dict:
    """
    Resolve the sandbox TDX tickets of RingCentral requests whose Service
    Order was completed in the last `days` days. With dry_run, nothing in
    TDX changes. `only` limits it to one Service Order number.

    Raises PCR360Error if the PCR360 query fails; a failure on one ticket is
    recorded in its result and the rest still run.
    """

    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")

    with _lock:
        orders = pcr360.test_completed_ringcentral_orders(since)

        if only:
            orders = [o for o in orders if o["SD_NUMBER"] == only.strip().upper()]

        run = {}
        results = [_close_one(order, dry_run, run) for order in orders]

    counts: dict[str, int] = {}
    for result in results:
        counts[result["action"]] = counts.get(result["action"], 0) + 1

    logger.info(
        "RingCentral request close-out (%s, completed since %s): %s",
        "dry run" if dry_run else "live",
        since,
        counts or "nothing to do",
    )

    return {"dry_run": dry_run, "since": since, "counts": counts, "results": results}


def _closed_names(run: dict, app_id: int) -> set[str]:
    key = ("closed_names", app_id)

    if key not in run:
        statuses = _tdx(tdx.get_ticket_statuses, app_id)
        run[key] = {st["Name"].strip().lower() for st in statuses if st.get("StatusClass") in CLOSED_STATUS_CLASSES}

    return run[key]


def _close_one(order: dict, dry_run: bool, run: dict) -> dict:
    so_number = order["SD_NUMBER"]
    tid = ticket_id(order.get("DESCRIPTION"))
    result = {"service_order": so_number, "completed": order.get("COMPLETE_DATE"), "ticket": tid}

    if tid is None:
        return {**result, "action": "no ticket number"}

    if tid in _known_closed:
        return {**result, "action": "already closed"}

    if tid in _left_open:
        return {**result, "action": "reopened, left open"}

    try:
        ticket = _tdx(tdx.get_ticket, tid)
    except Exception as exc:
        logger.error("Could not read sandbox TDX ticket %s for %s: %s", tid, so_number, _why(exc))
        return {**result, "action": "error", "error": f"read failed: {_why(exc)}"}

    result["ticket_status"] = ticket.get("StatusName")
    app_id = ticket.get("AppID") or get_settings().tdx_app_id

    if ticket.get("StatusClass") in CLOSED_STATUS_CLASSES:
        _known_closed.add(tid)
        return {**result, "action": "already closed"}

    try:
        reopened = closed_before(_tdx(tdx.get_ticket_feed, app_id, tid), _closed_names(run, app_id))
    except Exception as exc:
        logger.error("Could not read the history of sandbox TDX ticket %s for %s: %s", tid, so_number, _why(exc))
        return {**result, "action": "error", "error": f"history read failed: {_why(exc)}"}

    if reopened:
        _left_open.add(tid)
        logger.warning(
            "Sandbox TDX ticket %s (%s) was closed before and reopened (%s); left open for a person",
            tid,
            so_number,
            ticket.get("StatusName"),
        )
        return {**result, "action": "reopened, left open"}

    if dry_run:
        logger.info("Dry run: would resolve sandbox TDX ticket %s (%s)", tid, so_number)
        return {**result, "action": "would resolve"}

    try:
        _tdx(tdx.update_ticket_status, app_id, tid, RESOLVED_STATUS_ID, comment(so_number))
    except Exception as exc:
        logger.error("Could not resolve sandbox TDX ticket %s for %s: %s", tid, so_number, _why(exc))
        return {**result, "action": "error", "error": f"update failed: {_why(exc)}"}

    _known_closed.add(tid)
    logger.info("Resolved sandbox TDX ticket %s (%s completed in PCR360)", tid, so_number)
    return {**result, "action": "resolved"}


INTERVAL_SECONDS = 15 * 60


async def run_forever() -> None:
    """The timer: run close_completed every INTERVAL_SECONDS. Never raises."""

    mode = get_settings().ringcentral_request_autoclose
    logger.info("RingCentral request close-out timer started (%s, every %d min)", mode, INTERVAL_SECONDS // 60)

    while True:
        await asyncio.sleep(INTERVAL_SECONDS)

        try:
            await run_in_threadpool(close_completed, DEFAULT_DAYS, mode != "on")
        except Exception as exc:
            logger.error("RingCentral request close-out run failed: %s", exc)
