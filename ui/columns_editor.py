"""Inline (TablePlus-style) editing for a table's Columns grid.

Owns a slim toolbar (Add / Drop / Preview SQL / Apply / Discard) and the
editing behaviour of an existing QTableWidget (Column, Type, Null, Key,
Default). Nothing is written here: Apply emits ``apply_requested`` and the
connection panel runs it through the normal write guard + confirmation.
"""
from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QBrush, QColor, QFont, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QMessageBox, QPushButton,
    QStyledItemDelegate, QTableWidget, QTableWidgetItem, QWidget,
)

from services.structure_diff import build_alter_sql

_ORIG = Qt.UserRole        # col-0 item: original metadata dict (None = new row)
_DELETED = Qt.UserRole + 1  # col-0 item: True when marked for drop
_SNAP = Qt.UserRole + 2    # every item: text as loaded, to detect edits

_C_NAME, _C_TYPE, _C_NULL, _C_KEY, _C_DEFAULT = range(5)
# Same palette as the Data grid (ui/editable_table.py): the exact cell that
# changed gets a stronger amber fill + amber text, the rest of its row a
# faint tint; new rows green, dropped rows red.
_PAL = {  # key: (dark, light) -> (cell/row bg, text)
    "cell": (("#4d3500", "#ffd60a"), ("#ffe58a", "#7a5c00")),
    "row":  (("#2a1e00", None), ("#fff9e6", None)),
    "new":  (("#0d2a0d", "#4ec9a0"), ("#e6ffed", "#1a6e3c")),
    "del":  (("#2a0d0d", "#f48771"), ("#ffe6e6", "#b00020")),
}


def _style(key, widget):
    dark = widget.palette().window().color().lightness() < 128
    bg, fg = _PAL[key][0 if dark else 1]
    return QBrush(QColor(bg)), (QBrush(QColor(fg)) if fg else None)


class _NullDelegate(QStyledItemDelegate):
    def createEditor(self, parent, option, index):
        box = QComboBox(parent)
        box.addItems(["YES", "NO"])
        return box

    def setEditorData(self, editor, index):
        editor.setCurrentText(str(index.data() or "YES").upper())

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentText())


