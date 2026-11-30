import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QTableWidget
from ui.columns_editor import ColumnsEditor

_app = QApplication.instance() or QApplication([])

COLS = [{"Field": "id", "Type": "bigint", "Null": "NO", "Key": "PRI", "Default": None, "Extra": "auto_increment"},
        {"Field": "n", "Type": "int unsigned", "Null": "YES", "Key": "", "Default": None, "Extra": ""}]


def make():
    t = QTableWidget(0, 5)
    e = ColumnsEditor(t, "mysql", "tbl")
    e.load(COLS)
    return t, e


def test_no_pending_then_edit_type():
    t, e = make()
    assert e.pending_count() == 0 and e.apply_btn.isHidden() and e.discard_btn.isHidden() and e.preview_btn.isHidden()
    t.item(1, 1).setText("bigint unsigned")
    assert e.pending_count() == 1 and not e.apply_btn.isHidden() and not e.discard_btn.isHidden()
    got = []
    e.apply_requested.connect(lambda sql, d: got.append((sql, d)))
    e.apply()
    assert got[-1] == ("ALTER TABLE `tbl` MODIFY COLUMN `n` bigint unsigned;", [])


def test_drop_toggle_and_discard():
    t, e = make()
    t.setCurrentCell(1, 0)
    e.toggle_drop()
    got = []
    e.apply_requested.connect(lambda sql, d: got.append((sql, d)))
    e.apply()
    assert got[-1] == ("ALTER TABLE `tbl` DROP COLUMN `n`;", ["n"])
    e.discard()
    assert e.pending_count() == 0 and t.rowCount() == 2


def test_add_column_row(monkeypatch):
    t, e = make()
    monkeypatch.setattr(t, "editItem", lambda *_: None)
    e.add_column()
    t.item(2, 0).setText("extra")
    got = []
    e.apply_requested.connect(lambda sql, d: got.append((sql, d)))
    e.apply()
    assert got[-1][0] == "ALTER TABLE `tbl` ADD COLUMN `extra` varchar(255);"


def test_save_shortcut_applies_only_when_pending():
    from PySide6.QtWidgets import QTableWidget
    from ui.columns_editor import ColumnsEditor
    t = QTableWidget()
    t.setColumnCount(5)
    ed = ColumnsEditor(t, "mysql", "t")
    ed.load([{"Field": "id", "Type": "int", "Null": "NO", "Key": "PRI", "Default": None, "Extra": ""}])
    got = []
    ed.apply_requested.connect(lambda sql, d: got.append(sql))
    ed._save_shortcut()
    assert got == []
    t.item(0, 0).setText("pk")
    ed._save_shortcut()
    assert len(got) == 1 and "CHANGE COLUMN" in got[0]
    assert len(ed._save_shortcuts) == 2
