"""Pure ALTER TABLE generation for the inline Columns editor.

Unlike the popup StructureEditorDialog (which rebuilds a type from a
normalised name + length and so loses e.g. ``unsigned``), this keeps the
column's full type string exactly as the database reported it and only
emits statements for rows the user actually changed.

Row shape (dicts):
    orig     dict | None   metadata as returned by get_columns()
                           (Field, Type, Null, Default, Extra); None = new column
    name     str           current (possibly renamed) name
    type     str           current full type string, e.g. "int unsigned"
    null     str           "YES" / "NO"
    default  str           display text; "" / "None" = no default
    deleted  bool

Known limits (documented in the UI): column comments, charset/collation and
primary-key membership are not editable here. MySQL MODIFY/CHANGE restates
a column, so a column comment or non-default collation on an edited column
is reset by the server; generated columns are refused.
"""
import re

from utils.df_export import _quote_identifier

_TYPE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_ (),']*$")
_NUM_RE = re.compile(r"^-?\d+(\.\d+)?$")
_FUNC_RE = re.compile(r"^(CURRENT_TIMESTAMP|NOW|CURRENT_DATE|CURRENT_TIME|UUID)\s*\(\s*\d*\s*\)$", re.I)
_KEEP_EXTRA_RE = re.compile(r"auto_increment|on update current_timestamp(\(\d*\))?", re.I)


def _norm(text) -> str:
    return "" if text is None else str(text).strip()


def _no_default(text: str) -> bool:
    return text == "" or text.upper() == "NONE"


def default_literal(text: str, db_type: str):
    """SQL for a DEFAULT clause value, or None when there is no default."""
    text = _norm(text)
    if _no_default(text):
        return None
    up = text.upper()
    if up in ("NULL", "CURRENT_TIMESTAMP", "CURRENT_DATE", "CURRENT_TIME") or _FUNC_RE.match(text):
        return text.upper()
    if _NUM_RE.match(text):
        return text
    escaped = text.replace("'", "''")
    if db_type == "mysql":
        escaped = escaped.replace("\\", "\\\\")
    return f"'{escaped}'"


def _check_type(t: str, name: str) -> str:
    t = _norm(t)
    if not t or not _TYPE_RE.match(t):
        raise ValueError(f"Invalid or empty type for column '{name}': {t!r}")
    return t


def _mysql_extra(orig) -> str:
    extra = _norm((orig or {}).get("Extra", ""))
    if "generated" in extra.lower():
        raise ValueError("Generated columns can't be edited here.")
    kept = [m.group(0).upper() for m in _KEEP_EXTRA_RE.finditer(extra)]
    return (" " + " ".join(kept)) if kept else ""


def _definition(db_type, row, orig):
    q = lambda n: _quote_identifier(n, db_type)  # noqa: E731
    d = f"{q(row['name'])} {_check_type(row['type'], row['name'])}"
    if _norm(row["null"]).upper() == "NO":
        d += " NOT NULL"
    lit = default_literal(row["default"], db_type)
    if lit is not None:
        d += f" DEFAULT {lit}"
    if db_type == "mysql":
        d += _mysql_extra(orig)
    return d


def _orig_field(orig, key, alt=""):
    return _norm((orig or {}).get(key, alt))


def build_alter_sql(db_type: str, table: str, rows: list) -> list:
    """Return the list of ALTER statements (empty when nothing changed).
    Raises ValueError for invalid input."""
    q = lambda n: _quote_identifier(n, db_type)  # noqa: E731
    live = [r for r in rows if not r.get("deleted")]
    names = [_norm(r["name"]) for r in live]
    if any(not n for n in names):
        raise ValueError("Every column needs a name.")
    if len({n.lower() for n in names}) != len(names):
        raise ValueError("Duplicate column names.")
    if not live:
        raise ValueError("A table needs at least one column.")

    stmts, adds = [], []
    for r in rows:
        orig = r.get("orig")
        if r.get("deleted"):
            if orig:
                stmts.append(f"ALTER TABLE {q(table)} DROP COLUMN {q(_orig_field(orig, 'Field'))};")
            continue
        if orig is None:
            adds.append(f"ALTER TABLE {q(table)} ADD COLUMN {_definition(db_type, r, None)};")
            continue

        old_name = _orig_field(orig, "Field")
        renamed = _norm(r["name"]) != old_name
        type_changed = _norm(r["type"]).lower() != _orig_field(orig, "Type").lower()
        null_changed = _norm(r["null"]).upper() != _orig_field(orig, "Null", "YES").upper()
        orig_def = _norm(orig.get("Default"))
        def_changed = (_norm(r["default"]) != orig_def
                       and not (_no_default(_norm(r["default"])) and _no_default(orig_def)))
        if not (renamed or type_changed or null_changed or def_changed):
            continue

        if db_type == "mysql":
            r = dict(r, name=_norm(r["name"]))
            d = _definition("mysql", r, orig)
            if renamed:
                stmts.append(f"ALTER TABLE {q(table)} CHANGE COLUMN {q(old_name)} {d};")
            else:
                stmts.append(f"ALTER TABLE {q(table)} MODIFY COLUMN {d};")
        else:
            new = _norm(r["name"])
            if renamed:
                stmts.append(f"ALTER TABLE {q(table)} RENAME COLUMN {q(old_name)} TO {q(new)};")
            if type_changed:
                stmts.append(f"ALTER TABLE {q(table)} ALTER COLUMN {q(new)} TYPE "
                             f"{_check_type(r['type'], new)};")
            if null_changed:
                clause = "SET NOT NULL" if _norm(r["null"]).upper() == "NO" else "DROP NOT NULL"
                stmts.append(f"ALTER TABLE {q(table)} ALTER COLUMN {q(new)} {clause};")
            if def_changed:
                lit = default_literal(r["default"], db_type)
                clause = "DROP DEFAULT" if lit is None else f"SET DEFAULT {lit}"
                stmts.append(f"ALTER TABLE {q(table)} ALTER COLUMN {q(new)} {clause};")
    return stmts + adds
