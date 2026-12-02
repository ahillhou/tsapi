"""On-demand reports (CSV downloads). Protected by REPORTS_SECRET."""

import logging
from datetime import date

from fastapi import APIRouter, Depends, File, HTTPException, Query, Response, UploadFile
from fastapi.concurrency import run_in_threadpool

from app.clients.pcr360 import PCR360Error
from app.clients.ringcentral.analytics import MAX_ANALYTICS_DAYS
from app.clients.ringcentral.errors import RingCentralError
from app.core import audit
from app.core.security import require_reports_secret
from app.services import att_number_audit, company_rules_report, number_audit, ringcentral_reports, spreadsheet

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/reports",
    tags=["reports"],
    dependencies=[Depends(require_reports_secret)],
)


@router.get(
    "/ringcentral/unused-licenses",
    summary="RingCentral users with no calls (CSV)",
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {}}, "description": "CSV file"},
        401: {"description": "Missing or wrong secret (use Authorize)"},
        502: {"description": "RingCentral refused or failed"},
    },
)
async def unused_licenses(
    days: int = Query(
        ringcentral_reports.DEFAULT_UNUSED_DAYS,
        ge=1,
        le=MAX_ANALYTICS_DAYS,
        description="Look back this many days (1-184).",
    ),
):
    """
    Enabled RingCentral users with no inbound or outbound calls in the last
    `days` days: candidates for reclaiming a license.

    On this page: click **Authorize**, paste the reports secret, then
    **Try it out** > **Execute** > **Download file**. It can take a minute
    or two for a large account.
    """

    try:
        rows = await run_in_threadpool(ringcentral_reports.unused_licenses, days)
    except RingCentralError as exc:
        logger.error("Unused licenses report failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None

    body = ringcentral_reports.to_csv(rows, ringcentral_reports.UNUSED_COLUMNS)
    filename = f"ringcentral-unused-{days}d-{date.today().isoformat()}.csv"

    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _run_number_audit() -> dict:
    try:
        return await run_in_threadpool(number_audit.run_audit)
    except (RingCentralError, PCR360Error) as exc:
        logger.error("Number audit failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None


@router.get(
    "/number-audit",
    summary="Phone number audit: PCR360 vs RingCentral (CSV)",
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {}}, "description": "CSV file"},
        401: {"description": "Missing or wrong secret (use Authorize)"},
        502: {"description": "PCR360 or RingCentral refused or failed"},
    },
)
async def phone_number_audit(
    include_matches: bool = Query(
        False,
        description="Also list numbers that agree (PCR360 Active, RingCentral assigned).",
    ),
):
    """
    Every phone number in PCR360 **production** or RingCentral, one row
    each. The **Comparison** column says where the number is in each system:

    - PCR360 side: *Not in PCR360*, *Available*, *Active*, *Order Pending*, *Inactive*
    - RingCentral side: *not in RingCentral*, *assigned* (on an extension), *unassigned*

    e.g. "PCR360 Available, RingCentral assigned" or "PCR360 Active, not in
    RingCentral". Numbers that agree (Active and assigned) are left out unless
    **include_matches** is true. Filter on **RingCentral Type** to drop e.g.
    ContactCenterNumber. Read-only on both systems; takes 1-3 minutes.

    On this page: click **Authorize**, paste the reports secret, then
    **Try it out** > **Execute** > **Download file**. For just the counts,
    use **/reports/number-audit/summary**.
    """

    audit = await _run_number_audit()
    rows = [
        {c: row[c] for c in number_audit.COLUMNS}
        for row in audit["rows"]
        if include_matches or not number_audit.is_match(row)
    ]

    body = ringcentral_reports.to_csv(rows, number_audit.COLUMNS)
    filename = f"number-audit-{date.today().isoformat()}.csv"

    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get(
    "/number-audit/summary",
    summary="Phone number audit: counts only (JSON)",
    responses={
        401: {"description": "Missing or wrong secret (use Authorize)"},
        502: {"description": "PCR360 or RingCentral refused or failed"},
    },
)
async def phone_number_audit_summary():
    """
    How many numbers fall in each comparison (see /reports/number-audit),
    matches included, shown right on this page. Takes 1-3 minutes.
    """

    audit = await _run_number_audit()

    return {
        "pcr360_phone_services": audit["pcr360_phone_services"],
        "ringcentral_numbers": audit["ringcentral_numbers"],
        "counts": number_audit.summarize(audit["rows"]),
    }


