"""↑/↓ in the sidebar table search move through the visible tables;
Enter opens the highlighted one; Escape clears the search."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit, QTreeWidget, QTreeWidgetItem

from ui.tree_search_nav import TreeSearchNav

_app = QApplication.instance() or QApplication([])


def _setup(names=("alpha", "beta", "gamma", "delta")):
    edit = QLineEdit()
    tree = QTreeWidget()
    items = [QTreeWidgetItem([n]) for n in names]
    tree.addTopLevelItems(items)
    opened = []
    nav = TreeSearchNav(edit, tree, lambda it: opened.append(it.text(0)))
    return edit, tree, items, opened, nav


def test_down_starts_at_first_and_moves():
    edit, tree, items, _, _nav = _setup()
    QTest.keyClick(edit, Qt.Key_Down)
    assert tree.currentItem() is items[0]
    QTest.keyClick(edit, Qt.Key_Down)
    assert tree.currentItem() is items[1]
    QTest.keyClick(edit, Qt.Key_Up)
    assert tree.currentItem() is items[0]
    QTest.keyClick(edit, Qt.Key_Up)   # clamps at top
    assert tree.currentItem() is items[0]


def test_hidden_items_are_skipped():
    edit, tree, items, _, _nav = _setup()
    items[1].setHidden(True)
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClick(edit, Qt.Key_Down)
    assert tree.currentItem() is items[2]


def test_up_with_nothing_selected_starts_at_bottom():
    edit, tree, items, _, _nav = _setup()
    QTest.keyClick(edit, Qt.Key_Up)
    assert tree.currentItem() is items[-1]


def test_enter_opens_highlighted_item():
    edit, tree, items, opened, _nav = _setup()
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClick(edit, Qt.Key_Return)
    assert opened == ["beta"]


def test_enter_with_single_match_opens_it():
    edit, tree, items, opened, _nav = _setup()
    for it in items[1:]:
        it.setHidden(True)
    QTest.keyClick(edit, Qt.Key_Return)
    assert opened == ["alpha"]


def test_enter_with_no_highlight_and_many_matches_does_nothing():
    edit, tree, items, opened, _nav = _setup()
    QTest.keyClick(edit, Qt.Key_Return)
    assert opened == []


def test_typing_resets_navigation_to_top():
    edit, tree, items, _, _nav = _setup()
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClick(edit, Qt.Key_Down)
    QTest.keyClicks(edit, "a")
    QTest.keyClick(edit, Qt.Key_Down)
    assert tree.currentItem() is items[0]


def test_escape_clears_search():
    edit, tree, items, _, _nav = _setup()
    edit.setText("abc")
    QTest.keyClick(edit, Qt.Key_Escape)
    assert edit.text() == ""
