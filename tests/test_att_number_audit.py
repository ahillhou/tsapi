"""POST /reports/number-audit/att: AT&T's number report vs RingCentral and PCR360."""

import io
import zipfile

import pytest
from test_number_audit import NumbersPlatform, _pcr, _rc

from app.clients.ringcentral import auth as rc_auth
from app.clients.ringcentral import phone_numbers
from app.services import att_number_audit as att
from app.services import ringcentral_reports, spreadsheet

PATH = "/reports/number-audit/att"
SECRET = {"X-Webhook-Secret": "report-secret"}
HEADER = ["Public TN", "Private Number", "User's Last Name", "User's First Name", "Group Name"]


def _att_row(number):
    # As AT&T exports it: quotes inside the cells, the number repeated.
    return [f"'{number}'", "'--'", f"'{number}'", "'User'", "'KNOXVILLE'"]


def make_xlsx(rows):
    """A minimal .xlsx like Excel writes: shared strings plus one inline string."""

    strings, sheet_rows = [], []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if c == 4:  # exercise the inline-string form too
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>')
            else:
                strings.append(value)
                cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
        sheet_rows.append(f'<row r="{r}">{"".join(cells)}</row>')

    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr(
            "xl/workbook.xml",
            f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="in" sheetId="1" r:id="rId1"/></sheets></workbook>',
        )
        z.writestr(
            "xl/_rels/workbook.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>',
        )
        z.writestr(
            "xl/sharedStrings.xml",
            f'<sst xmlns="{main}">' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>",
        )
        z.writestr("xl/worksheets/sheet1.xml", f'<worksheet xmlns="{main}"><sheetData>{"".join(sheet_rows)}</sheetData></worksheet>')
    return out.getvalue()


def multipart(filename, content, field="report"):
    boundary = "testboundary123"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="{field}"; filename="{filename}"\r\n'
        "Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + content + f"\r\n--{boundary}--\r\n".encode()
    return body, {"Content-Type": f"multipart/form-data; boundary={boundary}"}


# ---- reading the file --------------------------------------------------------


def test_xlsx_rows_are_read_like_the_att_export():
    rows = spreadsheet.read_rows("UserInvRpt.xlsx", make_xlsx([HEADER, _att_row("8659740485")]))

    assert rows == [HEADER, ["'8659740485'", "'--'", "'8659740485'", "'User'", "'KNOXVILLE'"]]


def test_csv_works_too():
    rows = spreadsheet.read_rows("att.csv", b"\xef\xbb\xbfPublic TN,Group\r\n8659740485,KNOXVILLE\r\n")

    assert rows == [["Public TN", "Group"], ["8659740485", "KNOXVILLE"]]


@pytest.mark.parametrize("content", [b"PK\x03\x04 not really a zip", b"PK" + b"\0" * 50])
def test_broken_xlsx_is_a_clear_error(content):
    with pytest.raises(spreadsheet.SpreadsheetError):
        spreadsheet.read_rows("att.xlsx", content)


def test_oversized_upload_is_refused(monkeypatch):
    monkeypatch.setattr(spreadsheet, "MAX_UPLOAD_BYTES", 10)

    with pytest.raises(spreadsheet.SpreadsheetError, match="over"):
        spreadsheet.read_rows("att.csv", b"x" * 11)


def test_att_numbers_from_the_public_tn_column():
    rows = [
        HEADER,
        _att_row("8659740485"),
        _att_row("8659740485"),  # repeated: listed once
        ["''", "'--'"],  # empty
        ["'0426'", "'--'"],  # not a phone number
        ["'+1 (865) 974-0486'"],
        _att_row("8649460376"),
    ]

    assert att.att_numbers(rows) == (["8659740485", "8659740486", "8649460376"], 1)


def test_att_numbers_without_a_header_use_the_first_column():
    assert att.att_numbers([["8659740485", "x"], ["8659740486"]]) == (["8659740485", "8659740486"], 0)


# ---- comparison --------------------------------------------------------------


def _audit_rows(pcr_rows, rc_numbers):
    from app.services.number_audit import build_audit

    return build_audit(pcr_rows, rc_numbers)


