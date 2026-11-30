"""Issue #356: the FK picker's lookup query is bounded, binds the search
term as a parameter, and quotes identifiers for the dialect."""
from services import fk_lookup


def test_build_lookup_query():
    cols = [
        {"Field": "id", "Type": "int"},
        {"Field": "name", "Type": "varchar(100)"},
        {"Field": "email", "Type": "text"},
        {"Field": "age", "Type": "integer"},
    ]
    search_cols = fk_lookup.text_columns(cols, exclude="id")
    assert search_cols == ["name", "email"]

    sql, params = fk_lookup.build_query("postgresql", "users", "id", search_cols, "50%_off'")
    assert sql == (
        'SELECT * FROM "users" WHERE CAST("id" AS TEXT) ILIKE %s OR '
        'CAST("name" AS TEXT) ILIKE %s OR CAST("email" AS TEXT) ILIKE %s '
        'ORDER BY "id" LIMIT 200'
    )
    assert params == ["%50\\%\\_off'%"] * 3  # term never spliced into the SQL

    sql, params = fk_lookup.build_query("mysql", "users", "id", [], "")
    assert sql == "SELECT * FROM `users` ORDER BY `id` LIMIT 200" and params == []
