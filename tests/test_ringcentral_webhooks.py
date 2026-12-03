import pytest

from app.services.nurse_dayoff import parse_command

NBSP = " "
RULE_PATH = "/restapi/v2/accounts/~/extensions/{}/comm-handling/voice/interaction-rules/r9"
DAYOFF = {"command": "OUT", "extensionId": "101", "sender": "+15555550100"}


@pytest.mark.parametrize(
    "message, expected",
    [
        ("OUT", {"command": "OUT", "target_extension": None}),
        ("  in  ", {"command": "IN", "target_extension": None}),
        ("out 1234", {"command": "OUT", "target_extension": "1234"}),
        ("", None),
        ("   ", None),
        ("!!!", None),
    ],
)
def test_parse_command(message, expected):
    assert parse_command(message) == expected


@pytest.mark.parametrize("message", ["Out", "out.", "OUT!", "I'm out", "Out today"])
def test_ways_to_say_out(message):
    assert parse_command(message) == {"command": "OUT", "target_extension": None}


@pytest.mark.parametrize("message", ["In", "in.", "IN!", "I'm in", "In today"])
def test_ways_to_say_in(message):
    assert parse_command(message) == {"command": "IN", "target_extension": None}


@pytest.mark.parametrize(
    "message, expected",
    [
        ("Out 1234", ("OUT", "1234")),
        ("out for ext 1234", ("OUT", "1234")),
        ("Out ext. 1234", ("OUT", "1234")),
        ("out x1234", ("OUT", "1234")),
        ("1234 out", ("OUT", "1234")),
        ("In #1234", ("IN", "1234")),
        ("in ext1234", ("IN", "1234")),
    ],
)
def test_ways_to_give_an_extension(message, expected):
    command, extension = expected
    assert parse_command(message) == {"command": command, "target_extension": extension}


@pytest.mark.parametrize(
    "message, expected",
    [("Out today, in tomorrow", "OUT"), ("in, then out", "IN")],
)
def test_first_keyword_wins(message, expected):
    assert parse_command(message)["command"] == expected


@pytest.mark.parametrize(
    "text, reply",
    [
        ("Out", "Call rule enabled for Nurse 101."),
        ("In", "Call rule disabled for Nurse 101."),
    ],
)
def test_out_and_in_text_back(client, rc, text, reply):
    response = client.post("/demo/dayoff", json_body={**DAYOFF, "command": text})

    assert response.json()["message"] == reply


# The old words are no longer commands: only OUT and IN are.
@pytest.mark.parametrize(
    "message",
    ["hello", "outside", "inside", "office", "DAYOFF", "Day off", "BACK", "ON", "OFF", "Enable", "Disable", "OOO"],
)
def test_other_texts_are_not_commands(message):
    assert parse_command(message)["command"] not in ("OUT", "IN")


def _patches(rc):
    return [(path, body["enabled"]) for method, path, body in rc.calls if method == "PATCH"]


# ---- /demo/dayoff --------------------------------------------------------


def test_out_enables_own_rule_and_texts_back(client, rc):
    response = client.post("/demo/dayoff", json_body=DAYOFF)

    assert response.status_code == 200
    assert response.json() == {"status": "success", "message": "Call rule enabled for Nurse 101."}
    assert _patches(rc) == [(RULE_PATH.format("101"), True)]
    assert rc.sms_sent() == [
        {
            "from": {"phoneNumber": "+18659741100"},
            "to": [{"phoneNumber": "+15555550100"}],
            "text": "Call rule enabled for Nurse 101.",
        }
    ]


def test_manager_in_with_extension_number_targets_that_nurse(client, rc):
    response = client.post("/demo/dayoff", json_body={**DAYOFF, "command": "in 1234"})

    assert response.json()["message"] == "Call rule disabled for Target Nurse."
    assert _patches(rc) == [(RULE_PATH.format("555"), False)]


def test_invalid_command_changes_nothing_but_still_replies(client, rc):
    response = client.post("/demo/dayoff", json_body={**DAYOFF, "command": "hello"})

    assert response.json()["message"] == "Invalid command. Use OUT or IN."
    assert _patches(rc) == []
    assert len(rc.sms_sent()) == 1


def test_missing_rule_is_reported(client, rc):
    rc.no_rule_for.add("101")

    response = client.post("/demo/dayoff", json_body=DAYOFF)

    assert response.json()["message"] == "Call rule not found for Nurse 101."
    assert _patches(rc) == []


