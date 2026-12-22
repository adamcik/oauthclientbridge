import sys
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
    limit: Annotated[
        int, Option(min=1, max=db.MAX_ARCHIVE_BATCH, help="Maximum grants in this run.")
    ] = db.MAX_ARCHIVE_BATCH,
    count_only: Annotated[
        bool,
        Option(
            "--count-only",
            help="Print only the batch size; zero means no eligible grants.",
        ),
    ] = False,
    lifetime_days: Annotated[
        int | None, Option(min=1, help="Override DB_LIFETIME_DAYS.")
    ] = None,
    grace_days: Annotated[
        int | None, Option(min=0, help="Override DB_GRACE_DAYS.")
    ] = None,
    legacy_before: Annotated[
        str | None,
        Option(
            help="Override DB_LEGACY_BEFORE. All undated grants must predate this UTC date (YYYY-MM-DD)."
        ),
    ] = None,
    apply: Annotated[
        bool, Option("--apply", help="Save counts and delete rows.")
    ] = False,
) -> None:
    """Preview one batch of old grants. Repeat --apply until the count is zero.

    Use only for providers with a fixed grant lifetime. Archived clients become
    unknown and no longer qualify for the revoked-grant workaround. Grants with
    no creation timestamp are retained unless DB_LEGACY_BEFORE or --legacy-before
    is set. The same lifetime and grace apply to both groups.
    """
    try:
        database = settings.DatabaseSettings()
    except ValidationError as exc:
        if any(error["loc"] == ("legacy_before",) for error in exc.errors()):
            raise typer.BadParameter(
                "Expected YYYY-MM-DD", param_hint="DB_LEGACY_BEFORE"
            ) from exc
        raise
    if lifetime_days is not None:
        database.lifetime_days = lifetime_days
    if grace_days is not None:
        database.grace_days = grace_days
    if legacy_before is not None:
        try:
            database.legacy_before = settings.parse_legacy_before(legacy_before)
        except ValueError as exc:
            raise typer.BadParameter(
                "Expected YYYY-MM-DD", param_hint="--legacy-before"
            ) from exc
    try:
        result = db.archive_grants(database, apply=apply, limit=limit)
    except db.ArchiveSchemaRequired as exc:
        typer.echo("Run oauthclientbridge upgradedb before archiving.", err=True)
        raise typer.Exit(1) from exc
    if count_only:
        typer.echo(result.count)
        return
    action = "Archived" if apply else "Would archive"
    typer.echo(
        f"{action} {result.count} grants (limit: {limit}, cutoff: {result.cutoff} inclusive)."
    )
    if result.legacy_count:
        status = "Including" if result.includes_legacy else "Retaining"
        if not result.includes_legacy and result.legacy_count == limit:
            status = "Retaining at least"
        detail = (
            f"issued before {database.legacy_before} UTC, eligible on {result.legacy_eligible_on} UTC"
            if result.legacy_eligible_on
            else "DB_LEGACY_BEFORE unset"
        )
        typer.echo(f"{status} {result.legacy_count} undated grants ({detail}).")


@app.command()
def cleandb() -> None:
    """Vacuum the database to reclaim unused space."""
    database = settings.DatabaseSettings()
    db.vacuum(database)
    typer.echo(f"Vacuumed {database.database}")
