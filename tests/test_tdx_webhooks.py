import base64
import re

import pytest
import requests
from conftest import PCR_PROD_URL, PCR_TEST_SQL_URL, PCR_TEST_URL, TDX_PROD_BASE

from app.services import ringcentral_request
from app.services.tdx_remarks import (
    build_access_request_remarks,
    build_ringcentral_request_remarks,
)

PCR_HEADERS = {"Content-Type": "application/json", "Pcr-Html-Encoded": "TRUE"}


# ---- /tdx/webhook/access_request (production) -----------------------------


IQ_NUMBER = "IQ00000127"  # what creating an IQ actually returns (2026-11-10)
ATTACHMENT_HEADERS = {"Content-Type": "application/json"}


def _expected_inquiry(ticket):
    return {
        "type": "IQ",
        "email": "ahillhou@utk.edu",  # intentional, see pcr_access_request.py
        "subject": "Add PCR Access",
        "message": build_access_request_remarks(ticket),
        "topic": 482,
        "sdc": 6,
        "csr": 566,
    }


def _prod_attachment(name, file_id):
    return {
        "type": "ATTACHMENT",
        "sd_number": IQ_NUMBER,
        "files": [{"filename": name, "data": base64.b64encode(f"file:{file_id}".encode()).decode()}],
    }


@pytest.fixture
def iq(http):
    http.pcr_response = {"status": "success", "servicedesk": IQ_NUMBER}


def test_access_request_creates_production_inquiry(client, http, ticket, iq):
    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json() == {
        "status": "processed",
        "service_request": {"status": "success", "servicedesk": IQ_NUMBER},
    }

    inquiry = http.pcr_calls()[0]
    assert inquiry["url"] == PCR_PROD_URL
    assert inquiry["headers"] == PCR_HEADERS
    assert inquiry["json"] == _expected_inquiry(ticket)


def test_access_request_without_attachments_makes_one_call(client, http, ticket, iq):
    ticket["Attachments"] = []

    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    [call] = http.calls
    assert call["json"] == _expected_inquiry(ticket)


def test_access_request_copies_attachments_from_production_tdx_to_production_pcr(
    client, http, ticket, iq
):
    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    # Exactly: inquiry, then each file downloaded from PROD TDX and attached
    # to the PROD inquiry by its number, without Pcr-Html-Encoded. No remark.
    calls = [(c["method"], c["url"]) for c in http.calls]
    assert calls == [
        ("POST", PCR_PROD_URL),
        ("POST", f"{TDX_PROD_BASE}/api/auth"),
        ("GET", f"{TDX_PROD_BASE}/api/attachments/1/content"),
        ("POST", PCR_PROD_URL),
        ("GET", f"{TDX_PROD_BASE}/api/attachments/2/content"),
        ("POST", PCR_PROD_URL),
    ]

    _, upload_a, upload_b = http.pcr_calls()
    assert upload_a["headers"] == ATTACHMENT_HEADERS
    assert upload_a["json"] == _prod_attachment("a.pdf", "1")
    assert upload_b["headers"] == ATTACHMENT_HEADERS
    assert upload_b["json"] == _prod_attachment("b.png", "2")


def test_access_request_never_touches_the_tdx_sandbox_or_pcr_test(client, http, ticket, iq):
    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert not [c for c in http.calls if "sbtdwebapi" in c["url"] or "pcr360-test" in c["url"]]


def _remarks(http):
    return [c for c in http.pcr_calls() if c["json"]["type"] == "REMARKS"]


def test_rejected_attachment_leaves_a_note_and_still_returns_200(client, http, ticket, iq):
    http.pcr_fail_types = {"ATTACHMENT"}

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 200
    [remark] = _remarks(http)
    assert remark["url"] == PCR_PROD_URL
    assert remark["headers"] == PCR_HEADERS
    assert remark["json"] == {
        "type": "REMARKS",
        "sd_number": IQ_NUMBER,
        "remarks": (
            "Attachment a.pdf could not be added (PCR360 rejected the file)<br><br>"
            "Attachment b.png could not be added (PCR360 rejected the file)<br><br>"
            "Please get these files from TDX Ticket ID# 777."
        ),
    }


def test_file_over_50mb_is_not_downloaded_and_is_noted(client, http, ticket, iq):
    ticket["Attachments"][0]["Size"] = 63 * 1024 * 1024

    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    downloads = [c["url"] for c in http.calls if "/attachments/" in c["url"]]
    assert downloads == [f"{TDX_PROD_BASE}/api/attachments/2/content"]

    [remark] = _remarks(http)
    assert remark["json"]["remarks"] == (
        "Attachment a.pdf (63.0 MB) is over the 50 MB limit and was not added<br><br>"
        "Please get these files from TDX Ticket ID# 777."
    )


