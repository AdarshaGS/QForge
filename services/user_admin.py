"""Users, roles, and privileges (issue #358): listing queries plus
generators for CREATE/ALTER/DROP USER and GRANT/REVOKE.

Every generated statement carries three things:
  sql     — %s placeholders for values (passwords, MySQL 'user'@'host'),
            bound by the driver; literal % in identifiers escaped as %%.
  params  — the bound values.
  preview — what the confirmation dialog shows: same statement with
            values inlined as literals and any password masked.

Privilege keywords only ever come from the allowlists below; identifiers
are quoted with the dialect's quoting. Nothing here touches a database.
"""
from dataclasses import dataclass, field

from utils.df_export import _quote_identifier

MASK = "'••••••••'"

MYSQL_PRIVILEGES = (
    "ALL PRIVILEGES", "SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP",
    "ALTER", "INDEX", "REFERENCES", "CREATE VIEW", "SHOW VIEW", "TRIGGER",
    "EXECUTE", "CREATE ROUTINE", "ALTER ROUTINE", "EVENT", "LOCK TABLES",
)

# PostgreSQL privileges valid for each grant scope.
PG_SCOPE_PRIVILEGES = {
    "table": ("ALL PRIVILEGES", "SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    "all_tables": ("ALL PRIVILEGES", "SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"),
    "schema": ("ALL PRIVILEGES", "USAGE", "CREATE"),
    "database": ("ALL PRIVILEGES", "CONNECT", "CREATE", "TEMPORARY"),
}
PG_SCOPE_LABELS = {
    "table": "One table",
    "all_tables": "All tables in schema",
    "schema": "Schema",
    "database": "Database",
}
MYSQL_SCOPE_LABELS = {
    "table": "One table",
    "database": "Whole database",
    "global": "All databases (global)",
}


@dataclass
class Statement:
    sql: str
    params: list = field(default_factory=list)
    preview: str = ""


def _literal(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


class _Builder:
    def __init__(self, dialect: str):
        self.dialect = dialect
        self._sql, self._preview, self._params = [], [], []

    def raw(self, text: str) -> "_Builder":
        self._sql.append(text.replace("%", "%%"))
        self._preview.append(text)
        return self

    def ident(self, name: str) -> "_Builder":
        if not name:
            raise ValueError("A name is required.")
        return self.raw(_quote_identifier(name, self.dialect))

    def value(self, v, secret: bool = False) -> "_Builder":
        self._sql.append("%s")
        self._params.append(v)
        self._preview.append(MASK if secret else _literal(v))
        return self

    def account(self, user: str, host: str) -> "_Builder":
        """MySQL 'user'@'host' — both bound as string literals."""
        if not user:
            raise ValueError("A user name is required.")
        return self.value(user).raw("@").value(host or "%")

    def build(self) -> Statement:
        return Statement("".join(self._sql), list(self._params), "".join(self._preview))


def _dialect(db_type: str) -> str:
    return "mysql" if db_type == "mysql" else "postgresql"


# ── listing ──────────────────────────────────────────────────────────────

def list_users_sql(db_type: str) -> str:
    if db_type == "mysql":
        return "SELECT User, Host FROM mysql.user ORDER BY User, Host"
    return ("SELECT rolname, rolcanlogin, rolsuper, rolcreatedb, rolcreaterole "
            "FROM pg_roles WHERE rolname NOT LIKE 'pg\\_%' ORDER BY rolname")


def privileges_statement(db_type: str, user: str, host: str = "") -> Statement:
    """Read-only statement listing *user*'s privileges as rows of
    (scope, object, privileges)."""
    if db_type == "mysql":
        return _Builder("mysql").raw("SHOW GRANTS FOR ").account(user, host).build()
    b = _Builder("postgresql")
    b.raw("SELECT 'database' AS scope, datname AS object, concat_ws(', ', "
          "CASE WHEN has_database_privilege(").value(user).raw(", datname, 'CONNECT') THEN 'CONNECT' END, "
          "CASE WHEN has_database_privilege(").value(user).raw(", datname, 'CREATE') THEN 'CREATE' END, "
          "CASE WHEN has_database_privilege(").value(user).raw(", datname, 'TEMP') THEN 'TEMPORARY' END) "
          "AS privileges FROM pg_database WHERE NOT datistemplate "
          "UNION ALL "
          "SELECT 'table', table_schema || '.' || table_name, "
          "string_agg(privilege_type, ', ' ORDER BY privilege_type) "
          "FROM information_schema.table_privileges WHERE grantee = ").value(user).raw(
          " GROUP BY table_schema, table_name "
          "UNION ALL "
          "SELECT 'member of', r.rolname, '' FROM pg_auth_members m "
          "JOIN pg_roles r ON r.oid = m.roleid JOIN pg_roles u ON u.oid = m.member "
          "WHERE u.rolname = ").value(user).raw(" ORDER BY 1, 2")
    return b.build()


# ── user lifecycle ───────────────────────────────────────────────────────

def create_user(db_type: str, name: str, password: str, host: str = "%",
                can_login: bool = True, create_db: bool = False) -> Statement:
    if db_type == "mysql":
        b = _Builder("mysql").raw("CREATE USER ").account(name, host)
        if password:
            b.raw(" IDENTIFIED BY ").value(password, secret=True)
        return b.build()
    b = _Builder("postgresql").raw("CREATE ROLE ").ident(name).raw(" WITH ")
    b.raw("LOGIN" if can_login else "NOLOGIN")
    if create_db:
        b.raw(" CREATEDB")
    if password:
        b.raw(" PASSWORD ").value(password, secret=True)
    return b.build()


def change_password(db_type: str, name: str, password: str, host: str = "%") -> Statement:
    if not password:
        raise ValueError("Enter the new password.")
    if db_type == "mysql":
        return (_Builder("mysql").raw("ALTER USER ").account(name, host)
                .raw(" IDENTIFIED BY ").value(password, secret=True).build())
    return (_Builder("postgresql").raw("ALTER ROLE ").ident(name)
            .raw(" WITH PASSWORD ").value(password, secret=True).build())


def drop_user(db_type: str, name: str, host: str = "%") -> Statement:
    if db_type == "mysql":
        return _Builder("mysql").raw("DROP USER ").account(name, host).build()
    return _Builder("postgresql").raw("DROP ROLE ").ident(name).build()


# ── grant / revoke ───────────────────────────────────────────────────────

def _checked_privileges(privileges: list[str], allowed: tuple) -> str:
    privs = [p.strip().upper() for p in privileges if p and p.strip()]
    if not privs:
        raise ValueError("Pick at least one privilege.")
    bad = [p for p in privs if p not in allowed]
    if bad:
        raise ValueError(f"Not valid for this scope: {', '.join(bad)}")
    if "ALL PRIVILEGES" in privs:
        return "ALL PRIVILEGES"
    return ", ".join(privs)


def grant(db_type: str, privileges: list[str], scope: str, grantee: str, host: str = "%",
          database: str = "", schema: str = "", table: str = "", revoke: bool = False) -> Statement:
    """GRANT (or REVOKE, with revoke=True) *privileges* on *scope* to/from
    *grantee*. scope — MySQL: table | database | global; PostgreSQL:
    table | all_tables | schema | database."""
    if db_type == "mysql":
        if scope not in MYSQL_SCOPE_LABELS:
            raise ValueError(f"Unknown scope: {scope}")
        privs = _checked_privileges(privileges, MYSQL_PRIVILEGES)
        b = _Builder("mysql").raw(("REVOKE " if revoke else "GRANT ") + privs + " ON ")
        if scope == "global":
            b.raw("*.*")
        elif scope == "database":
            b.ident(database).raw(".*")
        else:
            b.ident(database).raw(".").ident(table)
        b.raw(" FROM " if revoke else " TO ").account(grantee, host)
        return b.build()

    if scope not in PG_SCOPE_PRIVILEGES:
        raise ValueError(f"Unknown scope: {scope}")
    privs = _checked_privileges(privileges, PG_SCOPE_PRIVILEGES[scope])
    b = _Builder("postgresql").raw(("REVOKE " if revoke else "GRANT ") + privs + " ON ")
    if scope == "table":
        b.raw("TABLE ").ident(schema or "public").raw(".").ident(table)
    elif scope == "all_tables":
        b.raw("ALL TABLES IN SCHEMA ").ident(schema or "public")
    elif scope == "schema":
        b.raw("SCHEMA ").ident(schema or "public")
    else:
        b.raw("DATABASE ").ident(database)
    b.raw(" FROM " if revoke else " TO ").ident(grantee)
    return b.build()


# ── execution (dedicated connection, background thread) ──────────────────

def fetch_users(db) -> list[dict]:
    """[{"name", "host", "flags"}] for the user list."""
    with db.connection.cursor() as cur:
        cur.execute(list_users_sql(db.db_type))
        cols = [d[0] for d in cur.description or []]
        rows = [r if isinstance(r, dict) else dict(zip(cols, r)) for r in cur.fetchall()]
    if db.db_type == "mysql":
        return [{"name": str(r.get("User", "")), "host": str(r.get("Host", "")), "flags": ""} for r in rows]
    out = []
    for r in rows:
        flags = [label for key, label in (("rolsuper", "superuser"), ("rolcanlogin", "login"),
                                          ("rolcreatedb", "create db"), ("rolcreaterole", "create role"))
                 if r.get(key)]
        out.append({"name": str(r.get("rolname", "")), "host": "", "flags": ", ".join(flags)})
    return out


def fetch_privileges(db, user: str, host: str = "") -> list[tuple[str, str, str]]:
    stmt = privileges_statement(db.db_type, user, host)
    with db.connection.cursor() as cur:
        cur.execute(stmt.sql, stmt.params)
        raw = cur.fetchall()
    rows = [list(r.values()) if isinstance(r, dict) else list(r) for r in raw]
    if db.db_type == "mysql":
        return [("grant", "", str(r[0])) for r in rows]
    return [(str(r[0]), str(r[1]), str(r[2] or "")) for r in rows if r[0] != "database" or r[2]]


def execute(db, stmt: Statement):
    """Run one generated statement. DbService._guard() is applied to the
    preview text first, so a Read-only profile is refused here as well as
    in the UI."""
    db._guard(stmt.preview)
    with db.connection.cursor() as cur:
        if stmt.params:
            cur.execute(stmt.sql, stmt.params)
        else:
            # No bound values: preview *is* the statement (no %% escaping),
            # so drivers' differing handling of an empty params list never matters.
            cur.execute(stmt.preview)
