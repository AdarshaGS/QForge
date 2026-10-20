"""Issue #351: a profile's SSL settings map onto each driver's connect()
kwargs, and a profile without SSL settings passes nothing extra."""
import ssl

import pytest

from utils import ssl_config


def test_ssl_settings_map_to_driver_kwargs(tmp_path):
    ca = tmp_path / "ca.pem"
    ca.write_text("unused")

    # Legacy profile (no "ssl" key): unchanged driver behaviour.
    assert ssl_config.postgres_kwargs(None) == {}
    assert ssl_config.mysql_kwargs(None) == {}

    pg = ssl_config.postgres_kwargs({"mode": "verify-ca", "ca": str(ca)})
    assert pg == {"sslmode": "verify-ca", "sslrootcert": str(ca)}

    # verify-full through an SSH tunnel keeps checking the real hostname.
    tunneled = ssl_config.postgres_kwargs(
        {"mode": "verify-full"}, real_host="db.example.com", tunneled=True,
    )
    assert tunneled["host"] == "db.example.com" and tunneled["hostaddr"] == "127.0.0.1"

    ctx = ssl_config.mysql_kwargs({"mode": "require"})["ssl"]
    assert ctx.verify_mode == ssl.CERT_NONE and not ctx.check_hostname
    ctx = ssl_config.mysql_kwargs({"mode": "verify-full"})["ssl"]
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname

    with pytest.raises(ssl_config.SslConfigError):
        ssl_config.mysql_kwargs({"mode": "verify-full"}, tunneled=True)
    with pytest.raises(ssl_config.SslConfigError):
        ssl_config.postgres_kwargs({"mode": "require", "ca": str(tmp_path / "missing.pem")})
