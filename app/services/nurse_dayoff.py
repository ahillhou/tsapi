"""
Student Health nurse "day off" via SMS.

A RingCentral workflow forwards a text like "DAYOFF" or "BACK" (optionally
followed by an extension number, for managers). We turn the nurse's
"Nurses Out of Office Custom Rule" on or off and text back the result.

A plain DAYOFF/BACK acts on the extension that owns the number the text
came from. (The workflow's own extension, sent as extensionId, is the
number everyone texts, ext 41100, so it says nothing about the sender.)
"""

import logging
import re

from app.clients.ringcentral.auth import get_platform
from app.clients.ringcentral.extensions import (
    get_extension,
    get_extension_by_number,
    get_extension_by_phone_number,
)
from app.clients.ringcentral.interaction_rules import (
    find_dayoff_rule,
    update_interaction_rule,
)
from app.clients.ringcentral.sms import send_reply
from app.core import audit

logger = logging.getLogger(__name__)

COMMANDS = ("DAYOFF", "BACK")

# Words that mean each command, so people can text it the way they'd say it:
# "Day off", "day-off", "I'm out today", "OOO", "Enable", "Back!", "I'm back",
# "Disable"... DAYOFF turns the out-of-office rule on, BACK turns it off.
# The first of these words in the text wins, so "Out today, back tomorrow"
# is DAYOFF and "Back from my day off" is BACK.
DAYOFF_WORDS = {"dayoff", "dayoffs", "out", "ooo", "sick", "pto", "vacation", "enable", "enabled"}
BACK_WORDS = {"back", "return", "returning", "returned", "disable", "disabled"}
# ON / OFF switch the rule itself: ON = rule on (DAYOFF), OFF = rule off
# (BACK). They're common words ("On PTO tomorrow", "Off sick"), so they
# count only when the text has no word above; then the first one wins.
# "Day off" is read as one word (dayoff), not as OFF.
FALLBACK_WORDS = {"on": "DAYOFF", "off": "BACK"}

# A token that is an extension number: "1234", "x1234", "ext1234", "#1234".
_EXTENSION = re.compile(r"^(?:ext|x|#)?(\d{3,8})$")


def parse_command(message: str) -> dict | None:
    """
    'dayoff 1234' -> {'command': 'DAYOFF', 'target_extension': '1234'}

    Case, punctuation and extra words don't matter ("Day off ext. 1234",
    "I'm back!"). A text with neither command gets its first word as the
    command, which handle() then rejects.
    """

    # "Day-off" / "day off" -> "dayoff"; "ext. 1234" -> "ext 1234".
    text = re.sub(r"\bdays?[\s\-_]*offs?\b", "dayoff", message.lower())
    words = re.findall(r"[a-z0-9#]+", text)

    if not words:
        return None

    command = None
    fallback = None
    target_extension = None

    for word in words:
        number = _EXTENSION.match(word)
        if number and target_extension is None:
            target_extension = number.group(1)
        elif command is None and word in DAYOFF_WORDS:
            command = "DAYOFF"
        elif command is None and word in BACK_WORDS:
            command = "BACK"
        elif fallback is None and word in FALLBACK_WORDS:
            fallback = FALLBACK_WORDS[word]

    command = command or fallback

    return {
        "command": command or words[0].upper(),
        "target_extension": target_extension,
    }




# One row per text in the "nurse-dayoff" audit log (app/core/audit.py),
# downloadable at /reports/audit/nurse-dayoff.
AUDIT_LOG = "nurse-dayoff"
AUDIT_COLUMNS = [
    "sender",  # phone number the text came from
    "message",  # the text as received
    "command",  # what it was read as: DAYOFF, BACK or the rejected word
    "typed_extension",  # extension number in the text (manager), if any
    "extension_number",  # extension acted on
    "extension_name",
    "rule_was_enabled",  # day-off rule before the change
    "rule_now_enabled",  # after (empty if nothing was changed)
    "outcome",  # see OUTCOMES
    "reply",  # text sent back
    "reply_sent",  # yes / no
    "error",  # what went wrong, for outcome "error"
    "workflow_extension_id",  # the workflow's extension (41100), never acted on
]
# enabled / disabled: the rule was switched; the rest changed nothing.
OUTCOMES = (
    "enabled",
    "disabled",
    "invalid_command",
    "phone_not_on_extension",
    "extension_not_found",
    "rule_not_found",
    "error",
)


class NurseDayOffService:

    def __init__(self, platform):
        self.platform = platform

    def handle(self, sender: str, message: str) -> str:
        """`sender` is the phone number the text came from. Returns the reply."""

        return self.run(sender, message)["reply"]

    def run(self, sender: str, message: str) -> dict:
        """Like handle(), but returns every detail for the audit log."""

        details: dict = {}

        def done(outcome: str, reply: str) -> dict:
            return {**details, "outcome": outcome, "reply": reply}

        parsed = parse_command(message)

        if not parsed:
            return done("invalid_command", "Invalid command.")

        command = parsed["command"]
        target_extension_number = parsed["target_extension"]
        details.update(command=command, typed_extension=target_extension_number)

        if command not in COMMANDS:
            return done("invalid_command", "Invalid command. Use DAYOFF or BACK.")

        if not target_extension_number:
            # Nurse texting about themselves: the extension that owns the
            # number they texted from.
            owner = get_extension_by_phone_number(self.platform, sender)

            if not owner:
                return done(
                    "phone_not_on_extension",
                    f"{command} needs your extension: this phone isn't on a RingCentral "
                    f"extension. Text {command} followed by your extension number.",
                )

            extension = get_extension(self.platform, owner["id"])
        else:
            # Manager texting about someone else's extension number
            extension = get_extension_by_number(self.platform, target_extension_number)

        if not extension:
            return done("extension_not_found", "Extension not found.")

        details.update(
            extension_number=extension.get("extensionNumber"),
            extension_name=extension.get("name"),
        )

        rule = find_dayoff_rule(self.platform, extension["id"])

        if not rule:
            return done("rule_not_found", f"Call rule not found for {extension['name']}.")

        enabled = command == "DAYOFF"
        details["rule_was_enabled"] = rule.get("enabled")

        update_interaction_rule(self.platform, extension["id"], rule["id"], enabled)
        details["rule_now_enabled"] = enabled

        return done(
            "enabled" if enabled else "disabled",
            f"Call rule {'enabled' if enabled else 'disabled'} for {extension['name']}.",
        )


def handle_sms_command(extension_id: str, command: str, sender: str) -> str:
    """
    Apply the command, text the result back to the sender, and add a row to
    the audit log (also when something fails).

    `extension_id` is the workflow's own extension (ext 41100); it is only
    logged, never acted on.
    """

    row = {"sender": sender, "message": command, "workflow_extension_id": extension_id}

    try:
        platform = get_platform()
        result = NurseDayOffService(platform).run(sender, command)
    except Exception as exc:
        row.update(outcome="error", reply_sent=False, error=f"{type(exc).__name__}: {exc}")
        audit.record(AUDIT_LOG, AUDIT_COLUMNS, row)
        raise

    logger.info("Day-off %r from %s (workflow ext %s): %s", command, sender, extension_id, result["reply"])

    sent = send_reply(platform, sender, result["reply"])

    audit.record(AUDIT_LOG, AUDIT_COLUMNS, {**row, **result, "reply_sent": sent})

    return result["reply"]
