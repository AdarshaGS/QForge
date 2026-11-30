"""Row detail sidebar for an EditableTableWidget (issue #355).

Shows the current row as a vertical list of fields, with JSON values
pretty-printed. Edits are written back into the grid cell itself, so they
go through the grid's normal tracked-change / undo / Commit flow — this
panel never talks to the database.
"""
import json

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ui.editable_table import _IS_NULL_ROLE

_LONG_TEXT = 80


def pretty_json(text: str) -> str | None:
    """Indented JSON for *text* if it's a JSON object/array, else None."""
    stripped = (text or "").strip()
    if not stripped or stripped[0] not in "[{":
        return None
    try:
        return json.dumps(json.loads(stripped), indent=2, ensure_ascii=False)
    except (ValueError, TypeError):
        return None


def value_to_write(original_text: str, edited_text: str) -> str | None:
    """What to write back into the grid cell after editing a field, or
    None if nothing changed. JSON that's semantically equal to the
    original (only re-indented by this panel) is not a change; changed
    JSON is written compactly so the cell stays one line."""
    if edited_text == original_text:
        return None
    if pretty_json(original_text) is not None:
        try:
            edited_obj = json.loads(edited_text)
        except ValueError:
            return edited_text  # invalid JSON: let the database reject it on commit
        if edited_obj == json.loads(original_text):
            return None
        return json.dumps(edited_obj, ensure_ascii=False)
    return edited_text


class _Field(QWidget):
    def __init__(self, panel: "RowDetailPanel", col: int, name: str):
        super().__init__()
        self._panel = panel
        self.col = col
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 6)
        lay.setSpacing(2)
        head = QHBoxLayout()
        self.name_label = QLabel(name)
        self.name_label.setStyleSheet("font-weight: 600; font-size: 11px;")
        head.addWidget(self.name_label, 1)
        self.null_btn = QPushButton("∅")
        self.null_btn.setToolTip("Set NULL")
        self.null_btn.setFixedSize(22, 18)
        self.null_btn.clicked.connect(lambda: self._panel._set_null(self.col))
        head.addWidget(self.null_btn)
        lay.addLayout(head)
        self.editor = QPlainTextEdit()
        self.editor.setTabChangesFocus(True)
        self.editor.installEventFilter(self)
        lay.addWidget(self.editor)

    def show_value(self, text: str, is_null: bool, read_only: bool):
        pretty = pretty_json(text)
        shown = pretty if pretty is not None else text
        self.editor.blockSignals(True)
        self.editor.setPlainText("" if is_null else shown)
        self.editor.blockSignals(False)
        self.editor.setPlaceholderText("NULL" if is_null else "")
        self.editor.setReadOnly(read_only)
        self.null_btn.setEnabled(not read_only and not is_null)
        lines = shown.count("\n") + 1 if not is_null else 1
        tall = pretty is not None or len(shown) > _LONG_TEXT or lines > 1
        h = self.editor.fontMetrics().lineSpacing()
        self.editor.setFixedHeight(min(240, h * max(lines, 4) + 12) if tall else h + 14)

    def eventFilter(self, obj, event):
        if obj is self.editor and event.type() == QEvent.FocusOut:
            self._panel._commit_field(self)
        return False

    def edited_text(self) -> str:
        return self.editor.toPlainText()


