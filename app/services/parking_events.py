"""
Parking & Transportation event messages, switched by text.

OIT sets up one custom rule per event on the Parking Customer Service queue
in the RingCentral admin portal, named "Event - <name>" (for example
"Event - Football"). Each one has the event recording as its welcome
greeting, a schedule, the same agents and wait settings as the queue, and
starts turned off. An event can have several rules for different hours,
named "Event - <name> - <part>" (for example "Event - Football - Day" and
"Event - Football - Night"); they are switched on and off together, and
RingCentral plays whichever one's schedule matches the call.

Approved staff then text the workflow number:

    FOOTBALL ON    turn on that event's message (any other one goes off)
    FOOTBALL OFF   turn it off
    EVENT OFF      turn every event message off
    EVENTS         list the event messages with ON/off (also LIST)
    STATUS         say which message is on, then list every custom rule
                   on the queue with ON/off (rules not named "Event - ..."
                   are listed but can't be switched by text)
    anything else  list the commands and events

The only thing this changes is whether a rule is on. Recordings, agents and
wait settings are whatever OIT set in the portal, so when the queue's
routing changes, the event rules need the same change there.
"""

import logging
import re

from app.clients.ringcentral.answering_rules import list_custom_rules, set_rule_enabled
from app.clients.ringcentral.auth import get_platform
from app.clients.ringcentral.errors import RingCentralError
from app.clients.ringcentral.sms import send_reply
from app.core.config import get_settings

logger = logging.getLogger(__name__)

# Fixed on purpose: production texts only ever touch Parking's real queue,
# test texts only the OIT Design test queue.
PARKING_QUEUE_ID = "1420646040"  # ext 46031, Parking Services
TEST_PARKING_QUEUE_ID = "560994041"  # ext 98765, OIT Design SMS Custom Rule Testing Queue

# "Event - Football", "event: Football", "Event – Home Football" -> the name.
# A rule can also be one part of an event: "Event - Football - Night"
# (name "Football", part "Night"). All parts of an event switch together.
EVENT_RULE_NAME = re.compile(r"^\s*event\s*[-–—:]\s*(\S.*?)\s*$", re.IGNORECASE)
EVENT_PART = re.compile(r"^(\S.*?)\s+[-–—]\s+(\S.*?)$")

ALL_OFF = {"EVENT OFF", "EVENTS OFF", "ALL OFF", "OFF"}
LIST = {"EVENTS", "EVENT LIST", "LIST", "LIST EVENTS"}

FAILED = "Sorry, that didn't work and nothing may have changed. Text STATUS to check, or contact OIT Telecom."


def event_parts(rule_name: str | None) -> tuple[str, str | None] | None:
    """
    'Event - Football' -> ('Football', None);
    'Event - Football - Night' -> ('Football', 'Night');
    any other rule name -> None.
    """

    match = EVENT_RULE_NAME.match(rule_name or "")
    if not match:
        return None
    rest = match.group(1)
    part = EVENT_PART.match(rest)
    return (part.group(1), part.group(2)) if part else (rest, None)


def event_name(rule_name: str | None) -> str | None:
    """'Event - Football' or 'Event - Football - Night' -> 'Football'; any other rule name -> None."""

    parts = event_parts(rule_name)
    return parts[0] if parts else None


def _key(text: str) -> str:
    return " ".join(text.upper().split())


def parse_command(message: str) -> tuple[str, str | None]:
    """
    'football on' -> ('ON', 'FOOTBALL'); 'event off' -> ('ALL_OFF', None);
    'status' -> ('STATUS', None); 'events' -> ('LIST', None);
    anything else -> ('HELP', None).
    """

    text = _key(message or "")
    words = text.split()

    if text == "STATUS":
        return ("STATUS", None)

    if text in LIST:
        return ("LIST", None)

    if text in ALL_OFF:
        return ("ALL_OFF", None)

    if len(words) > 1 and words[-1] in ("ON", "OFF"):
        name = words[:-1]
        if len(name) > 1 and name[0] == "EVENT":  # "EVENT FOOTBALL ON"
            name = name[1:]
        return (words[-1], " ".join(name))

    return ("HELP", None)


def _digits(number: str) -> str:
    """Last 10 digits, so +1 (865) 555-0100 and 8655550100 match."""

    return re.sub(r"\D", "", number or "")[-10:]


def is_allowed_sender(sender: str) -> bool:
    allowed = {_digits(n) for n in get_settings().parking_event_senders}
    return bool(_digits(sender)) and _digits(sender) in allowed


def _names(events: dict) -> str:
    return ", ".join(name for name, _ in events.values()) or "none set up yet"


