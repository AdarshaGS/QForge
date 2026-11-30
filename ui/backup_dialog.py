"""Backup Database (issue #353): runs pg_dump / mysqldump for one database
of the current connection and writes a file Restore Database can read.

The dump tool runs as a QProcess (cancellable, stderr shown live). An SSH
tunnel, when the profile uses one, is opened on a background thread on a
private DbService and closed when the dump ends. Passwords are handed over
via environment / a 0600 temp option file (services/backup.py), never on
the command line, in the log view, or in query history.
"""
import os
import threading
import time

from PySide6.QtCore import QObject, QProcess, QProcessEnvironment, QTimer, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from services import backup, preferences

_LOG_LIMIT = 200  # lines of tool output kept in the log view


class _TunnelOpener(QObject):
    ready = Signal(str, int)
    failed = Signal(str)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        from services.db_service import DbService
        self.service = DbService()
        self._config = config
        self._lock = threading.Lock()
        self._closed = False

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        try:
            host, port = self.service._setup_ssh_tunnel(
                self._config["ssh_tunnel"], self._config["host"], self._config["port"])
        except Exception as ex:
            self._emit(self.failed, str(ex))
            return
        with self._lock:
            closed = self._closed
        if closed:  # dialog closed while the tunnel was still opening
            self.close()
            return
        self._emit(self.ready, host, int(port))

    def close(self):
        with self._lock:
            self._closed = True
            tunnel, self.service.ssh_tunnel = self.service.ssh_tunnel, None
        if tunnel:
            try:
                tunnel.stop()
            except Exception:
                pass

    @staticmethod
    def _emit(signal, *args):
        try:
            signal.emit(*args)
        except RuntimeError:
            pass


def _path_row(edit: QLineEdit, on_browse) -> QWidget:
    w = QWidget()
    row = QHBoxLayout(w)
    row.setContentsMargins(0, 0, 0, 0)
    row.addWidget(edit, 1)
    btn = QPushButton("Browse…")
    btn.clicked.connect(on_browse)
    row.addWidget(btn)
    return w


