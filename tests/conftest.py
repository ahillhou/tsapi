"""
Shared test setup.

No test talks to the real TDX, PCR360 or RingCentral: `requests` and the
RingCentral platform are replaced with fakes that record every call, so
tests can assert exactly what would have been sent.
"""

import asyncio
import copy
import json
import os
from urllib.parse import unquote

# Set before the app is imported. Values already in the environment win
# over app/.env, so real local secrets are never used by tests.
TEST_ENV = {
    "TDX_USERNAME": "tdx-user",
    "TDX_PASSWORD": "tdx-pass",
    "PCR_API_KEY": "KEY-LEGACY",
    "PCR_TEST_API_KEY": "KEY-TEST",
    "PCR_PROD_API_KEY": "KEY-PROD",
    "RC_CLIENT_ID": "rc-id",
    "RC_CLIENT_SECRET": "rc-secret",
    "RC_JWT_TOKEN": "rc-jwt",
    "RC_SMS_FROM_NUMBER": "",  # use the default sender
    "PARKING_EVENT_SENDERS": "",
    "TDX_WEBHOOK_SECRET": "",
    "RINGCENTRAL_WEBHOOK_SECRET": "",
    "REPORTS_SECRET": "",
    "ACCESS_REQUEST_AUTOCLOSE": "",
    "RINGCENTRAL_REQUEST_AUTOCLOSE": "",
    "ENABLE_DEBUG_ROUTES": "",
    "LOG_LEVEL": "WARNING",
}
os.environ.update(TEST_ENV)

import pytest  # noqa: E402
import requests  # noqa: E402

from app.clients import tdx as tdx_client  # noqa: E402
from app.clients.ringcentral import auth as rc_auth  # noqa: E402
from app.core.config import get_settings  # noqa: E402

PCR_TEST_URL = "https://pcr360-test.utk.pcr-360.com/api/KEY-TEST/servicedesk.json"
PCR_TEST_SQL_URL = "https://pcr360-test.utk.pcr-360.com/api/KEY-TEST/sql.json"
PCR_PROD_URL = "https://pcr360.utk.pcr-360.com/api/KEY-PROD/servicedesk.json"
PCR_LEGACY_URL = "https://pcr360-test.utk.pcr-360.com/api/KEY-LEGACY/servicedesk.json"
TDX_BASE = "https://utk.teamdynamix.com/sbtdwebapi"
TDX_PROD_BASE = "https://utk.teamdynamix.com/tdwebapi"

SAMPLE_TICKET = {
    "ID": 777,
    "Title": "Form title",
    "Description": "ACCT-123",
    "RequestorName": "Pat Doe",
    "RequestorEmail": "pat@example.edu",
    "WebUiUrl": "https://tdx/ticket/777",
    "Attributes": [
        {"Name": "PCR Type", "ValueText": "Add"},
        {"Name": "PCR New Users", "ValueText": "a, b"},
        {"Name": "RC Ext Options", "ValueText": "New"},
        {"Name": "RC Exist Ext", "ValueText": "4-1234"},
        {"Name": "RC Account Type", "ValueText": "Standard"},
        {"Name": "RC Location", "ValueText": "Campus"},
        {"Name": "RC Outbound ID", "ValueText": "Main"},
        {"Name": "RC Queue Options", "ValueText": "Yes"},
        {"Name": "RC Queue Options List", "ValueText": "Q1"},
        {"Name": "RC Physical Handset", "ValueText": "Yes"},
        {"Name": "RC Physical Handset Data Port", "ValueText": "P12"},
        {"Name": "RC DASH COA", "ValueText": "COA1"},
    ],
    "Attachments": [
        {"Name": "a.pdf", "ContentUri": "api/attachments/1/content"},
        {"Name": "b.png", "ContentUri": "api/attachments/2/content"},
    ],
}


@pytest.fixture
def ticket():
    return copy.deepcopy(SAMPLE_TICKET)


