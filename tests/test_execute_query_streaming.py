"""max_rows streaming in DbService._execute_query_raw: MySQL uses an
unbuffered SSDictCursor and discards the connection on truncation;
PostgreSQL uses a named cursor for a single read-only SELECT only.
All fakes - no database needed."""
import pymysql.cursors
import pytest

from services.db_service import DbService


class FakeCursor:
    def __init__(self, rows, description=(("id", 3),), limit=None):
        self._rows = list(rows)
        self.description = description
        self.limit = limit  # raise if more than this many rows are fetched
        self.fetched = 0
        self.closed = False
        self.rowcount = 7
        self.executed = None
        self.itersize = None
        self.log = []          # every statement executed on this cursor
        self.fail_on = {}      # substring -> exception raised by execute

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, q):
        self.log.append(q)
        for frag, exc in self.fail_on.items():
            if frag in q:
                raise exc
        if q == "SELECT DATABASE()":       # schema lookup before streaming
            self._db_query = True
            return
        self.executed = q

    def fetchone(self):
        return ("mydb",)

    def fetchmany(self, n):
        if self.limit is not None and n > self.limit:
            raise AssertionError(f"asked for {n} rows, limit {self.limit}")
        out = self._rows[:n]
        self._rows = self._rows[n:]
        self.fetched += len(out)
        return out

    def fetchall(self):
        out, self._rows = self._rows, []
        return out

    def close(self):
        if getattr(self, "_db_query", False):
            self._db_query = False
            return
        self.closed = True


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor
        self.cursor_args = None
        self.cursor_kwargs = None
        self.cursor_calls = []
        self.force_closed = False
        self.pinged = False
        self.selected_db = None
        self.autocommit = True
        self.autocommit_during_execute = None
        self.committed = False
        self.rolled_back = False

    def cursor(self, *a, **kw):
        self.cursor_args, self.cursor_kwargs = a, kw
        self.cursor_calls.append(a)
        return self._cursor

    def _force_close(self):
        self.force_closed = True

    def ping(self, reconnect=False):
        self.pinged = reconnect

    def select_db(self, db):
        self.selected_db = db

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


def _svc(db_type, cursor):
    s = DbService()
    s.db_type = db_type
    s.connection = FakeConn(cursor)
    return s


def test_mysql_max_rows_uses_ssdictcursor_and_stops_at_limit():
    cur = FakeCursor([{"id": i} for i in range(50)], limit=4)
    s = _svc("mysql", cur)
    df = s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert (pymysql.cursors.SSDictCursor,) in s.connection.cursor_calls
    assert cur.fetched == 4
    assert len(df) == 3 and df.attrs["truncated"] is True
    # unread result: never cursor.close() (would drain it); connection reset
    assert not cur.closed
    assert s.connection.force_closed and s.connection.pinged
    # the schema current before the query (e.g. after USE) is restored
    assert s.connection.selected_db == "mydb"


def test_mysql_max_rows_not_truncated_closes_cursor_normally():
    cur = FakeCursor([{"id": 1}, {"id": 2}])
    s = _svc("mysql", cur)
    df = s._execute_query_raw("SELECT id FROM t", max_rows=10)
    assert len(df) == 2 and df.attrs["truncated"] is False
    assert cur.closed and not s.connection.force_closed


def test_mysql_max_rows_empty_result_keeps_columns():
    cur = FakeCursor([], description=(("id", 3), ("name", 253)))
    df = _svc("mysql", cur)._execute_query_raw("SELECT * FROM t", max_rows=5)
    assert list(df.columns) == ["id", "name"] and len(df) == 0


@pytest.mark.parametrize("sql", [
    "UPDATE t SET a=1", "INSERT INTO t VALUES (1)", "DELETE FROM t",
    "CREATE TABLE x (id int)", "ALTER TABLE t ADD c int", "DROP TABLE t",
    "SELECT * FROM t INTO OUTFILE '/tmp/x'", "SELECT 1; SELECT 2",
])
def test_mysql_max_rows_non_select_uses_buffered_cursor(sql):
    cur = FakeCursor([], description=None)
    s = _svc("mysql", cur)
    df = s._execute_query_raw(sql, max_rows=5)
    assert df.iloc[0]["Query OK, rows affected"] == 7
    assert s.connection.cursor_args == ()
    assert cur.closed and not s.connection.force_closed


