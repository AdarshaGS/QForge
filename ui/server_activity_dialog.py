"""Server Activity (issue #357): live sessions on the server, with Cancel
Query / Terminate Session.

Reads and kills go over the dialog's own dedicated connection. Every kill
is confirmed, blocked on Read-only profiles, and passes through the
panel's environment-aware guard (Staging/Production show the guard's own
confirmation on top).
"""
from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from services import server_activity
from ui.dedicated_db_worker import DedicatedDbWorker
from ui.sql_confirm_dialog import confirm_sql

_COLUMNS = ("ID", "User", "Database", "Client", "State", "Time", "Query")


class ServerActivityDialog(QDialog):
    def __init__(self, config: dict, guard_write, parent=None):
        """guard_write: ConnectionPanel._guard_write — the same
        environment/read-only confirmation every other write goes through."""
        super().__init__(parent)
        self._config = config
        self._guard_write = guard_write
        self._sessions: list[server_activity.Session] = []
        self._pending_list = None
        self.setWindowTitle(f"Server Activity — {config.get('name', '')}")
        self.resize(1000, 520)

        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Filter by user, database, state, or query…")
        self.filter_input.textChanged.connect(lambda _t: self._populate())
        top.addWidget(self.filter_input, 1)
        self.hide_idle = QCheckBox("Hide idle")
        self.hide_idle.setChecked(True)
        self.hide_idle.toggled.connect(lambda _c: self._populate())
        top.addWidget(self.hide_idle)
        self.auto_refresh = QCheckBox("Auto-refresh (3s)")
        self.auto_refresh.setChecked(True)
        self.auto_refresh.toggled.connect(self._on_auto_refresh)
        top.addWidget(self.auto_refresh)
        refresh_btn = QPushButton("⟳ Refresh")
        refresh_btn.clicked.connect(self.refresh)
        top.addWidget(refresh_btn)
        layout.addLayout(top)

        self.table = QTableWidget(0, len(_COLUMNS))
        self.table.setHorizontalHeaderLabels(_COLUMNS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(len(_COLUMNS) - 1, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._update_buttons)
        layout.addWidget(self.table, 1)

        bottom = QHBoxLayout()
        self.status_label = QLabel("Connecting…")
        self.status_label.setStyleSheet("color: #8e8e93; font-size: 11px;")
        self.status_label.setWordWrap(True)
        bottom.addWidget(self.status_label, 1)
        self.cancel_btn = QPushButton("Cancel Query")
        self.cancel_btn.clicked.connect(lambda: self._kill(terminate=False))
        bottom.addWidget(self.cancel_btn)
        self.terminate_btn = QPushButton("Terminate Session")
        self.terminate_btn.clicked.connect(lambda: self._kill(terminate=True))
        bottom.addWidget(self.terminate_btn)
        layout.addLayout(bottom)

        self._worker = DedicatedDbWorker(config, self)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.connect_failed.connect(self._on_connect_failed)

        self._timer = QTimer(self)
        self._timer.setInterval(3000)
        self._timer.timeout.connect(self.refresh)
        self._timer.start()
        self._update_buttons()
        self.refresh()

    # ── data ─────────────────────────────────────────────────────
    def refresh(self):
        if self._pending_list is not None:
            return  # previous fetch still running
        self._pending_list = self._worker.submit(server_activity.fetch)

    def _on_auto_refresh(self, on: bool):
        self._timer.start() if on else self._timer.stop()

    def _on_done(self, req_id: int, result):
        if req_id == self._pending_list:
            self._pending_list = None
            self._sessions = result
            self._populate()
        else:
            self.status_label.setText(
                "Signal sent — refreshing…" if result else
                "The server didn't confirm it (session already gone, or not permitted)."
            )
            self.refresh()

    def _on_failed(self, req_id: int, message: str):
        if req_id == self._pending_list:
            self._pending_list = None
            self.status_label.setText(
                f"Couldn't read sessions: {message}\n"
                "Seeing other users' sessions needs the PROCESS privilege (MySQL) "
                "or pg_read_all_stats / superuser (PostgreSQL)."
            )
        else:
            QMessageBox.warning(self, "Server Activity", message)

    def _on_connect_failed(self, message: str):
        self._timer.stop()
        self.status_label.setText(f"Couldn't connect: {message}")

    def _visible_sessions(self) -> list:
        term = self.filter_input.text().strip().lower()
        out = []
        for s in self._sessions:
            if self.hide_idle.isChecked() and (s.state.startswith("idle") or s.state.startswith("Sleep")):
                continue
            if term and term not in " ".join((s.user, s.database, s.state, s.query, str(s.id))).lower():
                continue
            out.append(s)
        return out

    def _populate(self):
        selected = self._selected()
        selected_id = selected.id if selected else None
        visible = self._visible_sessions()
        self.table.setRowCount(len(visible))
        for r, s in enumerate(visible):
            values = (str(s.id) + (" (this window)" if s.is_self else ""), s.user, s.database,
                      s.client, s.state, server_activity.format_duration(s.seconds),
                      " ".join(s.query.split()))
            for c, v in enumerate(values):
                item = QTableWidgetItem(v)
                if c == len(values) - 1:
                    item.setToolTip(s.query[:2000])
                item.setData(Qt.UserRole, r)
                self.table.setItem(r, c, item)
            if s.id == selected_id:
                self.table.selectRow(r)
        self._visible = visible
        self.status_label.setText(
            f"{len(visible)} shown of {len(self._sessions)} session(s). "
            "Other users' queries appear only with sufficient privileges."
        )
        self._update_buttons()

    def _selected(self):
        rows = self.table.selectionModel().selectedRows() if self.table.selectionModel() else []
        if not rows or not hasattr(self, "_visible"):
            return None
        r = rows[0].row()
        return self._visible[r] if 0 <= r < len(self._visible) else None

    def _update_buttons(self):
        s = self._selected()
        enabled = s is not None and not s.is_self and not self._config.get("read_only")
        self.cancel_btn.setEnabled(enabled)
        self.terminate_btn.setEnabled(enabled)
        if self._config.get("read_only"):
            tip = "Blocked: this connection is Read-only"
            self.cancel_btn.setToolTip(tip)
            self.terminate_btn.setToolTip(tip)

    # ── kill ─────────────────────────────────────────────────────
    def _kill(self, terminate: bool):
        s = self._selected()
        if s is None or s.is_self or self._config.get("read_only"):
            return
        db_type = self._config.get("type", "mysql")
        sql = server_activity.cancel_sql(db_type, s.id, terminate)
        what = "terminate session" if terminate else "cancel the running query of session"
        extra = (f"This will {what} {s.id} (user {s.user or '?'}, database {s.database or '?'}).\n"
                 f"Current query: {' '.join(s.query.split())[:300] or '(none)'}")
        if not confirm_sql(self, "Terminate Session" if terminate else "Cancel Query", sql, extra):
            return
        reason = "Terminates another database session" if terminate else "Cancels another session's query"
        if not self._guard_write(sql, extra_reason=reason):
            return
        self._worker.submit(lambda db, sid=s.id, t=terminate: server_activity.run_cancel(db, sid, t))

    def done(self, result):
        self._timer.stop()
        self._worker.stop()
        super().done(result)
