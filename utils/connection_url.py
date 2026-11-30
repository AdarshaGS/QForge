"""Parse a pasted connection URL into connection-profile fields (issue #352).

Accepts the forms hosting dashboards and `.env` files hand out:

    postgres://user:p%40ss@db.example.com:5432/app?sslmode=require
    postgresql+psycopg2://…        (SQLAlchemy driver suffix ignored)
    jdbc:postgresql://host/db?user=u&password=p
    mysql://user:pass@host:3306/db?ssl-mode=VERIFY_IDENTITY
    mariadb://…                    (treated as MySQL)

Returns plain profile keys (see ui/connection_dialog.get_form_data) and
never logs the URL — it usually carries a password.
"""
from urllib.parse import parse_qs, unquote, urlsplit

from utils import ssl_config

_SCHEMES = {
    "postgres": "postgresql",
    "postgresql": "postgresql",
    "mysql": "mysql",
    "mariadb": "mysql",
}
_DEFAULT_PORTS = {"postgresql": 5432, "mysql": 3306}

# MySQL's own ssl-mode spellings -> the libpq-style modes profiles store.
_MYSQL_SSL_MODES = {
    "disabled": ssl_config.DISABLE,
    "preferred": ssl_config.PREFER,
    "required": ssl_config.REQUIRE,
    "verify_ca": ssl_config.VERIFY_CA,
    "verify_identity": ssl_config.VERIFY_FULL,
}
_TRUTHY = ("1", "true", "yes", "on")


def _first(query: dict, *names: str) -> str:
    for name in names:
        values = query.get(name)
        if values and values[0] != "":
            return values[0]
    return ""


def _ssl_mode(query: dict) -> str:
    mode = _first(query, "sslmode", "ssl-mode", "ssl_mode").strip().lower()
    if mode:
        if mode in ssl_config.MODES:
            return mode
        if mode in _MYSQL_SSL_MODES:
            return _MYSQL_SSL_MODES[mode]
        if mode == "allow":  # libpq's allow ≈ try plaintext first; closest stored mode
            return ssl_config.PREFER
        raise ValueError(f"Unrecognised SSL mode in URL: {mode}")
    # Node-style ?ssl=true
    if _first(query, "ssl").strip().lower() in _TRUTHY:
        return ssl_config.REQUIRE
    return ssl_config.DEFAULT


def parse(url: str) -> dict:
    """Return {"type", "host", "port", "user", "password", "database",
    "ssl"} parsed from *url*. Raises ValueError with a user-facing message
    for anything it can't handle."""
    text = (url or "").strip()
    if not text:
        raise ValueError("Paste a connection URL first.")
    if text.lower().startswith("jdbc:"):
        text = text[5:]
    if "://" not in text:
        raise ValueError("Not a connection URL (expected something like postgres://…).")

    scheme = text.split("://", 1)[0].lower().split("+", 1)[0]
    db_type = _SCHEMES.get(scheme)
    if db_type is None:
        raise ValueError(f"Unsupported database type in URL: {scheme}")

    parts = urlsplit(text)
    netloc_host = parts.netloc.rsplit("@", 1)[-1]
    if "," in netloc_host:
        raise ValueError("URLs with several hosts aren't supported — use one host.")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("The port in this URL isn't a valid number.")

    query = parse_qs(parts.query, keep_blank_values=True)
    host = parts.hostname or ""
    if not host:
        # libpq allows ?host=… (and a socket directory) instead of a netloc host.
        host = _first(query, "host")
    if not host:
        raise ValueError("The URL has no host.")

    user = unquote(parts.username) if parts.username else _first(query, "user")
    password = unquote(parts.password) if parts.password is not None else _first(query, "password")
    database = unquote(parts.path.lstrip("/")) if parts.path else ""
    if not database:
        database = _first(query, "dbname", "database")

    ssl = {
        "mode": _ssl_mode(query),
        "ca": _first(query, "sslrootcert", "ssl-ca", "ssl_ca"),
        "cert": _first(query, "sslcert", "ssl-cert", "ssl_cert"),
        "key": _first(query, "sslkey", "ssl-key", "ssl_key"),
    }

    return {
        "type": db_type,
        "host": host,
        "port": port or _DEFAULT_PORTS[db_type],
        "user": user,
        "password": password,
        "database": database,
        "ssl": ssl,
    }