# --------------------------------------------------------------------------
# Fake HTTP (requests) for TDX and PCR360
# --------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, text=None, content=b""):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.text = text if text is not None else json.dumps(json_data)

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class FakeHTTP:
    """Records requests.post/get calls and returns canned responses."""

    def __init__(self):
        self.calls = []
        self.pcr_status = 200
        self.pcr_response = {"servicedesk": "SD-1"}
        self.tdx_logins = 0
        self.tdx_reject_next = 0  # answer this many TDX API calls with 401
        self.tdx_missing_attachments = set()  # attachment ids that 404
        self.pcr_fail_types = set()  # PCR360 payload types answered with HTTP 500
        # Answer to every sql.json query: one SDC workflow step by default.
        self.sql_status = 200
        self.sql_response = None  # overrides the body below when set
        self.sql_results = [{"SEQUENCE": "100", "WORKGROUPS_RECID": "6", "WORKER_CONTACTS_RECID": None}]
        # Answer to the contact-by-email query (CONTACTS_EMAILS); no match by default.
        self.contact_results = []
        # Answer to the dropdown UDF choices query (LIST_TYPES): the sample
        # ticket's answers (see SAMPLE_TICKET) are choices 1-4.
        self.udf_choice_results = [
            {"TYPE": "UDF_RC_EXTENSION", "RECID": "1", "VALUE": "New"},
            {"TYPE": "UDF_RC_EXTENSION", "RECID": "11", "VALUE": "Taking Over Someone Else's Number"},
            {"TYPE": "UDF_RC_LOCATION", "RECID": "2", "VALUE": "Campus"},
            {"TYPE": "UDF_RC_LOCATION", "RECID": "22", "VALUE": "Hybrid"},
            {"TYPE": "UDF_RC_ACCOUNT_TYPE", "RECID": "3", "VALUE": "Standard"},
            {"TYPE": "UDF_RC_DESK_PHONE", "RECID": "4", "VALUE": "Yes"},
            {"TYPE": "UDF_RC_DESK_PHONE", "RECID": "44", "VALUE": "No"},
        ]
        # Production TDX tickets by ID (GET /api/tickets/{id}); others 404.
        self.prod_tickets = {}
        # Production ticket feeds by ID (GET /api/{app}/tickets/{id}/feed); default empty.
        self.prod_feeds = {}
        # Sandbox tickets by ID; a ticket not listed answers with SAMPLE_TICKET.
        self.sandbox_tickets = {}
        self.sandbox_feeds = {}
        self.prod_statuses = [
            {"ID": 98854, "Name": "New", "StatusClass": 1},
            {"ID": 98855, "Name": "Open", "StatusClass": 2},
            {"ID": 98857, "Name": "Resolved", "StatusClass": 3},
            {"ID": 98859, "Name": "Cancelled", "StatusClass": 3},
            {"ID": 147427, "Name": "Referred", "StatusClass": 3},
        ]

    def _record(self, method, url, headers, kwargs, **extra):
        self.calls.append(
            {"method": method, "url": url, "headers": headers, "timeout": kwargs.get("timeout"), **extra}
        )

    @staticmethod
    def _is_tdx(url):
        return url.startswith((TDX_BASE, TDX_PROD_BASE))

    def _tdx_rejected(self, url):
        if self._is_tdx(url) and self.tdx_reject_next:
            self.tdx_reject_next -= 1
            return True
        return False

    def post(self, url, headers=None, json=None, **kwargs):
        self._record("POST", url, headers, kwargs, json=json)

        if self._is_tdx(url) and url.endswith("/api/auth"):
            self.tdx_logins += 1
            return FakeResponse(text=f"TDX-TOKEN-{self.tdx_logins}")

        if self._tdx_rejected(url):
            return FakeResponse(401, {})

        if self._is_tdx(url):
            return FakeResponse(json_data=[{"ID": 777}])

        if url.endswith("/sql.json") and "LIST_TYPES" in (json or {}).get("sql", ""):
            return FakeResponse(self.sql_status, {"status": "success", "results": self.udf_choice_results})

        if url.endswith("/sql.json") and "CONTACTS_EMAILS" in (json or {}).get("sql", ""):
            return FakeResponse(self.sql_status, {"status": "success", "results": self.contact_results})

        if url.endswith("/sql.json"):
            body = self.sql_response or {"status": "success", "results": self.sql_results}
            return FakeResponse(self.sql_status, body)

        if json and json.get("type") in self.pcr_fail_types:
            return FakeResponse(500, None, text="<html>An Error has Occurred</html>")

        return FakeResponse(self.pcr_status, self.pcr_response)

    def get(self, url, headers=None, params=None, **kwargs):
        self._record("GET", url, headers, kwargs, params=params)

        if self._tdx_rejected(url):
            return FakeResponse(401, {})

        if url.startswith(f"{TDX_BASE}/api/tickets/"):
            found = self.sandbox_tickets.get(int(url.rsplit("/", 1)[1]), SAMPLE_TICKET)
            return FakeResponse(json_data=copy.deepcopy(found))

        if url.startswith(f"{TDX_BASE}/api/") and url.endswith("/tickets/statuses"):
            return FakeResponse(json_data=copy.deepcopy(self.prod_statuses))

        if url.startswith(f"{TDX_BASE}/api/") and url.endswith("/feed"):
            return FakeResponse(json_data=copy.deepcopy(self.sandbox_feeds.get(int(url.split("/")[-2]), [])))

        if url.startswith(f"{TDX_PROD_BASE}/api/") and url.endswith("/tickets/statuses"):
            return FakeResponse(json_data=copy.deepcopy(self.prod_statuses))

        if url.startswith(f"{TDX_PROD_BASE}/api/") and url.endswith("/feed"):
            return FakeResponse(json_data=copy.deepcopy(self.prod_feeds.get(int(url.split("/")[-2]), [])))

        if url.startswith(f"{TDX_PROD_BASE}/api/tickets/"):
            found = self.prod_tickets.get(int(url.rsplit("/", 1)[1]))
            return FakeResponse(json_data=copy.deepcopy(found)) if found else FakeResponse(404, {})

        if "/attachments/" in url:
            file_id = url.rsplit("/", 2)[-2]
            if file_id in self.tdx_missing_attachments:
                return FakeResponse(404, {})
            return FakeResponse(content=b"file:" + file_id.encode())

        return FakeResponse(json_data={"recid": 42})

    def pcr_calls(self):
        return [c for c in self.calls if "pcr-360.com" in c["url"]]


