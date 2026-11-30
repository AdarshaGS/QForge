"""Issue #352: a pasted connection URL fills every profile field,
percent-decoding credentials and reading SSL query params."""
import pytest

from utils import connection_url


def test_parse_connection_urls():
    pg = connection_url.parse(
        "postgres://app%40corp:p%2Fss%3Aword@db.example.com:6543/my%20db?sslmode=require"
    )
    assert pg == {
        "type": "postgresql", "host": "db.example.com", "port": 6543,
        "user": "app@corp", "password": "p/ss:word", "database": "my db",
        "ssl": {"mode": "require", "ca": "", "cert": "", "key": ""},
    }

    my = connection_url.parse("jdbc:mysql://h/shop?user=u&password=p&ssl-mode=VERIFY_IDENTITY")
    assert (my["type"], my["port"], my["user"], my["password"], my["database"]) == (
        "mysql", 3306, "u", "p", "shop",
    )
    assert my["ssl"]["mode"] == "verify-full"

    assert connection_url.parse("mariadb://root@localhost")["type"] == "mysql"

    for bad in ("", "not a url", "oracle://h/db", "postgres://h1,h2/db", "postgres://h:abc/db"):
        with pytest.raises(ValueError):
            connection_url.parse(bad)
