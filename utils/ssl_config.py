"""Per-profile SSL/TLS settings (issue #351) and their mapping onto each
driver's connect() keyword arguments.

A profile stores only file *paths*, never key material:

    "ssl": {"mode": "verify-full", "ca": "~/certs/rds.pem",
            "cert": "", "key": ""}

A profile with no "ssl" section (every profile saved before this existed),
or mode "" (the "Driver default" choice), passes nothing extra to the
driver, so existing connections behave exactly as before: libpq's own
default (`prefer`) on PostgreSQL, no TLS on MySQL.

Kept free of Qt and of the DbService class so the mapping is testable on
its own.
"""
import os
import ssl

DEFAULT = ""
DISABLE = "disable"
PREFER = "prefer"
REQUIRE = "require"
VERIFY_CA = "verify-ca"
VERIFY_FULL = "verify-full"

# Order is the connection dialog's combo order.
MODES = (DEFAULT, DISABLE, PREFER, REQUIRE, VERIFY_CA, VERIFY_FULL)

COMBO_LABELS = {
    DEFAULT: "Driver default",
    DISABLE: "Disable",
    PREFER: "Prefer (use TLS if available)",
    REQUIRE: "Require (no certificate check)",
    VERIFY_CA: "Verify CA",
    VERIFY_FULL: "Verify CA + hostname",
}

# Modes where a connection that ends up unencrypted must fail rather than
# silently carry on in plaintext.
_ENFORCED = (REQUIRE, VERIFY_CA, VERIFY_FULL)


class SslConfigError(Exception):
    """A profile's SSL settings can't be applied (missing file,
    unsupported combination). Raised before any network I/O."""


def normalize(raw) -> dict:
    """Return a clean {"mode", "ca", "cert", "key"} dict from whatever a
    profile holds — missing, malformed, or an unknown mode all collapse to
    the driver-default mode with no files, never an exception."""
    if not isinstance(raw, dict):
        raw = {}
    mode = raw.get("mode")
    if not isinstance(mode, str) or mode.strip().lower() not in MODES:
        mode = DEFAULT
    else:
        mode = mode.strip().lower()
    out = {"mode": mode}
    for key in ("ca", "cert", "key"):
        v = raw.get(key)
        out[key] = v.strip() if isinstance(v, str) else ""
    return out


def is_enforced(cfg: dict) -> bool:
    return normalize(cfg).get("mode") in _ENFORCED


def _existing_path(path: str, label: str) -> str | None:
    if not path:
        return None
    full = os.path.expanduser(path)
    if not os.path.isfile(full):
        raise SslConfigError(f"SSL {label} file not found: {path}")
    return full


def postgres_kwargs(raw, real_host: str | None = None, tunneled: bool = False) -> dict:
    """psycopg2/libpq keyword arguments for *raw* SSL settings.

    When the connection runs through an SSH tunnel the socket goes to
    127.0.0.1, which would fail verify-full's hostname check. libpq lets
    `host` (used for certificate verification) differ from `hostaddr`
    (where the socket actually connects), so for verify-full over a tunnel
    the caller's host/hostaddr are rewritten here to keep the real check."""
    cfg = normalize(raw)
    mode = cfg["mode"]
    if mode == DEFAULT:
        return {}
    kwargs = {"sslmode": mode}
    if mode == DISABLE:
        return kwargs
    ca = _existing_path(cfg["ca"], "CA certificate")
    cert = _existing_path(cfg["cert"], "client certificate")
    key = _existing_path(cfg["key"], "client key")
    if ca:
        kwargs["sslrootcert"] = ca
    if cert:
        kwargs["sslcert"] = cert
    if key:
        kwargs["sslkey"] = key
    if tunneled and mode == VERIFY_FULL and real_host:
        kwargs["host"] = real_host
        kwargs["hostaddr"] = "127.0.0.1"
    return kwargs


def mysql_kwargs(raw, tunneled: bool = False) -> dict:
    """pymysql keyword arguments for *raw* SSL settings — an ssl.SSLContext
    built here rather than pymysql's dict form, so each mode's verification
    behaviour is explicit instead of inferred from which keys are present.

    MySQL has no equivalent of libpq's host/hostaddr split, so verify-full
    through an SSH tunnel (socket to 127.0.0.1) can't check the real
    hostname; that combination is refused rather than silently downgraded
    to a chain-only check."""
    cfg = normalize(raw)
    mode = cfg["mode"]
    if mode in (DEFAULT, DISABLE):
        return {}
    if tunneled and mode == VERIFY_FULL:
        raise SslConfigError(
            "Verify CA + hostname isn't supported for MySQL through an SSH "
            "tunnel (the tunnel's local address can't match the server "
            "certificate). Use Verify CA instead."
        )
    ca = _existing_path(cfg["ca"], "CA certificate")
    cert = _existing_path(cfg["cert"], "client certificate")
    key = _existing_path(cfg["key"], "client key")

    ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
    if mode in (PREFER, REQUIRE):
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    elif mode == VERIFY_CA:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_REQUIRED
    else:  # VERIFY_FULL
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
    if cert:
        ctx.load_cert_chain(cert, key)
    elif key:
        raise SslConfigError("An SSL client key needs a client certificate too.")
    return {"ssl": ctx}
