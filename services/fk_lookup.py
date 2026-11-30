"""Query building for the foreign-key value picker (issue #356).

Given a referenced table/column and a search term, build one bounded,
parameterized SELECT against the referenced table. The search term is
always a bound parameter, never spliced into SQL; identifiers come from
the database's own FK metadata and are quoted with the connection's
dialect quoting.
"""
from utils.df_export import _quote_identifier

DEFAULT_LIMIT = 200

# Columns worth searching/labelling besides the key itself.
_TEXT_TYPE_HINTS = ("char", "text", "string", "citext", "uuid", "enum", "name")


def text_columns(columns: list[dict], exclude: str, max_cols: int = 3) -> list[str]:
    """Up to *max_cols* text-like column names from get_columns() output
    (dicts with "Field"/"Type"), skipping *exclude* (the key column)."""
    out = []
    for c in columns or []:
        name, typ = str(c.get("Field", "")), str(c.get("Type", "")).lower()
        if name and name != exclude and any(h in typ for h in _TEXT_TYPE_HINTS):
            out.append(name)
        if len(out) >= max_cols:
            break
    return out


def build_query(db_type: str, ref_table: str, ref_column: str, search_columns: list[str],
                search: str = "", limit: int = DEFAULT_LIMIT) -> tuple[str, list]:
    """Return (sql, params) selecting rows of *ref_table*, optionally
    filtered by a case-insensitive substring match of *search* against
    the key column and *search_columns*. Uses %s placeholders, which both
    pymysql and psycopg2 accept."""
    dialect = "mysql" if db_type == "mysql" else "postgresql"
    q = lambda ident: _quote_identifier(ident, dialect)  # noqa: E731
    cast = (lambda col: f"CAST({q(col)} AS CHAR)") if dialect == "mysql" \
        else (lambda col: f"CAST({q(col)} AS TEXT)")
    like = "LIKE" if dialect == "mysql" else "ILIKE"

    sql = f"SELECT * FROM {q(ref_table)}"
    params: list = []
    term = (search or "").strip()
    if term:
        pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        clauses = []
        for col in [ref_column] + [c for c in search_columns if c != ref_column]:
            clauses.append(f"{cast(col)} {like} %s")
            params.append(pattern)
        sql += " WHERE " + " OR ".join(clauses)
    sql += f" ORDER BY {q(ref_column)} LIMIT {int(limit)}"
    return sql, params