# ---- audit logs (app/core/audit.py) -------------------------------------


@router.get(
    "/audit/{log}/months",
    summary="Months that have an audit log",
    responses={401: {"description": "Missing or wrong secret (use Authorize)"}},
)
async def audit_log_months(log: str):
    """
    Months with a CSV for this audit log, newest first, e.g. `nurse-dayoff`
    (one row per day-off/back text).
    """

    return {"log": log, "months": audit.months(log)}


@router.get(
    "/audit/{log}",
    summary="Download an audit log (CSV)",
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {}}, "description": "CSV file"},
        400: {"description": "Bad log name or month"},
        401: {"description": "Missing or wrong secret (use Authorize)"},
        404: {"description": "No rows for that month"},
    },
)
async def audit_log(
    log: str,
    month: str | None = Query(None, description="YYYY-MM; this month if left empty."),
):
    """
    One month of an audit log as recorded, e.g. `nurse-dayoff`: every
    day-off/back text, what it was read as, who it changed and the reply.

    On this page: click **Authorize**, paste the reports secret, then
    **Try it out** > **Execute** > **Download file**.
    """

    month = month or audit.now().strftime("%Y-%m")

    try:
        body = audit.read(log, month)
    except ValueError:
        raise HTTPException(status_code=400, detail="Log names are lower case; month is YYYY-MM") from None

    if body is None:
        raise HTTPException(status_code=404, detail=f"No {log} rows for {month}")

    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{log}-{month}.csv"'},
    )


# ---- AT&T number audit (upload) -----------------------------------------


async def _run_att_audit(report: UploadFile, all_numbers: bool, call_days: int = 0) -> dict:
    content = await report.read()

    try:
        rows = spreadsheet.read_rows(report.filename or "", content)
    except spreadsheet.SpreadsheetError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    try:
        return await run_in_threadpool(att_number_audit.run_att_audit, rows, all_numbers, call_days)
    except (RingCentralError, PCR360Error) as exc:
        logger.error("AT&T number audit failed: %s", exc)
        raise HTTPException(status_code=502, detail=str(exc)) from None


ATT_RESPONSES = {
    400: {"description": "The file isn't a readable .xlsx or .csv"},
    401: {"description": "Missing or wrong secret (use Authorize)"},
    502: {"description": "PCR360 or RingCentral refused or failed"},
}