class ColumnsEditor(QWidget):
    apply_requested = Signal(str, list)   # (sql, dropped_column_names)

    def __init__(self, table: QTableWidget, db_type: str, table_name: str, parent=None):
        super().__init__(parent)
        self.table, self.db_type, self.table_name = table, db_type, table_name
        self._loading = False
        self._editable = False

        table.setEditTriggers(
            QTableWidget.DoubleClicked | QTableWidget.EditKeyPressed | QTableWidget.AnyKeyPressed)
        table.setItemDelegateForColumn(_C_NULL, _NullDelegate(table))
        table.itemChanged.connect(self._on_item_changed)

        lay = QHBoxLayout(self)
        lay.setContentsMargins(6, 4, 6, 4)
        self.add_btn = QPushButton("+ Column")
        self.drop_btn = QPushButton("− Drop")
        self.preview_btn = QPushButton("Preview SQL")
        self.discard_btn = QPushButton("Discard")
        self.apply_btn = QPushButton("Apply Changes")
        self.apply_btn.setToolTip("Apply changes (Ctrl+S / Cmd+S)")
        self.status = QLabel("Double-click a cell to edit")
        for b in (self.add_btn, self.drop_btn):
            lay.addWidget(b)
        lay.addWidget(self.status, 1)
        for b in (self.preview_btn, self.discard_btn, self.apply_btn):
            lay.addWidget(b)
        self.add_btn.clicked.connect(self.add_column)
        self.drop_btn.clicked.connect(self.toggle_drop)
        self.preview_btn.clicked.connect(self.preview)
        self.discard_btn.clicked.connect(self.discard)
        self.apply_btn.clicked.connect(self.apply)
        # Ctrl+S (Cmd+S on macOS). The grid is a sibling of this widget, so
        # bind one shortcut to each; both fire only while focus is inside it.
        self._save_shortcuts = []
        for w in (self, self.table):
            sc = QShortcut(QKeySequence.StandardKey.Save, w)
            sc.setContext(Qt.WidgetWithChildrenShortcut)
            sc.activated.connect(self._save_shortcut)
            self._save_shortcuts.append(sc)
        self._refresh_buttons()

    # ── loading ──────────────────────────────────────────────────────────
    def load(self, cols):
        """(Re)populate from get_columns() output. Tuple-shaped rows (no
        metadata dict) make the grid read-only rather than guessing."""
        self._loading = True
        self.table.setRowCount(0)
        self._editable = all(isinstance(c, dict) for c in cols)
        for c in cols:
            if isinstance(c, dict):
                vals = [str(c.get("Field", "")), str(c.get("Type", "")), str(c.get("Null", "")),
                        str(c.get("Key", "")), str(c.get("Default", ""))]
            else:
                vals = [str(v) for v in list(c)[:5]]
            self._append_row(vals, c if isinstance(c, dict) else None)
        self._loading = False
        self._refresh_buttons()

    def _append_row(self, vals, orig):
        r = self.table.rowCount()
        self.table.insertRow(r)
        for ci, v in enumerate(vals):
            it = QTableWidgetItem(v)
            it.setData(_SNAP, v)
            if ci == _C_KEY or not self._editable:
                it.setFlags(it.flags() & ~Qt.ItemIsEditable)
            self.table.setItem(r, ci, it)
        self.table.item(r, _C_NAME).setData(_ORIG, orig)
        self.table.item(r, _C_NAME).setData(_DELETED, False)

    # ── editing ──────────────────────────────────────────────────────────
    def add_column(self):
        if not self._editable:
            return
        self._loading = True
        self._append_row(["", "varchar(255)", "YES", "", ""], None)
        r = self.table.rowCount() - 1
        for ci in range(5):
            self.table.item(r, ci).setData(_SNAP, None)  # new → always "changed"
        self._loading = False
        self._paint_row(r)
        self.table.setCurrentCell(r, _C_NAME)
        self.table.editItem(self.table.item(r, _C_NAME))
        self._refresh_buttons()

    def toggle_drop(self):
        r = self.table.currentRow()
        if r < 0 or not self._editable:
            return
        head = self.table.item(r, _C_NAME)
        if head.data(_ORIG) is None:            # new, unsaved row: just remove
            self.table.removeRow(r)
        else:
            head.setData(_DELETED, not head.data(_DELETED))
            self._paint_row(r)
        self._refresh_buttons()

    def _on_item_changed(self, item):
        if self._loading:
            return
        self._paint_row(item.row())
        self._refresh_buttons()

    def _paint_row(self, r):
        head = self.table.item(r, _C_NAME)
        if head is None:
            return
        deleted = bool(head.data(_DELETED))
        new = head.data(_ORIG) is None
        row_dirty = any(self.table.item(r, c) is not None
                        and self.table.item(r, c).data(_SNAP) != self.table.item(r, c).text()
                        for c in range(5))
        self._loading = True
        for ci in range(5):
            it = self.table.item(r, ci)
            if it is None:
                continue
            changed = it.data(_SNAP) != it.text()
            if deleted:
                key = "del"
            elif new:
                key = "new"
            elif changed:
                key = "cell"
            elif row_dirty:
                key = "row"
            else:
                key = None
            if key is None:
                it.setBackground(QBrush())
                it.setForeground(QBrush())
            else:
                bg, fg = _style(key, self.table)
                it.setBackground(bg)
                it.setForeground(fg if fg is not None else QBrush())
            f = it.font()
            f.setStrikeOut(deleted)
            it.setFont(f)
        self._loading = False

    def _rows(self):
        rows = []
        for r in range(self.table.rowCount()):
            g = lambda c: (self.table.item(r, c).text() if self.table.item(r, c) else "")  # noqa: E731
            head = self.table.item(r, _C_NAME)
            rows.append({"orig": head.data(_ORIG), "name": g(_C_NAME), "type": g(_C_TYPE),
                         "null": g(_C_NULL), "default": g(_C_DEFAULT),
                         "deleted": bool(head.data(_DELETED))})
        return rows

    def _dropped(self, rows):
        return [str(r["orig"].get("Field", "")) for r in rows if r["deleted"] and r["orig"]]

    def _build(self):
        try:
            return build_alter_sql(self.db_type, self.table_name, self._rows())
        except ValueError as ex:
            QMessageBox.warning(self, "Can't build ALTER", str(ex))
            return None

    def pending_count(self) -> int:
        n = 0
        for r in range(self.table.rowCount()):
            head = self.table.item(r, _C_NAME)
            if head is None:
                continue
            if head.data(_DELETED) or head.data(_ORIG) is None or any(
                    self.table.item(r, c).data(_SNAP) != self.table.item(r, c).text()
                    for c in range(5)):
                n += 1
        return n

    def _refresh_buttons(self):
        n = self.pending_count()
        for b in (self.add_btn, self.drop_btn):
            b.setEnabled(self._editable)
        for b in (self.preview_btn, self.discard_btn, self.apply_btn):
            b.setVisible(n > 0)   # only shown while there is something to apply
        if not self._editable:
            self.status.setText("Read-only (no column metadata)")
        else:
            self.status.setText(f"{n} pending change(s)" if n else "Double-click a cell to edit")

    # ── actions ──────────────────────────────────────────────────────────
    def preview(self):
        stmts = self._build()
        if stmts is None:
            return
        QMessageBox.information(self, "SQL Preview", "\n".join(stmts) or "-- No changes")

    def _save_shortcut(self):
        if not self._editable or self.pending_count() == 0:
            return
        self.table.setFocus()   # commits any open cell editor first
        self.apply()

    def apply(self):
        stmts = self._build()
        if stmts is None:
            return
        if not stmts:
            QMessageBox.information(self, "No Changes", "Nothing to apply.")
            return
        self.apply_requested.emit("\n".join(stmts), self._dropped(self._rows()))

    def discard(self):
        cols = [self.table.item(r, _C_NAME).data(_ORIG) for r in range(self.table.rowCount())
                if self.table.item(r, _C_NAME).data(_ORIG) is not None]
        self.load(cols)
