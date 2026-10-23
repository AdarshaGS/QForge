"""Default "Tab N" query-tab titles stay sequential after closes/moves;
user-renamed tabs are left alone."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication, QTabWidget, QWidget

from ui.connection_panel import ConnectionPanel

_app = QApplication.instance() or QApplication([])


class _PanelStub:
    _DEFAULT_TAB_RE = ConnectionPanel._DEFAULT_TAB_RE

    def __init__(self, titles):
        self.tabs = QTabWidget()
        for t in titles:
            self.tabs.addTab(QWidget(), t)

    def renumber(self):
        ConnectionPanel._renumber_default_tabs(self)

    def titles(self):
        return [self.tabs.tabText(i) for i in range(self.tabs.count())]


def test_closing_first_tabs_shifts_numbers_down():
    p = _PanelStub([f"Tab {i}" for i in range(1, 6)])
    p.tabs.removeTab(0)
    p.tabs.removeTab(0)
    p.renumber()
    assert p.titles() == ["Tab 1", "Tab 2", "Tab 3"]


def test_custom_names_untouched_and_skipped_in_numbering():
    p = _PanelStub(["Calculate Table Size", "Tab 7", "Tab 8", "Tab 4", "Tab 5"])
    p.renumber()
    assert p.titles() == ["Calculate Table Size", "Tab 1", "Tab 2", "Tab 3", "Tab 4"]


def test_markers_preserved():
    p = _PanelStub(["Tab 3 ⏳", "* Tab 9", "Tab 10x"])
    p.renumber()
    assert p.titles() == ["Tab 1 ⏳", "* Tab 2", "Tab 10x"]