@router.post(
    "/number-audit/att",
    summary="AT&T number report vs RingCentral and PCR360 (CSV)",
    response_class=Response,
    responses={200: {"content": {"text/csv": {}}, "description": "CSV file"}, **ATT_RESPONSES},
)
async def att_number_audit_csv(
    report: UploadFile = File(..., description="AT&T's User Inventory report (.xlsx or .csv)."),
    all_numbers: bool = Query(
        False,
        description="Also list every RingCentral/PCR360 number AT&T doesn't have "
        "(\"Not on AT&T list\"): the phone number audit and the AT&T list in one sheet.",
    ),
    call_days: int = Query(
        ringcentral_reports.DEFAULT_UNUSED_DAYS,
        ge=0,
        le=MAX_ANALYTICS_DAYS,
        description="Add the RingCentral user, department and calls in the last this many days "
        "for numbers on a user extension (0-184; 0 leaves them out).",
    ),
):
    """
    Upload AT&T's number inventory report (e.g. UserInvRpt_....xlsx) and get
    one row per AT&T number with a **Category**:

    - *In RingCentral (moved; AT&T still lists it)*: for the AT&T cleanup
    - *Not in RingCentral, PCR360 Active*: still at AT&T, or PCR is stale
    - *Not in RingCentral, PCR360 Available*: spare numbers nothing uses
    - *Not in RingCentral or PCR360*: nobody tracks it

    plus an **AT&T** column and the phone number audit's PCR360 and
    RingCentral columns. With **all_numbers**, every RingCentral and PCR360
    number AT&T doesn't list is added too (*Not on AT&T list*), so one sheet
    has all three systems. Numbers on a RingCentral user extension also get
    the user's name, department and **calls** over the last **call_days**
    days (as in /reports/ringcentral/unused-licenses): 0 calls = a license
    nobody uses. The numbers are read from the "Public TN" column (or the first column).
    Read-only on every system; the file isn't kept. Takes 1-3 minutes.

    On this page: click **Authorize**, paste the reports secret, then
    **Try it out**, choose the file, **Execute** > **Download file**.
    """

    audit = await _run_att_audit(report, all_numbers, call_days)
    body = ringcentral_reports.to_csv(audit["rows"], audit["columns"])
    filename = f"att-number-audit{'-all' if all_numbers else ''}-{date.today().isoformat()}.csv"

    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/number-audit/att/summary",
    summary="AT&T number report: counts only (JSON)",
    responses=ATT_RESPONSES,
)
async def att_number_audit_summary(
    report: UploadFile = File(..., description="AT&T's User Inventory report (.xlsx or .csv)."),
    all_numbers: bool = Query(
        False,
        description="Also list every RingCentral/PCR360 number AT&T doesn't have "
        "(\"Not on AT&T list\"): the phone number audit and the AT&T list in one sheet.",
    ),
):
    """How many AT&T numbers fall in each category (see /reports/number-audit/att)."""

    audit = await _run_att_audit(report, all_numbers)

    return {
        "att_numbers": audit["att_numbers"],
        "unreadable_cells": audit["unreadable"],
        "counts": att_number_audit.summarize(audit["rows"]),
    }


# ---- company custom rules (background job) ------------------------------


@router.post(
    "/ringcentral/custom-rules/run",
    summary="Start reading the company custom rules (background)",
    status_code=202,
    responses={401: {"description": "Missing or wrong secret (use Authorize)"}},
)
async def company_custom_rules_run():
    """
    Starts reading every RingCentral company custom rule (Phone System >
    Company > Company Call Handling > Custom rules). It takes several
    minutes; watch **/reports/ringcentral/custom-rules/status**, then
    download **/reports/ringcentral/custom-rules**. Running it again while
    it runs does nothing. Read-only.
    """

    return company_rules_report.start()


@router.get(
    "/ringcentral/custom-rules/status",
    summary="Progress of the company custom rules report",
    responses={401: {"description": "Missing or wrong secret (use Authorize)"}},
)
async def company_custom_rules_status():
    """`never run`, `running` (with rules read so far), `done` or `failed`."""

    return company_rules_report.status()


@router.get(
    "/ringcentral/custom-rules",
    summary="Company custom rules and their numbers (CSV)",
    response_class=Response,
    responses={
        200: {"content": {"text/csv": {}}, "description": "CSV file"},
        401: {"description": "Missing or wrong secret (use Authorize)"},
        409: {"description": "No finished run yet (start one with /run)"},
    },
)
async def company_custom_rules_csv():
    """
    The last finished run: one row per company custom rule and number it's
    linked to, with whether it's enabled, the action and where it sends
    calls (extension, name, type), its schedule and callers.

    On this page: **Authorize**, run **POST /reports/ringcentral/custom-rules/run**,
    wait until **status** says `done`, then **Try it out** > **Execute** here
    > **Download file**.
    """

    rows, finished = company_rules_report.latest_rows()

    if rows is None:
        state = company_rules_report.status()
        raise HTTPException(
            status_code=409,
            detail=f"No finished run yet ({state['status']}); start one with POST /reports/ringcentral/custom-rules/run",
        )

    body = ringcentral_reports.to_csv(rows, company_rules_report.COLUMNS)
    stamp = (finished or "").replace(":", "").replace(" ", "-")

    return Response(
        content=body,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="company-custom-rules-{stamp}.csv"'},
    )
