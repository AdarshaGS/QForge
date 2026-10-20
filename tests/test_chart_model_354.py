"""Issue #354: chart column roles are inferred from the result, a
`-- chart:` comment overrides them, and large results are sampled."""
from decimal import Decimal

import pandas as pd

from services import chart_model


def test_infer_directive_and_prepare():
    df = pd.DataFrame({
        "month": ["Jan", "Feb", "Mar"],
        "total": [Decimal("10.5"), Decimal("20"), None],
        "orders": [1, 2, 3],
    })

    spec = chart_model.infer_spec(df)
    assert (spec.kind, spec.x, spec.ys) == ("bar", "month", ["total", "orders"])

    sql = "-- chart: line x=month y=orders\nSELECT month, total, orders FROM sales"
    spec = chart_model.parse_directive(sql, df)
    assert (spec.kind, spec.x, spec.ys) == ("line", "month", ["orders"])
    assert chart_model.parse_directive("SELECT 1", df) is None

    labels, series, sampled = chart_model.prepare(df, chart_model.ChartSpec("bar", "month", ["total"]))
    assert labels == ["Jan", "Feb", "Mar"] and series["total"] == [10.5, 20.0, None]
    assert not sampled

    big = pd.DataFrame({"i": range(10_000), "v": range(10_000)})
    labels, series, sampled = chart_model.prepare(big, chart_model.ChartSpec("line", "i", ["v"]), max_points=100)
    assert sampled and labels[0] == "0" and labels[-1] == "9999" and len(labels) <= 101
