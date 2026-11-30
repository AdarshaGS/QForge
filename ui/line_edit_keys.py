"""macOS editing shortcuts that QLineEdit doesn't provide natively.

On macOS Qt reports Cmd as ControlModifier, and QLineEdit has no binding for
Cmd+Backspace (delete to start of line) — it silently does nothing. Install
this on a search box to get the standard Mac behaviour.
"""
import sys

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QLineEdit


class MacLineEditKeys(QObject):
    """Event filter: Cmd+Backspace deletes the selection, or everything
    before the cursor. Uses QLineEdit's own backspace() so undo still works."""

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.KeyPress
                and isinstance(obj, QLineEdit)
                and event.key() == Qt.Key_Backspace
                and event.modifiers() == Qt.ControlModifier):
            if not obj.hasSelectedText():
                pos = obj.cursorPosition()
                if pos == 0:
                    return True
                obj.setSelection(0, pos)
            obj.backspace()
            return True
        return super().eventFilter(obj, event)


def install_mac_line_edit_keys(line_edit: QLineEdit):
    """Attach the filter (macOS only — elsewhere Ctrl+Backspace already
    deletes a word natively, and we must not override that)."""
    if sys.platform != "darwin":
        return None
    f = MacLineEditKeys(line_edit)   # parented: lives as long as the edit
    line_edit.installEventFilter(f)
    return f
