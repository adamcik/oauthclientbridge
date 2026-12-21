import sys
from datetime import timedelta
from typing import Annotated

import typer
import uvicorn
from pydantic import ValidationError
from typer import (
    Option,  # pyright: ignore[reportUnknownVariableType] # Typer's Click ParamType annotation lacks a type argument.
)

import oauthclientbridge
from oauthclientbridge import db, settings, startup

app = typer.Typer(
    help="Run and administer OAuth Client Bridge.",
    add_completion=False,
    pretty_exceptions_enable=False,
)


def main() -> None:
    # Version inspection must also work when deployment configuration is invalid.
    if sys.argv[1:2] == ["--version"]:
        _show_version()
        return

    with startup.bootstrap():
        app(args=sys.argv[1:] or ["serve"])


def _show_version() -> None:
    typer.echo(
        f"oauthclientbridge {oauthclientbridge.__version__} "
        f"(revision: {oauthclientbridge.__revision__}, "
        f"dirty: {oauthclientbridge.__dirty__})"
    )


def _version_callback(value: bool) -> None:
    if value:
        _show_version()
        raise typer.Exit()


@app.callback()
def _options(
    version: Annotated[
        bool,
        Option(
            "--version",
            help="Show installed build provenance.",
            callback=_version_callback,
            is_eager=True,
        ),
    ] = False,
) -> None:
    pass


@app.command()
def serve(
    host: Annotated[str, Option()] = "127.0.0.1",
    port: Annotated[int, Option(min=1, max=65535)] = 8000,
    uds: Annotated[str | None, Option(help="Unix socket path.")] = None,
    fd: Annotated[
        int | None, Option(min=0, help="Inherited listening socket FD.")
    ] = None,
    workers: Annotated[int, Option(min=1, envvar="WORKERS")] = 4,
    timeout_graceful_shutdown: Annotated[
        int, Option(min=0, envvar="ASGI_GRACEFUL_SHUTDOWN_TIMEOUT")
    ] = 25,
) -> None:
    """Serve the ASGI application (the default when no command is given)."""
    uvicorn.run(
        "oauthclientbridge.asgi:create_app",
        factory=True,
        proxy_headers=False,
        host=host,
        port=port,
        uds=uds,
        fd=fd,
        workers=workers,
        timeout_graceful_shutdown=timeout_graceful_shutdown,
        log_config=None,
        access_log=False,
    )


@app.command()
def initdb() -> None:
    """Initialize the database configured by DB_DATABASE."""
    database = settings.DatabaseSettings()
    db.initialize(database)
    typer.echo(f"Initialized {database.database}")


@app.command()
def upgradedb() -> None:
    """Upgrade the database schema without removing existing tokens."""
    database = settings.DatabaseSettings()
    db.upgrade(database)
    typer.echo(f"Upgraded {database.database}")


@app.command()
def archivedb(
    lifetime_days: Annotated[
        int, Option(min=1, help="Grant lifetime from issue.")
    ] = 180,
    grace_days: Annotated[int, Option(min=0, help="Extra days to keep rows.")] = 30,
    legacy_only: Annotated[
        bool,
        Option(
            "--legacy-only",
            help="Only archive undated grants using DB_LEGACY_BEFORE.",
        ),
    ] = False,
    legacy_before: Annotated[
        str | None,
        Option(
            help="Only archive undated grants. Supply a verified date (YYYY-MM-DD UTC) before which all were issued. Lifetime and grace still apply."
        ),
    ] = None,
    apply: Annotated[
        bool, Option("--apply", help="Save counts and delete rows.")
    ] = False,
) -> None:
    """Preview replacing old grants with daily counts (Spotify defaults).

    Use only for providers with a fixed grant lifetime. Archived clients become
    unknown and no longer qualify for the revoked-grant workaround. Grants with
    no creation timestamp are retained unless --legacy-only or --legacy-before
    is set. Either selects only undated grants.
    """
    try:
        database = settings.DatabaseSettings()
    except ValidationError as exc:
        if any(error["loc"] == ("legacy_before",) for error in exc.errors()):
            raise typer.BadParameter(
                "Expected YYYY-MM-DD", param_hint="DB_LEGACY_BEFORE"
            ) from exc
        raise
    bound = database.legacy_before if legacy_only else None
    if legacy_before is not None:
        try:
            bound = settings.parse_legacy_before(legacy_before)
        except ValueError as exc:
            raise typer.BadParameter(
                "Expected YYYY-MM-DD", param_hint="--legacy-before"
            ) from exc
    if legacy_only and bound is None:
        raise typer.BadParameter(
            "Set DB_LEGACY_BEFORE or supply --legacy-before YYYY-MM-DD.",
            param_hint="--legacy-only",
        )
    if bound is not None:
        eligible = bound + timedelta(days=lifetime_days + grace_days)
        typer.echo(
            f"Undated grants issued before {bound} UTC are eligible on {eligible} UTC."
        )
    try:
        count = db.archive_grants(
            database,
            lifetime_days=lifetime_days,
            grace_days=grace_days,
            legacy_before=bound,
            apply=apply,
        )
    except db.LegacyRetentionPending as exc:
        typer.echo(f"Retaining {exc.count} undated grants until then.")
        return
    except db.ArchiveSchemaRequired as exc:
        typer.echo("Run oauthclientbridge upgradedb before archiving.", err=True)
        raise typer.Exit(1) from exc
    action = "Archived" if apply else "Would archive"
    if bound is not None:
        typer.echo(f"{action} {count} undated grants")
        return
    typer.echo(
        f"{action} {count} grants aged at least {lifetime_days + grace_days} days"
    )


@app.command()
def cleandb() -> None:
    """Vacuum the database to reclaim unused space."""
    database = settings.DatabaseSettings()
    db.vacuum(database)
    typer.echo(f"Vacuumed {database.database}")
