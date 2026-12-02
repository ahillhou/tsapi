"""/reports/ringcentral/custom-rules: company custom rules and their numbers."""

import copy
import threading

import pytest

from app.clients.ringcentral import auth as rc_auth
from app.clients.ringcentral import company_rules
from app.clients.ringcentral.errors import RingCentralError
from app.services import company_rules_report as report

SECRET = {"X-Webhook-Secret": "report-secret"}

RULES = {
    "1": {
        "id": "1",
        "name": "Chemistry main",
        "type": "Custom",
        "enabled": True,
        "callHandlingAction": "Bypass",
        "calledNumbers": [{"id": "a", "phoneNumber": "+18659740002"}, {"id": "b", "phoneNumber": "+18659740001"}],
        "extension": {"id": "900"},
    },
    "2": {
        "id": "2",
        "name": "Athletics after hours",
        "type": "Custom",
        "enabled": False,
        "callHandlingAction": "Operator",
        "calledNumbers": [{"phoneNumber": "+18659740003"}],
        "schedule": {"weeklyRanges": {"monday": [{"from": "17:00", "to": "23:59"}]}, "ref": "AfterHours"},
        "callers": [{"callerId": "+18655550100"}, {"name": "Front desk"}],
    },
    "3": {"id": "3", "name": "Empty rule", "type": "Custom", "enabled": True, "callHandlingAction": "Disconnect"},
    "4": "error",
}
LISTED = [
    {"id": "10", "name": "Work hours", "type": "BusinessHours", "enabled": True},
    *({"id": k, "name": f"rule {k}", "type": "Custom", "enabled": True} for k in RULES),
]
EXTENSIONS = [{"id": "900", "extensionNumber": "30001", "name": "Chemistry", "type": "Department"}]


class Resp:
    def __init__(self, data):
        self._data = data

    def json_dict(self):
        return copy.deepcopy(self._data)


class RulesPlatform:
    def __init__(self, rate_limited=0):
        self.calls = []
        self.rate_limited = rate_limited

    def logged_in(self):
        return True

    def get(self, path, params=None):
        self.calls.append(path)
        if path == company_rules.RULES_PATH:
            return Resp({"records": LISTED, "paging": {"totalPages": 1}})
        if path == company_rules.EXTENSIONS_PATH:
            return Resp({"records": EXTENSIONS if params["page"] == 1 else [], "paging": {"totalPages": 1}})
        if self.rate_limited:
            self.rate_limited -= 1
            raise RingCentralError("RingCentral HTTP 429 CMN-301: Request rate exceeded", 429, "CMN-301")
        rule = RULES[path.rsplit("/", 1)[1]]
        if rule == "error":
            raise RingCentralError("RingCentral HTTP 404 AWR-1: Rule not found", 404, "AWR-1")
        return Resp(rule)


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(report, "_state", {"status": "never run"})


# ---- reading the rules -----------------------------------------------------------


def test_reads_only_custom_rules_one_by_one_with_pauses():
    platform = RulesPlatform()
    sleeps, progress = [], []

    rules = company_rules.read_custom_rules(platform, sleep=sleeps.append, progress=lambda d, t: progress.append((d, t)))

    assert [r["id"] for r in rules] == ["1", "2", "3", "4"]
    assert rules[3]["error"].startswith("RingCentral HTTP 404")
    assert platform.calls[0] == company_rules.RULES_PATH
    assert sleeps == [company_rules.RULE_PAUSE_SECONDS] * 3
    assert progress[-1] == (4, 4)


def test_rate_limits_are_waited_out():
    platform = RulesPlatform(rate_limited=2)
    sleeps = []

    rules = company_rules.read_custom_rules(platform, sleep=sleeps.append)

    assert rules[0]["name"] == "Chemistry main"
    assert sleeps.count(company_rules.RATE_LIMIT_WAIT_SECONDS) == 2


# ---- rows ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "schedule, text",
    [
        (None, ""),
        ({"ref": "BusinessHours"}, "Business hours"),
        (
            {"weeklyRanges": {"tuesday": [{"from": "09:00", "to": "12:00"}], "monday": [{"from": "08:00", "to": "17:00"}]}},
            "Mon 08:00-17:00; Tue 09:00-12:00",
        ),
        ({"ranges": [{"from": "2026-12-24T00:00:00", "to": "2026-12-26T00:00:00"}]}, "2026-12-24T00:00:00 to 2026-12-26T00:00:00"),
    ],
)
def test_schedule_text(schedule, text):
    assert report.schedule_text(schedule) == text