# --------------------------------------------------------------------------
# Fake RingCentral platform
# --------------------------------------------------------------------------


class FakeRCResponse:
    def __init__(self, data):
        self._data = data

    def json_dict(self):
        return copy.deepcopy(self._data)


class FakePlatform:
    """
    Directory: extension 101 is "Nurse 101" (ID 101); extension number 1234
    is "Target Nurse" (ID 555). Every extension has the day-off rule unless
    its ID is in `no_rule_for`. Phone +15555550100 belongs to extension ID
    101 (see `phone_owners`); any other number is on no extension.
    """

    PHONE_LOOKUP = "/restapi/v2/accounts/~/phone-numbers?phoneNumber="

    RULE = {"id": "r9", "displayName": "Nurses Out of Office Custom Rule", "enabled": False}

    def __init__(self):
        self.calls = []
        self.no_rule_for = set()
        self.phone_owners = {"+15555550100": {"id": "101", "extensionNumber": "101"}}

    def logged_in(self):
        return True

    def login(self, **kwargs):
        pass

    def get(self, path, params=None):
        self.calls.append(("GET", path, params))

        if path.startswith(self.PHONE_LOOKUP):
            number = unquote(path[len(self.PHONE_LOOKUP):])
            owner = self.phone_owners.get(number)
            records = [{"phoneNumber": number, "extension": owner}] if owner else []
            return FakeRCResponse({"records": records})

        if path.endswith("/interaction-rules"):
            ext_id = path.split("/extensions/")[1].split("/")[0]
            records = [] if ext_id in self.no_rule_for else [self.RULE]
            return FakeRCResponse({"records": records})

        if "/interaction-rules/" in path:
            return FakeRCResponse(self.RULE)

        if path == "/restapi/v1.0/account/~/extension":
            if params["page"] == 1:
                return FakeRCResponse(
                    {"records": [{"id": "555", "extensionNumber": 1234, "name": "Target Nurse"}]}
                )
            return FakeRCResponse({"records": []})

        ext_id = path.rsplit("/", 1)[1]
        return FakeRCResponse({"id": ext_id, "name": f"Nurse {ext_id}"})

    def put(self, path, body):
        self.calls.append(("PUT", path, body))
        return FakeRCResponse({})

    def patch(self, path, body):
        self.calls.append(("PATCH", path, body))
        return FakeRCResponse({})

    def post(self, path, body):
        self.calls.append(("POST", path, body))
        return FakeRCResponse({"id": "sms-1"})

    def sms_sent(self):
        return [body for method, path, body in self.calls if path.endswith("/sms")]


