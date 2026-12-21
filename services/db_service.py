import re
import time
import uuid
import sqlparse
import pymysql
import pandas as pd
from utils.logger import get_logger
from utils import schema_cache
from utils import perf_metrics
from utils import ssl_config
from utils.df_export import _quote_identifier
from services import query_classifier
from services import query_cost

logger = get_logger()


def _dsskey_stub_class(paramiko_module):
    """A stand-in for paramiko.DSSKey that raises SSHException instead of
    being bare None.

    paramiko 3.0+ removed DSS/DSA key support entirely, but the pinned
    sshtunnel==0.4.0 still references `paramiko.DSSKey` unconditionally
    inside its private-key fallback loop (RSA -> DSS -> ECDSA -> Ed25519),
    which tries each key type in turn and catches `paramiko.SSHException`
    to move on to the next one. Patching `paramiko.DSSKey = None` breaks
    that fallback: if the *first* type tried (RSA) fails to parse a given
    key file, the loop falls through to the None stand-in and crashes with
    "'NoneType' object has no attribute 'from_private_key_file'" instead of
    trying ECDSA/Ed25519 next — exactly what happened for .pem files that
    aren't plain legacy RSA PEM (GitHub issue #14: a plain `id_rsa` key
    connected fine, a `.pem` key crashed with that exact error). Raising
    SSHException here instead preserves the loop's intended fallback."""
    class _RemovedDSSKey:
        @staticmethod
        def from_private_key_file(*args, **kwargs):
            raise paramiko_module.SSHException(
                "DSS/DSA keys are not supported (removed in paramiko 3.0+)"
            )
    return _RemovedDSSKey


def _ensure_dsskey_stub():
    """Idempotently patch paramiko.DSSKey with the stub above if this
    paramiko version removed DSSKey entirely."""
    import paramiko
    if not hasattr(paramiko, 'DSSKey'):
        paramiko.DSSKey = _dsskey_stub_class(paramiko)


def _lenient_read_row_from_packet(self, packet):
    """Drop-in replacement for pymysql.connections.MySQLResult's own
    row-decoder (copied from pymysql/connections.py, MIT licensed), with
    one change: a column that fails strict UTF-8 decoding falls back to
    errors='replace' instead of raising, so one bad byte in one cell shows
    up as U+FFFD instead of aborting the entire page fetch (issue #150)."""
    row = []
    for encoding, converter in self.converters:
        try:
            data = packet.read_length_coded_string()
        except IndexError:
            break
        if data is not None:
            if encoding is not None:
                try:
                    data = data.decode(encoding)
                except UnicodeDecodeError:
                    data = data.decode(encoding, errors="replace")
            if converter is not None:
                data = converter(data)
        row.append(data)
    return tuple(row)


def _ensure_lenient_mysql_decoding():
    """Idempotently patch pymysql to survive non-UTF-8-clean string columns
    (issue #150) instead of failing the whole page fetch on one bad byte.

    pymysql has no public hook for this: the `conv`/decoders connection
    param only supplies a converter that runs *after* string decoding
    already succeeded (services/db_service.py's own read of
    pymysql/connections.py's MySQLResult._get_descriptions confirms this —
    TEXT/VARCHAR columns get converter=None). The actual `data.decode(encoding)`
    call is hardcoded, strict, inside the private
    MySQLResult._read_row_from_packet. Patching that one method (rather
    than subclassing Connection/MySQLResult) covers both of pymysql's
    internal call sites that construct MySQLResult, since they all share
    this one class method.

    Guarded so a future pymysql release that reshapes this internal doesn't
    crash QForge on import — it just silently loses the lenient-decode
    behavior and pymysql's original strict behavior returns."""
    try:
        import pymysql.connections as _pymysql_connections
        if not hasattr(_pymysql_connections.MySQLResult, '_read_row_from_packet'):
            return
        _pymysql_connections.MySQLResult._read_row_from_packet = _lenient_read_row_from_packet
    except Exception as ex:
        logger.warning(f"Could not patch pymysql for lenient decoding: {ex}")


def _lenient_parse_field_descriptor(self, encoding):
    """Drop-in replacement for pymysql.connections.FieldDescriptorPacket's
    own column-metadata parser (copied from pymysql/connections.py, MIT
    licensed), with one change: a table/column identifier that fails strict
    decoding under the connection's negotiated charset falls back to
    errors='replace' instead of raising. This is the same failure mode as
    issue #150 (a legacy-charset identifier isn't clean UTF-8) but in a
    different pymysql method — #150 only patched row *values*
    (_read_row_from_packet); this one covers column/table *names*, which
    are parsed before a single row is read, so it previously aborted the
    query outright with no data shown at all."""
    def _decode(data):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            return data.decode(encoding, errors="replace")

    self.catalog = self.read_length_coded_string()
    self.db = self.read_length_coded_string()
    self.table_name = _decode(self.read_length_coded_string())
    self.org_table = _decode(self.read_length_coded_string())
    self.name = _decode(self.read_length_coded_string())
    self.org_name = _decode(self.read_length_coded_string())
    (
        self.charsetnr,
        self.length,
        self.type_code,
        self.flags,
        self.scale,
    ) = self.read_struct("<xHIBHBxx")


def _ensure_lenient_mysql_field_decoding():
    """Idempotently patch pymysql to survive non-UTF-8-clean column/table
    identifiers — see _lenient_parse_field_descriptor. Guarded the same way
    as _ensure_lenient_mysql_decoding, for the same reason."""
    try:
        import pymysql.connections as _pymysql_connections
        if not hasattr(_pymysql_connections.FieldDescriptorPacket, '_parse_field_descriptor'):
            return
        _pymysql_connections.FieldDescriptorPacket._parse_field_descriptor = _lenient_parse_field_descriptor
    except Exception as ex:
        logger.warning(f"Could not patch pymysql for lenient field decoding: {ex}")


class ReadOnlyViolation(Exception):
    """Raised when a write statement is attempted on a read-only connection.
    This is the backstop guard — always active regardless of which UI entry
    point called in, so it can't be bypassed by a new/forgotten call site."""
    pass


class TransactionError(Exception):
    """Raised on transaction-state misuse (double BEGIN, COMMIT/ROLLBACK
    with nothing open, or a connection lost while a transaction was open).
    Kept distinct from a raw driver error so the UI can show a clear
    message instead of a database-specific one."""
    pass