def test_file_that_cannot_be_downloaded_is_noted(client, http, ticket, iq):
    http.tdx_missing_attachments = {"2"}

    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    uploads = [c for c in http.pcr_calls() if c["json"]["type"] == "ATTACHMENT"]
    assert [u["json"]["files"][0]["filename"] for u in uploads] == ["a.pdf"]

    [remark] = _remarks(http)
    assert remark["json"]["remarks"].startswith(
        "Attachment b.png could not be downloaded from TDX and was not added<br><br>"
    )


def test_failed_note_still_returns_200(client, http, ticket, iq):
    http.pcr_fail_types = {"ATTACHMENT", "REMARKS"}

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json()["service_request"]["servicedesk"] == IQ_NUMBER


def test_unexpected_attachment_error_still_returns_200(client, http, ticket, iq, monkeypatch):
    from app.services import pcr_access_request

    def boom(*args, **kwargs):
        raise RuntimeError("unexpected")

    monkeypatch.setattr(pcr_access_request, "download_prod_attachment", boom)
    monkeypatch.setattr(pcr_access_request.pcr360, "upload_prod_attachment", boom)

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 200


def test_failed_inquiry_attaches_nothing(client, http, ticket):
    http.pcr_status = 400
    http.pcr_response = {"error": "bad topic"}

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 502
    assert len(http.calls) == 1


def test_access_request_pcr_error_returns_502(client, http, ticket):
    http.pcr_status = 400
    http.pcr_response = {"error": "bad topic"}

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 502
    assert response.json()["detail"]["status"] == "error"


def test_access_request_pcr_failure_body_with_http_200_returns_502(client, http, ticket):
    # PCR360 can report a failed write in the body while still returning 200.
    http.pcr_response = {"status": "failure", "message": "Invalid topic"}

    response = client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert response.status_code == 502
    assert response.json()["detail"]["message"] == "Invalid topic"


def test_access_request_without_data_is_rejected(client, http):
    response = client.post("/tdx/webhook/access_request", json_body={"nope": {}})

    assert response.status_code == 422
    assert http.calls == []


# ---- /tdx/webhook (RingCentral Request form -> PCR360 test SR) -----------


def _is_contact_lookup(call):
    return call["url"].endswith("/sql.json") and "CONTACTS_EMAILS" in call["json"]["sql"]


# The sample ticket's form answers as PCR360 UDFs (see conftest.SAMPLE_TICKET).
# Dropdowns are sent as the choice's list RECID (FakeHTTP.udf_choice_results).
SAMPLE_UDFS = {
    "udf_RC_EXTENSION": 1,
    "udf_RC_EXIST_EXT": "4-1234",
    "udf_RC_LOCATION": 2,
    "udf_RC_OUTBOUND_ID": "Main",
    "udf_RC_DASH_COA": "COA1",
    "udf_RC_ACCOUNT_TYPE": 3,
    "udf_RC_QUEUE_LIST": "Q1",
    "udf_RC_DESK_PHONE": 4,
    "udf_RC_DATA_PORT": "P12",
}


def _is_choices_lookup(call):
    return call["url"].endswith("/sql.json") and "LIST_TYPES" in call["json"]["sql"]


def _rc_calls(http):
    """PCR360 calls for a RingCentral request, minus the requestor and dropdown lookups (tested on their own)."""

    return [c for c in http.pcr_calls() if not _is_contact_lookup(c) and not _is_choices_lookup(c)]



def test_ringcentral_request_creates_sr_then_uploads_attachments(client, http, ticket):
    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json()["service_request"] == {"servicedesk": "SD-1"}

    so, lookup, step, upload_a, upload_b = _rc_calls(http)

    assert so["url"] == PCR_TEST_URL
    assert so["headers"] == PCR_HEADERS
    assert so["json"] == {
        "type": "SO",
        "csr": 1,
        "description": "RingCentral New Request - Pat Doe (TDX 777)",
        "remarks": build_ringcentral_request_remarks(ticket),
        **SAMPLE_UDFS,
    }

    # No department on the sample ticket -> SDC 8 (CSR Test); its steps are
    # read with SQL and copied onto the SO (PCR360 doesn't apply them itself).
    assert lookup["url"] == PCR_TEST_SQL_URL
    assert lookup["headers"] == PCR_HEADERS
    assert lookup["json"] == {
        "sql": "SELECT SEQUENCE, WORKGROUPS_RECID, WORKER_CONTACTS_RECID "
        "FROM SDC_WORKFLOW WHERE SDC_RECID = 8 ORDER BY SEQUENCE",
        "limit": 100,
    }
    assert step["url"] == PCR_TEST_URL
    assert step["json"] == {
        "type": "WORKFLOW",
        "sd_number": "SD-1",
        "sequence": 100,
        "workgroup": 6,
        "billable": 0,
        "status": "PENDING",
    }

    for upload, name, file_id in ((upload_a, "a.pdf", "1"), (upload_b, "b.png", "2")):
        assert upload["url"] == PCR_TEST_URL
        # No Pcr-Html-Encoded on attachments (PCR360 500s on the files list)
        assert upload["headers"] == {"Content-Type": "application/json"}
        assert upload["json"] == {
            "type": "ATTACHMENT",
            "sd_number": "SD-1",
            "files": [
                {
                    "filename": name,
                    "data": base64.b64encode(f"file:{file_id}".encode()).decode(),
                }
            ],
        }


