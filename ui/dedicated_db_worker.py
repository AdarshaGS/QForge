"""One dedicated database connection on a background thread, owned by a
dialog for its lifetime (Server Activity, Users & Privileges).

Same rule as ConnectionPanel._run_bg_db: never touch the panel's shared
DbService, which a query tab may be using — but keeps one connection open
across many small operations instead of reconnecting (and re-opening any
SSH tunnel) for each refresh.
"""
import queue
import threading

from PySide6.QtCore import QObject, Signal

_STOP = object()


class DedicatedDbWorker(QObject):
    # (request id, result) / (request id, error message); delivered on the
    # GUI thread via Qt's queued connection.
    done = Signal(int, object)
    failed = Signal(int, str)
    connect_failed = Signal(str)

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self._config = dict(config)
        self._jobs: queue.Queue = queue.Queue()
        self._next_id = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def submit(self, fn) -> int:
        """Queue `fn(db) -> result`; returns the request id echoed back in
        done/failed."""
        self._next_id += 1
        self._jobs.put((self._next_id, fn))
        return self._next_id

    def stop(self):
        self._jobs.put(_STOP)

    def _run(self):
        from services.db_service import DbService
        db = DbService()
        try:
            db.connect(self._config)
        except Exception as ex:
            self._emit(self.connect_failed, str(ex))
            while self._jobs.get() is not _STOP:
                pass
            return
        try:
            while True:
                job = self._jobs.get()
                if job is _STOP:
                    break
                req_id, fn = job
                try:
                    result = fn(db)
                except Exception as ex:
                    self._emit(self.failed, req_id, str(ex))
                    continue
                self._emit(self.done, req_id, result)
        finally:
            try:
                db.disconnect()
            except Exception:
                pass

    @staticmethod
    def _emit(signal, *args):
        try:
            signal.emit(*args)
        except RuntimeError:
            pass  # owning dialog already destroyed
