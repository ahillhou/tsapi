"""
TDX "RingCentral Request" form -> PCR360 Service Order (test).

The form's answers go into the SO's RC_* User Defined Fields (and the full
form into the remarks). It used to create a Service Request, but PCR360's
API drops UDFs on an SR and can't set them afterwards, so since 2026-12-01
it creates the Service Order directly.
"""

import logging
import re

from app.clients import pcr360
from app.clients.tdx import comment_on_ticket, download_attachment, get_ticket
from app.services.tdx_remarks import (
    build_ringcentral_request_remarks,
    build_service_request_remarks,
)

logger = logging.getLogger(__name__)

REQUEST_DESCRIPTION = "RingCentral New Request"

# Form field (TDX attribute name) -> PCR360 UDF identifier (PCR360 test,
# Admin > User Defined Fields, RECIDs 88-99, associated with Service Orders).
# Empty answers are left out.
TEXT_UDFS = {
    "RC Ext Options": "RC_EXT_REQUEST",
    "RC Exist Ext": "RC_EXIST_EXT",
    "RC Account Type": "RC_ACCOUNT_TYPE",
    "RC Location": "RC_LOCATION",
    "RC Address": "RC_LOCATION_DETAILS",
    "RC Outbound ID": "RC_OUTBOUND_ID",
    "RC Outbound ID Other": "RC_OUTBOUND_OTHER",
    "RC Queue Options List": "RC_QUEUE_LIST",
    "RC Physical Handset Data Port": "RC_DATA_PORT",
    "RC DASH COA": "RC_DASH_COA",
}
# Yes/No answers -> checkbox UDFs (1/0). Anything else is left out.
CHECKBOX_UDFS = {
    "RC Queue Options": "RC_QUEUE",
    "RC Physical Handset": "RC_DESK_PHONE",
}

# Longest SO description we send. PCR360 production has descriptions of
# 500 characters, so this is well inside its limit.
MAX_DESCRIPTION = 150

# Departments whose requests go to the OIT Communications Design group's
# workflow. Matched on the 6-digit department number in the ticket's
# Acct/Dept name; TDX shows it after the name, e.g.
# "SPSF Student Health Services 115017".
DESIGN_DEPARTMENTS = {
    "115017": "SPSF Student Health Services",
    "115009": "SPSF Student Counseling Services",
    "113018": "CHEW Employee Wellness",
    "111401": "OIT Technology Fee STF",
    "103008": "One Stop",
    "150012": "Athletic Information Tech",
    "110525": "Police Control",
    "190500": "VetMed Hospital Operations Administration",
    "103800": "Digital Learning",
}

# PCR360 (test) Service Desk Classification RECIDs (type Service Request).
# Each one's workflow steps assign the request to a workgroup. None = not
# created yet, so no sdc is sent. Look them up with:
#   SELECT RECID, NAME, SD_TYPE FROM SDC WHERE SD_TYPE = 'sd-service-request'
DESIGN_SDC: int | None = 7  # "SDC Design Test" -> Inventory Group (test stand-in)
DEFAULT_SDC: int | None = 8  # "SDC CSR Test" -> Customer Service Group

_DEPARTMENT_NUMBER = re.compile(r"\b(\d{6})\b")


def department_number(ticket: dict) -> str | None:
    """The 6-digit department number in the ticket's Acct/Dept, if any (last one wins)."""

    numbers = _DEPARTMENT_NUMBER.findall(ticket.get("AccountName") or "")
    return numbers[-1] if numbers else None


def is_design_department(ticket: dict) -> bool:
    return department_number(ticket) in DESIGN_DEPARTMENTS


def choose_sdc(ticket: dict) -> int | None:
    return DESIGN_SDC if is_design_department(ticket) else DEFAULT_SDC