def test_mysql_sql_error_does_not_force_close():
    cur = FakeCursor([])
    cur.fail_on = {"nope": RuntimeError("syntax error")}
    s = _svc("mysql", cur)
    with pytest.raises(RuntimeError):
        s._execute_query_raw("SELECT * FROM nope", max_rows=5)
    assert cur.closed
    assert not s.connection.force_closed and not s.connection.pinged


def _truncating_svc(read_only):
    cur = FakeCursor([{"id": i} for i in range(10)])
    s = _svc("mysql", cur)
    s.read_only = read_only
    return s, cur


def test_mysql_truncation_reapplies_session_setup_read_only():
    s, cur = _truncating_svc(True)
    s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert s.connection.pinged and not getattr(s.connection, "closed", False)
    assert any("net_read_timeout" in q for q in cur.log)
    assert "SET SESSION TRANSACTION READ ONLY" in cur.log
    assert s.connection.selected_db == "mydb"


def test_mysql_truncation_writable_profile_does_not_set_read_only():
    s, cur = _truncating_svc(False)
    s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert any("net_read_timeout" in q for q in cur.log)
    assert "SET SESSION TRANSACTION READ ONLY" not in cur.log


def test_mysql_truncation_read_only_failure_closes_connection():
    s, cur = _truncating_svc(True)
    cur.fail_on = {"READ ONLY": RuntimeError("denied")}
    conn = s.connection
    conn.close = lambda: setattr(conn, "closed", True)
    s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert conn.closed is True
    assert conn.selected_db is None


def test_mysql_database_lookup_failure_falls_back_to_buffered():
    cur = FakeCursor([{"id": 1}])
    cur.fail_on = {"DATABASE()": RuntimeError("x")}
    s = _svc("mysql", cur)
    df = s._execute_query_raw("SELECT id FROM t", max_rows=5)
    assert s.connection.cursor_args == () and len(df) == 1


def test_mysql_fetch_error_discards_connection():
    cur = FakeCursor([{"id": 1}])
    cur.fetchmany = lambda n: (_ for _ in ()).throw(RuntimeError("boom"))
    s = _svc("mysql", cur)
    with pytest.raises(RuntimeError):
        s._execute_query_raw("SELECT 1", max_rows=5)
    assert s.connection.force_closed


def test_mysql_without_max_rows_uses_buffered_default_cursor():
    cur = FakeCursor([{"id": 1}])
    s = _svc("mysql", cur)
    s._execute_query_raw("SELECT id FROM t")
    assert s.connection.cursor_args == ()
    assert cur.closed


def test_mysql_in_transaction_uses_buffered_cursor():
    cur = FakeCursor([{"id": 1}])
    s = _svc("mysql", cur)
    s.in_transaction = True
    s._execute_query_raw("SELECT id FROM t", max_rows=5)
    assert s.connection.cursor_args == ()


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t",
    "select * from t;",
    "-- hi\nSELECT 1",
    "WITH a AS (SELECT 1) SELECT * FROM a",
    "VALUES (1),(2)",
    "TABLE users",
])
def test_pg_streamable(sql):
    assert DbService._is_streamable_pg_select(sql)


@pytest.mark.parametrize("sql", [
    "UPDATE t SET a=1",
    "INSERT INTO t VALUES (1)",
    "DELETE FROM t",
    "SELECT 1; SELECT 2",
    "EXPLAIN SELECT 1",
    "SHOW search_path",
    "CREATE TABLE x (a int)",
    "SELECT * INTO newt FROM t",
    "SELECT * FROM t FOR UPDATE",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
    "",
])
def test_pg_not_streamable(sql):
    assert not DbService._is_streamable_pg_select(sql)


def test_pg_select_with_max_rows_uses_named_cursor():
    cur = FakeCursor([{"id": i} for i in range(5)])
    s = _svc("postgresql", cur)
    df = s._execute_query_raw("SELECT id FROM t", max_rows=3)
    args, kw = s.connection.cursor_args, s.connection.cursor_kwargs
    # Not WITH HOLD (that materialises the whole result under autocommit):
    # a short transaction instead, committed, autocommit restored.
    assert isinstance(args[0], str) and "withhold" not in kw
    assert len(df) == 3 and df.attrs["truncated"] is True
    assert cur.closed and cur.itersize
    assert s.connection.committed and not s.connection.rolled_back
    assert s.connection.autocommit is True


def test_pg_streaming_error_rolls_back_and_restores_autocommit():
    class Boom(FakeCursor):
        def execute(self, q):
            assert s.connection.autocommit is False   # inside a transaction
            raise RuntimeError("boom")
    cur = Boom([])
    s = _svc("postgresql", cur)
    with pytest.raises(RuntimeError):
        s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert s.connection.rolled_back and not s.connection.committed
    assert s.connection.autocommit is True
    assert cur.closed