def test_failed_attachment_still_returns_the_sr(client, http, ticket, monkeypatch):
    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if kwargs["json"].get("type") == "ATTACHMENT":
            response.status_code = 500
            response.text = "<html>error</html>"
        return response

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json()["service_request"] == {"servicedesk": "SD-1"}


def test_pcr_errors_never_include_the_api_key(client, http, ticket, monkeypatch, caplog):
    def post(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "post", post)

    with caplog.at_level("INFO"):
        response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 500
    assert "KEY-TEST" not in caplog.text
    assert "KEY-TEST" not in response.body.decode()


def test_ringcentral_request_downloads_attachments_from_tdx(client, http, ticket):
    client.post("/tdx/webhook", json_body={"data": ticket})

    downloads = [c for c in http.calls if "/attachments/" in c["url"]]

    assert [c["url"] for c in downloads] == [
        "https://utk.teamdynamix.com/sbtdwebapi/api/attachments/1/content",
        "https://utk.teamdynamix.com/sbtdwebapi/api/attachments/2/content",
    ]
    assert all(c["headers"]["Authorization"] == "Bearer TDX-TOKEN-1" for c in downloads)
    assert http.tdx_logins == 1  # one login reused for both downloads


def test_ringcentral_request_pcr_failure_is_an_error(client, http, ticket):
    http.pcr_status = 500

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 500


def test_ringcentral_request_failure_body_returns_502(client, http, ticket):
    http.pcr_response = {"status": "failure", "message": "Invalid sdc"}

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 502
    # Tried with the UDFs, then without; nothing else (no workflow, no files).
    assert [c["json"]["type"] for c in _rc_calls(http)] == ["SO", "SO"]


def test_ringcentral_request_without_attachments_sends_no_files(client, http, ticket):
    ticket["Attachments"] = None

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    calls = _rc_calls(http)
    assert [c["json"].get("type") for c in calls] == ["SO", None, "WORKFLOW"]
    assert "files" not in calls[0]["json"]


def test_pcr_html_error_page_is_shortened_in_logs(client, http, ticket, caplog, monkeypatch):
    http.pcr_status = 500
    html = "<html>" + "x" * 5000 + "</html>"

    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if "pcr-360.com" in url:
            response.text = html
        return response

    monkeypatch.setattr(requests, "post", post)

    with caplog.at_level("INFO", logger="app.clients.pcr360"):
        client.post("/tdx/webhook", json_body={"data": ticket})

    logged = [r.getMessage() for r in caplog.records if "SO status 500" in r.getMessage()]
    assert logged and all(len(m) < 500 for m in logged)


def test_ringcentral_request_puts_department_in_remarks(client, http, ticket):
    ticket["AccountName"] = "SPSF Student Health Services 115017"

    client.post("/tdx/webhook", json_body={"data": ticket})

    [so, *_] = _rc_calls(http)
    assert "Department: SPSF Student Health Services 115017<br><br>" in so["json"]["remarks"]


# ---- Demo polish: SR title, TDX comment, attachments after the reply -----


@pytest.mark.parametrize(
    "requestor, account, expected",
    [
        ("Pat Doe", "SPSF Student Health Services 115017",
         "RingCentral New Request - Pat Doe, SPSF Student Health Services 115017 (TDX 777)"),
        ("Pat Doe", None, "RingCentral New Request - Pat Doe (TDX 777)"),
        (None, "Police Control 110525", "RingCentral New Request - Police Control 110525 (TDX 777)"),
        ("  ", "", "RingCentral New Request (TDX 777)"),
    ],
)
def test_sr_description_names_requestor_department_and_ticket(ticket, requestor, account, expected):
    ticket["RequestorName"] = requestor
    ticket["AccountName"] = account

    assert ringcentral_request.sr_description(ticket) == expected


def test_long_sr_description_is_cut_short(ticket):
    ticket["AccountName"] = "x" * 400

    description = ringcentral_request.sr_description(ticket)

    assert len(description) == ringcentral_request.MAX_DESCRIPTION
    assert description.endswith("...")