def apply_sdc_workflow(sd_number: str, sdc: int) -> None:
    """
    Copy an SDC's workflow steps onto a new Service Order.

    PCR360 doesn't apply an SDC's workflow to a new record, so the steps are read from the
    SDC (SDC_WORKFLOW) and added one by one. Editing the SDC's workflow in
    PCR360 changes what new requests get, with no code change. Never raises:
    the SO already exists, so a failure leaves a remark on it instead.
    """

    try:
        steps = pcr360.sdc_workflow_steps(sdc)
    except pcr360.PCR360Error as exc:
        logger.error("Could not read SDC %s workflow for %s: %s", sdc, sd_number, exc)
        steps = None

    if steps is None:
        _workflow_remark(sd_number, sdc, "its workflow could not be read")
        return

    if not steps:
        logger.warning("SDC %s has no workflow steps; %s has no workflow", sdc, sd_number)
        _workflow_remark(sd_number, sdc, "it has no workflow steps")
        return

    failed = []

    for step in steps:
        added = pcr360.add_workflow_step(sd_number, **step)

        if added.get("status") in ("error", "failure"):
            logger.error("Workflow step %s was not added to %s: %s", step, sd_number, added)
            failed.append(step)

    logger.info("SDC %s: %d of %d workflow steps added to %s", sdc, len(steps) - len(failed), len(steps), sd_number)

    if failed:
        flows = ", ".join(str(step["sequence"]) for step in failed)
        _workflow_remark(sd_number, sdc, f"workflow step(s) {flows} could not be added")


def _workflow_remark(sd_number: str, sdc: int, problem: str) -> None:
    pcr360.add_remark(
        f"SDC {sdc}: {problem}. Please assign this request to its workgroup manually.",
        sd_number=sd_number,
    )


def sr_description(ticket: dict) -> str:
    """
    The SO's description, so requests can be told apart in PCR360's lists:
    "RingCentral New Request - Pat Doe, SPSF Student Health Services 115017 (TDX 777)".
    """

    who = ", ".join(
        part.strip() for part in (ticket.get("RequestorName"), ticket.get("AccountName")) if part and part.strip()
    )
    description = f"{REQUEST_DESCRIPTION} - {who}" if who else REQUEST_DESCRIPTION

    if ticket.get("ID"):
        description += f" (TDX {ticket['ID']})"

    if len(description) > MAX_DESCRIPTION:
        description = description[: MAX_DESCRIPTION - 3].rstrip() + "..."

    return description


def find_requestor(ticket: dict) -> int | None:
    """
    The PCR360 (test) contact whose Primary email is the ticket's requestor
    email, or None (no match, several, or the lookup failed). Never raises:
    the requestor is still in the remarks either way.
    """

    try:
        recid = pcr360.test_contact_by_email(ticket.get("RequestorEmail"))
    except pcr360.PCR360Error as exc:
        logger.warning("Requestor lookup failed for ticket %s: %s", ticket.get("ID"), exc)
        return None

    logger.info("Ticket %s requestor -> PCR360 contact %s", ticket.get("ID"), recid if recid else "none found")
    return recid


def form_udfs(ticket: dict) -> dict[str, str | int]:
    """The form's answers as {UDF identifier: value}; empty answers left out."""

    values: dict[str, str | int] = {}

    for attr in ticket.get("Attributes") or []:
        name = attr.get("Name")
        value = (attr.get("ValueText") or "").strip()

        if not value:
            continue

        if name in TEXT_UDFS:
            values[TEXT_UDFS[name]] = value
        elif name in CHECKBOX_UDFS and value.lower() in ("yes", "no"):
            values[CHECKBOX_UDFS[name]] = 1 if value.lower() == "yes" else 0

    return values


def tdx_comment(sd_number: str) -> str:
    return f"PCR360 (test) Service Order {sd_number} created. Added automatically by TS API."


