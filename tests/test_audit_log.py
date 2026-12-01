"""CSV audit logs (app/core/audit.py), the nurse day-off rows, and the download routes."""

import csv
import io
from datetime import datetime

import pytest

from app.core import audit
from app.services import nurse_dayoff

DAYOFF = {"command": "Day off", "extensionId": "1619021040", "sender": "+15555550100"}
SECRET = {"X-Webhook-Secret": "report-secret"}
NOW = datetime(2026, 12, 1, 9, 30, 5, tzinfo=audit.TIMEZONE)


@pytest.fixture(autouse=True)
def fixed_time(monkeypatch):
    monkeypatch.setattr(audit, "now", lambda: NOW)


def _rows(folder, log="nurse-dayoff", month="2026-12"):
    text = (folder / f"{log}-{month}.csv").read_text(encoding="utf-8-sig")
    return list(csv.DictReader(io.StringIO(text)))


# ---- the CSV file --------------------------------------------------------


def test_record_writes_a_header_once_then_rows(audit_dir):
    audit.record("demo", ["a", "b"], {"a": 1, "b": None, "ignored": "x"})
    audit.record("demo", ["a", "b"], {"b": True})

    raw = (audit_dir / "demo-2026-12.csv").read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")  # Excel reads it as UTF-8
    assert raw.count(b"\xef\xbb\xbf") == 1
    assert raw.decode("utf-8-sig").splitlines() == [
        "time,a,b",
        "2026-12-01 09:30:05,1,",
        "2026-12-01 09:30:05,,yes",
    ]


def test_each_month_gets_its_own_file(audit_dir, monkeypatch):
    audit.record("demo", ["a"], {"a": "dec"})
    monkeypatch.setattr(audit, "now", lambda: datetime(2027, 1, 2, tzinfo=audit.TIMEZONE))
    audit.record("demo", ["a"], {"a": "jan"})

    assert audit.months("demo") == ["2027-01", "2026-12"]


def test_commas_quotes_and_newlines_stay_in_one_cell(audit_dir):
    audit.record("demo", ["a"], {"a": 'Back, "really"\nnow'})

    assert _rows(audit_dir, "demo") == [{"time": "2026-12-01 09:30:05", "a": 'Back, "really"\nnow'}]


def test_a_write_failure_never_raises(audit_dir, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(audit.Path, "open", broken)

    audit.record("demo", ["a"], {"a": 1})

    assert "Could not write the demo audit log row" in caplog.text


@pytest.mark.parametrize("log, month", [("../etc", "2026-12"), ("Demo", "2026-12"), ("demo", "2026-1"), ("demo", "../x")])
def test_names_and_months_cannot_leave_the_folder(log, month):
    with pytest.raises(ValueError):
        audit.log_path(log, month)


# ---- nurse day-off rows --------------------------------------------------


def test_dayoff_text_is_recorded(client, audit_dir):
    client.post("/demo/dayoff", json_body=DAYOFF)

    assert _rows(audit_dir) == [{
        "time": "2026-12-01 09:30:05",
        "sender": "+15555550100",
        "message": "Day off",
        "command": "DAYOFF",
        "typed_extension": "",
        "extension_number": "",
        "extension_name": "Nurse 101",
        "rule_was_enabled": "no",
        "rule_now_enabled": "yes",
        "outcome": "enabled",
        "reply": "Call rule enabled for Nurse 101.",
        "reply_sent": "yes",
        "error": "",
        "workflow_extension_id": "1619021040",
    }]


def test_manager_text_records_the_extension_acted_on(client, audit_dir):
    client.post("/demo/dayoff", json_body={**DAYOFF, "command": "back x1234"})

    [row] = _rows(audit_dir)
    assert {k: row[k] for k in ("command", "typed_extension", "extension_number", "extension_name", "outcome")} == {
        "command": "BACK",
        "typed_extension": "1234",
        "extension_number": "1234",
        "extension_name": "Target Nurse",
        "outcome": "disabled",
    }


@pytest.mark.parametrize(
    "body, outcome",
    [
        ({"command": "hello"}, "invalid_command"),
        ({"sender": "+15555559999"}, "phone_not_on_extension"),
        ({"command": "dayoff 9999"}, "extension_not_found"),
    ],
)
def test_texts_that_change_nothing_are_recorded_with_why(client, rc, audit_dir, monkeypatch, body, outcome):
    if outcome == "extension_not_found":
        monkeypatch.setattr(nurse_dayoff, "get_extension_by_number", lambda platform, number: None)

    client.post("/demo/dayoff", json_body={**DAYOFF, **body})

    [row] = _rows(audit_dir)
    assert row["outcome"] == outcome
    assert row["rule_now_enabled"] == ""
    assert row["reply_sent"] == "yes"


def test_missing_rule_is_recorded(client, rc, audit_dir):
    rc.no_rule_for.add("101")

    client.post("/demo/dayoff", json_body=DAYOFF)

    [row] = _rows(audit_dir)
    assert (row["outcome"], row["extension_name"], row["rule_now_enabled"]) == ("rule_not_found", "Nurse 101", "")


def test_failed_reply_is_recorded(client, rc, audit_dir, monkeypatch):
    def broken_post(path, body):
        raise RuntimeError("SMS down")

    monkeypatch.setattr(rc, "post", broken_post)

    client.post("/demo/dayoff", json_body=DAYOFF)

    [row] = _rows(audit_dir)
    assert (row["outcome"], row["reply_sent"]) == ("enabled", "no")


def test_ringcentral_error_is_recorded_and_still_raised(rc, audit_dir, monkeypatch):
    def broken_patch(path, body):
        raise RuntimeError("RingCentral down")

    monkeypatch.setattr(rc, "patch", broken_patch)

    with pytest.raises(RuntimeError):
        nurse_dayoff.handle_sms_command("1619021040", "DAYOFF", "+15555550100")

    [row] = _rows(audit_dir)
    assert (row["outcome"], row["error"], row["reply_sent"]) == ("error", "RuntimeError: RingCentral down", "no")
    assert row["message"] == "DAYOFF"


# ---- download ------------------------------------------------------------


@pytest.fixture
def reports(make_client):
    return make_client(REPORTS_SECRET="report-secret")


def test_download_this_months_log(reports, audit_dir):
    reports.post("/demo/dayoff", json_body=DAYOFF)

    response = reports.get("/reports/audit/nurse-dayoff", headers=SECRET)

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"] == 'attachment; filename="nurse-dayoff-2026-12.csv"'
    assert response.body == (audit_dir / "nurse-dayoff-2026-12.csv").read_bytes()


def test_list_months(reports):
    reports.post("/demo/dayoff", json_body=DAYOFF)

    response = reports.get("/reports/audit/nurse-dayoff/months", headers=SECRET)

    assert response.json() == {"log": "nurse-dayoff", "months": ["2026-12"]}


@pytest.mark.parametrize(
    "query, status",
    [("month=2026-11", 404), ("month=nov", 400)],
)
def test_missing_month_and_bad_month(reports, query, status):
    response = reports.get("/reports/audit/nurse-dayoff", headers=SECRET, query=query)

    assert response.status_code == status


def test_download_needs_the_reports_secret(reports):
    assert reports.get("/reports/audit/nurse-dayoff").status_code == 401