def test_ringcentral_request_notes_the_sr_on_the_sandbox_tdx_ticket(client, http, ticket):
    client.post("/tdx/webhook", json_body={"data": ticket})

    [feed] = [c for c in http.calls if c["url"].endswith("/feed")]
    assert feed["method"] == "POST"
    assert feed["url"] == "https://utk.teamdynamix.com/sbtdwebapi/api/2278/tickets/777/feed"
    assert feed["json"] == {
        "NewStatusID": 0,
        "Comments": "PCR360 (test) Service Order SD-1 created. Added automatically by TS API.",
        "IsPrivate": True,
        "IsRichHtml": False,
        "Notify": [],
    }
    assert not [c for c in http.calls if "/tdwebapi/" in c["url"]]  # never production TDX


def test_ringcentral_request_uses_the_tickets_own_app(client, http, ticket):
    ticket["AppID"] = 1234

    client.post("/tdx/webhook", json_body={"data": ticket})

    [feed] = [c for c in http.calls if c["url"].endswith("/feed")]
    assert feed["url"] == "https://utk.teamdynamix.com/sbtdwebapi/api/1234/tickets/777/feed"


def test_ringcentral_request_order_is_sr_workflow_comment_then_files(client, http, ticket):
    client.post("/tdx/webhook", json_body={"data": ticket})

    steps = []
    for c in http.calls:
        if c["url"].endswith("/api/auth"):
            continue
        if c["url"].endswith("/sql.json") and "CONTACTS_EMAILS" in c["json"]["sql"]:
            steps.append("requestor lookup")
        elif c["url"].endswith("/sql.json") and "LIST_TYPES" in c["json"]["sql"]:
            steps.append("dropdown choices")
        elif c["url"].endswith("/feed"):
            steps.append("TDX comment")
        elif "/attachments/" in c["url"]:
            steps.append("download")
        elif c["url"].endswith("/sql.json"):
            steps.append("SQL")
        else:
            steps.append(c["json"]["type"])

    assert steps == [
        "requestor lookup",
        "dropdown choices",
        "SO",
        "SQL",
        "WORKFLOW",
        "TDX comment",
        "download",
        "ATTACHMENT",
        "download",
        "ATTACHMENT",
    ]


def test_failed_tdx_comment_still_copies_the_files(client, http, ticket, monkeypatch):
    def post(url, **kwargs):
        if url.endswith("/feed"):
            raise requests.ConnectionError("TDX down")
        return http.post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert [c["json"]["type"] for c in _rc_calls(http) if c["json"].get("type") == "ATTACHMENT"] == [
        "ATTACHMENT",
        "ATTACHMENT",
    ]


def test_attachment_that_cannot_be_downloaded_is_noted_and_the_rest_still_copied(client, http, ticket):
    http.tdx_missing_attachments = {"1"}

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    types = [c["json"].get("type") for c in _rc_calls(http)]
    assert types == ["SO", None, "WORKFLOW", "REMARKS", "ATTACHMENT"]
    [remark] = [c for c in _rc_calls(http) if c["json"].get("type") == "REMARKS"]
    assert remark["url"] == PCR_TEST_URL
    assert "a.pdf could not be copied from TDX ticket 777" in remark["json"]["remarks"]


def test_failed_sr_sends_no_comment_and_no_files(client, http, ticket):
    http.pcr_response = {"status": "failure", "message": "nope"}

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert not [c for c in http.calls if c["url"].endswith("/feed") or "/attachments/" in c["url"]]


# ---- Department -> workflow (SDC) routing ---------------------------------


def _sdc_looked_up(http):
    [lookup] = [c for c in _rc_calls(http) if c["url"].endswith("/sql.json")]
    return int(re.search(r"SDC_RECID = (\d+)", lookup["json"]["sql"]).group(1))


@pytest.fixture
def sdcs(monkeypatch):
    monkeypatch.setattr(ringcentral_request, "DESIGN_SDC", 11)
    monkeypatch.setattr(ringcentral_request, "DEFAULT_SDC", 22)


@pytest.mark.parametrize(
    "account_name",
    [
        # How TDX shows them: name, then the department number
        "SPSF Student Health Services 115017",
        "SPSF Student Counseling Services 115009",
        "CHEW Employee Wellness 113018",
        "OIT Technology Fee STF 111401",
        "One Stop 103008",
        "Athletic Information Tech 150012",
        "Police Control 110525",
        "VetMed Hospital Operations Administration 190500",
        "Digital Learning 103800",
        # Tolerate other layouts
        "115017 - SPSF Student Health Services",
        "Digital Learning (103800) ",
    ],
)
def test_design_departments_go_to_design_sdc(client, http, ticket, sdcs, account_name):
    ticket["AccountName"] = account_name

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert _sdc_looked_up(http) == 11


