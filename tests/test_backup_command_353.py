"""Issue #353: the dump command never carries the password in argv —
PostgreSQL gets it via PGPASSWORD, MySQL via a 0600 option file that is
the first argument — and SSL settings map onto the tools' own options."""
import os
import stat

from services import backup


def test_build_dump_commands_keep_password_out_of_argv():
    mysql = {"type": "mysql", "user": "app", "password": 'p"w\\d', "ssl": {"mode": "verify-ca"}}
    argv, env, cleanup = backup.build_command(
        mysql, "/bin/mysqldump", "shop", "plain", "/tmp/shop.sql", "127.0.0.1", 3306)
    try:
        assert all('p"w' not in a for a in argv) and env == {}
        assert argv[1].startswith("--defaults-extra-file=") and len(cleanup) == 1
        opt_file = cleanup[0]
        assert stat.S_IMODE(os.stat(opt_file).st_mode) == 0o600
        assert open(opt_file).read() == '[client]\npassword="p\\"w\\\\d"\n'
        assert "--ssl-mode=VERIFY_CA" in argv and argv[-2:] == ["--databases", "shop"]
        assert "--result-file=/tmp/shop.sql" in argv
        assert "<temp password file>" in backup.redact(argv)
    finally:
        for p in cleanup:
            os.remove(p)

    pg = {"type": "postgresql", "host": "db.example.com", "user": "app", "password": "secret",
          "ssl": {"mode": "verify-full"}}
    argv, env, cleanup = backup.build_command(
        pg, "/bin/pg_dump", "shop", "custom", "/tmp/shop.dump", "127.0.0.1", 50123, tunneled=True)
    assert "secret" not in " ".join(argv) and cleanup == []
    assert env == {"PGPASSWORD": "secret", "PGSSLMODE": "verify-full", "PGHOSTADDR": "127.0.0.1"}
    # Tunneled verify-full: certificate checked against the real host name.
    assert argv[1:5] == ["-h", "db.example.com", "-p", "50123"]
    assert ["-F", "c"] == argv[argv.index("-F"):argv.index("-F") + 2]
