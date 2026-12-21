"""Cmd+Backspace (Qt ControlModifier on macOS) in a search box clears the
whole field, and a window-wide Cmd+Backspace shortcut (the data grid's
"delete selected rows") must not fire while typing there."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QVBoxLayout, QWidget

from ui.line_edit_keys import MacLineEditKeys

_app = QApplication.instance() or QApplication([])


def _edit(text="portfolio", cursor=None):
    edit = QLineEdit(text)
    edit.installEventFilter(MacLineEditKeys(edit))
    if cursor is not None:
        edit.setCursorPosition(cursor)
    return edit


def test_cmd_backspace_clears_whole_value():
    edit = _edit("portfolio")
    QTest.keyClick(edit, Qt.Key_Backspace, Qt.ControlModifier)
    assert edit.text() == ""


def test_cmd_backspace_clears_even_with_cursor_mid_text():
    edit = _edit("portfolio", cursor=4)
    QTest.keyClick(edit, Qt.Key_Backspace, Qt.ControlModifier)
    assert edit.text() == ""


def test_undo_restores_cleared_value():
    edit = _edit("portfolio")
    QTest.keyClick(edit, Qt.Key_Backspace, Qt.ControlModifier)
    edit.undo()
    assert edit.text() == "portfolio"


def test_plain_backspace_still_deletes_one_char():
    edit = _edit("portfolio")
    QTest.keyClick(edit, Qt.Key_Backspace)
    assert edit.text() == "portfoli"


def test_window_shortcut_does_not_fire_from_search_box():
    window = QWidget()
    layout = QVBoxLayout(window)
    edit = _edit("portfolio")
    layout.addWidget(edit)
    fired = []
    shortcut = QShortcut(QKeySequence("Ctrl+Backspace"), window)
    shortcut.activated.connect(lambda: fired.append(True))
    window.show()
    window.activateWindow()
    edit.setFocus()
    QApplication.processEvents()

    QTest.keyClick(edit, Qt.Key_Backspace, Qt.ControlModifier)

    assert fired == []
    assert edit.text() == ""
    window.close()
