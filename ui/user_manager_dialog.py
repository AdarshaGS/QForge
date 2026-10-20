"""Users & Privileges (issue #358).

Lists users/roles and their privileges; creates, alters, and drops users
and grants/revokes privileges through generated SQL that is always shown
(password masked) and confirmed before it runs. Every statement also goes
through the panel's environment/read-only guard, and runs on the dialog's
own dedicated connection. Passwords are bound as driver parameters — never
logged, put in query history, or shown.
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from services import user_admin
from ui.dedicated_db_worker import DedicatedDbWorker
from ui.sql_confirm_dialog import confirm_sql


def _password_field() -> QLineEdit:
    edit = QLineEdit()
    edit.setEchoMode(QLineEdit.Password)
    return edit


class _NewUserDialog(QDialog):
    def __init__(self, db_type: str, parent=None):
        super().__init__(parent)
        self.db_type = db_type
        self.setWindowTitle("New User" if db_type == "mysql" else "New Role")
        form = QFormLayout(self)
        self.name = QLineEdit()
        form.addRow("Name", self.name)
        self.host = QLineEdit("%")
        if db_type == "mysql":
            self.host.setToolTip("% = any host; localhost = local connections only")
            form.addRow("Host", self.host)
        self.password = _password_field()
        self.confirm = _password_field()
        form.addRow("Password", self.password)
        form.addRow("Confirm", self.confirm)
        self.can_login = QCheckBox("Can log in")
        self.can_login.setChecked(True)
        self.create_db = QCheckBox("Can create databases")
        if db_type != "mysql":
            form.addRow("", self.can_login)
            form.addRow("", self.create_db)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._check)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _check(self):
        if not self.name.text().strip():
            QMessageBox.warning(self, "New User", "Enter a name.")
            return
        if self.password.text() != self.confirm.text():
            QMessageBox.warning(self, "New User", "The passwords don't match.")
            return
        self.accept()

    def statement(self) -> user_admin.Statement:
        return user_admin.create_user(
            self.db_type, self.name.text().strip(), self.password.text(),
            host=self.host.text().strip() or "%",
            can_login=self.can_login.isChecked(), create_db=self.create_db.isChecked(),
        )


class _PasswordDialog(QDialog):
    def __init__(self, label: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(f"Change Password — {label}")
        form = QFormLayout(self)
        self.password = _password_field()
        self.confirm = _password_field()
        form.addRow("New password", self.password)
        form.addRow("Confirm", self.confirm)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._check)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _check(self):
        if not self.password.text():
            QMessageBox.warning(self, "Change Password", "Enter a password.")
            return
        if self.password.text() != self.confirm.text():
            QMessageBox.warning(self, "Change Password", "The passwords don't match.")
            return
        self.accept()


class _GrantDialog(QDialog):
    def __init__(self, db_type: str, grantee: str, host: str, revoke: bool,
                 default_database: str, default_schema: str, parent=None):
        super().__init__(parent)
        self.db_type, self.grantee, self.host, self.revoke = db_type, grantee, host, revoke
        self.setWindowTitle(("Revoke from " if revoke else "Grant to ") + grantee)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.scope = QComboBox()
        labels = user_admin.MYSQL_SCOPE_LABELS if db_type == "mysql" else user_admin.PG_SCOPE_LABELS
        for key, text in labels.items():
            self.scope.addItem(text, key)
        form.addRow("On", self.scope)
        self.database = QLineEdit(default_database)
        self.schema = QLineEdit(default_schema or "public")
        self.table = QLineEdit()
        form.addRow("Database", self.database)
        if db_type != "mysql":
            form.addRow("Schema", self.schema)
        form.addRow("Table", self.table)
        layout.addLayout(form)
        self._priv_box = QWidget()
        self._priv_grid = QGridLayout(self._priv_box)
        self._checks: list[QCheckBox] = []
        layout.addWidget(QLabel("Privileges"))
        layout.addWidget(self._priv_box)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._check)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.scope.currentIndexChanged.connect(self._on_scope)
        self._on_scope()

    def _allowed(self) -> tuple:
        if self.db_type == "mysql":
            return user_admin.MYSQL_PRIVILEGES
        return user_admin.PG_SCOPE_PRIVILEGES[self.scope.currentData()]

    def _on_scope(self, *_):
        # Keep ticks that are still valid for the new scope.
        ticked = {c.text() for c in self._checks if c.isChecked()}
        for c in self._checks:
            c.setParent(None)
        self._checks = []
        for i, priv in enumerate(self._allowed()):
            c = QCheckBox(priv)
            c.setChecked(priv in ticked)
            self._priv_grid.addWidget(c, i // 3, i % 3)
            self._checks.append(c)
        scope = self.scope.currentData()
        self.table.setEnabled(scope == "table")
        self.database.setEnabled(scope in ("table", "database") if self.db_type == "mysql"
                                 else scope == "database")
        self.schema.setEnabled(scope in ("table", "all_tables", "schema"))

    def _check(self):
        try:
            self.statement()
        except ValueError as ex:
            QMessageBox.warning(self, self.windowTitle(), str(ex))
            return
        self.accept()

    def statement(self) -> user_admin.Statement:
        privs = [c.text() for c in self._checks if c.isChecked()]
        return user_admin.grant(
            self.db_type, privs, self.scope.currentData(), self.grantee, host=self.host,
            database=self.database.text().strip(), schema=self.schema.text().strip(),
            table=self.table.text().strip(), revoke=self.revoke,
        )


class UserManagerDialog(QDialog):
    def __init__(self, config: dict, guard_write, parent=None):
        super().__init__(parent)
        self._config = config
        self._db_type = config.get("type", "mysql")
        self._guard_write = guard_write
        self._users: list[dict] = []
        self._list_req = None
        self._priv_req = None
        self._exec_reqs: dict[int, str] = {}
        self.setWindowTitle(f"Users & Privileges — {config.get('name', '')}")
        self.resize(940, 560)

        layout = QVBoxLayout(self)
        if config.get("read_only"):
            ro = QLabel("🔒 This connection is Read-only — viewing only; changes are blocked.")
            ro.setStyleSheet("font-weight: 600;")
            layout.addWidget(ro)

        splitter = QSplitter(Qt.Horizontal)
        left = QWidget()
        left_l = QVBoxLayout(left)
        left_l.setContentsMargins(0, 0, 0, 0)
        self.filter_input = QLineEdit()
        self.filter_input.setPlaceholderText("Filter users…")
        self.filter_input.textChanged.connect(lambda _t: self._populate_users())
        left_l.addWidget(self.filter_input)
        self.user_list = QListWidget()
        self.user_list.currentItemChanged.connect(lambda *_: self._load_privileges())
        left_l.addWidget(self.user_list, 1)
        splitter.addWidget(left)

        right = QWidget()
        right_l = QVBoxLayout(right)
        right_l.setContentsMargins(0, 0, 0, 0)
        self.priv_title = QLabel("Select a user")
        self.priv_title.setStyleSheet("font-weight: 700;")
        right_l.addWidget(self.priv_title)
        self.priv_table = QTableWidget(0, 3)
        self.priv_table.setHorizontalHeaderLabels(("Scope", "Object", "Privileges"))
        self.priv_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.priv_table.verticalHeader().setVisible(False)
        self.priv_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        right_l.addWidget(self.priv_table, 1)
        splitter.addWidget(right)
        splitter.setSizes([260, 680])
        layout.addWidget(splitter, 1)

        buttons = QHBoxLayout()
        self.status_label = QLabel("Connecting…")
        self.status_label.setStyleSheet("color: #8e8e93; font-size: 11px;")
        self.status_label.setWordWrap(True)
        buttons.addWidget(self.status_label, 1)
        self.new_btn = QPushButton("New User…")
        self.pw_btn = QPushButton("Change Password…")
        self.grant_btn = QPushButton("Grant…")
        self.revoke_btn = QPushButton("Revoke…")
        self.drop_btn = QPushButton("Drop User…")
        refresh_btn = QPushButton("⟳")
        refresh_btn.setToolTip("Refresh")
        for b in (self.new_btn, self.pw_btn, self.grant_btn, self.revoke_btn, self.drop_btn, refresh_btn):
            buttons.addWidget(b)
        layout.addLayout(buttons)
        self.new_btn.clicked.connect(self._new_user)
        self.pw_btn.clicked.connect(self._change_password)
        self.grant_btn.clicked.connect(lambda: self._grant(revoke=False))
        self.revoke_btn.clicked.connect(lambda: self._grant(revoke=True))
        self.drop_btn.clicked.connect(self._drop_user)
        refresh_btn.clicked.connect(self.refresh)

        self._worker = DedicatedDbWorker(config, self)
        self._worker.done.connect(self._on_done)
        self._worker.failed.connect(self._on_failed)
        self._worker.connect_failed.connect(lambda m: self.status_label.setText(f"Couldn't connect: {m}"))
        self._update_buttons()
        self.refresh()

    # ── loading ──────────────────────────────────────────────────
    def refresh(self):
        self._list_req = self._worker.submit(user_admin.fetch_users)

    def _selected_user(self) -> dict | None:
        item = self.user_list.currentItem()
        return item.data(Qt.UserRole) if item else None

    def _populate_users(self):
        current = self._selected_user()
        term = self.filter_input.text().strip().lower()
        self.user_list.blockSignals(True)
        self.user_list.clear()
        for u in self._users:
            label = f"{u['name']}@{u['host']}" if self._db_type == "mysql" else u["name"]
            if term and term not in label.lower():
                continue
            item = QListWidgetItem(label + (f"  ({u['flags']})" if u["flags"] else ""))
            item.setData(Qt.UserRole, u)
            self.user_list.addItem(item)
            if current and u == current:
                self.user_list.setCurrentItem(item)
        self.user_list.blockSignals(False)
        self._update_buttons()
        self._load_privileges()

    def _load_privileges(self):
        self._update_buttons()
        u = self._selected_user()
        self.priv_table.setRowCount(0)
        if not u:
            self.priv_title.setText("Select a user")
            return
        self.priv_title.setText(f"Privileges — {u['name']}" + (f"@{u['host']}" if u["host"] else ""))
        self._priv_req = self._worker.submit(
            lambda db, n=u["name"], h=u["host"]: user_admin.fetch_privileges(db, n, h)
        )

    def _on_done(self, req_id: int, result):
        if req_id == self._list_req:
            self._users = result
            self.status_label.setText(f"{len(result)} user(s)")
            self._populate_users()
        elif req_id == self._priv_req:
            self.priv_table.setRowCount(len(result))
            for r, row in enumerate(result):
                for c, v in enumerate(row):
                    self.priv_table.setItem(r, c, QTableWidgetItem(v))
            self.priv_table.resizeColumnsToContents()
        elif req_id in self._exec_reqs:
            self.status_label.setText(f"✓ {self._exec_reqs.pop(req_id)}")
            self.refresh()

    def _on_failed(self, req_id: int, message: str):
        if req_id == self._list_req:
            self.status_label.setText(
                f"Couldn't list users: {message}\n"
                "Listing users needs read access to mysql.user (MySQL)."
            )
        elif req_id in self._exec_reqs:
            self._exec_reqs.pop(req_id, None)
            QMessageBox.warning(self, "Users & Privileges", message)
        else:
            self.status_label.setText(message)

    def _update_buttons(self):
        writable = not self._config.get("read_only")
        has_user = self._selected_user() is not None
        self.new_btn.setEnabled(writable)
        for b in (self.pw_btn, self.grant_btn, self.revoke_btn, self.drop_btn):
            b.setEnabled(writable and has_user)

    # ── changes ──────────────────────────────────────────────────
    def _run(self, stmt: user_admin.Statement, title: str, done_text: str):
        """Preview → confirm → environment/read-only guard → execute."""
        if not confirm_sql(self, title, stmt.preview):
            return
        if not self._guard_write(stmt.preview):
            return
        req = self._worker.submit(lambda db, s=stmt: user_admin.execute(db, s))
        self._exec_reqs[req] = done_text
        self.status_label.setText("Running…")

    def _new_user(self):
        dlg = _NewUserDialog(self._db_type, self)
        if dlg.exec():
            try:
                stmt = dlg.statement()
            except ValueError as ex:
                QMessageBox.warning(self, "New User", str(ex))
                return
            self._run(stmt, "Create User", f"Created {dlg.name.text().strip()}")

    def _change_password(self):
        u = self._selected_user()
        if not u:
            return
        dlg = _PasswordDialog(u["name"], self)
        if dlg.exec():
            stmt = user_admin.change_password(self._db_type, u["name"], dlg.password.text(), u["host"])
            self._run(stmt, "Change Password", f"Password changed for {u['name']}")

    def _drop_user(self):
        u = self._selected_user()
        if not u:
            return
        stmt = user_admin.drop_user(self._db_type, u["name"], u["host"])
        self._run(stmt, "Drop User", f"Dropped {u['name']}")

    def _grant(self, revoke: bool):
        u = self._selected_user()
        if not u:
            return
        dlg = _GrantDialog(self._db_type, u["name"], u["host"], revoke,
                           self._config.get("database", ""), self._config.get("schema", ""), self)
        if dlg.exec():
            stmt = dlg.statement()
            self._run(stmt, "Revoke" if revoke else "Grant",
                      ("Revoked from " if revoke else "Granted to ") + u["name"])

    def done(self, result):
        self._worker.stop()
        super().done(result)