def test_every_att_number_gets_a_category():
    audit = _audit_rows(
        [
            _pcr("8650000001", "ACTIVE"),
            _pcr("8650000002", "AVAILABLE"),  # moved to RC but PCR says free
            _pcr("8650000003", "ACTIVE"),
            _pcr("8650000004", "AVAILABLE"),
            _pcr("8650000005", "ORDER_PENDING"),
            _pcr("8650000006", "INACTIVE"),
            _pcr("8650000099", "ACTIVE"),  # not on AT&T's list: not in this report
        ],
        [_rc("+18650000001", ext="41000"), _rc("+18650000002", ext="41001"), _rc("+18650000008", "CompanyNumber")],
    )
    numbers = [f"865000000{i}" for i in (7, 6, 5, 4, 3, 2, 1, 8)]

    rows = att.build_att_audit(numbers, audit)

    assert [(r["Number"], r["Category"], r["Comparison"]) for r in rows] == [
        ("865-000-0001", att.IN_RC, "PCR360 Active, RingCentral assigned"),
        ("865-000-0002", att.IN_RC, "PCR360 Available, RingCentral assigned"),
        ("865-000-0008", att.IN_RC, "Not in PCR360, RingCentral unassigned"),
        ("865-000-0003", "Not in RingCentral, PCR360 Active", "PCR360 Active, not in RingCentral"),
        ("865-000-0005", "Not in RingCentral, PCR360 Order Pending", "PCR360 Order Pending, not in RingCentral"),
        ("865-000-0006", "Not in RingCentral, PCR360 Inactive", "PCR360 Inactive, not in RingCentral"),
        ("865-000-0004", "Not in RingCentral, PCR360 Available", "PCR360 Available, not in RingCentral"),
        ("865-000-0007", att.NEITHER, "Not in PCR360, not in RingCentral"),
    ]
    assert rows[0]["RingCentral Extension"] == "41000"
    assert set(rows[0]) == set(att.COLUMNS)


def test_summary_lists_every_category():
    rows = att.build_att_audit(["8650000007"], [])

    assert att.summarize(rows) == {**{c: 0 for c in att.CATEGORIES if c != att.NOT_ON_ATT}, att.NEITHER: 1}


# ---- routes ------------------------------------------------------------------


@pytest.fixture
def report_client(make_client):
    return make_client(REPORTS_SECRET="report-secret")


ACTIVITY = {"41000": {"name": "Idle Person", "department": "OIT", "calls": 0}}


@pytest.fixture
def numbers(monkeypatch):
    platform = NumbersPlatform([[_rc("+18650000001", ext="41000")]])
    monkeypatch.setattr(rc_auth, "_platform", platform)
    monkeypatch.setattr(phone_numbers.time, "sleep", lambda s: None)
    platform.activity_days = []

    def user_activity(days):
        platform.activity_days.append(days)
        return ACTIVITY

    monkeypatch.setattr(ringcentral_reports, "user_activity", user_activity)
    return platform


def _upload(client, path, filename, content, query="", **headers):
    body, content_type = multipart(filename, content)
    return client.post(path, content=body, headers={**content_type, **headers}, query=query)


def test_route_returns_a_csv_row_per_att_number(report_client, http, numbers):
    http.sql_results = [_pcr("8650000001", "ACTIVE"), _pcr("8650000002", "AVAILABLE")]
    report = make_xlsx([HEADER, _att_row("8650000002"), _att_row("8650000001"), _att_row("8650000003")])

    response = _upload(report_client, PATH, "UserInvRpt.xlsx", report, **SECRET)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith('attachment; filename="att-number-audit-')
    lines = response.body.decode().split("\r\n")
    assert lines[0] == (
        "Category,Number,AT&T,Comparison,PCR360 Status,PCR360 Pool,"
        "RingCentral Type,RingCentral Status,RingCentral Extension,"
        "RingCentral User,RingCentral Department,RingCentral Calls (180 days)"
    )
    assert lines[1:] == [
        "In RingCentral (moved; AT&T still lists it),865-000-0001,On AT&T list,"
        '"PCR360 Active, RingCentral assigned",ACTIVE,ADMIN,DirectNumber,Normal,41000,Idle Person,OIT,0',
        '"Not in RingCentral, PCR360 Available",865-000-0002,On AT&T list,'
        '"PCR360 Available, not in RingCentral",AVAILABLE,ADMIN,,,,,,',
        'Not in RingCentral or PCR360,865-000-0003,On AT&T list,"Not in PCR360, not in RingCentral",,,,,,,,',
        "",
    ]
    assert numbers.activity_days == [180]


def test_all_numbers_adds_what_att_doesnt_list(report_client, http, numbers):
    http.sql_results = [_pcr("8650000001", "ACTIVE"), _pcr("8650000009", "INACTIVE")]
    numbers.pages[0].append(_rc("+18650000008", "CompanyNumber"))
    report = b"Public TN\r\n8650000001\r\n"

    response = _upload(report_client, PATH, "att.csv", report, query="all_numbers=true", **SECRET)

    assert 'filename="att-number-audit-all-' in response.headers["content-disposition"]
    rows = [line.split(",")[:3] for line in response.body.decode().split("\r\n")[1:-1]]
    assert [r[:2] for r in rows] == [
        ["In RingCentral (moved; AT&T still lists it)", "865-000-0001"],
        ["Not on AT&T list", "865-000-0008"],
        ["Not on AT&T list", "865-000-0009"],
    ]
    assert [r[2] for r in rows] == ["On AT&T list", "Not on AT&T list", "Not on AT&T list"]


