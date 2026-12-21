"""Cmd+Enter on a cell in the SQL editor's result grid must open the cell
popup (as it does in the table Data tab) instead of being swallowed by the
SQL tab's window-level Ctrl/Cmd+Return "Run" shortcut. With focus in the
editor, Cmd+Enter must still run the query."""
import os

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from ui.editable_table import EditableTableWidget
from ui.sql_tab import SqlTab

_app = QApplication.instance() or QApplication([])


def _tab(monkeypatch):
    opened, ran = [], []
    monkeypatch.setattr(EditableTableWidget, "_open_cell_detail",
                        lambda self, item: opened.append(item.text()))
    tab = SqlTab()
    tab.run_shortcut.activated.disconnect()
    tab.run_shortcut.activated.connect(lambda: ran.append(True))
    tab.resize(1000, 800)
    tab.show()
    tab.activateWindow()
    tab.load_dataframe(pd.DataFrame({"id": [1], "doc": ['{"a":1}']}))
    QTest.qWait(20)
    return tab, opened, ran


def test_cmd_enter_on_result_cell_opens_popup_not_run(monkeypatch):
    tab, opened, ran = _tab(monkeypatch)
    grid = tab.result_table
    grid.setFocus()
    grid.setCurrentCell(0, 1)
    QTest.keyClick(grid, Qt.Key_Return, Qt.ControlModifier)
    assert opened == ['{"a":1}']
    assert ran == []


def test_cmd_enter_in_editor_still_runs(monkeypatch):
    tab, opened, ran = _tab(monkeypatch)
    tab.editor.setFocus()
    QTest.keyClick(tab.editor, Qt.Key_Return, Qt.ControlModifier)
    assert ran == [True]
    assert opened == []