def test_pg_named_cursor_empty_result_keeps_columns():
    cur = FakeCursor([], description=(("id",), ("name",)))
    df = _svc("postgresql", cur)._execute_query_raw("SELECT * FROM t WHERE false", max_rows=3)
    assert list(df.columns) == ["id", "name"]


@pytest.mark.parametrize("sql", ["UPDATE t SET a=1", "SELECT 1; SELECT 2", "EXPLAIN SELECT 1"])
def test_pg_other_statements_use_client_cursor(sql):
    cur = FakeCursor([{"id": 1}])
    s = _svc("postgresql", cur)
    s._execute_query_raw(sql, max_rows=3)
    assert s.connection.cursor_args == ()
    assert "withhold" not in s.connection.cursor_kwargs


def test_pg_without_max_rows_uses_client_cursor():
    cur = FakeCursor([{"id": 1}])
    s = _svc("postgresql", cur)
    s._execute_query_raw("SELECT id FROM t")
    assert s.connection.cursor_args == ()


# ── PostgreSQL inside a manual transaction (BEGIN; big SELECT; UPDATE; ...) ──

def _pg_tx_svc(cur):
    s = _svc("postgresql", cur)
    s.begin_transaction()                 # autocommit off, in_transaction on
    assert s.connection.autocommit is False and s.in_transaction
    return s


def test_pg_in_transaction_streams_without_touching_the_transaction():
    cur = FakeCursor([{"id": i} for i in range(5)], limit=4)
    s = _pg_tx_svc(cur)
    df = s._execute_query_raw("SELECT id FROM t", max_rows=3)
    assert isinstance(s.connection.cursor_args[0], str)      # named cursor
    assert cur.fetched == 4                                  # max_rows + 1 only
    assert len(df) == 3 and df.attrs["truncated"] is True
    assert cur.closed
    # the user's transaction is left exactly as it was
    assert not s.connection.committed and not s.connection.rolled_back
    assert s.connection.autocommit is False and s.in_transaction


def test_pg_in_transaction_update_after_select_stays_in_transaction():
    cur = FakeCursor([{"id": i} for i in range(5)])
    s = _pg_tx_svc(cur)
    s._execute_query_raw("SELECT id FROM t", max_rows=3)
    s._execute_update_raw("UPDATE t SET a = 1")
    assert cur.executed == "UPDATE t SET a = 1"
    assert not s.connection.committed and s.in_transaction   # no implicit commit
    s.commit_transaction()
    assert s.connection.committed and s.connection.autocommit is True


def test_pg_in_transaction_error_does_not_roll_back_for_the_user():
    cur = FakeCursor([])
    cur.fail_on = {"nope": RuntimeError("relation does not exist")}
    s = _pg_tx_svc(cur)
    with pytest.raises(RuntimeError):
        s._execute_query_raw("SELECT * FROM nope", max_rows=3)
    assert cur.closed
    assert not s.connection.rolled_back and not s.connection.committed
    assert s.connection.autocommit is False and s.in_transaction


def test_pg_in_transaction_empty_result_keeps_columns():
    cur = FakeCursor([], description=(("id",), ("name",)))
    df = _pg_tx_svc(cur)._execute_query_raw("SELECT * FROM t WHERE false", max_rows=3)
    assert list(df.columns) == ["id", "name"] and len(df) == 0


@pytest.mark.parametrize("sql", [
    "SELECT * FROM t FOR UPDATE",
    "SELECT * FROM t FOR NO KEY UPDATE",
    "SELECT * FROM t FOR SHARE",
    "SELECT * FROM t FOR KEY SHARE",
    "select * from t where id > 1 for update skip locked",
    "SELECT * FROM t FOR UPDATE OF t NOWAIT",
])
def test_pg_in_transaction_locking_select_is_never_streamed(sql):
    # A named cursor would lock only the rows it fetched, not every match.
    cur = FakeCursor([{"id": 1}])
    s = _pg_tx_svc(cur)
    s._execute_query_raw(sql, max_rows=3)
    assert s.connection.cursor_args == ()                    # client cursor
    assert not s.connection.committed and s.in_transaction


def test_pg_in_transaction_without_max_rows_uses_client_cursor():
    cur = FakeCursor([{"id": 1}])
    s = _pg_tx_svc(cur)
    s._execute_query_raw("SELECT id FROM t")
    assert s.connection.cursor_args == ()
