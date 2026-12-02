"""
AT&T number audit: every number on AT&T's inventory report, checked
against RingCentral and PCR360 (production).

AT&T's "User Inventory" export (UserInvRpt_....xlsx) is a plain list of
numbers in a "Public TN" column (values like '8659740485', quotes
included); the other columns just repeat the number. Numbers already in
RingCentral have been moved there, so AT&T shouldn't still list them
(737 on the 2026-11-04 report, the list behind the AT&T cleanup
paperwork). Each AT&T number gets a Category:

    In RingCentral (moved; AT&T still lists it)
    Not in RingCentral, PCR360 Active         still at AT&T, or PCR is stale
    Not in RingCentral, PCR360 Order Pending
    Not in RingCentral, PCR360 Inactive
    Not in RingCentral, PCR360 Available      spare numbers nothing uses
    Not in RingCentral or PCR360              nobody tracks it

plus the phone number audit's own PCR360-vs-RingCentral columns, so e.g.
a moved number that PCR360 still calls Available stands out.
Read-only on every system; the uploaded file is not kept.
"""

import logging
import re

from app.services import number_audit
from app.services.number_audit import ten_digits

logger = logging.getLogger(__name__)

NUMBER_HEADERS = ("public tn", "tn", "telephone number", "phone number", "number")

IN_RC = "In RingCentral (moved; AT&T still lists it)"
NOT_IN_RC = {
    "ACTIVE": "Not in RingCentral, PCR360 Active",
    "ORDER_PENDING": "Not in RingCentral, PCR360 Order Pending",
    "INACTIVE": "Not in RingCentral, PCR360 Inactive",
    "AVAILABLE": "Not in RingCentral, PCR360 Available",
}
NEITHER = "Not in RingCentral or PCR360"
CATEGORIES = [IN_RC, *NOT_IN_RC.values(), NEITHER]

COLUMNS = ["Category", "Number", *[c for c in number_audit.COLUMNS if c != "Number"]]


def att_numbers(rows: list[list[str]]) -> tuple[list[str], int]:
    """
    The 10-digit numbers in the report's number column ("Public TN", or the
    first column if no header matches), in file order without repeats, and
    how many non-empty cells weren't a phone number.
    """

    if not rows:
        return [], 0

    header = [re.sub(r"\s+", " ", (h or "").strip().strip("'")).lower() for h in rows[0]]
    column = next((header.index(h) for h in NUMBER_HEADERS if h in header), None)
    data = rows[1:] if column is not None else rows
    column = column or 0

    numbers, seen, unreadable = [], set(), 0
    for row in data:
        cell = (row[column] if column < len(row) else "").strip().strip("'").strip()
        if not cell:
            continue
        number = ten_digits(cell) if len(re.sub(r"\D", "", cell)) in (10, 11) else None
        if not number:
            unreadable += 1
        elif number not in seen:
            seen.add(number)
            numbers.append(number)

    return numbers, unreadable


def category(audit_row: dict | None) -> str:
    if audit_row is None:
        return NEITHER
    if audit_row["RingCentral Type"] or audit_row["RingCentral Status"]:
        return IN_RC
    return NOT_IN_RC.get(audit_row["PCR360 Status"], f"Not in RingCentral, PCR360 {audit_row['PCR360 Status']}")


def build_att_audit(att: list[str], audit_rows: list[dict]) -> list[dict]:
    """One row per AT&T number, sorted by category then number. Pure."""

    by_number = {re.sub(r"\D", "", r["Number"]): r for r in audit_rows}
    rows = []

    for number in att:
        found = by_number.get(number)
        row = {c: "" for c in COLUMNS}
        if found:
            row.update({c: found[c] for c in COLUMNS if c in found})
        else:
            row["Comparison"] = number_audit.label(None, None)
            row["Number"] = f"{number[:3]}-{number[3:6]}-{number[6:]}"
        row["Category"] = category(found)
        rows.append(row)

    order = {c: i for i, c in enumerate(CATEGORIES)}
    rows.sort(key=lambda r: (order.get(r["Category"], len(order)), r["Number"]))
    return rows


def summarize(rows: list[dict]) -> dict[str, int]:
    counts = {c: 0 for c in CATEGORIES}
    for row in rows:
        counts[row["Category"]] = counts.get(row["Category"], 0) + 1
    return counts


def run_att_audit(rows: list[list[str]]) -> dict:
    """
    Compare the uploaded report with RingCentral and PCR360 (read-only).
    Returns {"att_numbers", "unreadable", "rows"}.
    """

    att, unreadable = att_numbers(rows)
    audit = number_audit.run_audit()
    result = build_att_audit(att, audit["rows"])

    logger.info(
        "AT&T number audit: %d AT&T numbers (%d unreadable cells); %s",
        len(att),
        unreadable,
        summarize(result),
    )

    return {"att_numbers": len(att), "unreadable": unreadable, "rows": result}
