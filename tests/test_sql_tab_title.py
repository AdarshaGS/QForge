"""New query tabs are titled "SQL Query" (no numbers); sessions saved with
the old numbered "Tab N" default restore under the new title."""
import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication

from ui.connection_panel import ConnectionPanel

_app = QApplication.instance() or QApplication([])


def test_default_title_is_unnumbered():
    assert ConnectionPanel._DEFAULT_SQL_TAB_TITLE == "SQL Query"


@pytest.mark.parametrize("name", ["Tab 1", "Tab 12", "Tab 3 ⏳"])
def test_legacy_numbered_names_are_recognised(name):
    assert ConnectionPanel._LEGACY_DEFAULT_TAB_RE.match(name)


@pytest.mark.parametrize("name", ["Calculate Table Size", "Tab 10x", "My Tab 2", "SQL Query"])
def test_custom_names_are_kept(name):
    assert not ConnectionPanel._LEGACY_DEFAULT_TAB_RE.match(name)