def test_without_all_numbers_only_att_numbers_are_listed(report_client, http, numbers):
    http.sql_results = [_pcr("8650000009", "INACTIVE")]

    response = _upload(report_client, PATH, "att.csv", b"Public TN\r\n8650000001\r\n", **SECRET)

    assert [line.split(",")[1] for line in response.body.decode().split("\r\n")[1:-1]] == ["865-000-0001"]


def test_summary_counts_not_on_att_only_when_asked(report_client, http, numbers):
    http.sql_results = [_pcr("8650000009", "INACTIVE")]
    report = b"Public TN\r\n8650000001\r\n"

    plain = _upload(report_client, PATH + "/summary", "att.csv", report, **SECRET).json()
    full = _upload(report_client, PATH + "/summary", "att.csv", report, query="all_numbers=true", **SECRET).json()

    assert att.NOT_ON_ATT not in plain["counts"]
    assert full["counts"][att.NOT_ON_ATT] == 1


def test_summary_route(report_client, http, numbers):
    http.sql_results = [_pcr("8650000002", "AVAILABLE")]
    report = b"Public TN\r\n8650000001\r\n8650000002\r\n8650000003\r\nnot a number\r\n"

    response = _upload(report_client, PATH + "/summary", "att.csv", report, **SECRET)

    assert response.json() == {
        "att_numbers": 3,
        "unreadable_cells": 1,
        "counts": {
            att.IN_RC: 1,
            "Not in RingCentral, PCR360 Active": 0,
            "Not in RingCentral, PCR360 Order Pending": 0,
            "Not in RingCentral, PCR360 Inactive": 0,
            "Not in RingCentral, PCR360 Available": 1,
            att.NEITHER: 1,
        },
    }


@pytest.mark.parametrize("path", [PATH, PATH + "/summary"])
def test_routes_need_the_reports_secret(report_client, http, numbers, path):
    response = _upload(report_client, path, "att.csv", b"Public TN\r\n8650000001\r\n")

    assert response.status_code == 401
    assert http.calls == [] and numbers.calls == []


def test_unreadable_file_is_400_before_any_lookup(report_client, http, numbers):
    response = _upload(report_client, PATH, "att.xlsx", b"PK not a zip", **SECRET)

    assert response.status_code == 400
    assert http.calls == [] and numbers.calls == []


def test_pcr_failure_is_502(report_client, http, numbers):
    http.sql_status = 400
    http.sql_response = {"status": "failure", "message": "SQL is not valid"}

    response = _upload(report_client, PATH, "att.csv", b"Public TN\r\n8650000001\r\n", **SECRET)

    assert response.status_code == 502
    assert "KEY-PROD" not in response.body.decode()


def test_call_days_sets_the_window_and_zero_leaves_activity_out(report_client, http, numbers):
    report = CSV_REPORT

    thirty = _upload(report_client, PATH, "att.csv", report, query="call_days=30", **SECRET)
    none = _upload(report_client, PATH, "att.csv", report, query="call_days=0", **SECRET)

    assert thirty.body.decode().splitlines()[0].endswith(",RingCentral Calls (30 days)")
    assert none.body.decode().splitlines()[0].endswith(",RingCentral Extension")
    assert numbers.activity_days == [30]


@pytest.mark.parametrize("days", ["-1", "185"])
def test_call_days_out_of_range_is_422(report_client, http, numbers, days):
    response = _upload(report_client, PATH, "att.csv", CSV_REPORT, query=f"call_days={days}", **SECRET)

    assert response.status_code == 422


CSV_REPORT = b"Public TN\r\n8650000001\r\n"


def test_activity_only_fills_user_extensions():
    rows = [
        {"RingCentral Extension": "41000"},
        {"RingCentral Extension": "46031"},  # a queue: not a user
        {"RingCentral Extension": ""},
    ]

    att.add_activity(rows, {"41000": {"name": "A", "department": "D", "calls": 7}}, 90)

    assert [(r["RingCentral User"], r["RingCentral Calls (90 days)"]) for r in rows] == [("A", 7), ("", ""), ("", "")]


def test_user_activity_reads_users_and_call_counts(monkeypatch):
    from datetime import datetime, timezone

    from test_reports import ReportPlatform

    platform = ReportPlatform()
    monkeypatch.setattr(rc_auth, "_platform", platform)

    activity = ringcentral_reports.user_activity(30, now=datetime(2026, 11, 12, tzinfo=timezone.utc))

    assert activity["1001"] == {"name": "Busy Person", "department": "OIT", "calls": 12}
    assert activity["1002"]["calls"] == 0
    assert activity["1004"]["calls"] == 0  # missing from analytics = no calls
    [post] = [c for c in platform.calls if c[0] == "POST"][:1]
    assert post[2]["timeSettings"]["timeRange"]["timeFrom"].startswith("2026-10-13")