@pytest.mark.parametrize(
    "account_name",
    [
        "Some Other Dept 999999",
        "Member",
        "",
        None,
        "Not a match 1150170",
        "Not a match x115017",
        "Not a match 11501",
    ],
)
def test_other_departments_go_to_default_sdc(client, http, ticket, sdcs, account_name):
    ticket["AccountName"] = account_name

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert _sdc_looked_up(http) == 22


def test_missing_account_name_goes_to_default_sdc(client, http, ticket, sdcs):
    ticket.pop("AccountName", None)

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert _sdc_looked_up(http) == 22


def test_every_sdc_step_is_copied_in_order(client, http, ticket, sdcs):
    ticket["AccountName"] = "One Stop 103008"
    ticket["Attachments"] = []
    http.sql_results = [
        {"SEQUENCE": "100", "WORKGROUPS_RECID": "9", "WORKER_CONTACTS_RECID": None},
        {"SEQUENCE": "200", "WORKGROUPS_RECID": "13", "WORKER_CONTACTS_RECID": "566"},
    ]

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert _sdc_looked_up(http) == 11
    steps = [c["json"] for c in _rc_calls(http) if c["json"].get("type") == "WORKFLOW"]
    assert steps == [
        {"type": "WORKFLOW", "sd_number": "SD-1", "sequence": 100, "workgroup": 9,
         "billable": 0, "status": "PENDING"},
        {"type": "WORKFLOW", "sd_number": "SD-1", "sequence": 200, "workgroup": 13,
         "billable": 0, "status": "PENDING", "worker": 566},
    ]
    assert not [c for c in _rc_calls(http) if c["json"].get("type") == "REMARKS"]


def _remark_texts(http):
    return [c["json"]["remarks"] for c in _rc_calls(http) if c["json"].get("type") == "REMARKS"]


def test_failed_step_leaves_a_remark_and_keeps_the_sr(client, http, ticket, sdcs):
    ticket["Attachments"] = []
    http.pcr_fail_types = {"WORKFLOW"}

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json()["service_request"] == {"servicedesk": "SD-1"}
    assert _remark_texts(http) == [
        "SDC 22: workflow step(s) 100 could not be added. "
        "Please assign this request to its workgroup manually."
    ]


@pytest.mark.parametrize(
    "fail, problem",
    [
        ({"sql_status": 400}, "its workflow could not be read"),
        ({"sql_response": {"status": "failure", "message": "no SQL permission"}}, "its workflow could not be read"),
        ({"sql_results": []}, "it has no workflow steps"),
    ],
)
def test_unreadable_or_empty_sdc_leaves_a_remark(client, http, ticket, sdcs, fail, problem):
    ticket["Attachments"] = []
    for key, value in fail.items():
        setattr(http, key, value)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert not [c for c in _rc_calls(http) if c["json"].get("type") == "WORKFLOW"]
    assert _remark_texts(http) == [f"SDC 22: {problem}. Please assign this request to its workgroup manually."]


@pytest.mark.parametrize(
    "account_name, sdc",
    [
        ("One Stop 103008", 7),  # SDC Design Test on PCR360 test
        ("Some Other Dept 999999", 8),  # SDC CSR Test on PCR360 test
    ],
)
def test_pcr_test_sdc_recids(client, http, ticket, account_name, sdc):
    ticket["AccountName"] = account_name

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert _sdc_looked_up(http) == sdc


def test_no_sdc_sent_when_unset(client, http, ticket, monkeypatch):
    monkeypatch.setattr(ringcentral_request, "DESIGN_SDC", None)
    monkeypatch.setattr(ringcentral_request, "DEFAULT_SDC", None)
    ticket["AccountName"] = "SPSF Student Health Services 115017"

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert [c["json"].get("type") for c in _rc_calls(http)][:2] == ["SO", "ATTACHMENT"]
    assert not [c for c in _rc_calls(http) if c["url"].endswith("/sql.json")]


# ---- /tdx/webhook/test_access_request (PCR360 test) -----------------------


def test_test_access_request_uses_sandbox_tdx_and_pcr_test(client, http, ticket, iq):
    http.pcr_fail_types = {"ATTACHMENT"}
    ticket["Attachments"] = ticket["Attachments"][:1]

    response = client.post("/tdx/webhook/test_access_request", json_body={"data": ticket})

    assert response.status_code == 200

    inquiry, upload, remark = http.pcr_calls()
    assert inquiry["url"] == PCR_TEST_URL
    assert inquiry["json"]["email"] == "pat@example.edu"
    assert inquiry["json"]["topic"] == 349

    # Attachments go to the inquiry number, downloaded from the TDX sandbox
    assert upload["url"] == PCR_TEST_URL
    assert upload["headers"] == ATTACHMENT_HEADERS
    assert upload["json"]["sd_number"] == IQ_NUMBER
    assert "sd_recid" not in upload["json"]
    assert remark["url"] == PCR_TEST_URL
    assert remark["json"]["sd_number"] == IQ_NUMBER

    downloads = [c["url"] for c in http.calls if "/attachments/" in c["url"]]
    assert downloads == ["https://utk.teamdynamix.com/sbtdwebapi/api/attachments/1/content"]
    assert not [c for c in http.calls if "pcr360.utk" in c["url"] or "/tdwebapi/" in c["url"]]


