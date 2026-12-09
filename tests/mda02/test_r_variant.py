"""MDA-02-R: key numbers on the independent variant (reviewer-style data, formulas written out here).

The expected values are computed from the generated rows in this file, not read from planted truth or advisor output.
"""

from __future__ import annotations

import math
from collections import Counter
from datetime import date, timedelta

import pytest

from mini_data_agent.pro import analysis_def, diagnosis, quality
from mini_data_agent.pro.query import GovernedQuery
from tests.mda02.support import requires_pro
from tests.mda02.variant import build_variant

pytestmark = requires_pro


@pytest.fixture(scope="module")
def v(shared):
    return build_variant(shared / "variant-numbers")


RULES = {
    "schema": "mda.quality.1",
    "ruleset_id": "variant",
    "version": "1",
    "scope_id": "review-scope",
    "status": "confirmed",
    "rules": [
        {"rule_id": "nn", "type": "not_null", "asset": "main.checks", "column": "flag"},
        {"rule_id": "unique", "type": "unique", "asset": "main.checks", "columns": ["dup"]},
        {"rule_id": "range", "type": "range", "asset": "main.checks", "column": "x", "min": 0, "max": 9},
        {"rule_id": "cross", "type": "cross_field", "asset": "main.checks", "left": "x", "right": "y", "op": ">="},
        {"rule_id": "fk", "type": "referential", "asset": "main.checks", "column": "fk", "ref_asset": "main.customers", "ref_column": "customer_id"},
    ],
}


def test_quality_counts_on_the_variant_match_independent_arithmetic_across_a_pagination_boundary(v):
    session = v.session()
    report = quality.run_quality(session, quality.ruleset_from_document(session, RULES), persist=False)
    rows = v.checks
    expected = {
        "nn": sum(r[2] is None for r in rows),
        "unique": 1257,  # dup = i // 3: three rows share every value, so every row is in a failing group
        "range": sum(r[3] < 0 for r in rows),
        "cross": sum(r[3] < r[4] for r in rows),
        "fk": sum(r[5] not in (1, None) for r in rows),
    }
    actual = {r["rule_id"]: r["failed_rows"] for r in report["rules"]}
    assert actual == expected and report["status"] == "completed" and report["deadline"]["expired"] is False
    pulled = quality._pull(GovernedQuery(v.session()), "main.checks", ["id", "dup", "flag", "x", "y", "fk"], 1257)
    assert pulled["complete"] and len(pulled["rows"]) == 1257 and Counter(map(tuple, pulled["rows"])) == Counter(tuple(r[:6]) for r in rows)  # 1257 > 1000 rows per statement
    assert all("secret_col" not in str(r) for r in report["rules"])


def test_diagnosis_on_the_variant_matches_independent_arithmetic(v):
    document = {"schema": "mda.analysis.1", "analysis_id": "variant", "scope_id": "review-scope", "asset": "main.orders", "time_column": "order_date", "measure": {"agg": "sum", "column": "amount_cents"}, "volume": {"column": "units"}, "key_column": "order_id", "dimensions": ["region"]}
    session = v.session()
    definition = analysis_def.parse_analysis(document, quality.load_scope(session))
    report = diagnosis.run_diagnosis(session, definition, analysis_def.parse_window("2026-03-01:2026-03-14"), analysis_def.parse_window("2026-03-15:2026-03-28"), persist=False)
    daily = {str(date(2026, 3, 1) + timedelta(days=i)): sum(r[6] for r in v.orders if r[1] == str(date(2026, 3, 1) + timedelta(days=i))) for i in range(28)}
    ref, tgt = list(daily.values())[:14], list(daily.values())[14:]
    mean_a, mean_b = sum(ref) / 14, sum(tgt) / 14
    t = (mean_b - mean_a) / math.sqrt(sum((x - mean_a) ** 2 for x in ref) / 13 / 14 + sum((x - mean_b) ** 2 for x in tgt) / 13 / 14)
    formula_ref = sum(1000 + 10 * (i % 7) + 500 + 5 * (i % 7) for i in range(14))
    formula_tgt = sum(1000 + 10 * (i % 7) + 250 + 5 * (i % 7) for i in range(14, 28))
    assert (sum(ref), sum(tgt)) == (formula_ref, formula_tgt) and formula_tgt - formula_ref == -3500
    assert report["status"] == "completed"
    assert (report["facts"]["reference_total"], report["facts"]["target_total"], report["facts"]["change"]) == (sum(ref), sum(tgt), -3500)
    assert (report["decomposition"]["volume_effect"], report["decomposition"]["price_effect"], report["decomposition"]["identity_residual"]) == (0, -3500, 0)  # units are 10 + 5 on every day
    welch = report["statistics"]["window_comparison"]["welch_t"]
    assert (welch["statistic"] if isinstance(welch, dict) else welch) == pytest.approx(t, rel=1e-9)
    region = next(d for d in report["dimensions"] if d["dimension"] == "region")
    assert {c["member"]: c["change"] for c in region["contributions"]} == {"north": 0, "south": -3500}  # only south moved, by 14 days x (500 - 250)
    assert report["residual"]["identity_residual"] == 0 and report["residual"]["top_segment"] == {"dimension": "region", "member": "south"}
