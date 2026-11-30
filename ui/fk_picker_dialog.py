"""Foreign-key value picker (issue #356): choose a referenced row instead
of typing its key into an FK cell.

Runs every lookup on a background thread against its own dedicated
DbService — never the tab's connection, which may be mid-query — opened
once when the dialog opens and closed when it closes.
"""
import queue
import threading

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from services import fk_lookup
from utils.logger import get_logger

logger = get_logger()

_CLOSE = object()


def _cell_text(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, (bytes, bytearray)):
        return value.hex().upper()
    return str(value)


class FkPickerDialog(QDialog):
    _results_ready = Signal(int, list, list)   # (request id, column names, rows)
    _failed = Signal(str)

    def __init__(self, config: dict, ref_table: str, ref_column: str,
                 current_value: str = "", parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Pick {ref_table}.{ref_column}")
        self.resize(720, 460)
        self._config = dict(config)
        self._ref_table = ref_table
        self._ref_column = ref_column
        self._columns: list[str] = []
        self._key_index = 0
        self._request_id = 0
        self.selected_value: str | None = None

        layout = QVBoxLayout(self)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(f"Search {ref_column} and text columns…")
        self.search_input.setText(current_value)
        layout.addWidget(self.search_input)

        self.table = QTableWidget()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.doubleClicked.connect(lambda _idx: self._accept_current())
        layout.addWidget(self.table, 1)

        self.status_label = QLabel("Connecting…")
        self.status_label.setStyleSheet("color: #8e8e93; font-size: 11px;")
        layout.addWidget(self.status_label)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept_current)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

        self._results_ready.connect(self._show_results)
        self._failed.connect(self._show_error)

        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(250)
        self._debounce.timeout.connect(self._search)
        self.search_input.textChanged.connect(lambda _t: self._debounce.start())

        self._requests: queue.Queue = queue.Queue()
        self._worker = threading.Thread(target=self._run_worker, daemon=True)
        self._worker.start()
        self._search()

    # ── background worker ────────────────────────────────────────
    def _run_worker(self):
        from services.db_service import DbService
        db = DbService()
        search_cols: list[str] = []
        try:
            db.connect(self._config)
            search_cols = fk_lookup.text_columns(db.get_columns(self._ref_table), self._ref_column)
        except Exception as ex:
            self._failed.emit(f"Couldn't connect: {ex}")
            self._drain_until_close()
            return
        try:
            while True:
                req = self._requests.get()
                if req is _CLOSE:
                    break
                # Only the newest pending search matters.
                while not self._requests.empty():
                    nxt = self._requests.get()
                    if nxt is _CLOSE:
                        return
                    req = nxt
                req_id, term = req
                sql, params = fk_lookup.build_query(
                    db.db_type, self._ref_table, self._ref_column, search_cols, term,
                )
                try:
                    with db.connection.cursor() as cur:
                        cur.execute(sql, params)
                        cols = [d[0] for d in cur.description or []]
                        raw = cur.fetchall()
                    rows = [list(r.values()) if isinstance(r, dict) else list(r) for r in raw]
                    self._results_ready.emit(req_id, cols, rows)
                except Exception as ex:
                    logger.warning(f"FK picker lookup failed: {ex}")
                    self._failed.emit(f"Lookup failed: {ex}")
        finally:
            try:
                db.disconnect()
            except Exception:
                pass

    def _drain_until_close(self):
        while self._requests.get() is not _CLOSE:
            pass

    # ── UI side ──────────────────────────────────────────────────
    def _search(self):
        self._request_id += 1
        self.status_label.setText("Searching…")
        self._requests.put((self._request_id, self.search_input.text()))

    def _show_results(self, req_id: int, cols: list, rows: list):
        if req_id != self._request_id:
            return  # a newer search is on its way
        self._columns = cols
        self._key_index = cols.index(self._ref_column) if self._ref_column in cols else 0
        self.table.clear()
        self.table.setColumnCount(len(cols))
        self.table.setHorizontalHeaderLabels(cols)
        self.table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                item = QTableWidgetItem(_cell_text(value))
                if value is None:
                    item.setData(Qt.UserRole, None)
                self.table.setItem(r, c, item)
        self.table.resizeColumnsToContents()
        if rows:
            self.table.selectRow(0)
        limit_note = f" (first {fk_lookup.DEFAULT_LIMIT} — refine the search)" \
            if len(rows) >= fk_lookup.DEFAULT_LIMIT else ""
        self.status_label.setText(f"{len(rows)} row(s){limit_note}")

    def _show_error(self, message: str):
        self.status_label.setText(message)

    def _accept_current(self):
        row = self.table.currentRow()
        if row < 0:
            return
        item = self.table.item(row, self._key_index)
        if item is None:
            return
        self.selected_value = item.text()
        self.accept()

    def done(self, result):
        self._requests.put(_CLOSE)
        super().done(result)
