"""Opening the filter panel must not leave a tall empty box with the filter
row floating mid-way: the panel stays at its rows' natural height and the
grid keeps the remaining space. Covers the table Data tab and the SQL
editor's result filter."""
import os

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from ui.sql_tab import SqlTab
from ui.table_view_widget import TableViewWidget

_app = QApplication.instance() or QApplication([])


class FakeDbService:
    db_type = "mysql"

    def execute_query(self, query):
        if "COUNT(*)" in query:
            return pd.DataFrame([{"total": 3}])
        return pd.DataFrame({"id": [1, 2, 3]})

    def get_columns(self, table_name):
        return [{"Field": "id"}]


def _assert_compact(panel):
    QTest.qWait(50)
    hint = panel.sizeHint().height()
    assert panel.height() <= hint + 2, (panel.height(), hint)


def test_table_view_filter_panel_stays_compact():
    w = TableViewWidget(FakeDbService(), "widgets")
    for _ in range(100):
        if not getattr(w, "_loading", False):
            break
        QTest.qWait(10)
    w.resize(1200, 1000)
    w.show()
    w.toggle_filter()
    _assert_compact(w.filter_container)
    assert w.data_table.height() > 400


def test_sql_tab_result_filter_panel_stays_compact():
    tab = SqlTab()
    tab.resize(1200, 1400)
    tab.show()
    tab.load_dataframe(pd.DataFrame({"id": range(5), "doc": ["{}"] * 5}))
    tab.toggle_filter()
    _assert_compact(tab.filter_container)
    _assert_compact(tab._status_row)
    assert tab._result_container.height() > 400