def _create_order(description: str, remarks: str, requestor: int | None, udfs: dict) -> dict:
    """
    Create the SO with as much as PCR360 accepts: requestor and UDFs, then
    UDFs only, then neither. PCR360 refuses the whole record over one bad
    value (e.g. an unknown requestor contact) without creating anything, so
    a refused try is safe to repeat with less. The remarks always have
    everything. The last try's result (or error) is the answer.
    """

    tries = []
    for option in ((requestor, udfs), (None, udfs), (None, {})):
        if option not in tries:
            tries.append(option)

    for number, (who, fields) in enumerate(tries, start=1):
        last = number == len(tries)

        try:
            result = pcr360.create_service_order(description=description, remarks=remarks, requestor=who, udfs=fields)
        except pcr360.PCR360Error as exc:
            if last:
                raise
            logger.warning("PCR360 refused the SO (requestor %s, %d UDFs): %s; trying with less", who, len(fields), exc)
            continue

        if (result.get("servicedesk") and result.get("status") not in ("error", "failure")) or last:
            return result

        logger.warning("PCR360 refused the SO (requestor %s, %d UDFs): %s; trying with less", who, len(fields), result)

    raise AssertionError("unreachable")


def submit_ringcentral_request(ticket: dict) -> dict:
    """
    Create the Service Order (requestor and form UDFs set) and copy its
    SDC's workflow onto it.

    Attachments and the TDX comment come afterwards (finish_ringcentral_request),
    after TDX has its answer, so large files can't hold up or fail the form.
    """

    attachments = ticket.get("Attachments") or []
    design = is_design_department(ticket)
    sdc = choose_sdc(ticket)

    logger.info(
        "RingCentral request: ticket %s, %s, dept %r -> %s workflow (sdc %s), %d attachments",
        ticket["ID"],
        ticket["Title"],
        ticket.get("AccountName"),
        "design" if design else "default",
        sdc,
        len(attachments),
    )

    description = sr_description(ticket)
    remarks = build_ringcentral_request_remarks(ticket)  # always has the requestor's name and email
    requestor = find_requestor(ticket)
    udfs = form_udfs(ticket)

    result = _create_order(description, remarks, requestor, udfs)

    sd_number = result.get("servicedesk")
    if not sd_number or result.get("status") == "failure":
        # The route turns this into a 502 for TDX.
        logger.error("PCR360 did not create the SO: %s", result)
        return result

    logger.info("PCR360 SO number: %s", sd_number)

    if sdc is not None:
        apply_sdc_workflow(sd_number, sdc)

    return result


def finish_ringcentral_request(ticket: dict, result: dict) -> None:
    """
    After TDX has its answer: note the SO number on the TDX ticket, then copy
    the ticket's attachments to the SO one call each (sending files with the
    create made PCR360 fail the whole record, 2026-11-10). Never raises: a
    file that can't be copied gets a remark on the SO instead.
    """

    sd_number = result.get("servicedesk")
    if not sd_number or result.get("status") in ("error", "failure"):
        return

    try:
        comment_on_ticket(ticket["ID"], tdx_comment(sd_number), ticket.get("AppID"))
        logger.info("Noted %s on TDX ticket %s", sd_number, ticket["ID"])
    except Exception as exc:
        logger.error("Could not comment on TDX ticket %s about %s: %s", ticket["ID"], sd_number, type(exc).__name__)

    for attachment in ticket.get("Attachments") or []:
        name = attachment.get("Name") or "attachment"

        try:
            file_content = download_attachment(attachment["ContentUri"])
            upload = pcr360.upload_attachment(sd_number=sd_number, filename=name, file_content=file_content)
            failed = upload.get("status") in ("error", "failure")
        except Exception as exc:
            logger.error("Attachment %s was not copied to %s: %s", name, sd_number, type(exc).__name__)
            failed = True
        else:
            if failed:
                logger.error("Attachment %s was not added to %s: %s", name, sd_number, upload)

        if failed:
            pcr360.add_remark(  # never raises
                f"Attachment {name} could not be copied from TDX ticket {ticket['ID']}; "
                "please get it from the ticket.",
                sd_number=sd_number,
            )


def process_ringcentral_ticket(ticket_id: int) -> dict:
    """Fetch a ticket from TDX and create a Service Request from it (debug)."""

    ticket = get_ticket(ticket_id)

    return pcr360.create_service_request(
        description=ticket["Title"],
        remarks=build_service_request_remarks(ticket),
    )
