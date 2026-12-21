"""macOS editing shortcuts that QLineEdit doesn't provide natively.

On macOS Qt reports Cmd as ControlModifier, and QLineEdit has no binding for
Cmd+Backspace — it silently does nothing. Install this on a search box so
Cmd+Backspace clears the whole field.
"""
import sys

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QLineEdit


class MacLineEditKeys(QObject):
    """Event filter: Cmd+Backspace clears the whole field. Uses QLineEdit's
    own backspace() on a full selection so undo (Cmd+Z) still restores it.

    Also claims the key at ShortcutOverride time, so a window-wide
    Cmd+Backspace shortcut (e.g. the data grid's "delete selected rows")
    never fires while the user is typing in this box."""

    @staticmethod
    def _is_cmd_backspace(event) -> bool:
        return (event.key() == Qt.Key_Backspace
                and event.modifiers() == Qt.ControlModifier)

    def eventFilter(self, obj, event):
        if not isinstance(obj, QLineEdit):
            return super().eventFilter(obj, event)
        if event.type() == QEvent.ShortcutOverride and self._is_cmd_backspace(event):
            event.accept()   # deliver as a KeyPress here, not as a shortcut
            return True
        if event.type() == QEvent.KeyPress and self._is_cmd_backspace(event):
            if obj.text():
                obj.selectAll()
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