class BackupDialog(QDialog):
    def __init__(self, config: dict, databases: list[str] | None = None, parent=None):
        super().__init__(parent)
        self._config = dict(config)
        self._db_type = config.get("type", "mysql")
        self._tool = backup.tool_name(self._db_type)
        self._process: QProcess | None = None
        self._tunnel: _TunnelOpener | None = None
        self._cleanup: list[str] = []
        self._out_path = ""
        self._started_at = 0.0
        self._cancelled = False
        self.setWindowTitle(f"Backup Database — {config.get('name', '')}")
        self.resize(640, 480)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.database = QComboBox()
        self.database.setEditable(True)
        names = list(databases or [])
        current = config.get("database") or ""
        if current and current not in names:
            names.insert(0, current)
        self.database.addItems(names)
        if current:
            self.database.setCurrentText(current)
        form.addRow("Database", self.database)

        self.format = QComboBox()
        for key, (label, _ext, _flag) in backup.formats(self._db_type).items():
            self.format.addItem(label, key)
        form.addRow("Format", self.format)

        self.output = QLineEdit()
        form.addRow("Save to", _path_row(self.output, self._browse_output))

        self.binary = QLineEdit(preferences.get(backup.preference_key(self._db_type), "") or "")
        detected = backup.find_binary(self._tool)
        self.binary.setPlaceholderText(detected or f"{self._tool} not found — set its path")
        form.addRow(self._tool, _path_row(self.binary, self._browse_binary))
        layout.addLayout(form)

        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(_LOG_LIMIT)
        self.log.setPlaceholderText(f"{self._tool} output appears here.")
        layout.addWidget(self.log, 1)

        bottom = QHBoxLayout()
        self.status_label = QLabel("")
        self.status_label.setStyleSheet("color: #8e8e93; font-size: 11px;")
        bottom.addWidget(self.status_label, 1)
        self.start_btn = QPushButton("Start Backup")
        self.start_btn.setDefault(True)
        self.start_btn.clicked.connect(self._start)
        bottom.addWidget(self.start_btn)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel)
        bottom.addWidget(self.cancel_btn)
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.close)
        bottom.addWidget(close_btn)
        layout.addLayout(bottom)

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._tick)

        self.database.currentTextChanged.connect(lambda _t: self._suggest_output())
        self.format.currentIndexChanged.connect(lambda _i: self._suggest_output())
        self._suggest_output()

    # ── form ─────────────────────────────────────────────────────
    def _suggest_output(self):
        folder = os.path.dirname(self.output.text()) or os.path.expanduser("~/Downloads")
        if not os.path.isdir(folder):
            folder = os.path.expanduser("~")
        name = backup.default_filename(self._config, self.database.currentText().strip(),
                                       self.format.currentData())
        self.output.setText(os.path.join(folder, name))

    def _browse_output(self):
        path, _ = QFileDialog.getSaveFileName(self, "Save Backup As", self.output.text())
        if path:
            self.output.setText(path)

    def _browse_binary(self):
        path, _ = QFileDialog.getOpenFileName(self, f"Locate {self._tool}", "/opt/homebrew/bin")
        if path:
            self.binary.setText(path)

    def _set_running(self, running: bool):
        self.start_btn.setEnabled(not running)
        self.cancel_btn.setEnabled(running)
        for w in (self.database, self.format, self.output, self.binary):
            w.setEnabled(not running)

    # ── run ──────────────────────────────────────────────────────
    def _start(self):
        override = self.binary.text().strip()
        binary = backup.find_binary(self._tool, override)
        if not binary:
            QMessageBox.warning(
                self, "Backup Database",
                f"Couldn't find {self._tool}" + (f" at {override}" if override else "") + ".\n\n"
                + ("Install it with: brew install libpq" if self._db_type != "mysql"
                   else "Install it with: brew install mysql-client")
                + "\nor set the path to the tool above.",
            )
            return
        preferences.set(backup.preference_key(self._db_type), override)
        self._binary = binary
        out = os.path.expanduser(self.output.text().strip())
        if not out:
            QMessageBox.warning(self, "Backup Database", "Choose where to save the backup.")
            return
        if os.path.exists(out) and QMessageBox.question(
                self, "Backup Database", f"{out} already exists. Replace it?") != QMessageBox.Yes:
            return
        if not self.database.currentText().strip():
            QMessageBox.warning(self, "Backup Database", "Pick a database to back up.")
            return
        self._out_path = out
        self._cancelled = False
        self.log.clear()
        self._set_running(True)
        ssh = self._config.get("ssh_tunnel") or {}
        if ssh.get("enabled"):
            self.status_label.setText("Opening SSH tunnel…")
            self._tunnel = _TunnelOpener(self._config, self)
            self._tunnel.ready.connect(lambda h, p: self._launch(h, p, tunneled=True))
            self._tunnel.failed.connect(self._fail)
            self._tunnel.start()
        else:
            self._launch(self._config.get("host", ""), int(self._config.get("port") or 0), tunneled=False)

    def _launch(self, host: str, port: int, tunneled: bool):
        if self._cancelled:
            self._finish()
            return
        try:
            argv, env, self._cleanup = backup.build_command(
                self._config, self._binary, self.database.currentText().strip(),
                self.format.currentData(), self._out_path, host, port, tunneled=tunneled)
        except Exception as ex:
            self._fail(str(ex))
            return
        self.log.appendPlainText("$ " + backup.redact(argv))
        penv = QProcessEnvironment.systemEnvironment()
        for k, v in env.items():
            penv.insert(k, v)
        self._process = QProcess(self)
        self._process.setProcessEnvironment(penv)
        self._process.setProcessChannelMode(QProcess.MergedChannels)
        self._process.readyReadStandardOutput.connect(self._read_output)
        self._process.finished.connect(self._on_finished)
        self._process.errorOccurred.connect(self._on_error)
        self._started_at = time.monotonic()
        self._timer.start()
        self._process.start(argv[0], argv[1:])

    def _read_output(self):
        if self._process:
            text = bytes(self._process.readAllStandardOutput()).decode(errors="replace")
            for line in text.splitlines():
                if line.strip():
                    self.log.appendPlainText(line)

    def _tick(self):
        elapsed = int(time.monotonic() - self._started_at)
        try:
            size = os.path.getsize(self._out_path)
        except OSError:
            size = 0
        self.status_label.setText(f"Running… {elapsed}s · {_human_size(size)} written")

    def _on_error(self, error):
        if error == QProcess.FailedToStart:
            self._fail(f"{self._tool} failed to start: {self._process.errorString()}")

    def _on_finished(self, code: int, status):
        self._read_output()
        elapsed = int(time.monotonic() - self._started_at)
        if self._cancelled:
            self.status_label.setText("Cancelled.")
            self._remove_partial()
        elif status == QProcess.NormalExit and code == 0:
            size = _human_size(os.path.getsize(self._out_path)) if os.path.exists(self._out_path) else "?"
            self.status_label.setText(f"✓ Backup finished in {elapsed}s · {size}")
            self.log.appendPlainText(f"Saved to {self._out_path}")
        else:
            self.status_label.setText(f"✗ {self._tool} exited with code {code} — see output above.")
        self._finish()

    def _fail(self, message: str):
        self.status_label.setText("✗ Backup failed.")
        self.log.appendPlainText(message)
        self._finish()

    def _remove_partial(self):
        try:
            if self._out_path and os.path.exists(self._out_path):
                os.remove(self._out_path)
        except OSError:
            pass

    def _cancel(self):
        self._cancelled = True
        if self._process and self._process.state() != QProcess.NotRunning:
            self._process.terminate()
            QTimer.singleShot(3000, self._kill_if_running)
        self.status_label.setText("Cancelling…")

    def _kill_if_running(self):
        if self._process and self._process.state() != QProcess.NotRunning:
            self._process.kill()

    def _finish(self):
        self._timer.stop()
        for path in self._cleanup:
            try:
                os.remove(path)
            except OSError:
                pass
        self._cleanup = []
        if self._tunnel:
            self._tunnel.close()
            self._tunnel = None
        self._process = None
        self._set_running(False)

    def closeEvent(self, event):
        running = self._process and self._process.state() != QProcess.NotRunning
        if running and QMessageBox.question(
                self, "Backup Database",
                "A backup is still running. Cancel it and close?") != QMessageBox.Yes:
            event.ignore()
            return
        self._cancelled = True
        if running:
            self._process.kill()
            self._process.waitForFinished(3000)
        self._finish()
        super().closeEvent(event)

    def reject(self):
        self.close()


def _human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"
