"""
RingCentral company call-handling rules (Admin Portal: Phone System >
Company > Sites > Company Call Handling > Custom rules). Read-only.

The list only has id/name/type/enabled; the numbers a rule answers
(`calledNumbers`) and what it does (`callHandlingAction`, `extension`,
`unconditionalForwarding`, `schedule`, `callers`...) come from reading each
rule, one request per rule. Those are paced and rate limits (CMN-301) are
waited out, so ~400 rules take several minutes.
"""

import logging
import time

from app.clients.ringcentral.errors import RingCentralError

logger = logging.getLogger(__name__)

RULES_PATH = "/restapi/v1.0/account/~/answering-rule"
EXTENSIONS_PATH = "/restapi/v1.0/account/~/extension"

RULE_PAUSE_SECONDS = 1.3
RATE_LIMIT_WAIT_SECONDS = 65
RATE_LIMIT_RETRIES = 3


def _get(platform, path, params=None, sleep=time.sleep) -> dict:
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        try:
            return platform.get(path, params).json_dict()
        except RingCentralError as exc:
            if exc.code != "CMN-301" or attempt == RATE_LIMIT_RETRIES:
                raise
            logger.warning("Company rules rate limited; waiting %ss", RATE_LIMIT_WAIT_SECONDS)
            sleep(RATE_LIMIT_WAIT_SECONDS)

    raise AssertionError("unreachable")


def list_company_rules(platform, sleep=time.sleep) -> list[dict]:
    """Company rules as listed: [{"id", "name", "type", "enabled"}, ...]."""

    rules: list[dict] = []
    page = 1

    while True:
        data = _get(platform, RULES_PATH, {"page": page, "perPage": 1000}, sleep)
        rules += data.get("records") or []

        if page >= (data.get("paging") or {}).get("totalPages", 1):
            return rules

        page += 1


def get_company_rule(platform, rule_id: str, sleep=time.sleep) -> dict:
    return _get(platform, f"{RULES_PATH}/{rule_id}", None, sleep)


def read_custom_rules(platform, sleep=time.sleep, progress=None) -> list[dict]:
    """
    Every company Custom rule in full. `progress(done, total)` is called
    after each rule. A rule that can't be read (other than rate limits)
    comes back as {"id", "name", "enabled", "error"} instead of failing
    the whole list.
    """

    custom = [r for r in list_company_rules(platform, sleep) if r.get("type") == "Custom"]
    rules = []

    for done, rule in enumerate(custom, start=1):
        try:
            rules.append(get_company_rule(platform, rule["id"], sleep))
        except RingCentralError as exc:
            logger.error("Could not read company rule %s: %s", rule.get("id"), exc)
            rules.append({**rule, "error": str(exc)})

        if progress:
            progress(done, len(custom))
        if done < len(custom):
            sleep(RULE_PAUSE_SECONDS)

    return rules


def list_all_extensions(platform, sleep=time.sleep) -> list[dict]:
    """Every extension of any type (users, queues, IVRs...), for naming rule targets."""

    extensions: list[dict] = []
    page = 1

    while True:
        data = _get(platform, EXTENSIONS_PATH, {"page": page, "perPage": 1000}, sleep)
        records = data.get("records") or []
        extensions += records

        total_pages = (data.get("paging") or {}).get("totalPages")
        if not records or (total_pages is not None and page >= total_pages):
            return extensions

        page += 1
