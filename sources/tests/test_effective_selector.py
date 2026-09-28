"""_effective_selector must not let a logs-domain word act as a filter.

Regression for P0.1 (confirmed live): `inspect_infrastructure(sections=
"logs,status,problems", selector="syslog")` -- produced from a plain request
like "Check syslog on node2" -- passed "syslog" straight through as both the
status/problems substring filter and the `search_linux_log_anomalies` query.
Real Check_MK log services are named after the file they watch ("Log
/var/log/kern.log", "Log /var/log/messages"), so the domain word that
correctly identified *what the request was about* silently excluded the
active CRIT services it was actually asking for.
"""

from __future__ import annotations

from nerdush.agent.infrastructure_inspection_tool import _effective_selector


# Regression case: logs domain word is suppressed when logs is requested.
def test_logs_domain_word_is_suppressed_when_logs_is_requested() -> None:
    assert _effective_selector("syslog", ["logs", "status", "problems"]) == ""


# Regression case: multi token domain phrase is also suppressed.
def test_multi_token_domain_phrase_is_also_suppressed() -> None:
    # logs-anomalies reuses the same English loanwords ("syslog", "log",
    # "journal") across all five languages -- they are not translated, so
    # there is no separate single-word Russian anchor to test here. The
    # logs-lines rule does have a genuine translated compound anchor
    # ("журнал строка", "log line"); confirms the space-joined multi-token
    # keys built by log_domain_anchor_terms() match real vocabulary, not
    # just the single-word English case already covered above.
    assert _effective_selector("журнал строка", ["logs"]) == ""


# Regression case: logs domain word is case insensitive.
def test_logs_domain_word_is_case_insensitive() -> None:
    assert _effective_selector("SysLog", ["logs"]) == ""


# Regression case: same word is not suppressed without logs in scope.
def test_same_word_is_not_suppressed_without_logs_in_scope() -> None:
    # Outside a logs-domain request, the same word is far more likely a
    # deliberate filter than an accidental domain restatement.
    assert _effective_selector("log", ["status"]) == "log"


# Regression case: non domain word is never suppressed even with logs requested.
def test_non_domain_word_is_never_suppressed_even_with_logs_requested() -> None:
    # A real, specific filter -- the exact file name, not the domain word --
    # must keep working. This is the confirmed-safe case from a different
    # domain (raid) generalized to logs: literal content, not a topic label.
    assert _effective_selector("kern.log", ["logs", "status"]) == "kern.log"


# Regression case: unrelated domain word is never suppressed.
def test_unrelated_domain_word_is_never_suppressed() -> None:
    # raid is real, distinguishing content in Check_MK's own service names
    # ("RAID Status"); nothing here should touch it. Confirms the guard is
    # scoped to the logs vocabulary only, not every domain-anchor term.
    assert _effective_selector("raid", ["storage"]) == "raid"


# Regression case: empty selector is still a no op.
def test_empty_selector_is_still_a_no_op() -> None:
    assert _effective_selector("", ["logs", "status"]) == ""
