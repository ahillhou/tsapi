"""Resolve sandbox TDX tickets of RingCentral requests whose Service Order is complete."""

import pytest
import requests

from app.core.config import get_settings
from app.services import access_request_close, ringcentral_request_close
from app.services.ringcentral_request_close import close_completed, ticket_id
from tests.conftest import TDX_BASE, FakeResponse

TEST_SQL_URL = "https://pcr360-test.utk.pcr-360.com/api/KEY-TEST/sql.json"
ROUTE = "/jobs/ringcentral-requests/close"
SECRET = {"X-Webhook-Secret": "r3port"}


def _order(so, tid):
    return {
        "SD_NUMBER": so,
        "DESCRIPTION": f"RingCentral New Request - Pat Doe, Member (TDX {tid})",
        "COMPLETE_DATE": "2026-12-01 09:30:00",
    }


def _ticket(tid, status_class=1, name="New", app_id=2278):
    return {"ID": tid, "AppID": app_id, "StatusClass": status_class, "StatusName": name}


@pytest.fixture(autouse=True)
def waits(monkeypatch):
    """No real sleeping; forgets tickets seen closed."""

    slept = []
    monkeypatch.setattr(access_request_close, "sleep", slept.append)
    ringcentral_request_close._known_closed.clear()
    ringcentral_request_close._left_open.clear()
    yield slept
    ringcentral_request_close._known_closed.clear()
    ringcentral_request_close._left_open.clear()


@pytest.fixture
def pcr(http):
    """Two completed RingCentral Service Orders whose sandbox tickets are still open."""

    http.sql_results = [_order("SO000100", 24614819), _order("SO000101", 24614820)]
    http.sandbox_tickets = {24614819: _ticket(24614819), 24614820: _ticket(24614820, 2, "Open")}
    return http


def _feed_posts(http):
    return [c for c in http.calls if c["method"] == "POST" and c["url"].endswith("/feed")]


def _ticket_reads(http):
    return [c for c in http.calls if c["method"] == "GET" and "/api/tickets/" in c["url"]]


# ---- what is sent ----------------------------------------------------------


def test_live_run_resolves_each_ticket_in_the_sandbox_with_exact_payload(pcr):
    result = close_completed(dry_run=False)

    assert [c["url"] for c in _feed_posts(pcr)] == [
        f"{TDX_BASE}/api/2278/tickets/24614819/feed",
        f"{TDX_BASE}/api/2278/tickets/24614820/feed",
    ]
    assert _feed_posts(pcr)[0]["json"] == {
        "NewStatusID": 98857,
        "Comments": "Service Order SO000100 completed in PCR360 (test). Closed automatically by TS API.",
        "IsPrivate": True,
        "IsRichHtml": False,
        "Notify": [],
    }
    assert result["counts"] == {"resolved": 2}
    assert result["results"][0] == {
        "service_order": "SO000100",
        "completed": "2026-12-01 09:30:00",
        "ticket": 24614819,
        "ticket_status": "New",
        "action": "resolved",
    }


def test_reads_pcr_test_only_and_never_production(pcr):
    close_completed(dry_run=False)

    [query] = [c for c in pcr.calls if "pcr-360.com" in c["url"]]  # one read, no writes
    assert query["url"] == TEST_SQL_URL
    sql = query["json"]["sql"]
    assert "SD.SD_TYPE = 'sd-service-order'" in sql
    assert "LIKE 'RingCentral New Request%(TDX %)'" in sql
    assert "L.CODE IN ('COMPLETE', 'FINALIZED')" in sql
    assert "SD.COMPLETE_DATE >= '" in sql
    assert not [c for c in pcr.calls if "/tdwebapi/" in c["url"]]


def test_dry_run_is_the_default_and_changes_nothing(pcr):
    result = close_completed()

    assert result["dry_run"] is True
    assert result["counts"] == {"would resolve": 2}
    assert _feed_posts(pcr) == []


def test_calls_are_paced(pcr, waits):
    close_completed(dry_run=False)

    # 2 ticket reads, 1 statuses read, 2 feed reads, 2 updates
    assert waits == [access_request_close.PAUSE_SECONDS] * 7


# ---- what is left alone ----------------------------------------------------


