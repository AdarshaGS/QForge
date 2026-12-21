"""Page-first/count-after loading, next-page prefetch and the always-100
default page size of TableViewWidget (offscreen Qt)."""
import os
import threading
import time

import pandas as pd
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

pytest.importorskip("PySide6")
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from services import preferences
from ui.table_view_widget import TableViewWidget, _PAGE_SIZE_PREF_KEY

_app = QApplication.instance() or QApplication([])

TOTAL = 250


class FakeDb:
    db_type = "mysql"

    def __init__(self, total=TOTAL, count_gate=None, count_fail=False):
        self.total = total
        self.count_gate = count_gate
        self.count_fail = count_fail
        self.log = []          # ("page", offset) / ("count", filter)
        self.count_started = threading.Event()

    def execute_query(self, query):
        if "COUNT(*)" in query:
            self.log.append(("count", query))
            self.count_started.set()
            if self.count_gate is not None:
                assert self.count_gate.wait(5)
            if self.count_fail:
                raise RuntimeError("boom")
            return pd.DataFrame([{"total": self.total}])
        limit = int(query.split("LIMIT")[1].split("OFFSET")[0])
        offset = int(query.split("OFFSET")[1])
        self.log.append(("page", offset))
        n = max(0, min(limit, self.total - offset))
        return pd.DataFrame({"id": range(offset, offset + n)})

    def get_columns(self, table_name):
        return [{"Field": "id"}]

    def pages(self):
        return [o for k, o in self.log if k == "page"]


def _wait(pred, timeout_ms=5000):
    elapsed = 0
    while not pred() and elapsed < timeout_ms:
        QTest.qWait(10)
        elapsed += 10
    assert pred()


def _settled(w):
    return not w._loading


def _widget(db, flt=""):
    w = TableViewWidget(db, "widgets")
    _wait(lambda: _settled(w))
    return w


def _filtered(db):
    """Widget already loaded, then filter applied via the internal path."""
    w = _widget(db)
    w.current_filter = "id > 0"
    w.reset_and_load_first_page()
    return w


@pytest.fixture(autouse=True)
def _dedicated(monkeypatch):
    """Without a config the widget falls back to the shared service (no
    background prefetch/count); hand it the fake as a "dedicated" connection."""
    monkeypatch.setattr(TableViewWidget, "_open_dedicated_db", lambda self: self.db_service)


@pytest.fixture(autouse=True)
def _prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(preferences, "_FILE", str(tmp_path / "preferences.json"))


def test_page_renders_before_count_runs_and_label_updates():
    gate = threading.Event()
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: w._count_status == "known")
    db.count_gate = gate
    db.log.clear(); db.count_started.clear()
    w.current_filter = "id > 0"
    w.reset_and_load_first_page()
    _wait(lambda: _settled(w) and w.limit_label.text().startswith("Showing"))
    assert db.count_started.wait(5)
    # Page applied while COUNT(*) is still blocked.
    assert db.log[0][0] == "page"
    assert "counting…" in w.limit_label.text()
    assert "1–100" in w.limit_label.text()
    assert w.next_btn.isEnabled()
    gate.set()
    _wait(lambda: "250" in w.limit_label.text())
    assert w.total_rows == TOTAL
    assert w.page_label.text() == "1/3"


def test_count_failure_shows_many_and_next_follows_full_page():
    db = FakeDb(count_fail=True)
    w = _filtered(db)
    _wait(lambda: _settled(w) and w._count_status == "unknown" and "many" in w.limit_label.text())
    assert "250" not in w.limit_label.text()
    assert w.next_btn.isEnabled()


def test_short_page_with_pending_count_disables_next():
    gate = threading.Event()
    db = FakeDb(total=40)
    w = _widget(db)
    _wait(lambda: w._count_status == "known")
    db.count_gate = gate
    w.current_filter = "id > 0"
    w.reset_and_load_first_page()
    _wait(lambda: "counting…" in w.limit_label.text())
    assert not w.next_btn.isEnabled()
    gate.set()
    _wait(lambda: w.total_rows == 40)


def test_stale_count_from_older_filter_is_ignored():
    gate = threading.Event()
    db = FakeDb(total=999)
    w = _widget(db)
    _wait(lambda: w._count_status == "known")
    db.count_gate = gate
    w.current_filter = "id > 0"
    w.reset_and_load_first_page()           # count #1 blocked, would say 999
    _wait(lambda: "counting…" in w.limit_label.text())
    gate_new = threading.Event()
    # New filter: bumps the count generation, old count must be dropped.
    db.total = 120
    w.current_filter = "id > 5"
    w.reset_and_load_first_page()
    gate.set()
    _wait(lambda: w.total_rows == 120)
    QTest.qWait(100)
    assert w.total_rows == 120
    assert w._count_status == "known"