def _state(rules: list[dict]) -> str:
    """'ON' when every part is on, 'off' when none is, else 'partly on (Day ON, Night off)'."""

    enabled = [bool(rule.get("enabled")) for rule in rules]
    if all(enabled):
        return "ON"
    if not any(enabled):
        return "off"
    parts = ", ".join(
        f"{(event_parts(rule.get('name')) or ('', None))[1] or 'main'} {'ON' if rule.get('enabled') else 'off'}"
        for rule in rules
    )
    return f"partly on ({parts})"


def _help(events: dict) -> str:
    return (
        "Text <EVENT> ON or <EVENT> OFF, EVENT OFF, EVENTS, or STATUS. "
        f"Events: {_names(events)}."
    )


def _event_list(events: dict) -> str:
    """'Events: Football off, Home Concert ON. Text <EVENT> ON to turn one on.'"""

    if not events:
        return "No event messages are set up yet."
    states = ", ".join(f"{name} {_state(rules)}" for name, rules in events.values())
    return f"Events: {states}. Text <EVENT> ON to turn one on."


def _all_rules(rules: list[dict]) -> str:
    """
    Every custom rule on the queue, one per line, in RingCentral's order.
    An event's Day/Night rules show once, as the event:

        All custom rules:
        Football ON
        Home Concert off
        Lunch break ON (not switched by text)
    """

    if not rules:
        return "No custom rules on this queue yet."

    rows: list[tuple[str, list[dict]] | str] = []  # an event (name, its rules) or a finished line
    events: dict[str, tuple[str, list[dict]]] = {}
    for rule in rules:
        name = event_name(rule.get("name"))
        if not name:
            state = "ON" if rule.get("enabled") else "off"
            rows.append(f"{rule.get('name') or 'Unnamed rule'} {state} (not switched by text)")
        elif _key(name) in events:
            events[_key(name)][1].append(rule)
        else:
            events[_key(name)] = (name, [rule])
            rows.append(events[_key(name)])

    lines = [row if isinstance(row, str) else f"{row[0]} {_state(row[1])}" for row in rows]
    return "All custom rules:\n" + "\n".join(lines)


def switch_event(platform, queue_id: str, message: str) -> str:
    """Apply one texted command to the queue's event rules; return the reply."""

    rules = list_custom_rules(platform, queue_id)
    events: dict[str, tuple[str, list[dict]]] = {}  # key -> (display name, its rules)
    for rule in rules:
        name = event_name(rule.get("name"))
        if name:
            events.setdefault(_key(name), (name, []))[1].append(rule)

    action, target = parse_command(message)
    on = [(name, rule) for name, event_rules in events.values() for rule in event_rules if rule.get("enabled")]

    if action == "STATUS":
        if on:
            names = list(dict.fromkeys(name for name, _ in on))
            summary = f"Event message on: {', '.join(names)}."
        else:
            summary = "No event message is on."
        return f"{summary}\n{_all_rules(rules)}"

    if action == "LIST":
        return _event_list(events)

    if action == "HELP":
        return _help(events)

    if action == "ALL_OFF":
        for _, rule in on:
            set_rule_enabled(platform, queue_id, rule["id"], False)
        return "All event messages are off."

    if target not in events:
        return f"No event called {target}. {_help(events)}"

    name, event_rules = events[target]
    mine = {rule["id"] for rule in event_rules}

    if action == "OFF":
        for rule in event_rules:
            if rule.get("enabled"):
                set_rule_enabled(platform, queue_id, rule["id"], False)
        return f"{name} message is off."

    # ON: switch the others off first, so a failure part-way through never
    # leaves two events' messages playing.
    for _, other in on:
        if other["id"] not in mine:
            set_rule_enabled(platform, queue_id, other["id"], False)

    for rule in event_rules:
        if not rule.get("enabled"):
            set_rule_enabled(platform, queue_id, rule["id"], True)

    return f"{name} message is on. Callers hear it until you text {target} OFF."


def handle_event_sms(queue_id: str, message: str, sender: str) -> dict:
    """
    Check the sender, apply the command, text back the result.

    Returns {"status": "ignored"} for numbers not in PARKING_EVENT_SENDERS
    (no reply is sent to them), otherwise {"status": "success"|"failed",
    "message": <the reply>}.
    """

    if not is_allowed_sender(sender):
        logger.warning("Parking event text from %s ignored: not an approved number", sender)
        return {"status": "ignored"}

    platform = get_platform()

    try:
        reply = switch_event(platform, queue_id, message)
        status = "success"
    except RingCentralError as exc:
        logger.error("Parking event command %r on queue %s failed: %s", message, queue_id, exc)
        reply = FAILED
        status = "failed"

    logger.info("Parking event %r from %s on queue %s: %s", message, sender, queue_id, reply)

    send_reply(platform, sender, reply)

    return {"status": status, "message": reply}
