"""Native database backup through pg_dump / mysqldump (issue #353).

Builds the command line and environment for the vendor dump tool; the
dialog runs it. The password never appears in argv (visible to every
process via `ps`) or in logs:
  PostgreSQL — PGPASSWORD in the child's environment only.
  MySQL      — a 0600 temp option file passed as --defaults-extra-file,
               deleted when the dump finishes.

SSL settings come from the profile (utils/ssl_config) and map onto the
tools' own flags/env. The caller supplies host/port — the real server, or
127.0.0.1 and the local port of an SSH tunnel it opened.
"""
import os
import shutil
import tempfile
from datetime import datetime

from utils import ssl_config

# Where Homebrew / Postgres.app put the client tools on macOS. A GUI app
# launched from Finder doesn't inherit the shell's PATH, so shutil.which()
# alone misses most real installs.
SEARCH_DIRS = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/opt/homebrew/opt/libpq/bin",
    "/opt/homebrew/opt/mysql-client/bin",
    "/usr/local/opt/libpq/bin",
    "/usr/local/opt/mysql-client/bin",
    "/Applications/Postgres.app/Contents/Versions/latest/bin",
)

# (label, file extension, pg_dump -F value | None for MySQL)
PG_FORMATS = {
    "custom": ("Custom archive (pg_restore)", ".dump", "c"),
    "plain": ("Plain SQL", ".sql", "p"),
}
MYSQL_FORMATS = {
    "plain": ("Plain SQL", ".sql", None),
}

_MYSQL_SSL_MODES = {
    ssl_config.DISABLE: "DISABLED",
    ssl_config.PREFER: "PREFERRED",
    ssl_config.REQUIRE: "REQUIRED",
    ssl_config.VERIFY_CA: "VERIFY_CA",
    ssl_config.VERIFY_FULL: "VERIFY_IDENTITY",
}


def tool_name(db_type: str) -> str:
    return "mysqldump" if db_type == "mysql" else "pg_dump"


def formats(db_type: str) -> dict:
    return MYSQL_FORMATS if db_type == "mysql" else PG_FORMATS


def preference_key(db_type: str) -> str:
    return f"backup.{tool_name(db_type)}_path"


def find_binary(name: str, override: str = "") -> str | None:
    """Explicit path from preferences first, then PATH, then the usual
    macOS install locations."""
    if override:
        path = os.path.expanduser(override.strip())
        return path if os.path.isfile(path) and os.access(path, os.X_OK) else None
    found = shutil.which(name)
    if found:
        return found
    for d in SEARCH_DIRS:
        candidate = os.path.join(d, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def default_filename(config: dict, database: str, fmt: str) -> str:
    ext = formats(config.get("type", "mysql")).get(fmt, (None, ".sql"))[1]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    base = database or config.get("name") or "backup"
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in base)
    return f"{safe}-{stamp}{ext}"


def _option_file_value(value: str) -> str:
    # MySQL option files: double-quoted value, backslash escapes.
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_mysql_option_file(password: str) -> str:
    fd, path = tempfile.mkstemp(prefix="qforge-dump-", suffix=".cnf")
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, f"[client]\npassword={_option_file_value(password)}\n".encode())
    finally:
        os.close(fd)
    return path


def build_command(config: dict, binary: str, database: str, fmt: str, out_path: str,
                  host: str, port: int, tunneled: bool = False):
    """Return (argv, env_overrides, cleanup_paths). cleanup_paths must be
    deleted once the process exits (MySQL's password option file)."""
    db_type = config.get("type", "mysql")
    if fmt not in formats(db_type):
        raise ValueError(f"Unsupported format: {fmt}")
    if not database:
        raise ValueError("Pick a database to back up.")
    ssl_cfg = ssl_config.normalize(config.get("ssl"))
    password = config.get("password") or ""
    user = config.get("user") or ""

    if db_type == "mysql":
        if tunneled and ssl_cfg["mode"] == ssl_config.VERIFY_FULL:
            raise ssl_config.SslConfigError(
                "Verify CA + hostname isn't supported for MySQL through an SSH tunnel."
            )
        cleanup = []
        argv = [binary]
        if password:
            opt_file = _write_mysql_option_file(password)
            cleanup.append(opt_file)
            # Must be the first option or mysqldump rejects it.
            argv.append(f"--defaults-extra-file={opt_file}")
        argv += [
            f"--host={host}", f"--port={int(port)}", f"--user={user}",
            "--single-transaction", "--routines", "--triggers", "--events",
            "--protocol=TCP", f"--result-file={out_path}",
        ]
        mode = ssl_cfg["mode"]
        if mode in _MYSQL_SSL_MODES:
            argv.append(f"--ssl-mode={_MYSQL_SSL_MODES[mode]}")
        for key, flag in (("ca", "--ssl-ca"), ("cert", "--ssl-cert"), ("key", "--ssl-key")):
            if ssl_cfg[key] and mode != ssl_config.DISABLE:
                argv.append(f"{flag}={os.path.expanduser(ssl_cfg[key])}")
        argv += ["--databases", database]
        return argv, {}, cleanup

    # PostgreSQL
    env = {}
    if password:
        env["PGPASSWORD"] = password
    pg_ssl = ssl_config.postgres_kwargs(config.get("ssl"), real_host=config.get("host"), tunneled=tunneled)
    for key, var in (("sslmode", "PGSSLMODE"), ("sslrootcert", "PGSSLROOTCERT"),
                     ("sslcert", "PGSSLCERT"), ("sslkey", "PGSSLKEY"), ("hostaddr", "PGHOSTADDR")):
        if key in pg_ssl:
            env[var] = pg_ssl[key]
    argv = [
        binary, "-h", pg_ssl.get("host", host), "-p", str(int(port)), "-U", user,
        "-d", database, "-F", PG_FORMATS[fmt][2], "-f", out_path, "--no-password",
    ]
    return argv, env, []


def redact(argv: list[str]) -> str:
    """Command line for display. Nothing secret is in argv by design; the
    option-file path is shortened so it doesn't look like it is."""
    shown = []
    for a in argv:
        if a.startswith("--defaults-extra-file="):
            a = "--defaults-extra-file=<temp password file>"
        shown.append(a)
    return " ".join(shown)
