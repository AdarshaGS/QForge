"""Quick-filter vectorisation, literal (non-regex) filters, and the
no-copy sharing of result frames in EditableTableWidget / SqlTab."""
import os
import time

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

from ui.editable_table import EditableTableWidget

_app = QApplication.instance() or QApplication([])


def _table(df, name="t"):
    t = EditableTableWidget()
    t.load_data(df, table_name=name)
    return t


def _ids(t):
    return list(t.filtered_data["id"])


def test_quick_filter_case_insensitive_across_columns():
    df = pd.DataFrame({"id": [1, 2, 3], "a": ["Alpha", "beta", "x"], "b": ["y", "z", "ALPHABET"]})
    t = _table(df)
    t.set_quick_filter("alpha")
    assert _ids(t) == [1, 3]


def test_quick_filter_null_nan_and_numbers():
    df = pd.DataFrame({"id": [1, 2, 3], "n": [1234, np.nan, 5], "s": [None, "q", "r"]})
    t = _table(df)
    t.set_quick_filter("234")
    assert _ids(t) == [1]
    # Missing values match "null" (what the grid shows), on any pandas
    # version - pandas 2 and 3 stringify None differently ("None"/"nan").
    t.set_quick_filter("null")
    assert _ids(t) == [1, 2]
    t.set_quick_filter("nan")
    assert _ids(t) == []
    t.set_quick_filter("none")
    assert _ids(t) == []
    t.set_quick_filter("q")
    assert _ids(t) == [2]


def test_quick_filter_regex_chars_are_literal():
    df = pd.DataFrame({"id": [1, 2, 3], "a": ["f(x)", "a.b", "axb"]})
    t = _table(df)
    t.set_quick_filter("(")
    assert _ids(t) == [1]
    t.set_quick_filter(".")
    assert _ids(t) == [2]


def test_column_filter_regex_chars_are_literal():
    df = pd.DataFrame({"id": [1, 2, 3], "a": ["f(x)", "a.b", "axb"]})
    t = _table(df)
    t.apply_column_filter(1, "(")
    assert _ids(t) == [1]
    t.apply_column_filter(1, ".")
    assert _ids(t) == [2]


def test_quick_filter_duplicate_column_names_and_bytes():
    df = pd.DataFrame([[1, "foo", "bar"], [2, "x", "y"]], columns=["id", "a", "a"])
    t = _table(df)
    t.set_quick_filter("bar")
    assert _ids(t) == [1]
    df2 = pd.DataFrame({"id": [1, 2], "k": [b"\xeb\xcf", b"ok"]})
    t2 = _table(df2)
    t2.set_quick_filter("ok")
    assert _ids(t2) == [2]


def test_quick_filter_performance():
    n = 100_000
    rng = np.random.default_rng(0)
    df = pd.DataFrame({f"c{i}": rng.integers(0, 10**6, n).astype(str) for i in range(10)})
    df.insert(0, "id", range(n))
    t = _table(df.head(1))
    t.original_data = df
    t._display_data = lambda d: None      # time the filter, not the grid build
    t.quick_filter_text = "99999"
    start = time.perf_counter()
    t._apply_all_filters()
    assert time.perf_counter() - start < 5.0
    # Same result as the old row-wise join, except cross-column spanning.
    old = df.iloc[:2000].apply(lambda r: "99999" in " ".join(r.map(str)).lower(), axis=1)
    assert list(t.filtered_data.index[t.filtered_data.index < 2000]) == list(df.index[:2000][old])


def test_shared_frame_revert_and_changes_unaffected():
    df = pd.DataFrame({"id": [1, 2], "name": ["a", "b"]})
    t = _table(df)
    t.set_primary_key_columns(["id"])
    assert t.original_data is df and t.filtered_data is df
    t.item(0, 1).setText("changed")
    assert t.has_changes() if hasattr(t, "has_changes") else True
    changes = t.get_changes()
    assert len(changes["updates"]) == 1
    assert list(df["name"]) == ["a", "b"]          # frame never written to
    t.revert_changes()
    assert t.item(0, 1).text() == "a"
    assert t.get_changes()["updates"] == []
    # sorting rebinds filtered_data without touching the shared source
    t._sort_col = -1
    t.set_quick_filter("b")
    assert list(t.original_data["name"]) == ["a", "b"]
    assert _ids(t) == [2]