class DbService:

    def __init__(self):
        self.connection = None
        self.connection_name = None
        self.db_type = None  # 'mysql', 'postgresql'
        self.ssh_tunnel = None  # SSH tunnel object
        self.read_only = False
        self.in_transaction = False
        self._config = None   # stored for auto-reconnect
        # Issue #256: per-connection cache for get_columns/get_foreign_keys/
        # get_primary_keys/get_indexes, keyed by (kind, table_name). These
        # are called repeatedly for the same table from many independent
        # places (ERD, Schema Compare, table view, FK filter chips,
        # dependency analyzer) with no sharing today — each pays a fresh
        # SHOW/information_schema round-trip. Cleared wherever the table
        # namespace this connection sees could have changed: connect(),
        # select_db(), set_schema(), and any schema-changing statement this
        # connection runs (_invalidate_schema_cache_if_ddl).
        self._metadata_cache = {}

    def _cached_metadata(self, kind: str, table_name: str, fetch):
        key = (kind, table_name)
        if key not in self._metadata_cache:
            self._metadata_cache[key] = fetch()
        return self._metadata_cache[key]

    def clear_metadata_cache(self):
        self._metadata_cache = {}

    def _q(self, identifier: str) -> str:
        """Quote *identifier* (table/column/index name) for this
        connection's dialect, escaping any embedded quote char the same way
        utils/df_export._quote_identifier does for exported SQL (issue
        #114) — table/column names ultimately come from the connected
        database's own schema metadata, which a crafted or compromised
        database can put anything into."""
        return _quote_identifier(identifier, "mysql" if self.db_type == "mysql" else "postgresql")

    def _guard(self, sql: str):
        """Raise ReadOnlyViolation if *sql* contains a write statement and
        this connection is read-only. No-op otherwise. Classifies the
        actual SQL text (not which public method was called), since
        execute_query()/execute_update() will both run any statement."""
        if not self.read_only:
            return
        for stmt in query_classifier.split_statements(sql):
            c = query_classifier.classify(stmt)
            if c.kind in query_classifier.READ_ONLY_BLOCKED_KINDS:
                raise ReadOnlyViolation(
                    f"This connection is read-only — blocked: {stmt[:200]}"
                )

    def begin_transaction(self):
        """Start a manual transaction, turning off this connection's
        per-statement autocommit until commit_transaction()/
        rollback_transaction() is called. Dialect-specific: MySQL and
        PostgreSQL drivers autocommit by default (see connect()), so
        starting a manual transaction means explicitly disabling that."""
        if not self.connection:
            raise TransactionError("No active database connection.")
        if self.in_transaction:
            raise TransactionError("A transaction is already open on this connection.")

        if self.db_type == "mysql":
            self.connection.autocommit(False)
            with self.connection.cursor() as cur:
                cur.execute("BEGIN")
        elif self.db_type == "postgresql":
            self.connection.autocommit = False
        else:
            raise TransactionError(f"Transactions are not supported for {self.db_type}")

        self.in_transaction = True

    def commit_transaction(self):
        """Commit the open manual transaction and restore autocommit."""
        if not self.in_transaction:
            raise TransactionError("No open transaction to commit.")
        self.connection.commit()
        self._restore_autocommit()
        self.in_transaction = False

    def rollback_transaction(self):
        """Roll back the open manual transaction and restore autocommit."""
        if not self.in_transaction:
            raise TransactionError("No open transaction to roll back.")
        self.connection.rollback()
        self._restore_autocommit()
        self.in_transaction = False

    def _restore_autocommit(self):
        """Undo the autocommit=False set by begin_transaction() for
        drivers that need it explicitly re-enabled (MySQL/PostgreSQL)."""
        if self.db_type == "mysql":
            self.connection.autocommit(True)
        elif self.db_type == "postgresql":
            self.connection.autocommit = True

    def connect(self, config):
        """Connect to database based on type"""

        self.clear_metadata_cache()
        db_type = config.get("type", "mysql").lower()
        self.db_type = db_type
        self.read_only = bool(config.get("read_only"))
        self.in_transaction = False

        logger.info(f"Connecting to {db_type} database: {config['name']}")

        _connect_t0 = time.perf_counter()
        if db_type == "mysql":
            self._connect_mysql(config)
        elif db_type == "postgresql":
            self._connect_postgresql(config)
        else:
            raise Exception(f"Unsupported database type: {db_type}")
        perf_metrics.record("database", "db_connect", (time.perf_counter() - _connect_t0) * 1000)

        self.connection_name = config["name"]
        self._config = config   # save for reconnect
        logger.info(f"Successfully connected to {db_type} database")
        return self.connection
    
    def _connect_mysql(self, config):
        """Connect to MySQL database"""
        _ensure_lenient_mysql_decoding()
        _ensure_lenient_mysql_field_decoding()
        # Check if SSH tunnel is needed
        ssh_tunnel_config = config.get("ssh_tunnel", {"enabled": False})
        
        tunneled = bool(ssh_tunnel_config.get("enabled", False))
        # Issue #351: resolved before the tunnel opens, so a missing cert
        # file or an unsupported combination fails without any network I/O.
        ssl_kwargs = ssl_config.mysql_kwargs(config.get("ssl"), tunneled=tunneled)

        if tunneled:
            host, port = self._setup_ssh_tunnel(ssh_tunnel_config, config["host"], config["port"])
        else:
            host = config["host"]
            port = config["port"]
        
        # Database is optional - can connect without specifying one
        connect_params = {
            "host": host,
            "port": port,
            "user": config["user"],
            "password": config["password"],
            "cursorclass": pymysql.cursors.DictCursor,
            "autocommit": True,
            # Prevent pymysql from timing out long-running queries.
            # read_timeout / write_timeout are the client-side socket limits.
            # 3600 = 1 hour — matches what TablePlus and DBeaver use.
            "read_timeout": 3600,
            "write_timeout": 3600,
            "connect_timeout": 30,
        }
        
        # Only add database if provided
        if config.get("database"):
            connect_params["database"] = config["database"]
        connect_params.update(ssl_kwargs)
        
        self.connection = pymysql.connect(**connect_params)
        if ssl_config.is_enforced(config.get("ssl")):
            self._require_mysql_tls()

        if not self._apply_mysql_session_setup(self.connection, config.get("read_only")):
            logger.warning("MySQL session read-only was NOT applied on connect")

    def _apply_mysql_session_setup(self, conn, read_only):
        """Post-connect MySQL session setup, shared by connect() and the
        streaming discard path (a re-opened connection loses all of it).
        Timeouts are best-effort. Returns False only if *read_only* was
        requested and could not be applied."""
        # Push session-level timeouts on the server side so net_read_timeout
        # (default 30 s) and wait_timeout don't kill long queries.
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SET SESSION net_read_timeout=3600, "
                    "net_write_timeout=3600, "
                    "wait_timeout=28800, "
                    "interactive_timeout=28800"
                )
        except Exception as ex:
            logger.debug(f"Non-fatal: failed to set session timeouts: {ex}")

        if read_only:
            try:
                with conn.cursor() as cur:
                    cur.execute("SET SESSION TRANSACTION READ ONLY")
            except Exception as ex:
                logger.warning(f"Failed to set MySQL session read-only: {ex}")
                return False
        return True

    def _connect_postgresql(self, config):
        """Connect to PostgreSQL database"""
        try:
            import psycopg2
            import psycopg2.extras

            # Check if SSH tunnel is needed
            ssh_tunnel_config = config.get("ssh_tunnel", {"enabled": False})
            tunneled = bool(ssh_tunnel_config.get("enabled", False))
            # Issue #351 — see the MySQL path above. Tunnel-aware so
            # verify-full still checks the real hostname (host/hostaddr).
            ssl_kwargs = ssl_config.postgres_kwargs(
                config.get("ssl"), real_host=config.get("host"), tunneled=tunneled,
            )

            if tunneled:
                host, port = self._setup_ssh_tunnel(ssh_tunnel_config, config["host"], config["port"])
            else:
                host = config["host"]
                port = config["port"]

            # Database is optional for PostgreSQL too
            connect_params = {
                "host": host,
                "port": port,
                "user": config["user"],
                "password": config["password"],
                # Without this, a stalled/unreachable server hangs the
                # caller on the OS's default TCP timeout instead of failing
                # with a message — matches MySQL's connect_timeout above.
                "connect_timeout": 30,
            }

            # Only add database if provided
            if config.get("database"):
                connect_params["database"] = config["database"]
            connect_params.update(ssl_kwargs)

            # A proxy/access-broker in front of the real server (rather than
            # Postgres itself) can hand back a socket that completes the
            # handshake and then dies before its first real command — seen
            # in practice as "server closed the connection unexpectedly" on
            # the very next statement. Each fresh TCP connection through such
            # a proxy is a new roll of the dice on which backend answers it,
            # so a retry (a genuinely new connection, not a retry on the same
            # dead socket) is usually enough to land on a live one. The
            # SELECT 1 probe exists purely to surface that failure here,
            # inside the retry loop, instead of letting a "successfully
            # connected" connection die on the caller's first real query.
            last_err = None
            for attempt in range(1, 4):
                try:
                    self.connection = psycopg2.connect(**connect_params)
                    self.connection.autocommit = True
                    with self.connection.cursor() as cur:
                        cur.execute("SELECT 1")
                    last_err = None
                    break
                except Exception as ex:
                    last_err = ex
                    try:
                        self.connection.close()
                    except Exception:
                        pass
                    self.connection = None
                    if attempt < 3:
                        logger.warning(
                            f"PostgreSQL connect attempt {attempt} failed "
                            f"({ex}) — retrying"
                        )
                        time.sleep(0.5)
            if last_err is not None:
                raise last_err

            # A Postgres database can hold many schemas beyond the 'public'
            # default (get_tables/get_views/etc. below all key off
            # current_schema()) — config["schema"] lets a connection profile
            # pin one, set here via search_path so every later query on this
            # connection resolves unqualified names against it.
            if config.get("schema"):
                try:
                    with self.connection.cursor() as cur:
                        cur.execute(
                            f"SET search_path TO {self._q(config['schema'])}, public"
                        )
                except Exception as ex:
                    logger.warning(f"Failed to set PostgreSQL search_path: {ex}")

            if config.get("read_only"):
                try:
                    self.connection.set_session(readonly=True)
                except Exception as ex:
                    logger.warning(f"Failed to set PostgreSQL session read-only: {ex}")
        except ImportError:
            raise Exception("psycopg2 not installed. Run: pip install psycopg2-binary")

    def _require_mysql_tls(self):
        """Fail the connect if a Require/Verify-mode MySQL session ended up
        unencrypted (issue #351). pymysql only starts TLS when the server
        advertises it, so a server without TLS would otherwise be used in
        plaintext with no error."""
        cipher = ""
        try:
            with self.connection.cursor() as cur:
                cur.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
                row = cur.fetchone() or {}
                cipher = row.get("Value") or ""
        except Exception as ex:
            logger.warning(f"Could not confirm MySQL TLS status: {ex}")
        if not cipher:
            try:
                self.connection.close()
            except Exception:
                pass
            self.connection = None
            raise ssl_config.SslConfigError(
                "The server did not negotiate TLS, but this connection's SSL "
                "mode requires it. Check that SSL is enabled on the server."
            )

    def _setup_ssh_tunnel(self, ssh_config, db_host, db_port):
        """Setup SSH tunnel and return local host/port"""
        try:
            from sshtunnel import SSHTunnelForwarder
            import os

            try:
                _ensure_dsskey_stub()
            except ImportError as ex:
                logger.debug(f"paramiko DSSKey patch skipped: {ex}")

            ssh_host = ssh_config.get("host")
            ssh_port = ssh_config.get("port", 22)
            ssh_user = ssh_config.get("user")
            ssh_password = ssh_config.get("password", "")
            ssh_key_path = ssh_config.get("key_path", "")
            use_key = ssh_config.get("use_key", False)
            
            logger.info(f"Setting up SSH tunnel: use_key={use_key}, key_path={ssh_key_path}")
            
            # Use key or password authentication
            if use_key and ssh_key_path and ssh_key_path.strip():
                # Expand user path if needed (~/.ssh/id_rsa -> /Users/username/.ssh/id_rsa)
                ssh_key_path = os.path.expanduser(ssh_key_path.strip())
                
                # Verify key file exists
                if not os.path.exists(ssh_key_path):
                    raise Exception(f"SSH key file not found: {ssh_key_path}")
                
                logger.info(f"Using SSH key authentication with: {ssh_key_path}")
                
                self.ssh_tunnel = SSHTunnelForwarder(
                    (ssh_host, ssh_port),
                    ssh_username=ssh_user,
                    ssh_private_key=ssh_key_path,
                    remote_bind_address=(db_host, db_port)
                )
            elif ssh_password:
                logger.info(f"Using SSH password authentication")
                self.ssh_tunnel = SSHTunnelForwarder(
                    (ssh_host, ssh_port),
                    ssh_username=ssh_user,
                    ssh_password=ssh_password,
                    remote_bind_address=(db_host, db_port)
                )
            else:
                raise Exception("SSH tunnel requires either password or private key")
            
            self.ssh_tunnel.start()
            logger.info(f"SSH tunnel established to {ssh_host}:{ssh_port} -> localhost:{self.ssh_tunnel.local_bind_port}")
            
            # Return localhost and local bind port
            return '127.0.0.1', self.ssh_tunnel.local_bind_port
            
        except ImportError:
            raise Exception("sshtunnel not installed. Run: pip install sshtunnel")
        except Exception as ex:
            logger.error(f"SSH tunnel setup failed: {str(ex)}")
            raise Exception(f"SSH tunnel failed: {str(ex)}")

    def disconnect(self):

        if self.connection:
            logger.info(f"Disconnecting from database: {self.connection_name}")
            self.connection.close()

        self.connection = None
        self.in_transaction = False

        # Close SSH tunnel if active
        if self.ssh_tunnel:
            try:
                self.ssh_tunnel.stop()
                logger.info("SSH tunnel closed")
            except Exception as ex:
                logger.error(f"Error closing SSH tunnel: {str(ex)}")
            self.ssh_tunnel = None

    def _is_connection_error(self, ex):
        """Return True if the exception looks like a dropped/lost connection."""
        msg = str(ex).lower()
        # pymysql's signature for "this connection object is already
        # closed" — an empty-message, zero-code error, not a phrase.
        if msg in ("(0, '')", "0", ""):
            return True
        keywords = (
            'lost connection', 'server has gone away', 'broken pipe',
            'connection reset', 'interface error',
            'server closed', 'operationalerror', 'not connected',
            'connection refused', 'timed out',
        )
        # Issue #220: matched literal 'connection closed' before, which
        # missed psycopg2's actual "connection already closed" — matching
        # both words independently (in order) survives that kind of
        # word-order/insertion variant instead of needing every driver's
        # exact phrasing enumerated.
        return ('connection' in msg and 'closed' in msg) or any(k in msg for k in keywords)

    def kill_current_query(self):
        """Best-effort: kill the running query on the server side.

        MySQL — opens a second connection and sends KILL QUERY <thread_id>
        (MySQL connections have no in-band cancel mechanism, so this needs
        a separate connection to issue it from).

        PostgreSQL — psycopg2's Connection.cancel() sends a real cancel
        request (libpq PQcancel, using the connection's own cancellation
        key) over its own short-lived socket. It's specifically designed
        to be called from another thread while the connection is blocked
        inside a query — e.g. genuinely stuck waiting on a row/table lock
        held by another session — so this actually interrupts the server
        side (issue #295) instead of only the worker thread giving up on
        waiting for a response that was never coming.

        Others — no-op (the cancel flag in the worker thread still stops
        the UI from waiting, but doesn't interrupt the server side).
        """
        if not self.connection:
            return
        if self.db_type == "mysql":
            try:
                import pymysql
                thread_id = self.connection.thread_id()
                # Open a short-lived kill connection using the same config
                kc = pymysql.connect(
                    host=self._config.get("host", "127.0.0.1"),
                    port=int(self._config.get("port", 3306)),
                    user=self._config.get("user", ""),
                    password=self._config.get("password", ""),
                    database=self._config.get("database", ""),
                    connect_timeout=3,
                    **ssl_config.mysql_kwargs(self._config.get("ssl")),
                )
                with kc.cursor() as cur:
                    cur.execute(f"KILL QUERY {thread_id}")
                kc.close()
                logger.info(f"Sent KILL QUERY {thread_id}")
            except Exception as ex:
                logger.warning(f"kill_current_query failed (non-fatal): {ex}")
        elif self.db_type == "postgresql":
            try:
                self.connection.cancel()
                logger.info("Sent Postgres query cancel request")
            except Exception as ex:
                logger.warning(f"kill_current_query (postgres) failed (non-fatal): {ex}")

    def _reconnect(self, config=None):
        """Re-establish the connection using *config*, or the previously
        stored config if not given (the automatic-retry-after-a-dropped-
        connection path, where nothing about the profile has changed)."""
        config = config or self._config
        if not config:
            raise Exception("No connection config stored — cannot reconnect")
        logger.info(f"Attempting reconnect to {self.connection_name}...")
        # Close cleanly first
        try:
            if self.connection:
                self.connection.close()
        except Exception:
            pass
        self.connection = None
        # Re-open SSH tunnel if needed
        if self.ssh_tunnel:
            try:
                self.ssh_tunnel.stop()
            except Exception:
                pass
            self.ssh_tunnel = None
        self.connect(config)
        logger.info("Reconnect successful")

    def select_db(self, database: str):
        """Point the live connection at *database* (MySQL only — Postgres
        connections are bound to one database for their lifetime).
        Callers use this instead of `self.connection.select_db(...)`
        directly because that bypasses the reconnect-on-drop retry
        execute_query() gets for free — a connection that went stale (idle
        timeout, dropped tunnel) would otherwise fail select_db() outright
        and leave the switch permanently stuck."""
        if self.connection:
            try:
                self.connection.select_db(database)
                self.clear_metadata_cache()  # different database == different table namespace
                return
            except Exception as ex:
                if not self._is_connection_error(ex):
                    raise
        self._reconnect(dict(self._config, database=database))

    def is_connected(self):
        """Check if connected by opening a *separate* short-lived connection.
        Never touches self.connection so it cannot corrupt a running query's
        packet sequence."""
        if not self._config or not self.connection:
            return False
        try:
            if self.db_type == "mysql":
                import pymysql as _pm
                kc = _pm.connect(
                    host=self._config.get("host", "127.0.0.1"),
                    port=int(self._config.get("port", 3306)),
                    user=self._config.get("user", ""),
                    password=self._config.get("password", ""),
                    connect_timeout=5,
                    **ssl_config.mysql_kwargs(self._config.get("ssl")),
                )
                kc.close()
                return True
            elif self.db_type == "postgresql":
                import psycopg2 as _pg
                kc = _pg.connect(
                    host=self._config.get("host", "127.0.0.1"),
                    port=int(self._config.get("port", 5432)),
                    user=self._config.get("user", ""),
                    password=self._config.get("password", ""),
                    connect_timeout=5,
                    **ssl_config.postgres_kwargs(self._config.get("ssl")),
                )
                kc.close()
                return True
            else:
                return False
        except Exception:
            return False

    def _transaction_kind(self, query: str) -> str | None:
        """Return 'BEGIN'/'COMMIT'/'ROLLBACK' if *query* is exactly one
        transaction-control statement (however the user wrote it — typed
        directly in the editor or via the Begin/Commit/Rollback buttons),
        else None. Keeping this the single detection point means
        in_transaction stays accurate regardless of entry point."""
        stmts = query_classifier.split_statements(query)
        if len(stmts) != 1:
            return None
        kind = query_classifier.classify(stmts[0]).kind
        return kind if kind in query_classifier.TRANSACTION_KINDS else None

    def _run_transaction_kind(self, kind: str):
        """Execute a detected transaction-control statement and return a
        status DataFrame, matching the existing DML-feedback shape used by
        _execute_query_raw's 'Query OK, rows affected' rows."""
        if kind == "BEGIN":
            self.begin_transaction()
            status = "Started"
        elif kind == "COMMIT":
            self.commit_transaction()
            status = "Committed"
        else:
            self.rollback_transaction()
            status = "Rolled back"
        return pd.DataFrame([{"Transaction": status}])

    def execute_query(self, query, max_rows=None):
        """Execute a SELECT query and return results as DataFrame.

        max_rows: if given, stop fetching after this many rows. The result
        is streamed (MySQL: unbuffered SSDictCursor; PostgreSQL: a named
        server-side cursor for a single read-only SELECT/WITH/VALUES/TABLE
        statement, client-side cursor otherwise) so at most max_rows+1
        rows are pulled off the wire, instead of the driver buffering the
        whole result before fetchmany() trims it. The returned
        DataFrame carries df.attrs['truncated'] = True when more rows
        existed than were fetched. None (default) fetches everything, for
        callers like exports that need the full result."""

        if not self.connection:
            raise Exception("No active database connection")

        self._guard(query)

        tx_kind = self._transaction_kind(query)
        if tx_kind:
            return self._run_transaction_kind(tx_kind)

        try:
            result = self._execute_query_raw(query, max_rows)
        except Exception as ex:
            if self._is_connection_error(ex):
                if self.in_transaction:
                    self.in_transaction = False
                    self._reconnect()
                    raise TransactionError(
                        "Connection was lost while a transaction was open — "
                        "it was rolled back. Reconnected; please retry."
                    ) from ex
                logger.warning(f"Connection lost during query, reconnecting... ({ex})")
                self._reconnect()
                result = self._execute_query_raw(query, max_rows)
            else:
                raise

        # A single-statement Run (the common case for ad-hoc DDL — Run All
        # is the only path that routes a detected write through
        # execute_update(), which already did this) went entirely through
        # this read path with no schema-cache invalidation at all (issue
        # #290/#291): typing one ALTER TABLE and hitting plain Run left
        # both the on-disk schema cache and every connection's in-memory
        # metadata cache silently stale until an explicit Refresh Schema.
        self._invalidate_schema_cache_if_ddl(query)
        return result

    def execute_multi_query(self, script: str, max_rows=None) -> list[tuple[str, object, object]]:
        """Split *script* into statements, execute each. Returns list of
        (label, DataFrame|int|Exception, CostEstimate|None) tuples, one per
        statement: a SELECT produces its result DataFrame, a write produces
        the affected-row count (int, possibly 0), and a statement that
        raised produces the Exception — the caller (ConnectionPanel.
        _on_query_multi_done) uses this to show every statement's own
        outcome as its own result tab, not just the SELECTs. The cost slot
        is a best-effort, plan-only EXPLAIN estimate (same one the single-
        statement path emits for the status-bar badge) — None for writes,
        for a statement whose own EXPLAIN failed, or for a read that itself
        raised (nothing to estimate a plan for if it never got that far).

        Routes each statement by its real classification (not a first-
        keyword guess), so a write hidden behind a leading comment or
        wrapped in a `WITH` CTE is routed to execute_update() — and
        therefore still passes through self._guard() — instead of silently
        being treated as a read.
        """
        results: list[tuple[str, object, object]] = []
        stmts = query_classifier.split_statements(script)
        for stmt in stmts:
            label = stmt[:40].replace("\n", " ").strip() + ("…" if len(stmt) > 40 else "")
            if query_classifier.classify(stmt).is_write:
                try:
                    affected = self.execute_update(stmt)
                    results.append((label, affected, None))
                except Exception as ex:
                    results.append((label, ex, None))
            else:
                cost = None
                try:
                    cost = query_cost.estimate_cost(self, stmt)
                    if cost.error:
                        cost = None
                except Exception:
                    cost = None
                try:
                    df = self.execute_query(stmt, max_rows=max_rows)
                    results.append((label, df, cost))
                except Exception as ex:
                    results.append((label, ex, None))
        return results

    def get_foreign_keys(self, table_name: str) -> list[dict]:
        """Return FK definitions for *table_name*.
        Each dict has keys: column, ref_table, ref_column.
        Cached per connection (issue #256) — see _cached_metadata.
        """
        return self._cached_metadata("foreign_keys", table_name,
                                      lambda: self._fetch_foreign_keys(table_name))

    def _fetch_foreign_keys(self, table_name: str) -> list[dict]:
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME
                    FROM information_schema.KEY_COLUMN_USAGE
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = %s
                      AND REFERENCED_TABLE_NAME IS NOT NULL
                """, (table_name,))
                rows = cursor.fetchall()
                cursor.close()
                return [{"column": list(r.values())[0],
                         "ref_table": list(r.values())[1],
                         "ref_column": list(r.values())[2]} for r in rows]
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT kcu.column_name,
                           ccu.table_name  AS ref_table,
                           ccu.column_name AS ref_column
                    FROM information_schema.table_constraints tc
                    JOIN information_schema.key_column_usage kcu
                         ON tc.constraint_name = kcu.constraint_name
                    JOIN information_schema.constraint_column_usage ccu
                         ON ccu.constraint_name = tc.constraint_name
                    WHERE tc.constraint_type = 'FOREIGN KEY'
                      AND tc.table_name = %s
                """, (table_name,))
                rows = cursor.fetchall()
                cursor.close()
                return [{"column": r[0], "ref_table": r[1], "ref_column": r[2]} for r in rows]
        except Exception:
            pass
        return []

    def get_primary_keys(self, table_name: str) -> list[str]:
        """Return the primary-key column name(s) for *table_name*, in key
        order. Empty list if the table has no primary key or on failure.
        Cached per connection (issue #256) — see _cached_metadata."""
        return self._cached_metadata("primary_keys", table_name,
                                      lambda: self._fetch_primary_keys(table_name))

    def _fetch_primary_keys(self, table_name: str) -> list[str]:
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute(f"SHOW KEYS FROM {self._q(table_name)} WHERE Key_name = 'PRIMARY'")
                rows = cursor.fetchall()
                cursor.close()
                rows.sort(key=lambda r: r["Seq_in_index"])
                return [r["Column_name"] for r in rows]
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT a.attname
                    FROM pg_index i
                    JOIN pg_attribute a
                         ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
                    WHERE i.indrelid = %s::regclass AND i.indisprimary
                    ORDER BY array_position(i.indkey, a.attnum)
                """, (table_name,))
                rows = cursor.fetchall()
                cursor.close()
                return [r[0] for r in rows]
        except Exception:
            pass
        return []

    _MYSQL_ENUM_RE = re.compile(r"^enum\((.*)\)$", re.IGNORECASE)
    _MYSQL_ENUM_ITEM_RE = re.compile(r"'((?:[^']|'')*)'")

    def get_enum_values(self, table_name: str, column: str) -> list[str] | None:
        """Real allowed-value set for an ENUM-typed *column*, or None if it
        isn't one (issue #211). MySQL's `Type` string already spells the
        values out (`enum('a','b')`) — no extra query. Postgres enums are a
        named type (`udt_name`), so the labels live in `pg_enum`."""
        try:
            columns = self.get_columns(table_name)
            col = next((c for c in columns if c.get("Field") == column), None)
            if not col:
                return None
            if self.db_type == "mysql":
                m = self._MYSQL_ENUM_RE.match((col.get("Type") or "").strip())
                if not m:
                    return None
                return [item.replace("''", "'") for item in self._MYSQL_ENUM_ITEM_RE.findall(m.group(1))]
            elif self.db_type == "postgresql":
                if (col.get("Type") or "") != "USER-DEFINED":
                    return None
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT e.enumlabel
                    FROM pg_enum e
                    JOIN pg_type t ON t.oid = e.enumtypid
                    WHERE t.typname = %s
                    ORDER BY e.enumsortorder
                """, (col.get("udt_name"),))
                rows = [r[0] for r in cursor.fetchall()]
                cursor.close()
                return rows or None
        except Exception:
            pass
        return None

    _CHECK_IN_RE = re.compile(
        r"[`\"]?(\w+)[`\"]?\s*(?:=\s*ANY\s*\(\s*ARRAY\s*\[(.*?)\]|IN\s*\((.*?)\))",
        re.IGNORECASE | re.DOTALL,
    )
    _CHECK_ITEM_RE = re.compile(r"'((?:[^']|'')*)'")

    def get_check_constraint_values(self, table_name: str) -> dict[str, list[str]]:
        """Best-effort {column: [allowed values]} for simple
        `col IN ('a','b',...)` / `col = ANY (ARRAY['a','b',...])` shaped
        CHECK constraints (issue #211) — anything more complex (ranges,
        multi-column, regex) is silently skipped, never raised, and that
        column just falls back to today's generic generation."""
        result: dict[str, list[str]] = {}
        try:
            cursor = self.connection.cursor()
            if self.db_type == "mysql":
                cursor.execute("""
                    SELECT cc.CHECK_CLAUSE
                    FROM information_schema.CHECK_CONSTRAINTS cc
                    JOIN information_schema.TABLE_CONSTRAINTS tc
                         ON tc.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
                        AND tc.CONSTRAINT_SCHEMA = cc.CONSTRAINT_SCHEMA
                    WHERE tc.TABLE_SCHEMA = DATABASE() AND tc.TABLE_NAME = %s
                """, (table_name,))
                clauses = [r["CHECK_CLAUSE"] for r in cursor.fetchall()]
            elif self.db_type == "postgresql":
                cursor.execute("""
                    SELECT pg_get_constraintdef(oid)
                    FROM pg_constraint
                    WHERE conrelid = %s::regclass AND contype = 'c'
                """, (table_name,))
                clauses = [r[0] for r in cursor.fetchall()]
            else:
                clauses = []
            cursor.close()
            for clause in clauses:
                m = self._CHECK_IN_RE.search(clause or "")
                if not m:
                    continue
                column, items_src = m.group(1), (m.group(2) or m.group(3) or "")
                values = [v.replace("''", "'") for v in self._CHECK_ITEM_RE.findall(items_src)]
                if values:
                    result[column] = values
        except Exception:
            return {}
        return result

    def get_estimated_row_count(self, table_name: str) -> int | None:
        """Fast, stats-based row-count estimate — reads catalog metadata
        instead of scanning the table, so it stays instant on tables too
        big for a real COUNT(*) to be worth blocking on. None if this
        dialect has no such stat (caller should fall back to COUNT(*))."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TABLE_ROWS FROM information_schema.TABLES
                    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s
                """, (table_name,))
                row = cursor.fetchone()
                cursor.close()
                if row is not None:
                    val = row["TABLE_ROWS"] if isinstance(row, dict) else row[0]
                    return int(val) if val is not None else None
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("SELECT reltuples::bigint FROM pg_class WHERE oid = %s::regclass", (table_name,))
                row = cursor.fetchone()
                cursor.close()
                if row is not None and row[0] is not None:
                    return max(0, int(row[0]))
        except Exception:
            pass
        return None

    def get_generated_columns(self, table_name: str) -> list[str]:
        """Column names that are computed (`GENERATED ALWAYS AS`/STORED or
        VIRTUAL) and therefore can't appear in an INSERT column list (issue
        #160). Empty list — not an error — on any dialect/version that
        doesn't expose this, meaning "believed to have none"."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute(f"SHOW COLUMNS FROM {self._q(table_name)}")
                rows = cursor.fetchall()
                cursor.close()
                return [r["Field"] for r in rows if "GENERATED" in (r.get("Extra") or "").upper()]
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = %s AND is_generated = 'ALWAYS'",
                    (table_name,),
                )
                rows = cursor.fetchall()
                cursor.close()
                return [r[0] for r in rows]
        except Exception:
            pass
        return []

    def bump_sequence_for_column(self, table_name: str, column: str) -> bool:
        """After inserting rows with an explicit value for an
        identity/serial column (issue #215's dependency-ordered mock data
        generation gives a parent table's PK explicit values so children
        can reference them before the parent is committed), make sure the
        column's sequence won't hand out a colliding value on the next
        auto-assigned insert.

        Postgres only: unlike MySQL's AUTO_INCREMENT, an explicit INSERT
        into a serial/identity column does *not* advance its backing
        sequence, so a later auto-assigned insert could collide with a
        value we just wrote. MySQL self-adjusts its AUTO_INCREMENT
        counter up on an explicit higher value, so nothing to do there
        (returns True immediately).

        Never raises — this is best-effort and must not block the
        generation flow it runs after. Returns False on failure (issue
        #293) so the caller can surface it instead of the collision risk
        failing completely silently; a caller that doesn't care can
        still ignore the return value."""
        if self.db_type != "postgresql":
            return True
        try:
            cursor = self.connection.cursor()
            cursor.execute(
                "SELECT setval(pg_get_serial_sequence(%s, %s), "
                f"(SELECT COALESCE(MAX({self._q(column)}), 1) FROM {self._q(table_name)}))",  # nosec B608 -- identifiers quoted/escaped via self._q(); table/column names are parameterized separately for pg_get_serial_sequence()
                (table_name, column),
            )
            cursor.close()
            return True
        except Exception as ex:
            logger.debug(f"bump_sequence_for_column failed for {table_name}.{column}: {ex}")
            return False

    def content_select_list(self, table_name: str) -> str:
        """Column list for a content-export `SELECT`, with generated
        columns excluded (issue #160) — they can't appear in the INSERT
        statements built from that data anyway, so there's no point
        exporting them. `"*"` when the table has none (or the dialect can't
        tell)."""
        generated = set(self.get_generated_columns(table_name))
        if not generated:
            return "*"
        cols = [self._q(c["Field"]) for c in self.get_columns(table_name) if c["Field"] not in generated]
        return ", ".join(cols) if cols else "*"

    def _decode_mysql_bit_columns(self, cursor, rows):
        """MySQL BIT(n) columns — the standard way to store a boolean flag
        in a lot of schemas (`enabled BIT(1)`, etc.) — come back from
        pymysql as raw *bytes* (b'\\x00'/b'\\x01' for BIT(1)), since pymysql
        has no built-in converter for FIELD_TYPE.BIT. Left alone, that
        bytes value later gets displayed and exported the same way a
        genuine BLOB column is: as a hex string ("00"/"01" instead of a
        plain "0"/"1", issue #278) — converts each BIT column's value in
        every row, in place, to the plain Python int MySQL itself reports
        when you CAST(... AS UNSIGNED) a BIT value."""
        bit_cols = [d[0] for d in cursor.description if d[1] == pymysql.FIELD_TYPE.BIT]
        if not bit_cols:
            return rows
        for row in rows:
            for col in bit_cols:
                value = row.get(col)
                if isinstance(value, (bytes, bytearray)):
                    row[col] = int.from_bytes(value, byteorder="big")
        return rows

    # TINYINT/SMALLINT/MEDIUMINT/INT/BIGINT, plus BIT (already decoded to a
    # plain int above by the time this runs) — every MySQL column type that
    # comes back from pymysql as a Python int rather than Decimal/float.
    _MYSQL_INT_FIELD_TYPES = frozenset({
        pymysql.FIELD_TYPE.TINY, pymysql.FIELD_TYPE.SHORT, pymysql.FIELD_TYPE.INT24,
        pymysql.FIELD_TYPE.LONG, pymysql.FIELD_TYPE.LONGLONG, pymysql.FIELD_TYPE.BIT,
    })

    def _use_nullable_int_dtype(self, description, df):
        """A MySQL integer column that has even one NULL value forces
        pandas to promote the *whole* column to float64 when building a
        DataFrame from row dicts — plain Python int has no NaN
        representation, so pandas falls back to float, and NULL becomes
        NaN. Every other value in that column then displays with a
        spurious ".0" (issue #279) even though nothing about the column is
        actually decimal — e.g. a nullable BIGINT foreign key showing
        "1.0"/"2.0" instead of "1"/"2" the moment any row in the page has
        it NULL. Casting those columns to pandas' nullable Int64 dtype
        instead keeps NULL as pd.NA (already handled identically to NaN by
        every isna()/isna()-style check elsewhere) without the float
        fallback. DECIMAL/FLOAT/DOUBLE columns are a different FIELD_TYPE
        (and pymysql already returns them as Decimal/float, not int) so
        they're untouched — genuinely decimal data keeps showing as
        decimal."""
        int_cols = [d[0] for d in description if d[1] in self._MYSQL_INT_FIELD_TYPES]
        for col in int_cols:
            if col not in df.columns:
                continue
            try:
                df[col] = df[col].astype("Int64")
            except (TypeError, ValueError, OverflowError):
                # A value didn't actually fit (shouldn't happen for a
                # column MySQL itself declared integer) — leave as pandas
                # inferred it rather than lose the data.
                pass
        return df

    def _fetch_rows(self, cursor, max_rows):
        """fetchall(), or fetchmany(max_rows) with one extra row peeked to
        detect truncation without pulling the whole result set first."""
        if max_rows is None:
            return cursor.fetchall(), False
        rows = cursor.fetchmany(max_rows + 1)
        return rows[:max_rows], len(rows) > max_rows

    def stream_table_rows(self, table_name: str, chunk_size: int = 2000):
        """Yield (columns, rows) chunks for `SELECT * FROM table_name`, read
        via cursor.fetchmany() instead of execute_query()'s fetchall() —
        exports use this so memory and time-to-first-byte don't scale with
        table size (issue #158). `rows` is a list of plain tuples in column
        order regardless of dialect (mysql's cursor yields dicts, postgres
        yields tuples already).

        Uses this DbService's own connection directly, with no reconnect
        logic — callers exporting in the background should pass a dedicated
        DbService instance (as `_run_query_in_tab` already does for ad-hoc
        queries) rather than sharing the interactive connection used for
        schema browsing.
        """
        if not self.connection:
            raise Exception("No active database connection")
        cursor = self.connection.cursor()
        try:
            cursor.execute(f"SELECT * FROM {self._q(table_name)}")  # nosec B608 -- identifier quoted/escaped via self._q()
            columns = [d[0] for d in cursor.description]
            while True:
                rows = cursor.fetchmany(chunk_size)
                if not rows:
                    break
                if self.db_type == "mysql":
                    rows = self._decode_mysql_bit_columns(cursor, rows)
                yield columns, [tuple(r.values()) if isinstance(r, dict) else tuple(r) for r in rows]
        finally:
            cursor.close()

    def _execute_mysql_streaming(self, query, max_rows, current_db=None):
        """max_rows path for MySQL: an unbuffered SSDictCursor so only
        max_rows+1 rows are read off the socket instead of the whole result.

        An unbuffered result must be fully consumed before the connection
        can run another statement, and SSCursor.close() would read-and-
        discard every remaining row (defeating the purpose, and hanging on
        huge results). So when the result was truncated (or fetching
        failed) the connection is discarded instead: the socket is dropped
        without reading, which makes the server abort the query, and the
        same connection object is re-opened via ping(reconnect=True) against
        the same host/port (i.e. the live SSH tunnel's local port, so the
        tunnel is left alone). KILL QUERY from a second connection is not
        used because that connection bypasses SSH tunnels (known issue)."""
        import pymysql.cursors
        cursor = self.connection.cursor(pymysql.cursors.SSDictCursor)
        unread = False   # a result set is open with rows still on the socket
        try:
            cursor.execute(query)   # an SQL error here leaves nothing unread
            if cursor.description:
                unread = True
                cols = [d[0] for d in cursor.description]
                description = cursor.description
                rows, truncated = self._fetch_rows(cursor, max_rows)
                unread = truncated
                rows = self._decode_mysql_bit_columns(cursor, rows)
                df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
                df = self._use_nullable_int_dtype(description, df)
                df.attrs["truncated"] = truncated
                return df
            return pd.DataFrame([{"Query OK, rows affected": cursor.rowcount}])
        finally:
            if unread:
                self._discard_mysql_unread_result(current_db)
            else:
                try:
                    cursor.close()
                except Exception as ex:
                    logger.debug(f"Closing streaming cursor failed: {ex}")

    @classmethod
    def _is_streamable_mysql_select(cls, query) -> bool:
        """Only a single plain SELECT / WITH..SELECT is streamed on MySQL;
        DML, DDL, SHOW/EXPLAIN/DESCRIBE etc. keep the buffered path. Reuses
        the PG check (no INTO / FOR UPDATE / multi-statement), minus the
        VALUES / TABLE forms."""
        if not cls._is_streamable_pg_select(query):
            return False
        try:
            text = sqlparse.format(
                query_classifier.split_statements(query)[0], strip_comments=True).strip()
            return text.lstrip("(").split(None, 1)[0].lower() in ("select", "with")
        except Exception:
            return False

    def _mysql_current_database(self):
        """Current schema (None if no schema selected). Raises on failure."""
        cursor = self.connection.cursor()
        try:
            cursor.execute("SELECT DATABASE()")
            row = cursor.fetchone()
        finally:
            cursor.close()
        if isinstance(row, dict):
            return next(iter(row.values()), None)
        return row[0] if row else None

    def _discard_mysql_unread_result(self, current_db=None):
        """Drop the connection holding an unread unbuffered result and
        re-open it (see _execute_mysql_streaming), then re-apply the session
        setup connect() does (timeouts, READ ONLY) and restore the schema
        that was current before the query. Session variables and temporary
        tables do not survive this. Never raises. If a read-only profile's
        READ ONLY cannot be re-applied the connection is closed rather than
        left writable (the next query reconnects through connect())."""
        conn = self.connection
        try:
            conn._force_close()
        except Exception as ex:
            logger.debug(f"MySQL force-close after truncation failed: {ex}")
        try:
            conn.ping(reconnect=True)
        except Exception as ex:
            logger.warning(f"MySQL reconnect after truncation failed, full reconnect: {ex}")
            try:
                self._reconnect()   # goes through connect(): full session setup
            except Exception as ex2:
                logger.warning(f"Full reconnect after truncation failed: {ex2}")
                return
            return_after_full = True
        else:
            return_after_full = False
        if not return_after_full:
            ok = self._apply_mysql_session_setup(self.connection, self.read_only)
            if ok and self._config and ssl_config.is_enforced(self._config.get("ssl")):
                try:
                    self._require_mysql_tls()
                except Exception as ex:
                    logger.warning(f"TLS check after truncation failed: {ex}")
                    ok = False
            if not ok:
                logger.warning("Session setup could not be re-applied after truncation; closing connection")
                try:
                    self.connection.close()
                except Exception as ex:
                    logger.debug(f"Closing connection failed: {ex}")
                return
        if current_db:
            try:
                self.connection.select_db(current_db)
            except Exception as ex:
                logger.warning(f"Restoring schema after truncation failed: {ex}")

    _PG_STREAM_FORBIDDEN = re.compile(
        r"\b(insert|update|delete|merge|into|for\s+(no\s+key\s+)?(update|share|key\s+share))\b",
        re.IGNORECASE)

    @classmethod
    def _is_streamable_pg_select(cls, query) -> bool:
        """True only for one read-only SELECT / WITH..SELECT / VALUES / TABLE
        statement (named cursors fail on anything else). Conservative: any
        doubt returns False and the client-side cursor is used."""
        try:
            stmts = query_classifier.split_statements(query)
            if len(stmts) != 1:
                return False
            text = sqlparse.format(stmts[0], strip_comments=True).strip().rstrip(";").strip()
            if not text or ";" in text:
                return False
            first = text.split(None, 1)[0].lstrip("(").lower() or text[:1]
            if text.startswith("("):
                first = "select"
            if first not in ("select", "with", "values", "table"):
                return False
            if first in ("select", "with") and query_classifier.classify(text).kind != "SELECT":
                return False
            return not cls._PG_STREAM_FORBIDDEN.search(text)
        except Exception:
            return False

    def _execute_pg_streaming(self, query, max_rows):
        """max_rows path for PostgreSQL: a named (server-side) cursor inside
        a short read transaction, fetched max_rows+1 rows at a time, so the
        server only produces the rows actually fetched.

        Not WITH HOLD: under autocommit a WITH HOLD cursor is materialised
        in full on the server when its implicit transaction commits, i.e.
        the whole query still runs to completion. The transaction is
        committed afterwards, matching what autocommit would have done for
        the statement (e.g. a SELECT calling a side-effecting function), and
        autocommit is always restored.

        Inside a manual transaction (in_transaction) the cursor simply lives
        in the user's open transaction: nothing is committed, rolled back or
        switched — their own COMMIT/ROLLBACK decides, and later statements
        (e.g. an UPDATE) run in that same transaction.

        Note: when the result is truncated, volatile functions in the
        select list (random(), nextval(), ...) are evaluated only for the
        rows actually fetched, not for the whole result."""
        conn = self.connection
        if self.in_transaction:
            rows, truncated, cols = self._pg_named_cursor_fetch(conn, query, max_rows)
        else:
            was_autocommit = conn.autocommit
            conn.autocommit = False
            ok = False
            try:
                rows, truncated, cols = self._pg_named_cursor_fetch(conn, query, max_rows)
                conn.commit()
                ok = True
            finally:
                if not ok:
                    try:
                        conn.rollback()
                    except Exception as ex:
                        logger.debug(f"Rollback after streaming failure failed: {ex}")
                try:
                    conn.autocommit = was_autocommit
                except Exception as ex:
                    logger.warning(f"Restoring autocommit failed: {ex}")
        df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
        df.attrs["truncated"] = truncated
        return df

    def _pg_named_cursor_fetch(self, conn, query, max_rows):
        """Run *query* on a named (server-side) cursor in *conn*'s current
        transaction; return (rows, truncated, columns). Always closes the
        cursor; never commits or rolls back."""
        import psycopg2.extras
        cursor = conn.cursor(
            f"qforge_{uuid.uuid4().hex}",
            cursor_factory=psycopg2.extras.RealDictCursor,
        )
        cursor.itersize = 10_000
        try:
            cursor.execute(query)
            rows, truncated = self._fetch_rows(cursor, max_rows)
            # Named cursors only learn their columns from the first FETCH.
            cols = [d[0] for d in cursor.description] if cursor.description else []
        finally:
            try:
                cursor.close()
            except Exception as ex:
                logger.debug(f"Closing named cursor failed: {ex}")
        return rows, truncated, cols

    def _execute_query_raw(self, query, max_rows=None):
        """Internal: run a SQL statement without reconnect logic.
        For statements that return a result set (SELECT/SHOW/EXPLAIN/DESCRIBE),
        returns a DataFrame.  For DML (UPDATE/INSERT/DELETE/…) returns an empty
        DataFrame with an '_affected_rows' column so the UI can show the count."""
        if self.db_type == "mysql":
            if (max_rows is not None and not self.in_transaction
                    and self._is_streamable_mysql_select(query)):
                try:
                    # Re-opening after a truncated result resets session
                    # state; remember the schema (the user may have run USE).
                    # If it can't be read, fall back to the buffered path.
                    current_db = self._mysql_current_database()
                except Exception as ex:
                    logger.debug(f"SELECT DATABASE() failed, not streaming: {ex}")
                else:
                    return self._execute_mysql_streaming(query, max_rows, current_db)
            cursor = self.connection.cursor()
            cursor.execute(query)
            if cursor.description:
                cols = [d[0] for d in cursor.description]
                description = cursor.description
                rows, truncated = self._fetch_rows(cursor, max_rows)
                rows = self._decode_mysql_bit_columns(cursor, rows)
                cursor.close()
                df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
                df = self._use_nullable_int_dtype(description, df)
                df.attrs["truncated"] = truncated
                return df
            else:
                affected = cursor.rowcount
                cursor.close()
                return pd.DataFrame([{"Query OK, rows affected": affected}])

        elif self.db_type == "postgresql":
            import psycopg2.extras
            # Streams inside a manual transaction too (unlike MySQL, whose
            # truncation path reconnects and would end the transaction).
            if max_rows is not None and self._is_streamable_pg_select(query):
                return self._execute_pg_streaming(query, max_rows)
            cursor = self.connection.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cursor.execute(query)
            if cursor.description:
                cols = [d[0] for d in cursor.description]
                rows, truncated = self._fetch_rows(cursor, max_rows)
                cursor.close()
                df = pd.DataFrame(rows, columns=cols) if rows else pd.DataFrame(columns=cols)
                df.attrs["truncated"] = truncated
                return df
            else:
                affected = cursor.rowcount
                cursor.close()
                return pd.DataFrame([{"Query OK, rows affected": affected}])

        else:
            raise Exception(f"Unsupported database type: {self.db_type}")

    def execute_update(self, query):

        if not self.connection:
            raise Exception("No active database connection")

        self._guard(query)

        try:
            result = self._execute_update_raw(query)
        except Exception as ex:
            if self._is_connection_error(ex):
                if self.in_transaction:
                    self.in_transaction = False
                    self._reconnect()
                    raise TransactionError(
                        "Connection was lost while a transaction was open — "
                        "it was rolled back. Reconnected; please retry."
                    ) from ex
                logger.warning(f"Connection lost during update, reconnecting... ({ex})")
                self._reconnect()
                result = self._execute_update_raw(query)
            else:
                logger.error(f"Update execution error: {str(ex)}")
                raise

        self._invalidate_schema_cache_if_ddl(query)
        return result

    def _invalidate_schema_cache_if_ddl(self, query: str):
        """Issue #72/#256: every write in the app funnels through here, so
        this is the single place that can catch a successful schema-
        changing statement (raw SQL, the Create/Alter Table dialogs, etc.)
        and drop both the now-stale on-disk schema cache entry and this
        connection's in-memory per-table metadata cache."""
        if not self._config:
            return
        try:
            stmts = query_classifier.split_statements(query)
            changed = any(
                query_classifier.classify(s).kind in query_classifier.SCHEMA_CHANGING_KINDS
                for s in stmts
            )
            if changed:
                schema_cache.invalidate(
                    self._config.get("id", ""), self._config.get("database", ""))
                self.clear_metadata_cache()
        except Exception as ex:
            logger.debug(f"Schema-cache invalidation check failed: {ex}")

    def clone_database(self, source_db: str, new_db: str):
        """Create *new_db* as a full copy (structure + data) of *source_db*.

        PostgreSQL: `CREATE DATABASE ... WITH TEMPLATE` copies everything —
        tables, indexes, constraints, sequences — in one statement. Postgres
        requires exclusive access to the template while this runs, so this
        connection must not itself be attached to *source_db*; callers
        should connect to a different database (e.g. 'postgres') before
        calling this.

        MySQL has no single-statement equivalent, so this creates the
        schema and then loops `CREATE TABLE ... LIKE` (preserves indexes/
        keys, unlike the plain CTAS single-table clone uses) followed by
        `INSERT INTO ... SELECT *` for every table in *source_db*. A
        cross-table foreign key is copied as-is, so it still points at
        *source_db*'s table of the same name rather than *new_db*'s — full
        referential rewrite is out of scope here, same as MySQL's own
        `CREATE TABLE ... LIKE` behavior.
        """
        qsrc, qnew = self._q(source_db), self._q(new_db)
        if self.db_type == "postgresql":
            self.execute_update(f"CREATE DATABASE {qnew} WITH TEMPLATE {qsrc}")
        elif self.db_type == "mysql":
            self.execute_update(f"CREATE DATABASE {qnew}")
            cursor = self.connection.cursor()
            cursor.execute(
                "SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s",
                (source_db,)
            )
            tables = [list(row.values())[0] for row in cursor.fetchall()]
            cursor.close()
            for table in tables:
                qt = self._q(table)
                self.execute_update(f"CREATE TABLE {qnew}.{qt} LIKE {qsrc}.{qt}")
                self.execute_update(f"INSERT INTO {qnew}.{qt} SELECT * FROM {qsrc}.{qt}")  # nosec B608
        else:
            raise Exception(f"Clone database is not supported for {self.db_type}")

    def _execute_update_raw(self, query):
        """Internal: run DML without reconnect logic. The explicit commit()
        is a no-op under normal autocommit=True — skipped while a manual
        transaction is open so a script's own COMMIT/ROLLBACK decides when
        these statements take effect instead of each one committing
        immediately, which would end the transaction after the first write."""
        cursor = self.connection.cursor()
        cursor.execute(query)
        affected_rows = cursor.rowcount
        cursor.close()
        if not self.in_transaction:
            self.connection.commit()
        return affected_rows

    def execute_batch(self, query, rows, batch_size=500, on_batch=None, should_cancel=None):
        """Run `query` via executemany, in batches, committing once at the end.

        on_batch(start, batch_len) is called after each batch (for progress UI).
        should_cancel() is polled before each batch; returning True stops early.
        Returns (inserted, errors) — errors is the count of batches that raised.
        """
        if not self.connection:
            raise Exception("No active database connection")

        self._guard(query)

        inserted = 0
        errors = 0
        cursor = self.connection.cursor()
        try:
            for start in range(0, len(rows), batch_size):
                if should_cancel and should_cancel():
                    break
                chunk = rows[start:start + batch_size]
                try:
                    cursor.executemany(query, chunk)
                    inserted += len(chunk)
                except Exception as ex:
                    errors += 1
                    logger.error(f"Batch execute error: {ex}")
                if on_batch:
                    on_batch(start, len(chunk))
            self.connection.commit()
        finally:
            cursor.close()
        return inserted, errors

    def get_server_version(self) -> str:
        """Return a short version string like 'MySQL 8.0.41' or 'PostgreSQL 15.3'."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("SELECT VERSION()")
                row = cursor.fetchone()
                cursor.close()
                ver = list(row.values())[0] if isinstance(row, dict) else row[0]
                return f"MySQL {ver}"
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("SHOW server_version")
                row = cursor.fetchone()
                cursor.close()
                return f"PostgreSQL {row[0]}"
        except Exception:
            pass
        return self.db_type.title() if self.db_type else ""

    def get_tables(self):
        """Get list of tables based on database type"""
        
        if self.db_type == "mysql":
            cursor = self.connection.cursor()
            cursor.execute("SHOW TABLES")
            result = cursor.fetchall()
            tables = [list(row.values())[0] for row in result]
        
        elif self.db_type == "postgresql":
            cursor = self.connection.cursor()
            cursor.execute("""
                SELECT tablename FROM pg_tables
                WHERE schemaname = current_schema()
                ORDER BY tablename
            """)
            result = cursor.fetchall()
            tables = [row[0] for row in result]

        else:
            tables = []
        
        tables.sort()
        return tables
    
    def get_views(self):
        """Get list of views based on database type"""
        
        if self.db_type == "mysql":
            cursor = self.connection.cursor()
            cursor.execute("SHOW FULL TABLES WHERE Table_type = 'VIEW'")
            result = cursor.fetchall()
            views = [list(row.values())[0] for row in result]
        
        elif self.db_type == "postgresql":
            cursor = self.connection.cursor()
            cursor.execute("""
                SELECT viewname FROM pg_views
                WHERE schemaname = current_schema()
                ORDER BY viewname
            """)
            result = cursor.fetchall()
            views = [row[0] for row in result]

        else:
            views = []
        
        views.sort()
        return views
    
    def get_functions(self):
        """Get list of functions/procedures based on database type"""
        
        if self.db_type == "mysql":
            cursor = self.connection.cursor()
            # Get both functions and procedures
            cursor.execute("SHOW FUNCTION STATUS WHERE Db = DATABASE()")
            functions = [row['Name'] for row in cursor.fetchall()]
            cursor.execute("SHOW PROCEDURE STATUS WHERE Db = DATABASE()")
            procedures = [row['Name'] for row in cursor.fetchall()]
            items = functions + procedures
        
        elif self.db_type == "postgresql":
            cursor = self.connection.cursor()
            cursor.execute("""
                SELECT routine_name FROM information_schema.routines
                WHERE routine_schema = current_schema()
                ORDER BY routine_name
            """)
            result = cursor.fetchall()
            items = [row[0] for row in result]

        else:
            items = []
        
        items.sort() if items else None
        return items

    def get_function_definition(self, name: str) -> str:
        """Return the CREATE statement for a function/procedure *name*, for
        display in a read-only viewer. MySQL's get_functions() merges
        functions and procedures into one list, so SHOW CREATE FUNCTION is
        tried first and SHOW CREATE PROCEDURE is the fallback."""
        cursor = self.connection.cursor()
        if self.db_type == "mysql":
            try:
                cursor.execute(f"SHOW CREATE FUNCTION {self._q(name)}")
                row = cursor.fetchone()
                return list(row.values())[2] + ";" if row else ""
            except Exception:
                cursor.execute(f"SHOW CREATE PROCEDURE {self._q(name)}")
                row = cursor.fetchone()
                return list(row.values())[2] + ";" if row else ""

        elif self.db_type == "postgresql":
            cursor.execute(
                "SELECT pg_get_functiondef(oid) FROM pg_proc WHERE proname = %s LIMIT 1",
                (name,),
            )
            row = cursor.fetchone()
            return (row[0] + ";") if row and row[0] else ""

        else:
            return ""

    def get_columns(self, table_name):
        """Get columns for a table based on database type. Cached per
        connection (issue #256) — see _cached_metadata."""
        return self._cached_metadata("columns", table_name,
                                      lambda: self._fetch_columns(table_name))

    def _fetch_columns(self, table_name):
        if self.db_type == "mysql":
            cursor = self.connection.cursor()
            cursor.execute(f"SHOW COLUMNS FROM {self._q(table_name)}")
            return cursor.fetchall()
        
        elif self.db_type == "postgresql":
            cursor = self.connection.cursor()
            cursor.execute("""
                SELECT column_name as "Field", data_type as "Type",
                       is_nullable as "Null", column_default as "Default",
                       udt_name as "udt_name"
                FROM information_schema.columns
                WHERE table_name = %s
                ORDER BY ordinal_position
            """, (table_name,))
            result = cursor.fetchall()
            # Convert to dict format similar to MySQL. udt_name disambiguates
            # what "Type" alone can't: ARRAY columns (element type, e.g.
            # "_int4") and USER-DEFINED columns (enum/PostGIS geometry type
            # name) — see mock_data_generator.infer_generator (issues #211, #214).
            return [{"Field": row[0], "Type": row[1], "Null": row[2], "Default": row[3],
                     "udt_name": row[4]}
                    for row in result]

        else:
            return []

    def get_table_ddl(self, table_name: str) -> str:
        """Return this table's CREATE TABLE statement, followed by its
        indexes and foreign keys as separate statements — export
        "Structure" means all three, not just the bare CREATE TABLE.

        MySQL's SHOW CREATE TABLE already inlines indexes/FKs, so it needs
        nothing extra. PostgreSQL has no single built-in equivalent, so the
        table is reconstructed from information_schema columns + the
        primary key, then indexes (excluding the PK's own backing index)
        and FKs are appended — a reasonable approximation, not a full
        pg_dump (no comments/non-FK constraints)."""
        cursor = self.connection.cursor()
        if self.db_type == "mysql":
            cursor.execute(f"SHOW CREATE TABLE {self._q(table_name)}")
            row = cursor.fetchone()
            return list(row.values())[1] + ";" if row else ""

        elif self.db_type == "postgresql":
            cursor.execute(
                "SELECT a.attname FROM pg_index i "
                "JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey) "
                "WHERE i.indrelid = %s::regclass AND i.indisprimary",
                (table_name,),
            )
            pk_cols = [r[0] for r in cursor.fetchall()]
            col_defs = []
            for c in self.get_columns(table_name):
                line = f'{self._q(c["Field"])} {c["Type"]}'
                if c["Null"] == "NO":
                    line += " NOT NULL"
                if c["Default"] is not None:
                    line += f' DEFAULT {c["Default"]}'
                col_defs.append(line)
            if pk_cols:
                col_defs.append(f'PRIMARY KEY ({", ".join(self._q(c) for c in pk_cols)})')
            statements = [f'CREATE TABLE {self._q(table_name)} (\n  ' + ",\n  ".join(col_defs) + "\n);"]

            cursor.execute(
                "SELECT conname FROM pg_constraint WHERE conrelid = %s::regclass AND contype = 'p'",
                (table_name,),
            )
            pk_row = cursor.fetchone()
            pk_index_name = pk_row[0] if pk_row else None
            cursor.execute(
                "SELECT indexname, indexdef FROM pg_indexes "
                "WHERE schemaname = current_schema() AND tablename = %s",
                (table_name,),
            )
            statements.extend(
                indexdef + ";" for indexname, indexdef in cursor.fetchall()
                if indexname != pk_index_name
            )

            for fk in self.get_foreign_keys(table_name):
                statements.append(
                    f'ALTER TABLE {self._q(table_name)} ADD FOREIGN KEY ({self._q(fk["column"])}) '
                    f'REFERENCES {self._q(fk["ref_table"])} ({self._q(fk["ref_column"])});'
                )
            return "\n".join(statements)

        return ""

    def get_all_columns(self) -> dict:
        """Return {table_name: [col_name, ...]} for all tables in one query.
        Used to populate autocomplete — much faster than N individual SHOW COLUMNS calls."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TABLE_NAME, COLUMN_NAME
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                    ORDER BY TABLE_NAME, ORDINAL_POSITION
                """)
                rows = cursor.fetchall()
                result: dict = {}
                for row in rows:
                    tbl = list(row.values())[0]
                    col = list(row.values())[1]
                    result.setdefault(tbl, []).append(col)
                return result

            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT table_name, column_name
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                    ORDER BY table_name, ordinal_position
                """)
                rows = cursor.fetchall()
                result = {}
                for row in rows:
                    result.setdefault(row[0], []).append(row[1])
                return result

        except Exception:
            pass
        return {}

    def get_all_column_details(self) -> dict:
        """Return {table_name: [{name, type, nullable, default, key}, ...]}
        for every table in one round-trip — the type/PK-aware sibling of
        get_all_columns(), used to enrich SQL-editor autocomplete without
        paying an N+1 SHOW COLUMNS/PRAGMA cost per table. `key` is "PRI" for
        primary-key columns, "" otherwise (matching MySQL's own COLUMN_KEY
        vocabulary, reused across dialects for a single downstream shape)."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TABLE_NAME, COLUMN_NAME, COLUMN_TYPE, IS_NULLABLE,
                           COLUMN_DEFAULT, COLUMN_KEY
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                    ORDER BY TABLE_NAME, ORDINAL_POSITION
                """)
                rows = cursor.fetchall()
                result: dict = {}
                for r in rows:
                    r = dict(r)
                    result.setdefault(r["TABLE_NAME"], []).append({
                        "name": r["COLUMN_NAME"],
                        "type": r["COLUMN_TYPE"],
                        "nullable": r["IS_NULLABLE"] == "YES",
                        "default": r["COLUMN_DEFAULT"],
                        "key": "PRI" if r["COLUMN_KEY"] == "PRI" else "",
                    })
                return result

            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT c.table_name, c.column_name, c.data_type,
                           c.is_nullable, c.column_default,
                           CASE WHEN pk.column_name IS NOT NULL THEN 'PRI' ELSE '' END
                    FROM information_schema.columns c
                    LEFT JOIN (
                        SELECT kcu.table_name, kcu.column_name
                        FROM information_schema.table_constraints tc
                        JOIN information_schema.key_column_usage kcu
                             ON tc.constraint_name = kcu.constraint_name
                        WHERE tc.constraint_type = 'PRIMARY KEY'
                    ) pk ON pk.table_name = c.table_name AND pk.column_name = c.column_name
                    WHERE c.table_schema = current_schema()
                    ORDER BY c.table_name, c.ordinal_position
                """)
                rows = cursor.fetchall()
                result = {}
                for r in rows:
                    result.setdefault(r[0], []).append({
                        "name": r[1], "type": r[2], "nullable": r[3] == "YES",
                        "default": r[4], "key": r[5],
                    })
                return result

        except Exception:
            pass
        return {}

    def get_all_foreign_keys(self) -> dict:
        """Return {table_name: [{column, ref_table, ref_column, constraint}, ...]}
        for every table in one round-trip — the bulk sibling of
        get_foreign_keys(table_name), used to power FK-aware JOIN completion
        without an N+1 query per table. `constraint` (issue #236's Impact
        Analysis "Constraint / Column" display) is the FK's real constraint
        name from the catalog."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TABLE_NAME, COLUMN_NAME, REFERENCED_TABLE_NAME, REFERENCED_COLUMN_NAME,
                           CONSTRAINT_NAME
                    FROM information_schema.KEY_COLUMN_USAGE
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND REFERENCED_TABLE_NAME IS NOT NULL
                """)
                rows = cursor.fetchall()
                result: dict = {}
                for r in rows:
                    r = dict(r)
                    result.setdefault(r["TABLE_NAME"], []).append({
                        "column": r["COLUMN_NAME"],
                        "ref_table": r["REFERENCED_TABLE_NAME"],
                        "ref_column": r["REFERENCED_COLUMN_NAME"],
                        "constraint": r["CONSTRAINT_NAME"],
                    })
                return result

            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT tc.table_name, kcu.column_name,
                           ccu.table_name  AS ref_table,
                           ccu.column_name AS ref_column,
                           tc.constraint_name
                    FROM information_schema.table_constraints tc
                    JOIN information_schema.key_column_usage kcu
                         ON tc.constraint_name = kcu.constraint_name
                    JOIN information_schema.constraint_column_usage ccu
                         ON ccu.constraint_name = tc.constraint_name
                    WHERE tc.constraint_type = 'FOREIGN KEY'
                """)
                rows = cursor.fetchall()
                result = {}
                for r in rows:
                    result.setdefault(r[0], []).append(
                        {"column": r[1], "ref_table": r[2], "ref_column": r[3], "constraint": r[4]})
                return result

        except Exception:
            pass
        return {}

    def get_view_definitions(self) -> dict:
        """Return {view_name: definition_sql} for every view in one
        round-trip — used by services/dependency_analyzer.py's usage search
        (issue #236). {} on any dialect without catalog support, or on
        failure — never raises."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TABLE_NAME, VIEW_DEFINITION
                    FROM information_schema.VIEWS
                    WHERE TABLE_SCHEMA = DATABASE()
                """)
                rows = cursor.fetchall()
                cursor.close()
                return {list(r.values())[0]: (list(r.values())[1] or "") for r in rows}
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT viewname, definition FROM pg_views
                    WHERE schemaname = current_schema()
                """)
                rows = cursor.fetchall()
                cursor.close()
                return {r[0]: (r[1] or "") for r in rows}
        except Exception:
            pass
        return {}

    def _get_routine_definitions(self, mysql_routine_type: str, pg_prokind: str) -> dict:
        """Return {name: definition_sql} for every routine of one kind
        (MySQL: ROUTINE_TYPE 'FUNCTION'/'PROCEDURE'; Postgres: prokind
        'f'/'p') in one round-trip — shared by get_function_definitions()/
        get_procedure_definitions() below, used by
        services/dependency_analyzer.py's usage search (issue #236)."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT ROUTINE_NAME, ROUTINE_DEFINITION
                    FROM information_schema.ROUTINES
                    WHERE ROUTINE_SCHEMA = DATABASE() AND ROUTINE_TYPE = %s
                """, (mysql_routine_type,))
                rows = cursor.fetchall()
                cursor.close()
                return {list(r.values())[0]: (list(r.values())[1] or "") for r in rows}
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT p.proname, pg_get_functiondef(p.oid)
                    FROM pg_proc p
                    JOIN pg_namespace n ON p.pronamespace = n.oid
                    WHERE n.nspname = current_schema() AND p.prokind = %s
                """, (pg_prokind,))
                rows = cursor.fetchall()
                cursor.close()
                return {r[0]: (r[1] or "") for r in rows}
        except Exception:
            pass
        return {}

    def get_function_definitions(self) -> dict:
        """Functions only — the function-kind slice of
        _get_routine_definitions(), split out (issue #236) so Impact
        Analysis can group functions and procedures separately."""
        return self._get_routine_definitions("FUNCTION", "f")

    def get_procedure_definitions(self) -> dict:
        """Procedures only — see get_function_definitions()."""
        return self._get_routine_definitions("PROCEDURE", "p")

    def get_trigger_definitions(self) -> dict:
        """Return {trigger_name: definition_text} for every trigger in one
        round-trip, used by services/dependency_analyzer.py's usage search
        (issue #236). The definition text always includes the trigger's
        own table (Postgres's pg_get_triggerdef() embeds "ON tablename"
        natively; the MySQL branch prepends it manually since
        ACTION_STATEMENT is just the trigger body) — so a trigger defined
        *on* the table being searched for always matches, on top of any
        other table/column mentioned inside its body. Postgres excludes
        internal triggers (tgisinternal) — those back FK constraint
        enforcement, already covered exactly by get_all_foreign_keys()."""
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT TRIGGER_NAME, EVENT_OBJECT_TABLE, ACTION_STATEMENT
                    FROM information_schema.TRIGGERS
                    WHERE TRIGGER_SCHEMA = DATABASE()
                """)
                rows = cursor.fetchall()
                cursor.close()
                result: dict = {}
                for r in rows:
                    r = dict(r)
                    result[r["TRIGGER_NAME"]] = f"ON {r['EVENT_OBJECT_TABLE']} {r['ACTION_STATEMENT'] or ''}"
                return result
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT t.tgname, pg_get_triggerdef(t.oid)
                    FROM pg_trigger t
                    JOIN pg_class c ON t.tgrelid = c.oid
                    JOIN pg_namespace n ON c.relnamespace = n.oid
                    WHERE n.nspname = current_schema() AND NOT t.tgisinternal
                """)
                rows = cursor.fetchall()
                cursor.close()
                return {r[0]: (r[1] or "") for r in rows}
        except Exception:
            pass
        return {}

    # System schemas that aren't a user database, hidden from any picker
    # that lists sibling databases on a MySQL host.
    _MYSQL_SYSTEM_DBS = ("information_schema", "mysql", "performance_schema", "sys")

    def get_databases(self) -> list:
        """Other databases reachable on this already-open connection's host
        — used by database pickers (Schema Compare / Data Compare, issue
        feedback: a saved connection profile is host-level and one host can
        hold several databases, so comparing by profile alone isn't enough)."""
        if self.db_type == "mysql":
            cursor = self.connection.cursor()
            cursor.execute("SHOW DATABASES")
            names = [list(row.values())[0] for row in cursor.fetchall()]
            return sorted(n for n in names if n not in self._MYSQL_SYSTEM_DBS)
        if self.db_type == "postgresql":
            df = self.execute_query("SELECT datname FROM pg_database WHERE datistemplate = false ORDER BY datname")
            return df["datname"].tolist()
        return []

    def get_schemas(self) -> list:
        """PostgreSQL schemas in the current database (get_tables/get_views/
        etc. only ever see the one selected via search_path — see
        connect()'s config["schema"] handling) — used by the schema
        switcher. Empty for mysql/sqlite, where "database" already plays
        this role."""
        if self.db_type != "postgresql":
            return []
        df = self.execute_query(
            "SELECT schema_name FROM information_schema.schemata "
            "WHERE schema_name NOT IN ('pg_catalog', 'information_schema', 'pg_toast') "
            "AND schema_name NOT LIKE 'pg_temp%' AND schema_name NOT LIKE 'pg_toast_temp%' "
            "ORDER BY schema_name"
        )
        return df["schema_name"].tolist()

    def set_schema(self, schema: str):
        """Repoint this already-open PostgreSQL connection at a different
        schema (see connect()'s config["schema"] handling) — no reconnect
        needed, unlike switching database."""
        if self.db_type != "postgresql" or not self.connection:
            return
        with self.connection.cursor() as cur:
            cur.execute(f"SET search_path TO {self._q(schema)}, public")
        self.clear_metadata_cache()  # different schema == different table namespace

    def describe_table(self, table_name):

        cursor = self.connection.cursor()

        cursor.execute(
            f"DESCRIBE {self._q(table_name)}"
        )

        result = cursor.fetchall()

        return pd.DataFrame(result)

    def get_connection_name(self):

        return self.connection_name

    def get_indexes(self, table_name: str) -> list[dict]:
        """Return index definitions for *table_name*.
        Each dict has: name, columns, unique, type.
        Cached per connection (issue #256) — see _cached_metadata.
        """
        return self._cached_metadata("indexes", table_name,
                                      lambda: self._fetch_indexes(table_name))

    def _fetch_indexes(self, table_name: str) -> list[dict]:
        try:
            if self.db_type == "mysql":
                cursor = self.connection.cursor()
                cursor.execute(f"SHOW INDEX FROM {self._q(table_name)}")
                rows = cursor.fetchall()
                cursor.close()
                # Group columns by index name
                indexes: dict[str, dict] = {}
                for r in rows:
                    r = dict(r)
                    name = r.get("Key_name", "")
                    if name not in indexes:
                        indexes[name] = {
                            "name": name,
                            "columns": [],
                            "unique": r.get("Non_unique", 1) == 0,
                            "type": r.get("Index_type", "BTREE"),
                        }
                    indexes[name]["columns"].append(r.get("Column_name", ""))
                for idx in indexes.values():
                    idx["columns"] = ", ".join(idx["columns"])
                return list(indexes.values())
            elif self.db_type == "postgresql":
                cursor = self.connection.cursor()
                cursor.execute("""
                    SELECT i.relname AS index_name,
                           ix.indisunique AS is_unique,
                           am.amname AS index_type,
                           array_to_string(array_agg(a.attname ORDER BY k.pos), ', ') AS columns
                    FROM pg_class t
                    JOIN pg_index ix ON t.oid = ix.indrelid
                    JOIN pg_class i ON i.oid = ix.indexrelid
                    JOIN pg_am am ON i.relam = am.oid
                    JOIN pg_attribute a ON a.attrelid = t.oid
                    JOIN unnest(ix.indkey) WITH ORDINALITY AS k(attnum, pos)
                         ON a.attnum = k.attnum
                    WHERE t.relname = %s AND t.relkind = 'r'
                    GROUP BY i.relname, ix.indisunique, am.amname
                    ORDER BY i.relname
                """, (table_name,))
                rows = cursor.fetchall()
                cursor.close()
                return [{"name": r[0], "unique": r[1], "type": r[2], "columns": r[3]} for r in rows]
        except Exception:
            pass
        return []