def test_closed_ticket_is_left_alone_and_not_read_again(pcr):
    pcr.sandbox_tickets[24614819] = _ticket(24614819, 3, "Resolved")

    assert close_completed(dry_run=False)["counts"] == {"already closed": 1, "resolved": 1}

    reads = len(_ticket_reads(pcr))
    assert close_completed(dry_run=False)["counts"] == {"already closed": 2}
    assert len(_ticket_reads(pcr)) == reads  # both now known closed
    assert len(_feed_posts(pcr)) == 1


def test_reopened_ticket_is_left_open(pcr):
    pcr.sandbox_feeds[24614820] = [
        {"Body": 'Changed Status from "<b>Resolved</b>" to "<b>Open</b>".'},
        {"Body": 'Changed Status from "<b>New</b>" to "<b>Resolved</b>".'},
    ]

    result = close_completed(dry_run=False)

    assert result["counts"] == {"resolved": 1, "reopened, left open": 1}
    assert [c["url"] for c in _feed_posts(pcr)] == [f"{TDX_BASE}/api/2278/tickets/24614819/feed"]


def test_one_bad_ticket_does_not_stop_the_rest(pcr, monkeypatch):
    real_get = pcr.get

    def get(url, **kwargs):
        if url.endswith("/api/tickets/24614819"):
            return FakeResponse(403, {})
        return real_get(url, **kwargs)

    monkeypatch.setattr(requests, "get", get)

    result = close_completed(dry_run=False)

    assert result["results"][0]["action"] == "error"
    assert result["results"][0]["error"] == "read failed: HTTPError 403"
    assert result["results"][1]["action"] == "resolved"


def test_only_limits_to_one_service_order(pcr):
    result = close_completed(dry_run=False, only=" so000101 ")

    assert [r["service_order"] for r in result["results"]] == ["SO000101"]
    assert result["counts"] == {"resolved": 1}


def test_order_without_ticket_number_is_skipped(pcr):
    pcr.sql_results = [{"SD_NUMBER": "SO000102", "DESCRIPTION": "RingCentral New Request", "COMPLETE_DATE": None}]

    assert close_completed(dry_run=False)["counts"] == {"no ticket number": 1}
    assert _feed_posts(pcr) == []


@pytest.mark.parametrize(
    "description, expected",
    [
        ("RingCentral New Request - Pat Doe, Member (TDX 24614819)", 24614819),
        ("RingCentral New Request (TDX 777)", 777),
        ("RingCentral New Request", None),
        ("RingCentral New Request - Pat (TDX 12) extra", None),
        (None, None),
    ],
)
def test_ticket_id_from_description(description, expected):
    assert ticket_id(description) == expected


# ---- route and setting -----------------------------------------------------


def test_route_is_closed_until_reports_secret_is_set(client, pcr):
    assert client.post(ROUTE).status_code == 503
    assert pcr.calls == []


def test_route_needs_the_secret(make_client, pcr):
    response = make_client(REPORTS_SECRET="r3port").post(ROUTE, headers={"X-Webhook-Secret": "no"})

    assert response.status_code == 401
    assert pcr.calls == []


def test_route_defaults_to_dry_run(make_client, pcr):
    response = make_client(REPORTS_SECRET="r3port").post(ROUTE, headers=SECRET)

    assert response.status_code == 200
    assert response.json()["counts"] == {"would resolve": 2}
    assert _feed_posts(pcr) == []


def test_route_live_run(make_client, pcr):
    response = make_client(REPORTS_SECRET="r3port").post(ROUTE, headers=SECRET, query="dry_run=false&only=SO000100")

    assert response.json()["counts"] == {"resolved": 1}
    assert len(_feed_posts(pcr)) == 1


def test_route_pcr_failure_is_502(make_client, pcr):
    pcr.sql_status = 500

    response = make_client(REPORTS_SECRET="r3port").post(ROUTE, headers=SECRET)

    assert response.status_code == 502
    assert "KEY-TEST" not in response.body.decode()
    assert _feed_posts(pcr) == []


@pytest.mark.parametrize("value, expected", [("", "off"), ("dry_run", "dry_run"), (" ON ", "on"), ("yes", "off")])
def test_autoclose_setting(monkeypatch, value, expected):
    monkeypatch.setenv("RINGCENTRAL_REQUEST_AUTOCLOSE", value)
    get_settings.cache_clear()

    assert get_settings().ringcentral_request_autoclose == expected

    get_settings.cache_clear()
