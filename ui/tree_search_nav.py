"""Keyboard navigation from a search box into the list it filters.

While typing in the sidebar's table search, ↑/↓ move the highlight through
the visible (non-filtered) rows of the tree and Enter opens the highlighted
row — focus stays in the search box so the user can keep refining the
filter. Escape clears the search.
"""
from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QAbstractItemView, QLineEdit, QTreeWidget


class TreeSearchNav(QObject):
    """Event filter installed on a QLineEdit; drives `tree`'s current item.

    `on_activate(item)` is called for Enter/Return on the highlighted row.
    Only top-level rows are navigated (the sidebar tree is a flat list).
    """

    def __init__(self, line_edit: QLineEdit, tree: QTreeWidget, on_activate):
        super().__init__(line_edit)
        self._edit = line_edit
        self._tree = tree
        self._on_activate = on_activate
        line_edit.installEventFilter(self)
        # New search text re-ranks the list, so restart navigation at the top.
        line_edit.textChanged.connect(lambda _t: tree.clearSelection())

    def _visible_items(self):
        root = self._tree.invisibleRootItem()
        return [root.child(i) for i in range(root.childCount())
                if not root.child(i).isHidden()]

    def _move(self, step: int) -> None:
        items = self._visible_items()
        if not items:
            return
        current = self._tree.currentItem()
        if current in items and current.isSelected():
            idx = max(0, min(len(items) - 1, items.index(current) + step))
        else:
            # Nothing highlighted yet (or it was filtered out): ↓ starts at
            # the top, ↑ at the bottom.
            idx = 0 if step > 0 else len(items) - 1
        item = items[idx]
        self._tree.setCurrentItem(item)
        item.setSelected(True)
        self._tree.scrollToItem(item, QAbstractItemView.EnsureVisible)

    def eventFilter(self, obj, event):
        if obj is not self._edit or event.type() != QEvent.KeyPress:
            return super().eventFilter(obj, event)
        if event.modifiers() & ~Qt.KeypadModifier:
            return super().eventFilter(obj, event)
        key = event.key()
        if key == Qt.Key_Down:
            self._move(1)
            return True
        if key == Qt.Key_Up:
            self._move(-1)
            return True
        if key in (Qt.Key_Return, Qt.Key_Enter):
            current = self._tree.currentItem()
            if current is not None and current in self._visible_items() and current.isSelected():
                self._on_activate(current)
                return True
            items = self._visible_items()
            if len(items) == 1:   # single match: Enter opens it directly
                self._on_activate(items[0])
                return True
            return super().eventFilter(obj, event)
        if key == Qt.Key_Escape and self._edit.text():
            self._edit.clear()
            return True
        return super().eventFilter(obj, event)
