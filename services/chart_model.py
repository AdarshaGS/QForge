"""Data side of the results chart (issue #354): which columns make a
sensible X axis / Y series, the optional `-- chart:` comment directive,
and turning a DataFrame into plain lists a chart view can draw.

Pure pandas — no Qt — so it's testable without a display.
"""
import re
from dataclasses import dataclass, field

import pandas as pd

KINDS = ("bar", "line", "area", "pie", "scatter")

# Charts get unreadable (and QtCharts slow) well before this; larger
# results are sampled evenly and the view says so.
MAX_POINTS = 2000

_DIRECTIVE = re.compile(r"--\s*chart\s*:\s*(?P<body>.+)$", re.IGNORECASE | re.MULTILINE)


@dataclass
class ChartSpec:
    kind: str = "bar"
    x: str | None = None
    ys: list[str] = field(default_factory=list)


def _is_numeric(series: pd.Series) -> bool:
    return pd.api.types.is_numeric_dtype(series) and not pd.api.types.is_bool_dtype(series)


def _is_null(value) -> bool:
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):  # array-valued cells (Postgres arrays)
        return False


def numeric_columns(df: pd.DataFrame) -> list[str]:
    out = []
    for col in df.columns:
        s = df[col]
        if _is_numeric(s):
            out.append(str(col))
            continue
        # Drivers often hand back DECIMAL/NUMERIC as Decimal objects (object
        # dtype) — still chartable if every non-null value converts.
        if s.dtype == object:
            non_null = s.dropna()
            if len(non_null) and pd.to_numeric(non_null, errors="coerce").notna().all():
                out.append(str(col))
    return out


def infer_spec(df: pd.DataFrame) -> ChartSpec:
    """Default chart for *df*: first non-numeric column (or the first
    column) as X, the remaining numeric columns as Y series."""
    cols = [str(c) for c in df.columns]
    numeric = numeric_columns(df)
    x = next((c for c in cols if c not in numeric), cols[0] if cols else None)
    ys = [c for c in numeric if c != x]
    if not ys and x in numeric:
        ys = [x]
    kind = "line" if x is not None and _looks_temporal(df[_col(df, x)]) else "bar"
    return ChartSpec(kind=kind, x=x, ys=ys)


def _col(df: pd.DataFrame, name: str):
    """Map a string column name back to the DataFrame's own label."""
    for c in df.columns:
        if str(c) == name:
            return c
    raise KeyError(name)


def _looks_temporal(series: pd.Series) -> bool:
    if pd.api.types.is_datetime64_any_dtype(series):
        return True
    sample = series.dropna().head(1)
    return bool(len(sample)) and hasattr(sample.iloc[0], "isoformat")


def parse_directive(sql: str, df: pd.DataFrame) -> ChartSpec | None:
    """Read `-- chart: bar x=month y=total,orders` from *sql*. Returns
    None when there's no directive; unknown kinds/columns are dropped
    rather than raising, falling back to inferred values."""
    m = _DIRECTIVE.search(sql or "")
    if not m:
        return None
    spec = infer_spec(df)
    names = {str(c).lower(): str(c) for c in df.columns}
    for token in m.group("body").split():
        if "=" not in token:
            if token.lower() in KINDS:
                spec.kind = token.lower()
            continue
        key, _, value = token.partition("=")
        key = key.lower()
        if key == "x" and value.lower() in names:
            spec.x = names[value.lower()]
        elif key == "y":
            ys = [names[v.lower()] for v in value.split(",") if v.lower() in names]
            if ys:
                spec.ys = ys
        elif key in ("type", "kind") and value.lower() in KINDS:
            spec.kind = value.lower()
    return spec


def directive_for(spec: ChartSpec) -> str:
    """The comment that reproduces *spec* — offered for copy-to-editor."""
    return f"-- chart: {spec.kind} x={spec.x} y={','.join(spec.ys)}"


def prepare(df: pd.DataFrame, spec: ChartSpec, max_points: int = MAX_POINTS):
    """Return (labels, {y: [float|None]}, sampled) for *spec*.

    labels are display strings for the X axis; Y values are floats, None
    for nulls/non-numeric cells. Rows beyond *max_points* are sampled at an
    even stride, keeping first and last row."""
    if spec.x is None or not spec.ys:
        return [], {}, False
    sampled = len(df) > max_points
    if sampled:
        step = len(df) / max_points
        idx = sorted({int(i * step) for i in range(max_points)} | {len(df) - 1})
        df = df.iloc[idx]
    labels = ["NULL" if _is_null(v) else str(v) for v in df[_col(df, spec.x)].tolist()]
    series = {}
    for y in spec.ys:
        values = pd.to_numeric(df[_col(df, y)], errors="coerce")
        series[y] = [None if pd.isna(v) else float(v) for v in values.tolist()]
    return labels, series, sampled
