"""A live account that halts itself must page somebody.

THE DEFECT THIS PINS
    `live/fade_live.py` logs a halt with `log.error(...)`, once. The critical
    alarm matches level = CRITICAL and the error-rate alarm needs 20 errors in
    five minutes, so a halt reached nobody: SKYAIUSD halted the account at
    2026-12-08 07:24 UTC and it was found hours later by reading logs.

WHAT IS ASSERTED
    The metric filter's patterns are the messages the code really logs (reword
    the log line and this fails, instead of the alarm going quiet), the repeated
    "still HALTED" line is not counted, and the alarm can speak and be cleared.
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
CLOUDWATCH = (ROOT / "infra/terraform/cloudwatch.tf").read_text()
FADE_LIVE = (ROOT / "live/fade_live.py").read_text()


def _block(kind: str, name: str) -> str:
    m = re.search(rf'resource "{kind}" "{name}" \{{.*?\n\}}\n', CLOUDWATCH, re.S)
    assert m, f"{kind}.{name} is missing from cloudwatch.tf"
    return m.group(0)


def _pattern() -> str:
    m = re.search(r'pattern\s*=\s*"(.*)"\n', _block("aws_cloudwatch_log_metric_filter", "halts"))
    assert m, "the halts metric filter has no pattern"
    return m.group(1).replace('\\"', '"')


def test_the_filter_matches_the_messages_set_state_logs_on_a_new_halt():
    pattern = _pattern()
    # the new-halt line is a template: "fade live account %s: %s" % (status, reason) with status == "HALTED"
    assert 'log.error("fade live account %s: %s", status, reason)' in FADE_LIVE, \
        "set_state no longer logs a status change as `fade live account <STATUS>: <reason>`: update the alarm filter too"
    assert '"HALTED"' in FADE_LIVE
    assert 'log.error("fade live account (STOPPED) also HALTED: %s", reason)' in FADE_LIVE
    for prefix in ("fade live account HALTED", "fade live account (STOPPED) also HALTED"):
        assert f'$.message = "{prefix}*"' in pattern, f"the halts filter does not match {prefix!r}"


def test_the_repeated_still_halted_line_is_not_counted():
    assert "still HALTED" in FADE_LIVE
    assert "still HALTED" not in _pattern(), "every pass of a halted account would page again"


def test_the_filter_is_json_and_defaults_to_zero():
    block = _block("aws_cloudwatch_log_metric_filter", "halts")
    assert _pattern().startswith("{") and _pattern().endswith("}")
    assert 'default_value = "0"' in block and 'name          = "AccountHalts"' in block


def test_the_alarm_pages_on_one_halt_and_notifies_recovery_too():
    block = _block("aws_cloudwatch_metric_alarm", "account_halted")
    assert 'metric_name         = "AccountHalts"' in block
    assert "threshold           = 0" in block and "GreaterThanThreshold" in block
    assert "evaluation_periods  = 1" in block
    assert 'treat_missing_data  = "notBreaching"' in block, "no halt logged is the healthy state"
    assert "alarm_actions       = local.alarm_actions" in block, "an alarm that notifies nobody is not monitoring"
    assert "ok_actions          = local.alarm_actions" in block, "the resume should be announced too"