# ---- Outbound call hygiene ----------------------------------------------


def test_every_outbound_call_has_a_timeout(client, http, ticket):
    client.post("/tdx/webhook", json_body={"data": ticket})
    client.post("/tdx/webhook/access_request", json_body={"data": ticket})

    assert http.calls
    assert all(c["timeout"] for c in http.calls)


def test_pcr_exception_traceback_has_no_api_key(monkeypatch):
    import traceback

    from app.clients import pcr360

    def post(url, **kwargs):
        raise requests.ConnectionError(f"Max retries exceeded with url: {url}")

    monkeypatch.setattr(requests, "post", post)

    with pytest.raises(pcr360.PCR360Error) as info:
        pcr360.create_service_order("d", "r")

    printed = "".join(traceback.format_exception(info.value))
    assert "KEY-TEST" not in printed


def test_pcr_http_error_traceback_has_no_api_key(http):
    import traceback

    from app.clients import pcr360

    http.pcr_status = 500

    with pytest.raises(pcr360.PCR360Error) as info:
        pcr360.create_service_order("d", "r")

    assert "HTTP 500" in str(info.value)
    assert "KEY-TEST" not in "".join(traceback.format_exception(info.value))


@pytest.mark.parametrize(
    "servicedesk, target",
    [
        ("IQ00000127", {"sd_number": "IQ00000127"}),
        ("SO-000079", {"sd_number": "SO-000079"}),
        (33359, {"sd_recid": 33359}),
        ("33359", {"sd_recid": 33359}),
    ],
)
def test_sd_target(servicedesk, target):
    from app.clients import pcr360

    assert pcr360.sd_target(servicedesk) == target


# ---- Requestor: TDX requestor email -> PCR360 contact (Primary email) ------


def _sr_creates(http):
    """The SO create payloads (the form made SRs before 2026-12-01)."""

    return [c["json"] for c in http.pcr_calls() if c["json"].get("type") == "SO"]


def test_requestor_email_is_looked_up_in_pcr_test(client, http, ticket):
    ticket["RequestorEmail"] = " Pat@Example.EDU "

    client.post("/tdx/webhook", json_body={"data": ticket})

    [lookup] = [c for c in http.pcr_calls() if _is_contact_lookup(c)]
    assert lookup["url"] == PCR_TEST_SQL_URL
    assert lookup["json"] == {
        "sql": "SELECT DISTINCT E.CONTACTS_RECID FROM CONTACTS_EMAILS E "
        "JOIN LISTS L ON L.RECID = E.EMAIL_TYPE_LISTS_RECID "
        "WHERE L.CODE = 'PRIMARY' AND LOWER(E.EMAIL) = 'pat@example.edu'",
        "limit": 5,
    }


def test_matched_requestor_is_sent_on_the_sr(client, http, ticket):
    http.contact_results = [{"CONTACTS_RECID": "514"}]

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    [sr] = _sr_creates(http)
    assert sr == {
        "type": "SO",
        "csr": 1,
        "description": "RingCentral New Request - Pat Doe (TDX 777)",
        "remarks": build_ringcentral_request_remarks(ticket),
        "requestor": 514,
        **SAMPLE_UDFS,
    }
    assert "Requestor Email: pat@example.edu" in sr["remarks"]


@pytest.mark.parametrize(
    "contacts",
    [[], [{"CONTACTS_RECID": "514"}, {"CONTACTS_RECID": "515"}], [{"CONTACTS_RECID": None}]],
    ids=["no match", "several contacts", "blank"],
)
def test_no_single_match_sends_no_requestor(client, http, ticket, contacts):
    http.contact_results = contacts

    client.post("/tdx/webhook", json_body={"data": ticket})

    [sr] = _sr_creates(http)
    assert "requestor" not in sr


@pytest.mark.parametrize("email", [None, "", "   ", "not-an-email"])
def test_blank_or_odd_email_is_not_looked_up(client, http, ticket, email):
    ticket["RequestorEmail"] = email

    client.post("/tdx/webhook", json_body={"data": ticket})

    assert not [c for c in http.pcr_calls() if _is_contact_lookup(c)]
    assert "requestor" not in _sr_creates(http)[0]