@pytest.fixture(autouse=True)
def http(monkeypatch):
    fake = FakeHTTP()
    monkeypatch.setattr(requests, "post", fake.post)
    monkeypatch.setattr(requests, "get", fake.get)
    tdx_client.clear_token()
    yield fake
    tdx_client.clear_token()


@pytest.fixture(autouse=True)
def audit_dir(monkeypatch, tmp_path):
    """Audit logs (app/core/audit.py) go to a temp folder, never the real one."""

    folder = tmp_path / "audit"
    monkeypatch.setenv("AUDIT_LOG_DIR", str(folder))
    get_settings.cache_clear()
    yield folder
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def rc(monkeypatch):
    fake = FakePlatform()
    monkeypatch.setattr(rc_auth, "_platform", fake)
    return fake


# --------------------------------------------------------------------------
# App + minimal ASGI test client (no extra HTTP library needed)
# --------------------------------------------------------------------------


class Response:
    def __init__(self, status_code, body, headers=None):
        self.status_code = status_code
        self.body = body
        self.headers = headers or {}

    def json(self):
        return json.loads(self.body)


class Client:
    def __init__(self, app):
        self.app = app

    def request(self, method, path, json_body=None, content=None, headers=None, query=""):
        if json_body is not None:
            content = json.dumps(json_body).encode()
        elif isinstance(content, str):
            content = content.encode("utf-8")

        extra = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
        hdrs = [(b"host", b"test")]
        if not any(k == b"content-type" for k, v in extra):
            hdrs.append((b"content-type", b"application/json"))
        hdrs += extra

        return asyncio.run(self._call(method, path, content or b"", hdrs, query.encode()))

    def get(self, path, **kwargs):
        return self.request("GET", path, **kwargs)

    def post(self, path, **kwargs):
        return self.request("POST", path, **kwargs)

    async def _call(self, method, path, body, headers, query):
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": query,
            "root_path": "",
            "headers": headers,
            "server": ("test", 80),
            "client": ("10.0.0.5", 50000),
        }
        sent = False
        messages = []

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(3600)

        async def send(message):
            messages.append(message)

        try:
            await self.app(scope, receive, send)
        except Exception:
            # The server already sent a 500; the exception is re-raised for
            # logging. The status is checked below.
            pass

        start = next(m for m in messages if m["type"] == "http.response.start")
        status = start["status"]
        response_headers = {k.decode().lower(): v.decode() for k, v in start.get("headers", [])}
        raw = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")
        return Response(status, raw, response_headers)


@pytest.fixture
def make_client(monkeypatch):
    """Build a client for an app created with extra env settings."""

    def _make(**env):
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        get_settings.cache_clear()

        from app.main import create_app

        return Client(create_app())

    yield _make

    get_settings.cache_clear()


@pytest.fixture
def client(make_client):
    return make_client()