def test_ringcentral_non_breaking_spaces_and_padding_are_handled(client, rc):
    body = (
        '{"command":' + NBSP + '" OUT ",' + NBSP
        + '"extensionId": " 101 ", "sender": " +15555550100 "}'
    )

    response = client.post("/demo/dayoff", content=body)

    assert response.status_code == 200
    assert _patches(rc) == [(RULE_PATH.format("101"), True)]
    assert rc.sms_sent()[0]["to"] == [{"phoneNumber": "+15555550100"}]


def test_sms_failure_does_not_fail_the_request(client, rc, monkeypatch):
    def broken_post(path, body):
        raise RuntimeError("SMS down")

    monkeypatch.setattr(rc, "post", broken_post)

    response = client.post("/demo/dayoff", json_body=DAYOFF)

    assert response.status_code == 200
    assert _patches(rc) == [(RULE_PATH.format("101"), True)]


# ---- /ringcentral/dnd ----------------------------------------------------


@pytest.mark.parametrize(
    "command, action, dnd_status",
    [
        ("DAYOFF", "dnd_enabled", "DoNotAcceptAnyCalls"),
        (" back ", "dnd_disabled", "TakeAllCalls"),
    ],
)
def test_dnd(client, rc, command, action, dnd_status):
    response = client.post(
        "/ringcentral/dnd", json_body={"command": command, "extensionId": "202"}
    )

    assert response.json() == {"status": "success", "action": action}
    assert rc.calls == [
        (
            "PUT",
            "/restapi/v1.0/account/~/extension/202/presence",
            {"dndStatus": dnd_status},
        )
    ]


def test_dnd_unknown_command_is_ignored(client, rc):
    response = client.post(
        "/ringcentral/dnd", json_body={"command": "nope", "extensionId": "202"}
    )

    assert response.json() == {"status": "ignored", "command": "NOPE"}
    assert rc.calls == []


def test_ringcentral_dayoff_is_not_implemented(client, rc):
    response = client.post("/ringcentral/dayoff", json_body={"command": "DAYOFF"})

    assert response.status_code == 501
    assert rc.calls == []


# ---- plain OUT/IN acts on the sender's own extension ----------------

LOOKUP = "/restapi/v2/accounts/~/phone-numbers?phoneNumber=%2B15555550100"


def test_plain_out_targets_the_sender_not_the_workflow_extension(client, rc):
    # The workflow now runs on ext 41100, so extensionId is always that one.
    body = {"command": "OUT", "extensionId": "1619021040", "sender": "+15555550100"}

    response = client.post("/demo/dayoff", json_body=body)

    assert response.json()["message"] == "Call rule enabled for Nurse 101."
    gets = [path for method, path, *_ in rc.calls if method == "GET"]
    assert gets[0] == LOOKUP
    assert "/restapi/v1.0/account/~/extension/101" in gets
    assert not [p for p in gets if "1619021040" in p]
    assert _patches(rc) == [(RULE_PATH.format("101"), True)]


@pytest.mark.parametrize("sender", ["(555) 555-0100", "5555550100", "1-555-555-0100"])
def test_sender_number_formats_are_normalised(client, rc, sender):
    client.post("/demo/dayoff", json_body={**DAYOFF, "command": "IN", "sender": sender})

    assert [path for method, path, *_ in rc.calls if method == "GET"][0] == LOOKUP
    assert _patches(rc) == [(RULE_PATH.format("101"), False)]


def test_phone_not_on_an_extension_gets_told_to_add_the_extension(client, rc):
    response = client.post("/demo/dayoff", json_body={**DAYOFF, "sender": "+15555559999"})

    assert response.json()["message"] == (
        "OUT needs your extension: this phone isn't on a RingCentral extension. "
        "Text OUT followed by your extension number."
    )
    assert _patches(rc) == []
    assert rc.sms_sent()[0]["to"] == [{"phoneNumber": "+15555559999"}]


def test_naming_an_extension_skips_the_sender_lookup(client, rc):
    client.post("/demo/dayoff", json_body={**DAYOFF, "command": "out 1234"})

    assert not [p for m, p, *_ in rc.calls if m == "GET" and "phone-numbers" in p]
    assert _patches(rc) == [(RULE_PATH.format("555"), True)]


@pytest.mark.parametrize(
    "number, expected",
    [
        ("+18659741100", "+18659741100"),
        ("8659741100", "+18659741100"),
        ("1 (865) 974-1100", "+18659741100"),
        ("41100", None),
        ("", None),
    ],
)
def test_to_e164(number, expected):
    from app.clients.ringcentral.extensions import to_e164

    assert to_e164(number) == expected