def test_quote_in_email_cannot_break_the_query(ticket):
    from app.clients import pcr360

    sql = pcr360.CONTACT_BY_EMAIL_SQL.format(email="o'brien@example.edu".replace("'", "''"))
    assert "LOWER(E.EMAIL) = 'o''brien@example.edu'" in sql


def test_failed_lookup_still_creates_the_sr_without_requestor(client, http, ticket, monkeypatch):
    def post(url, **kwargs):
        if _is_contact_lookup({"url": url, "json": kwargs["json"]}):
            raise requests.ConnectionError("PCR down")
        return http.post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    [sr] = _sr_creates(http)
    assert "requestor" not in sr


def test_refused_requestor_retries_without_it(client, http, ticket, monkeypatch):
    http.contact_results = [{"CONTACTS_RECID": "999"}]

    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if kwargs["json"].get("requestor"):
            response.status_code = 400
            response._json = {"status": "failure", "message": "must reference a valid record in table [Requestor Contacts]"}
            response.text = str(response._json)
        return response

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert response.json()["service_request"] == {"servicedesk": "SD-1"}
    first, second = _sr_creates(http)
    assert first["requestor"] == 999
    assert second == {k: v for k, v in first.items() if k != "requestor"}


def test_failure_body_with_requestor_retries_without_it(client, http, ticket, monkeypatch):
    http.contact_results = [{"CONTACTS_RECID": "514"}]

    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if kwargs["json"].get("requestor"):
            response._json = {"status": "failure", "message": "nope"}
        return response

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    assert ["requestor" in sr for sr in _sr_creates(http)] == [True, False]


def test_sr_that_fails_without_requestor_is_still_a_502(client, http, ticket):
    http.pcr_response = {"status": "failure", "message": "Invalid"}

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 502
    first, second = _sr_creates(http)  # with the UDFs, then without
    assert {k: v for k, v in first.items() if k.startswith("udf_")} == SAMPLE_UDFS
    assert not [k for k in second if k.startswith("udf_")]


# ---- Form answers -> RC_* UDFs on the Service Order ------------------------


CHOICES = {
    "RC_EXTENSION": {"new utk ringcentral extension": 461, "taking over someone else's number": 462},
    "RC_LOCATION": {"on campus": 463, "hybrid": 464, "fully remote": 465},
    "RC_ACCOUNT_TYPE": {"standard ringcentral user": 466, "student worker softphone": 467},
    "RC_DESK_PHONE": {"yes": 470, "no": 471},
}


def _udfs(attributes):
    return ringcentral_request.form_udfs({"ID": 1, "Attributes": attributes}, CHOICES)


def test_form_udfs_map_every_answer(ticket, http):
    choices = ringcentral_request.dropdown_choices()

    assert {f"udf_{k}": v for k, v in ringcentral_request.form_udfs(ticket, choices).items()} == SAMPLE_UDFS


def test_real_form_answers_map_to_the_pcr_test_udfs():
    # Answers as the sandbox form sends them (ticket 24614821) and the PCR360
    # test list RECIDs (2026-12-01).
    assert _udfs([
        {"Name": "RC Ext Options", "ValueText": "New UTK RingCentral Extension"},
        {"Name": "RC Location", "ValueText": "On Campus"},
        {"Name": "RC Address", "ValueText": "Room 101"},
        {"Name": "RC Outbound ID", "ValueText": "Primary Number"},
        {"Name": "RC DASH COA", "ValueText": "1010101010"},
        {"Name": "RC Account Type", "ValueText": "Standard RingCentral User"},
        {"Name": "RC Queue Options", "ValueText": "No"},
        {"Name": "RC Physical Handset", "ValueText": "Yes"},
        {"Name": "RC Physical Handset Data Port", "ValueText": "2"},
    ]) == {
        "RC_EXTENSION": 461,
        "RC_LOCATION": 463,
        "RC_LOCATION_DETAILS": "Room 101",
        "RC_OUTBOUND_ID": "Primary Number",
        "RC_DASH_COA": "1010101010",
        "RC_ACCOUNT_TYPE": 466,
        "RC_DESK_PHONE": 470,
        "RC_DATA_PORT": "2",
    }


def test_takeover_and_queue_answers():
    assert _udfs([
        {"Name": "RC Ext Options", "ValueText": "Taking Over Someone Else's Number"},
        {"Name": "RC Exist Ext", "ValueText": "4-1234"},
        {"Name": "RC Queue Options", "ValueText": "Yes"},
        {"Name": "RC Queue Options List", "ValueText": "Help Desk\nBilling"},
    ]) == {"RC_EXTENSION": 462, "RC_EXIST_EXT": "4-1234", "RC_QUEUE_LIST": "Help Desk\nBilling"}