def test_next_uses_prefetched_page_without_new_query():
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: len(w._prefetch_cache) == 1)
    assert db.pages() == [0, 100]
    db.log.clear()
    w.next_page()
    # Instant: applied synchronously from cache, no OFFSET 100 query.
    assert w.current_page == 2
    assert 100 not in db.pages()
    assert w.data_table.rowCount() == 100
    # ...and the following page is prefetched.
    _wait(lambda: db.pages() == [200])


def test_prefetch_invalidated_by_filter_change():
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: len(w._prefetch_cache) == 1)
    old_key = next(iter(w._prefetch_cache))
    w.current_filter = "id > 1"
    w._count_status = "unset"
    w.reset_and_load_first_page()
    assert old_key not in w._prefetch_cache
    _wait(lambda: _settled(w))
    _wait(lambda: len(w._prefetch_cache) == 1)
    new_key = next(iter(w._prefetch_cache))
    assert new_key[0] == "id > 1" and new_key != old_key


def test_prefetch_invalidated_by_commit_and_reload():
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: len(w._prefetch_cache) == 1)
    w._invalidate_prefetch()   # what commit_changes()/refresh do first
    assert not w._prefetch_cache
    w.refresh_current_view()
    _wait(lambda: _settled(w))
    _wait(lambda: len(w._prefetch_cache) == 1)
    assert next(iter(w._prefetch_cache))[-1] == w._data_gen


def test_new_tab_opens_at_100_even_if_preference_says_1000():
    preferences.set(_PAGE_SIZE_PREF_KEY, 1000)
    w = _widget(FakeDb())
    assert w.page_size == 100


def test_next_during_blocked_count_does_not_wait():
    gate = threading.Event()
    db = FakeDb(count_gate=gate)
    w = TableViewWidget(db, "widgets")
    _wait(lambda: _settled(w))
    w.current_filter = "id > 0"
    w.reset_and_load_first_page()
    assert db.count_started.wait(5)
    _wait(lambda: _settled(w) and w.current_page == 1)
    db.log.clear()
    w.next_page()
    # Page 2 shows (cache or fresh query) although COUNT(*) is still blocked.
    _wait(lambda: _settled(w) and w.data_table.rowCount() == 100 and w.current_page == 2)
    assert w._count_status == "pending"
    gate.set()
    _wait(lambda: w._count_status == "known")


def test_shared_fallback_runs_no_prefetch_and_count_unknown(monkeypatch):
    monkeypatch.setattr(TableViewWidget, "_open_dedicated_db", lambda self: None)
    db = FakeDb()
    w = TableViewWidget(db, "widgets")
    w.current_filter = "id > 0"
    _wait(lambda: _settled(w))
    w.reset_and_load_first_page()
    _wait(lambda: _settled(w) and w._count_status == "unknown")
    QTest.qWait(100)
    assert not w._prefetch_cache
    assert db.pages().count(100) == 0
    assert all(k == "page" for k, _ in db.log) and set(db.pages()) == {0}
    assert "many" in w.limit_label.text()
    assert w.next_btn.isEnabled()


def test_reset_during_in_flight_load_does_not_stick_on_counting():
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: w._count_status == "known")
    w.current_filter = "id > 0"
    w._count_status = "unset"
    w.load_table_data()               # in flight
    w.reset_and_load_first_page()      # keep_count=False bumps the generation
    _wait(lambda: _settled(w) and w._count_status == "known")
    assert "counting" not in w.limit_label.text()
    assert w.total_rows == TOTAL


def test_late_count_after_failed_page_keeps_error_label():
    w = _widget(FakeDb())
    _wait(lambda: w._count_status == "known")
    w._count_status = "pending"
    w._on_page_load_failed("kaput")
    w._apply_count_result(TOTAL, w._count_gen)
    assert w.limit_label.text() == "Error: kaput"


def test_prefetch_older_than_ttl_is_not_used(monkeypatch):
    import ui.table_view_widget as tvw
    db = FakeDb()
    w = _widget(db)
    _wait(lambda: len(w._prefetch_cache) == 1)
    now = time.monotonic()
    monkeypatch.setattr(tvw, "_monotonic", lambda: now + tvw._PREFETCH_TTL_SECONDS + 5)
    db.log.clear()
    w.next_page()
    _wait(lambda: _settled(w) and w.current_page == 2 and 100 in db.pages())
    assert w.data_table.rowCount() == 100


def test_exact_count_of_exactly_one_page_has_no_next():
    db = FakeDb(total=100)
    w = _filtered(db)
    _wait(lambda: _settled(w) and w._count_status == "known")
    assert w.total_rows == 100
    assert "of 100" in w.limit_label.text()
    assert not w.next_btn.isEnabled()