class RowDetailPanel(QFrame):
    """Sidebar bound to one EditableTableWidget."""

    def __init__(self, table, parent=None):
        super().__init__(parent)
        self.table = table
        self._row = -1
        self._fields: list[_Field] = []
        self._writing = False
        self.setMinimumWidth(220)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 4, 6, 4)
        head = QHBoxLayout()
        self.title = QLabel("Row details")
        self.title.setStyleSheet("font-weight: 700;")
        head.addWidget(self.title, 1)
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(22, 20)
        close_btn.setToolTip("Hide row details")
        close_btn.clicked.connect(lambda: self.table.set_row_details_visible(False))
        head.addWidget(close_btn)
        outer.addLayout(head)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._body = QWidget()
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(0, 0, 4, 0)
        self._body_layout.addStretch()
        self._scroll.setWidget(self._body)
        outer.addWidget(self._scroll, 1)

        hint = QLabel("Edits go to the grid — Commit Changes to save.")
        hint.setWordWrap(True)
        hint.setStyleSheet("color: #8e8e93; font-size: 10px;")
        outer.addWidget(hint)

        table.currentCellChanged.connect(lambda r, _c, _pr, _pc: self.show_row(r))
        table.itemChanged.connect(self._on_item_changed)

    # ── reading the grid ─────────────────────────────────────────
    def _read_only(self) -> bool:
        return self.table.editTriggers() == QAbstractItemView.NoEditTriggers

    def _rebuild_fields(self):
        for f in self._fields:
            f.setParent(None)
            f.deleteLater()
        self._fields = []
        hdr = self.table.horizontalHeader()
        cols = [hdr.logicalIndex(v) for v in range(self.table.columnCount())
                if hdr.logicalIndex(v) < self.table.real_column_count()]
        for c in cols:
            if self.table.isColumnHidden(c):
                continue
            field = _Field(self, c, self.table._real_header_text(c))
            self._body_layout.insertWidget(self._body_layout.count() - 1, field)
            self._fields.append(field)

    def show_row(self, row: int):
        if not self.isVisible():
            self._row = row
            return
        if row < 0 or row >= self.table.rowCount():
            self._row = -1
            self.title.setText("Row details")
            for f in self._fields:
                f.show_value("", True, True)
            return
        if len(self._fields) != len([c for c in range(self.table.real_column_count())
                                     if not self.table.isColumnHidden(c)]):
            self._rebuild_fields()
        self._row = row
        self.title.setText(f"Row {row + 1}")
        ro = self._read_only()
        for f in self._fields:
            item = self.table.item(row, f.col)
            text = item.text() if item else ""
            is_null = bool(item.data(_IS_NULL_ROLE)) if item else True
            f.show_value(text, is_null, ro)

    def refresh(self):
        self._rebuild_fields()
        self.show_row(self.table.currentRow())

    def _on_item_changed(self, item):
        if self._writing or not self.isVisible() or item.row() != self._row:
            return
        for f in self._fields:
            if f.col == item.column():
                f.show_value(item.text(), bool(item.data(_IS_NULL_ROLE)), self._read_only())

    # ── writing to the grid ──────────────────────────────────────
    def _commit_field(self, field: _Field):
        if self._row < 0 or self._read_only():
            return
        item = self.table.item(self._row, field.col)
        if item is None:
            return
        was_null = bool(item.data(_IS_NULL_ROLE))
        edited = field.edited_text()
        if was_null and edited == "":
            return
        new_text = value_to_write("" if was_null else item.text(), edited)
        if new_text is None:
            return
        self._writing = True
        try:
            item.setData(_IS_NULL_ROLE, False)
            item.setText(new_text)
        finally:
            self._writing = False
        field.show_value(item.text(), False, False)

    def _set_null(self, col: int):
        if self._row < 0 or self._read_only():
            return
        item = self.table.item(self._row, col)
        if item is None:
            return
        self.table.setCurrentCell(self._row, col)
        self.table.set_cell_null()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()


class _HideFollower(QObject):
    """Hide the panel while its table is hidden (no result to show) and
    bring it back when the table reappears, if the user had it open."""

    def __init__(self, table, panel):
        super().__init__(table)
        self._panel = panel
        table.installEventFilter(self)

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Hide:
            self._panel.setVisible(False)
        elif event.type() == QEvent.Show and obj._row_details_wanted:
            self._panel.setVisible(True)
        return False


def attach(table) -> QSplitter:
    """Wrap *table* in a horizontal splitter with a (hidden) RowDetailPanel
    and return the splitter, to be added to the layout in the table's place."""
    splitter = QSplitter(Qt.Horizontal)
    splitter.setChildrenCollapsible(False)
    splitter.addWidget(table)
    panel = RowDetailPanel(table)
    splitter.addWidget(panel)
    splitter.setStretchFactor(0, 1)
    splitter.setStretchFactor(1, 0)
    panel.hide()
    table._row_detail_panel = panel
    table._row_details_wanted = False
    _HideFollower(table, panel)
    return splitter