@pytest.mark.parametrize(
    "outbound, other, expected",
    [
        ("Primary Number", None, "Primary Number"),
        ("Main Department Number", "", "Main Department Number"),
        ("Another 4-XXXX Number", "4-5678", "4-5678"),
        ("another 4-xxxx number", "4-5678", "4-5678"),
        ("Another 4-XXXX Number", None, "Another 4-XXXX Number"),
        ("Primary Number", "4-5678", "Primary Number"),
    ],
)
def test_outbound_caller_id_shows_the_number_when_another_is_chosen(outbound, other, expected):
    attributes = [{"Name": "RC Outbound ID", "ValueText": outbound}]
    if other is not None:
        attributes.append({"Name": "RC Outbound ID Other", "ValueText": other})

    assert _udfs(attributes) == {"RC_OUTBOUND_ID": expected}


@pytest.mark.parametrize("answer, expected", [("Yes", 470), ("no", 471), (" YES ", 470), ("Maybe", None)])
def test_dropdown_answers_match_choices_case_insensitively(answer, expected):
    assert _udfs([{"Name": "RC Physical Handset", "ValueText": answer}]).get("RC_DESK_PHONE") == expected


def test_reworded_choice_is_left_out_not_guessed():
    assert _udfs([{"Name": "RC Location", "ValueText": "Partly Remote"}]) == {}


def test_empty_and_unknown_fields_are_left_out():
    assert _udfs([
        {"Name": "RC Exist Ext", "ValueText": ""},
        {"Name": "RC Address", "ValueText": None},
        {"Name": "RC Location", "ValueText": "  Hybrid  "},
        {"Name": "RC Queue Options", "ValueText": "Yes"},  # no UDF of its own: the queue list says it
        {"Name": "Something Else", "ValueText": "x"},
    ]) == {"RC_LOCATION": 464}


def test_both_copies_of_the_form_fields_map_by_name():
    # The sandbox has two attribute sets (158xxx and 159xxx) with the same names.
    assert _udfs([{"ID": 159979, "Name": "RC Ext Options", "ValueText": "New UTK RingCentral Extension"}]) == {
        "RC_EXTENSION": 461
    }


def test_choices_are_read_from_pcr_test_for_the_four_dropdowns(client, http, ticket):
    client.post("/tdx/webhook", json_body={"data": ticket})

    [lookup] = [c for c in http.pcr_calls() if _is_choices_lookup(c)]
    assert lookup["url"] == PCR_TEST_SQL_URL
    assert lookup["json"] == {
        "sql": "SELECT T.TYPE, L.RECID, L.VALUE FROM LISTS L "
        "JOIN LIST_TYPES T ON T.RECID = L.LIST_TYPES_RECID "
        "WHERE T.TYPE IN ('UDF_RC_EXTENSION', 'UDF_RC_LOCATION', 'UDF_RC_ACCOUNT_TYPE', 'UDF_RC_DESK_PHONE') "
        "AND L.STATUS = 1",
        "limit": 500,
    }


def test_unreadable_choices_still_create_the_so_without_dropdowns(client, http, ticket, monkeypatch):
    def post(url, **kwargs):
        if _is_choices_lookup({"url": url, "json": kwargs["json"]}):
            raise requests.ConnectionError("PCR down")
        return http.post(url, **kwargs)

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    [so] = _sr_creates(http)
    assert {k for k in so if k.startswith("udf_")} == {
        "udf_RC_EXIST_EXT",
        "udf_RC_OUTBOUND_ID",
        "udf_RC_DASH_COA",
        "udf_RC_QUEUE_LIST",
        "udf_RC_DATA_PORT",
    }


def test_refused_udfs_retry_without_them(client, http, ticket, monkeypatch):
    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if any(k.startswith("udf_") for k in kwargs["json"]):
            response.status_code = 400
            response._json = {"status": "failure", "message": "bad UDF"}
            response.text = str(response._json)
        return response

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    first, second = _sr_creates(http)
    assert "udf_RC_DESK_PHONE" in first
    assert second == {
        "type": "SO",
        "csr": 1,
        "description": "RingCentral New Request - Pat Doe (TDX 777)",
        "remarks": build_ringcentral_request_remarks(ticket),
    }


def test_retries_drop_requestor_then_udfs(client, http, ticket, monkeypatch):
    http.contact_results = [{"CONTACTS_RECID": "514"}]

    def post(url, **kwargs):
        response = http.post(url, **kwargs)
        if kwargs["json"].get("type") == "SO" and len(_sr_creates(http)) < 3:
            response._json = {"status": "failure", "message": "nope"}
        return response

    monkeypatch.setattr(requests, "post", post)

    response = client.post("/tdx/webhook", json_body={"data": ticket})

    assert response.status_code == 200
    tries = _sr_creates(http)
    assert [("requestor" in t, "udf_RC_DESK_PHONE" in t) for t in tries] == [(True, True), (False, True), (False, False)]
