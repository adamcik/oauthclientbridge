import os
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import freezegun
import pytest
import uvicorn
from typer.testing import CliRunner

from oauthclientbridge import cli


@dataclass(frozen=True)
class VersionCase:
    id: str
    args: list[str]


@pytest.mark.parametrize(
    "case",
    [
        VersionCase(id="standalone", args=["--version"]),
        VersionCase(id="before-command", args=["--version", "serve"]),
    ],
    ids=lambda case: case.id,
)
def test_version_works_without_valid_deployment_configuration(
    case: VersionCase,
) -> None:
    result = subprocess.run(
        ["oauthclientbridge", *case.args],
        env={**os.environ, "LOG_LEVEL": "invalid", "DB_DATABASE": "/missing/database"},
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "oauthclientbridge " in result.stdout
    assert "revision:" in result.stdout
    assert "dirty:" in result.stdout
    assert result.stderr == ""


def test_typer_exposes_version_option() -> None:
    result = CliRunner().invoke(cli.app, ["--version"])

    assert result.exit_code == 0, result.output
    assert "revision:" in result.output
    assert "dirty:" in result.output


def test_version_is_not_a_subcommand_option() -> None:
    result = CliRunner().invoke(cli.app, ["serve", "--version"])

    assert result.exit_code == 2, result.output
    assert "No such option: --version" in result.output


@pytest.mark.parametrize(
    ("args", "fd"),
    [
        pytest.param([], None, id="default"),
        pytest.param(["serve"], None, id="explicit"),
        pytest.param(["serve", "--fd", "3"], 3, id="inherited-socket"),
    ],
)
def test_serve_starts_uvicorn(
    args: list[str], fd: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["oauthclientbridge", *args])
    monkeypatch.delenv("WORKERS", raising=False)
    monkeypatch.delenv("ASGI_GRACEFUL_SHUTDOWN_TIMEOUT", raising=False)

    # Check server configuration without starting worker processes or binding a port.
    with (
        mock.patch.object(uvicorn, "run") as run,
        pytest.raises(SystemExit) as exit,
    ):
        cli.main()

    assert exit.value.code == 0
    run.assert_called_once_with(
        "oauthclientbridge.asgi:create_app",
        factory=True,
        proxy_headers=False,
        host="127.0.0.1",
        port=8000,
        uds=None,
        fd=fd,
        workers=4,
        timeout_graceful_shutdown=25,
        log_config=None,
        access_log=False,
    )


def test_serve_uses_options_and_runtime_environment() -> None:
    with mock.patch.object(uvicorn, "run") as run:
        result = CliRunner().invoke(
            cli.app,
            ["serve", "--uds", "/run/asgi/server.sock", "--workers", "2"],
            env={"WORKERS": "3", "ASGI_GRACEFUL_SHUTDOWN_TIMEOUT": "10"},
        )

    assert result.exit_code == 0, result.output
    run.assert_called_once_with(
        "oauthclientbridge.asgi:create_app",
        factory=True,
        proxy_headers=False,
        host="127.0.0.1",
        port=8000,
        uds="/run/asgi/server.sock",
        fd=None,
        workers=2,
        timeout_graceful_shutdown=10,
        log_config=None,
        access_log=False,
    )


def test_serve_rejects_invalid_worker_count() -> None:
    with mock.patch.object(uvicorn, "run") as run:
        result = CliRunner().invoke(cli.app, ["serve", "--workers", "0"])

    assert result.exit_code == 2
    run.assert_not_called()


@dataclass(frozen=True)
class UsageCase:
    id: str
    args: list[str]
    exit_code: int


@pytest.mark.parametrize(
    "case",
    [
        UsageCase(id="help", args=["--help"], exit_code=0),
        UsageCase(id="usage-error", args=["serve", "--workers", "0"], exit_code=2),
    ],
    ids=lambda case: case.id,
)
def test_main_preserves_typer_help_and_usage_errors(
    case: UsageCase,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "argv", ["oauthclientbridge", *case.args])
    with pytest.raises(SystemExit) as exit:
        cli.main()

    assert exit.value.code == case.exit_code
    output = capsys.readouterr()
    assert "Usage:" in output.out + output.err
    assert "Startup failed" not in output.out + output.err


def test_initdb_creates_schema(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    result = CliRunner().invoke(cli.app, ["initdb"], env={"DB_DATABASE": str(database)})

    assert result.exit_code == 0, result.output
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(tokens)")}
    assert columns == {"client_id", "token", "created_at", "last_updated_at"}


def test_upgradedb_preserves_tokens_and_can_run_again(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE tokens(client_id TEXT PRIMARY KEY, token BLOB);"
            "INSERT INTO tokens VALUES ('client', X'746F6B656E');"
        )

    blocked = CliRunner().invoke(
        cli.app, ["archivedb", "--apply"], env={"DB_DATABASE": str(database)}
    )
    assert blocked.exit_code == 1
    assert "upgradedb" in blocked.output

    for _ in range(2):
        result = CliRunner().invoke(
            cli.app, ["upgradedb"], env={"DB_DATABASE": str(database)}
        )
        assert result.exit_code == 0, result.output

    archived = CliRunner().invoke(
        cli.app, ["archivedb", "--apply"], env={"DB_DATABASE": str(database)}
    )
    assert archived.exit_code == 0, archived.output
    assert "Archived 0" in archived.output

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT * FROM grant_stats").fetchall() == []
        assert connection.execute("SELECT * FROM tokens").fetchall() == [
            ("client", b"token", None, None)
        ]


def test_archive_includes_undated_grants_only_after_grace(
    tmp_path: Path,
) -> None:
    database = tmp_path / "sqlite.db"
    env = {"DB_DATABASE": str(database)}
    runner = CliRunner()
    assert runner.invoke(cli.app, ["initdb"], env=env).exit_code == 0
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            INSERT INTO tokens VALUES ('old', 'token', 1, 1);
            INSERT INTO tokens VALUES ('recent', 'token', unixepoch('2027-01-01'), NULL);
            INSERT INTO tokens VALUES ('boundary', 'token', unixepoch('2026-07-11'), NULL);
            INSERT INTO tokens VALUES ('legacy', 'token', NULL, NULL);
            INSERT INTO tokens VALUES ('revoked', NULL, NULL, 42);
            INSERT INTO tokens VALUES ('unknown', NULL, NULL, NULL);
        """)
    args = ["archivedb"]
    unsafe = runner.invoke(
        cli.app, [*args, "--apply"], env={**env, "DB_LEGACY_BEFORE": "0"}
    )
    assert unsafe.exit_code == 2
    assert "YYYY-MM-DD" in unsafe.output
    missing = runner.invoke(cli.app, args, env={**env, "DB_LEGACY_BEFORE": None})
    assert missing.exit_code == 0
    assert "Retaining 3 undated grants" in missing.output
    env["DB_LEGACY_BEFORE"] = "2026-07-11"
    with freezegun.freeze_time("2027-02-05 23:59:59"):
        dated_only = runner.invoke(cli.app, [*args, "--apply"], env=env)
        assert dated_only.exit_code == 0
        assert "Archived 1" in dated_only.output
        assert "Retaining 3 undated grants" in dated_only.output
        assert "2026-07-11" in dated_only.output
        assert "eligible on 2027-02-06 UTC" in dated_only.output
    with freezegun.freeze_time("2027-02-06"):
        override = {**env, "DB_LEGACY_BEFORE": "2026-07-12"}
        assert (
            "Retaining 3 undated grants"
            in runner.invoke(cli.app, args, env=override).output
        )
        assert (
            "Would archive 4"
            in runner.invoke(
                cli.app, ["archivedb", "--legacy-before", "2026-07-11"], env=override
            ).output
        )
        assert (
            "Archived 4" in runner.invoke(cli.app, [*args, "--apply"], env=env).output
        )
        assert (
            "Archived 0" in runner.invoke(cli.app, [*args, "--apply"], env=env).output
        )
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT client_id FROM tokens").fetchall() == [
            ("recent",)
        ]
        assert connection.execute(
            "SELECT * FROM grant_stats ORDER BY day"
        ).fetchall() == [(None, 3, 1), ("1970-01-01", 1, 1), ("2026-07-11", 1, 0)]


def test_archive_loop_is_bounded_and_counts_each_grant_once(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    env = {"DB_DATABASE": str(database), "DB_LEGACY_BEFORE": "2020-01-01"}
    runner = CliRunner()
    assert runner.invoke(cli.app, ["initdb"], env=env).exit_code == 0
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO tokens VALUES (?, NULL, NULL, 1)",
            [(str(i),) for i in range(1001)],
        )
        connection.execute("INSERT INTO tokens VALUES ('dated', 'token', 1, 1)")

    args = ["archivedb", "--count-only"]
    assert runner.invoke(cli.app, args, env=env).output.strip() == "1000"
    for limit in ("0", "-1", "1001"):
        assert (
            runner.invoke(
                cli.app, [*args, "--apply", "--limit", limit], env=env
            ).exit_code
            == 2
        )
    for expected, flags in [(1000, []), (1, ["--limit", "1"]), (1, []), (0, [])]:
        run = runner.invoke(cli.app, [*args, "--apply", *flags], env=env)
        assert run.exit_code == 0, run.output
        assert run.output.strip() == str(expected)
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT * FROM grant_stats ORDER BY day"
        ).fetchall() == [(None, 1001, 0), ("1970-01-01", 1, 1001)]


def test_archivedb_rolls_up_partial_days_once(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    env = {"DB_DATABASE": str(database)}
    runner = CliRunner()
    assert runner.invoke(cli.app, ["initdb"], env=env).exit_code == 0
    issued = datetime(2025, 1, 1, 12, tzinfo=UTC)
    start = int(issued.timestamp())
    expiry = start + 180 * 86400
    with sqlite3.connect(database) as connection:
        connection.executemany(
            "INSERT INTO tokens VALUES (?, ?, ?, ?)",
            [
                ("early", None, start, expiry - 1),
                ("expired", None, start, expiry),
                ("rotated", "token", start, expiry - 1),
                ("later", "token", start + 1, start + 1),
                ("legacy", "token", None, None),
            ],
        )

    with freezegun.freeze_time(issued + timedelta(days=210)):
        preview = runner.invoke(cli.app, ["archivedb"], env=env)
        assert "Would archive 3" in preview.output
        result = runner.invoke(cli.app, ["archivedb", "--apply"], env=env)
        assert "Archived 3" in result.output
        repeat = runner.invoke(cli.app, ["archivedb", "--apply"], env=env)
        assert "Archived 0" in repeat.output
        later = runner.invoke(
            cli.app, ["archivedb", "--apply", "--grace-days", "29"], env=env
        )
        assert "Archived 1" in later.output

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT client_id FROM tokens").fetchall() == [
            ("legacy",)
        ]
        assert connection.execute(
            "SELECT * FROM grant_stats ORDER BY day"
        ).fetchall() == [
            ("2025-01-01", 4, 0),
            ("2025-06-30", 0, 2),
        ]


def test_archivedb_rolls_back_counts_if_deletion_fails(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    env = {"DB_DATABASE": str(database)}
    runner = CliRunner()
    assert runner.invoke(cli.app, ["initdb"], env=env).exit_code == 0
    with sqlite3.connect(database) as connection:
        connection.executescript("""
            INSERT INTO tokens VALUES ('old', 'token', 1, 1);
            CREATE TRIGGER block BEFORE DELETE ON tokens BEGIN
                SELECT RAISE(ABORT, 'blocked');
            END;
        """)
    result = runner.invoke(cli.app, ["archivedb", "--apply"], env=env)
    assert isinstance(result.exception, sqlite3.IntegrityError)
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT token FROM tokens").fetchone() == ("token",)
        connection.execute("DROP TRIGGER block")
    assert runner.invoke(cli.app, ["archivedb", "--apply"], env=env).exit_code == 0
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT grants_issued FROM grant_stats"
        ).fetchone() == (1,)


def test_cleandb_reclaims_space_without_removing_tokens(tmp_path: Path) -> None:
    database = tmp_path / "sqlite.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(
            "CREATE TABLE tokens(client_id TEXT PRIMARY KEY, token BLOB);"
            "INSERT INTO tokens VALUES ('keep', X'746F6B656E');"
            "INSERT INTO tokens VALUES ('remove', zeroblob(100000));"
            "DELETE FROM tokens WHERE client_id = 'remove';"
        )
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] > 0

    result = CliRunner().invoke(
        cli.app, ["cleandb"], env={"DB_DATABASE": str(database)}
    )

    assert result.exit_code == 0, result.output
    with sqlite3.connect(database) as connection:
        assert connection.execute("PRAGMA freelist_count").fetchone()[0] == 0
        assert connection.execute("SELECT * FROM tokens").fetchall() == [
            ("keep", b"token")
        ]


def test_database_failure_exits_nonzero(tmp_path: Path) -> None:
    result = CliRunner().invoke(
        cli.app,
        ["initdb"],
        env={"DB_DATABASE": str(tmp_path / "missing" / "sqlite.db")},
    )

    assert result.exit_code != 0
    assert isinstance(result.exception, sqlite3.OperationalError)
