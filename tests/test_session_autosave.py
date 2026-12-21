"""session.json follows the open tabs during the session, not only on a clean
quit: a tab closed now must not come back next launch even if the app never
reaches closeEvent (force quit, crash, killed)."""
import json
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

import main
from main import MainWindow

_app = QApplication.instance() or QApplication([])


class _Panel:
    def __init__(self, tabs):
        self.label = "conn"
        self.config = {"id": "c1", "password": "x"}
        self.tabs = tabs

    def get_session_tabs(self):
        return list(self.tabs)


class _Win:
    """Just the MainWindow pieces save_session()/autosave use."""
    _panels: list
    _session_data = MainWindow._session_data
    save_session = MainWindow.save_session
    _sanitized_session_config = staticmethod(MainWindow._sanitized_session_config)


@pytest.fixture
def session_file(tmp_path, monkeypatch):
    path = tmp_path / "session.json"
    monkeypatch.setattr(main, "_SESSION_FILE", str(path))
    return path


def _tab_names(path):
    return [t["name"] for t in json.loads(path.read_text())[0]["tabs"]]


def test_closed_tab_is_dropped_from_session_without_quitting(session_file):
    panel = _Panel([{"type": "table", "name": "a"}, {"type": "table", "name": "b"}])
    win = _Win()
    win._panels = [panel]
    win.save_session(only_if_changed=True)
    assert _tab_names(session_file) == ["a", "b"]

    panel.tabs.pop()                      # user closes tab "b"
    win.save_session(only_if_changed=True)
    assert _tab_names(session_file) == ["a"]


def test_unchanged_session_is_not_rewritten(session_file):
    win = _Win()
    win._panels = [_Panel([{"type": "table", "name": "a"}])]
    win.save_session(only_if_changed=True)
    session_file.write_text("sentinel")   # would be clobbered by a rewrite
    win.save_session(only_if_changed=True)
    assert session_file.read_text() == "sentinel"


def test_plain_save_session_always_writes(session_file):
    win = _Win()
    win._panels = [_Panel([{"type": "table", "name": "a"}])]
    win.save_session()
    session_file.write_text("sentinel")
    win.save_session()
    assert _tab_names(session_file) == ["a"]


def test_saved_session_has_no_password(session_file):
    win = _Win()
    win._panels = [_Panel([])]
    win.save_session()
    assert "password" not in json.loads(session_file.read_text())[0]["config"]
