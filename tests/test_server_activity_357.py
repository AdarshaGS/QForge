"""Issue #357: cancel/terminate SQL per engine, ids forced to int, and
MySQL's own connection flagged so it can't be killed from the dialog."""
import pytest

from services import server_activity as sa


def test_cancel_sql_and_normalize():
    assert sa.cancel_sql("mysql", 42, terminate=False) == "KILL QUERY 42"
    assert sa.cancel_sql("mysql", "42", terminate=True) == "KILL 42"
    assert sa.cancel_sql("postgresql", 7, terminate=False) == "SELECT pg_cancel_backend(7)"
    assert sa.cancel_sql("postgresql", 7, terminate=True) == "SELECT pg_terminate_backend(7)"
    with pytest.raises(ValueError):
        sa.cancel_sql("mysql", "1; DROP TABLE users", terminate=True)

    rows = [
        {"Id": 5, "User": "app", "Host": "10.0.0.2:5123", "db": "shop", "Command": "Query",
         "Time": 75, "State": "executing", "Info": "SELECT 1"},
        {"Id": 9, "User": "me", "Host": "localhost", "db": None, "Command": "Sleep",
         "Time": 0, "State": "", "Info": None},
    ]
    s5, s9 = sa.normalize_rows("mysql", rows, own_id=9)
    assert (s5.state, s5.seconds, s5.query, s5.is_self) == ("Query: executing", 75, "SELECT 1", False)
    assert (s9.state, s9.database, s9.query, s9.is_self) == ("Sleep", "", "", True)
    assert sa.format_duration(3725) == "1h 02m"
