"""Sidebar Tables / Queries / History tabs share the sidebar width equally
(so they resize with the splitter), and the last-used tab is remembered."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication

from services import preferences
from services.db_service import DbService
from services.query_history import QueryHistory
from services.saved_queries import SavedQueries
from ui.connection_panel import ConnectionPanel

_app = QApplication.instance() or QApplication([])


@pytest.fixture
def make_panel(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_FILE", str(tmp_path / "preferences.json"))
    monkeypatch.setattr(QueryHistory, "get_recent_queries", lambda self, limit=100: [])
    config = {"id": "t", "name": "t", "type": "sqlite", "database": ":memory:"}
    return lambda: ConnectionPanel(config, DbService(), QueryHistory(), SavedQueries(),
                                   already_connected=True)


def _btn_widths(panel):
    return [b.width() for b in (panel._schema_btn, panel._queries_btn, panel._history_btn)]


def test_tabs_stretch_with_sidebar_width(make_panel):
    panel = make_panel()
    toggle = panel._schema_btn.parentWidget()
    toggle.layout().setGeometry(QRect(0, 0, 300, 30))
    narrow = _btn_widths(panel)
    toggle.layout().setGeometry(QRect(0, 0, 600, 30))
    wide = _btn_widths(panel)
    assert sum(wide) > sum(narrow)
    assert max(wide) - min(wide) <= 2          # equal shares
    assert sum(wide) >= 600 - 4                # fill the whole row


def test_last_sidebar_tab_is_restored(make_panel):
    panel = make_panel()
    assert panel._sidebar_stack.currentIndex() == 0
    panel._switch_sidebar(2)
    assert preferences.get("sidebar.active_tab") == 2

    reopened = make_panel()
    assert reopened._sidebar_stack.currentIndex() == 2
    assert reopened._history_btn.isChecked()
    assert not reopened._schema_btn.isChecked()


def test_default_tab_is_tables(make_panel):
    panel = make_panel()
    assert panel._sidebar_stack.currentIndex() == 0
    assert panel._schema_btn.isChecked()


def test_sidebar_lists_have_no_horizontal_scrollbar(make_panel):
    from PySide6.QtCore import Qt
    panel = make_panel()
    for view in (panel.schema_tree, panel._queries_list, panel._history_list):
        assert view.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff


def test_history_rows_are_plain_single_line(make_panel, monkeypatch):
    entries = [{"query": "SELECT a,\n       b\nFROM t", "timestamp": "x", "rows": 1,
                "cost_score": 80, "cost_label": "High"}]
    monkeypatch.setattr(QueryHistory, "get_recent_queries", lambda self, limit=100: entries)
    panel = make_panel()
    panel._reload_history_list()
    item = panel._history_list.item(0)
    assert item.text() == "SELECT a, b FROM t"
    assert item.data(Qt.ForegroundRole) is None      # default text colour
    assert "Cost: 80 (High)" in item.toolTip()
