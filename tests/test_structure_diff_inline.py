import pytest
from services.structure_diff import build_alter_sql


def row(field, typ, null="NO", default="None", extra="", **kw):
    orig = {"Field": field, "Type": typ, "Null": null, "Default": default, "Extra": extra}
    r = {"orig": orig, "name": field, "type": typ, "null": null, "default": default, "deleted": False}
    r.update(kw)
    return r


def test_untouched_rows_emit_nothing():
    assert build_alter_sql("mysql", "t", [row("a", "int unsigned")]) == []


def test_mysql_modify_keeps_unsigned_and_auto_increment():
    r = row("id", "bigint unsigned", extra="auto_increment")
    r["default"] = "5"
    assert build_alter_sql("mysql", "t", [r]) == [
        "ALTER TABLE `t` MODIFY COLUMN `id` bigint unsigned NOT NULL DEFAULT 5 AUTO_INCREMENT;"]


def test_mysql_rename_uses_change_column():
    r = row("a", "int")
    r["name"] = "b"
    assert build_alter_sql("mysql", "t", [r]) == [
        "ALTER TABLE `t` CHANGE COLUMN `a` `b` int NOT NULL;"]


def test_add_and_drop_order():
    d = row("old", "int", deleted=True)
    new = {"orig": None, "name": "n", "type": "varchar(10)", "null": "YES",
           "default": "x'y", "deleted": False}
    assert build_alter_sql("mysql", "t", [d, row("keep", "int"), new]) == [
        "ALTER TABLE `t` DROP COLUMN `old`;",
        "ALTER TABLE `t` ADD COLUMN `n` varchar(10) DEFAULT 'x''y';"]


def test_postgres_separate_clauses():
    r = row("a", "integer")
    r.update(type="bigint", null="YES", default="CURRENT_TIMESTAMP")
    assert build_alter_sql("postgresql", "t", [r]) == [
        'ALTER TABLE "t" ALTER COLUMN "a" TYPE bigint;',
        'ALTER TABLE "t" ALTER COLUMN "a" DROP NOT NULL;',
        'ALTER TABLE "t" ALTER COLUMN "a" SET DEFAULT CURRENT_TIMESTAMP;']


@pytest.mark.parametrize("bad", ["int; DROP TABLE x", "", "int--c"])
def test_rejects_bad_type(bad):
    r = row("a", "int")
    r["type"] = bad
    with pytest.raises(ValueError):
        build_alter_sql("mysql", "t", [r])


def test_duplicate_and_generated_and_empty():
    with pytest.raises(ValueError):
        build_alter_sql("mysql", "t", [row("a", "int"), row("A", "int")])
    g = row("g", "int", extra="VIRTUAL GENERATED")
    g["type"] = "bigint"
    with pytest.raises(ValueError):
        build_alter_sql("mysql", "t", [g])
    with pytest.raises(ValueError):
        build_alter_sql("mysql", "t", [row("a", "int", deleted=True)])
