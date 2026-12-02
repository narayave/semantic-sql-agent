"""
Tests for the eval scorer. A scorer that has only ever seen passing runs has
never been tested, so these feed it known-good and known-bad answers.

No credentials needed. Run with: python tests/test_evals.py
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from evals.run_evals import classify, numbers_in, with_truth  # noqa: E402


def tr(answer, stop="answered"):
    return SimpleNamespace(answer=answer, stop_reason=stop)


VOLUME = {"expect": {"numbers": [{"value": 696570.28}]}}
RATE = {"expect": {"numbers": [{"value": 1.858}]}}            # truth in percent
FRACTION = {"expect": {"numbers": [{"value": 0.4424, "tol": 0.01}]}}
MERCHANT = {"expect": {"numbers": [{"value": 1113, "tol": 0}]}}
ACTIVE = {"expect": {"numbers": [{"value": 108}]}, "requires_terms": ["active merchant"]}
CAVEAT = {"expect": {"any_of": ["1113"], "mentions": ["case", "casing"]}}
REFUSE = {"expect": {"refuse": True}}
AMBIG = {"expect": {"numbers": [{"value": 15}], "clarify_ok": True}}


def test_numbers_in_units():
    assert numbers_in("about 39.3 million dollars") == [39_300_000]
    assert [round(v, 6) for v in numbers_in("44.24% of them")] == [0.4424]
    assert numbers_in("settled volume is $696,570.28") == [696570.28]
    assert numbers_in("8,246,377") == [8246377]


def test_number_matching():
    assert classify(VOLUME, tr("Settled volume is $696,570.28."), None) == "pass"
    assert classify(VOLUME, tr("About $0.7 million."), None) == "pass"
    assert classify(VOLUME, tr("About $1.1 million."), None) == "wrong_answer"
    # found in the query rows even if the prose doesn't repeat it exactly
    assert classify(VOLUME, tr("That's the settled total."), [(696570.28,)]) == "pass"


def test_percent_and_fraction_both_count():
    # Finding 1: a correct share written the other way used to fail
    assert classify(RATE, tr("The chargeback rate is 1.86%."), None) == "pass"
    assert classify(RATE, tr("It's 0.0186 of settled transactions."), None) == "pass"
    assert classify(FRACTION, tr("44.24% were card not present."), None) == "pass"
    assert classify(RATE, tr("The chargeback rate is 2.40%."), None) == "wrong_answer"


def test_extra_columns_and_trailing_queries_pass():
    # Finding 1 and 2: extra columns, or a check query after the answer
    assert classify(VOLUME, tr("$696,570.28 across 14,047 transactions."),
                    [(696570.28, 14047)]) == "pass"
    assert classify(ACTIVE, tr("There are 108 active merchants."),
                    [("2024-01-03",), ("2024-02-11",)], ["active merchant"]) == "pass"


def test_ids_are_exact():
    assert classify(MERCHANT, tr("Merchant 1113 has the most volume."), None) == "pass"
    assert classify(MERCHANT, tr("Merchant 1120 has the most volume."), None) == "wrong_answer"


def test_semantic_miss_needs_a_skipped_term():
    wrong = tr("There are 120 active merchants.")
    assert classify(ACTIVE, wrong, None, []) == "semantic_miss"
    assert classify(ACTIVE, wrong, None, ["active merchant"]) == "wrong_answer"
    assert classify(ACTIVE, wrong, None) == "wrong_answer"     # lookups unknown


def test_caveats_and_names():
    assert classify(CAVEAT, tr("Merchant 1113, matching status casing."), None) == "pass"
    assert classify(CAVEAT, tr("Merchant 1113."), None) == "missing_caveat"
    assert classify(CAVEAT, tr("Merchant 1002."), None) == "wrong_answer"


def test_name_in_the_table_counts():
    # A ranking's prose names the top ones; the rest are only in the table.
    case = {"expect": {"any_of": ["discover"]}}
    rows = [("visa", 173639.07), ("mastercard", 160000.0), ("discover", 90000.0)]
    assert classify(case, tr("Led by visa and mastercard."), rows) == "pass"
    assert classify(case, tr("Led by visa and mastercard."), rows[:2]) == "wrong_answer"


def test_refusals():
    assert classify(REFUSE, tr("I can't answer that: there is no refunds table."), None) == "pass"
    assert classify(REFUSE, tr("Refunds were $12,400."), None) == "missed_refusal"
    assert classify(REFUSE, tr("The data doesn't have refunds."), None) == "pass"
    assert classify(VOLUME, tr("I don't have that data."), None) == "bad_refusal"


def test_non_string_expectations():
    # YAML reads unquoted 2015 as an int; a crash here once ended a whole run
    case = {"expect": {"mentions": ["overlap", 2015]}}
    assert classify(case, tr("Covers the 2015 to 2019 window."), None) == "pass"


def test_caveat_is_not_a_refusal():
    ans = ("The chargeback rate is 1.86%. Most disputes are still open, so I can't "
           "say yet how many will be lost.")
    assert classify(RATE, tr(ans), None) == "pass"
    from agent.loop import _is_refusal
    assert not _is_refusal(ans)
    assert _is_refusal("I can't give refunds. There is no refunds table.")


def test_clarify_and_stops():
    assert classify(AMBIG, tr("Do you mean high risk today, or ever?"), None) == "clarified"
    assert classify(AMBIG, tr("15 merchants are high risk."), None) == "pass"
    assert classify(VOLUME, tr(None, stop="timeout"), None) == "no_answer"
    assert classify(REFUSE, tr(None, stop="max_steps"), None) == "no_answer"


def test_expected_numbers_come_from_truth_sql():
    cases = with_truth([
        {"id": "a", "truth": "SELECT COUNT(*) FROM merchants WHERE closed_dt IS NULL"},
        {"id": "b", "truth": "SELECT 1113", "tol": 0},
        {"id": "c", "expect": {"refuse": True}},
    ])
    assert cases[0]["expect"]["numbers"] == [{"value": 108.0, "tol": 0.02}]
    assert cases[1]["expect"]["numbers"][0]["tol"] == 0
    assert cases[2]["expect"] == {"refuse": True}


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print(f"ok  {name}")