def test_one_row_per_rule_and_number():
    rules = company_rules.read_custom_rules(RulesPlatform(), sleep=lambda s: None)

    rows = report.build_rows(rules, EXTENSIONS)

    assert [(r["Rule"], r["Number"]) for r in rows] == [
        ("Athletics after hours", "865-974-0003"),
        ("Chemistry main", "865-974-0001"),
        ("Chemistry main", "865-974-0002"),
        ("Empty rule", ""),  # no numbers: still listed
        ("rule 4", ""),  # unreadable: name from the list, error filled in
    ]
    chem = next(r for r in rows if r["Number"] == "865-974-0001")
    assert chem == {
        "Rule": "Chemistry main",
        "Enabled": "yes",
        "Number": "865-974-0001",
        "Action": "Send to extension",
        "Sends To Extension": "30001",
        "Sends To Name": "Chemistry",
        "Sends To Type": "Department",
        "Schedule": "",
        "Callers": "",
        "Rule ID": "1",
        "Error": "",
    }
    athletics = next(r for r in rows if r["Rule"] == "Athletics after hours")
    assert (athletics["Enabled"], athletics["Action"], athletics["Callers"]) == ("no", "Send to operator", "+18655550100, Front desk")
    assert athletics["Schedule"] == "Mon 17:00-23:59; After hours"
    broken = next(r for r in rows if r["Rule ID"] == "4")
    assert broken["Error"].startswith("RingCentral HTTP 404")
    assert set(chem) == set(report.COLUMNS)


# ---- routes (background job) ---------------------------------------------------


@pytest.fixture
def report_client(make_client):
    return make_client(REPORTS_SECRET="report-secret")


@pytest.fixture
def platform(monkeypatch):
    fake = RulesPlatform()
    monkeypatch.setattr(rc_auth, "_platform", fake)
    monkeypatch.setattr(company_rules, "RULE_PAUSE_SECONDS", 0)
    return fake


def _wait_for_job():
    for thread in threading.enumerate():
        if thread.name == "company-rules-report":
            thread.join(timeout=10)


def test_run_then_download(report_client, platform):
    assert report_client.get("/reports/ringcentral/custom-rules/status", headers=SECRET).json() == {"status": "never run"}

    started = report_client.post("/reports/ringcentral/custom-rules/run", headers=SECRET)
    _wait_for_job()
    done = report_client.get("/reports/ringcentral/custom-rules/status", headers=SECRET).json()
    response = report_client.get("/reports/ringcentral/custom-rules", headers=SECRET)

    assert started.status_code == 202 and started.json()["status"] == "running"
    assert (done["status"], done["rules_read"], done["rules_total"], done["row_count"]) == ("done", 4, 4, 5)
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith('attachment; filename="company-custom-rules-')
    lines = response.body.decode().split("\r\n")
    assert lines[0] == ",".join(report.COLUMNS)
    assert lines[2] == "Chemistry main,yes,865-974-0001,Send to extension,30001,Chemistry,Department,,,1,"


def test_download_before_any_run_is_409(report_client, platform):
    response = report_client.get("/reports/ringcentral/custom-rules", headers=SECRET)

    assert response.status_code == 409
    assert "never run" in response.json()["detail"]


def test_failed_run_is_reported_in_status(report_client, platform, monkeypatch):
    def broken(path, params=None):
        raise RingCentralError("RingCentral HTTP 403 CMN-408: In order to call this API endpoint, user needs to have [ReadCompanyAnsweringRules] permission", 403, "CMN-408")

    monkeypatch.setattr(platform, "get", broken)

    report_client.post("/reports/ringcentral/custom-rules/run", headers=SECRET)
    _wait_for_job()
    state = report_client.get("/reports/ringcentral/custom-rules/status", headers=SECRET).json()

    assert state["status"] == "failed"
    assert "CMN-408" in state["error"]


def test_previous_result_stays_downloadable_during_a_new_run(report_client, platform, monkeypatch):
    report_client.post("/reports/ringcentral/custom-rules/run", headers=SECRET)
    _wait_for_job()

    gate = threading.Event()
    real_get = platform.get
    monkeypatch.setattr(platform, "get", lambda path, params=None: (gate.wait(5), real_get(path, params))[1])

    report_client.post("/reports/ringcentral/custom-rules/run", headers=SECRET)
    during = report_client.get("/reports/ringcentral/custom-rules", headers=SECRET)
    again = report_client.post("/reports/ringcentral/custom-rules/run", headers=SECRET).json()
    gate.set()
    _wait_for_job()

    assert during.status_code == 200
    assert again["status"] == "running"


@pytest.mark.parametrize(
    "method, path",
    [
        ("POST", "/reports/ringcentral/custom-rules/run"),
        ("GET", "/reports/ringcentral/custom-rules/status"),
        ("GET", "/reports/ringcentral/custom-rules"),
    ],
)
def test_routes_need_the_reports_secret(report_client, platform, method, path):
    assert report_client.request(method, path).status_code == 401
    assert platform.calls == []
