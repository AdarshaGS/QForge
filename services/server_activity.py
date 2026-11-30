"""Server sessions/queries and cancelling them (issue #357).

Per-engine SQL plus normalization into one row shape, so the dialog never
branches on the engine. Process ids are always forced through int() before
being placed into a statement.
"""
from dataclasses import dataclass

PG_LIST_SQL = """
SELECT pid,
       usename,
       datname,
       COALESCE(client_addr::text, 'local') AS client,
       state,
       COALESCE(EXTRACT(EPOCH FROM (now() - COALESCE(query_start, backend_start)))::bigint, 0) AS seconds,
       COALESCE(wait_event_type || ':' || wait_event, '') AS waiting,
       query
FROM pg_stat_activity
WHERE pid <> pg_backend_pid()
  AND backend_type = 'client backend'
ORDER BY (state = 'active') DESC, query_start NULLS LAST
"""

MYSQL_LIST_SQL = "SHOW FULL PROCESSLIST"


@dataclass
class Session:
    id: int
    user: str
    database: str
    client: str
    state: str
    seconds: int
    query: str
    is_self: bool = False


def list_sql(db_type: str) -> str:
    return MYSQL_LIST_SQL if db_type == "mysql" else PG_LIST_SQL


def _s(value) -> str:
    return "" if value is None else str(value)


def normalize_rows(db_type: str, rows: list[dict], own_id: int | None = None) -> list[Session]:
    """Turn driver rows (dicts keyed by column name) into Sessions. MySQL's
    own connection is flagged so the UI can refuse to kill it."""
    out = []
    for r in rows:
        if db_type == "mysql":
            sid = int(r.get("Id", 0))
            command = _s(r.get("Command"))
            state = _s(r.get("State"))
            out.append(Session(
                id=sid, user=_s(r.get("User")), database=_s(r.get("db")),
                client=_s(r.get("Host")),
                state=f"{command}: {state}" if state else command,
                seconds=int(r.get("Time") or 0), query=_s(r.get("Info")),
                is_self=(own_id is not None and sid == own_id),
            ))
        else:
            waiting = _s(r.get("waiting"))
            state = _s(r.get("state")) or "unknown"
            out.append(Session(
                id=int(r.get("pid", 0)), user=_s(r.get("usename")), database=_s(r.get("datname")),
                client=_s(r.get("client")),
                state=f"{state} ({waiting})" if waiting else state,
                seconds=int(r.get("seconds") or 0), query=_s(r.get("query")),
            ))
    return out


def cancel_sql(db_type: str, session_id: int, terminate: bool) -> str:
    """Stop the running query (terminate=False) or end the whole session."""
    sid = int(session_id)
    if db_type == "mysql":
        return f"KILL {sid}" if terminate else f"KILL QUERY {sid}"
    fn = "pg_terminate_backend" if terminate else "pg_cancel_backend"
    return f"SELECT {fn}({sid})"


def format_duration(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    minutes, s = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes}m {s:02d}s"
    hours, m = divmod(minutes, 60)
    return f"{hours}h {m:02d}m"


def fetch(db) -> list[Session]:
    """Run on a dedicated DbService (background thread)."""
    with db.connection.cursor() as cur:
        cur.execute(list_sql(db.db_type))
        cols = [d[0] for d in cur.description or []]
        raw = cur.fetchall()
    rows = [r if isinstance(r, dict) else dict(zip(cols, r)) for r in raw]
    own_id = db.connection.thread_id() if db.db_type == "mysql" else None
    return normalize_rows(db.db_type, rows, own_id)


def run_cancel(db, session_id: int, terminate: bool) -> bool:
    """Run on a dedicated DbService. Returns True if the server reports
    success (PostgreSQL returns a boolean; MySQL raises on failure)."""
    sql = cancel_sql(db.db_type, session_id, terminate)
    with db.connection.cursor() as cur:
        cur.execute(sql)
        if db.db_type == "mysql":
            return True
        row = cur.fetchone()
        return bool(row[0]) if row else False
