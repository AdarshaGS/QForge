"""Issue #358: generated user/privilege statements bind values as
parameters, mask passwords in the preview, quote identifiers, and only
accept allowlisted privilege keywords."""
import pytest

from services import user_admin as ua


def test_user_statements():
    stmt = ua.create_user("mysql", "bob", "s3cret", host="%")
    assert stmt.sql == "CREATE USER %s@%s IDENTIFIED BY %s"
    assert stmt.params == ["bob", "%", "s3cret"]
    assert stmt.preview == "CREATE USER 'bob'@'%' IDENTIFIED BY " + ua.MASK
    assert "s3cret" not in stmt.preview

    stmt = ua.create_user("postgresql", "report", "pw", can_login=True, create_db=True)
    assert stmt.preview == 'CREATE ROLE "report" WITH LOGIN CREATEDB PASSWORD ' + ua.MASK
    assert stmt.params == ["pw"]

    stmt = ua.grant("postgresql", ["select", "INSERT"], "table", "app", schema="public", table="orders")
    assert stmt.preview == 'GRANT SELECT, INSERT ON TABLE "public"."orders" TO "app"' and stmt.params == []

    stmt = ua.grant("mysql", ["SELECT", "ALL PRIVILEGES"], "database", "app", host="10.%", database="shop",
                    revoke=True)
    assert stmt.preview == "REVOKE ALL PRIVILEGES ON `shop`.* FROM 'app'@'10.%'"

    with pytest.raises(ValueError):
        ua.grant("mysql", ["SELECT ON *.* TO x; --"], "global", "app")
    with pytest.raises(ValueError):
        ua.grant("postgresql", ["CONNECT"], "table", "app", table="orders")  # not a table privilege
