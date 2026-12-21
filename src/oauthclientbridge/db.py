import contextlib
import sqlite3
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from importlib import resources

from opentelemetry import metrics, trace

from oauthclientbridge import telemetry, types
from oauthclientbridge.settings import DatabaseSettings
from oauthclientbridge.utils import time as time_utils

Error = sqlite3.Error
IntegrityError = sqlite3.IntegrityError

tracer = trace.get_tracer(__name__)
meter = metrics.get_meter(__name__)
_DATABASE_ERROR_LABELS: tuple[tuple[type[sqlite3.Error], types.DatabaseError], ...] = (
    (sqlite3.InterfaceError, types.DatabaseError.INTERFACE_ERROR),
    (sqlite3.DataError, types.DatabaseError.DATA_ERROR),
    (sqlite3.OperationalError, types.DatabaseError.OPERATIONAL_ERROR),
    (sqlite3.IntegrityError, types.DatabaseError.INTEGRITY_ERROR),
    (sqlite3.InternalError, types.DatabaseError.INTERNAL_ERROR),
    (sqlite3.ProgrammingError, types.DatabaseError.PROGRAMMING_ERROR),
    (sqlite3.NotSupportedError, types.DatabaseError.NOT_SUPPORTED_ERROR),
    (sqlite3.DatabaseError, types.DatabaseError.DATABASE_ERROR),
    (sqlite3.Error, types.DatabaseError.ERROR),
)

_db_cursor_total_counter = meter.create_counter(
    name="oauth.db.cursor.total",
    description="Measures the total number of logical database operations.",
)

_db_cursor_duration_histogram = meter.create_histogram(
    name="oauth.db.cursor.duration",
    description="Measures the duration of a logical database operation.",
    unit="s",
)


def generate_id() -> types.ClientId:
    return types.ClientId(uuid.uuid4())


def validate_client_id(client_id: str) -> types.ClientId:
    return types.ClientId(uuid.UUID(client_id))


@dataclass(frozen=True)
class TokenRecord:
    client_id: types.ClientId
    encrypted_token: types.EncryptedToken | None
    created_at: datetime | None
    last_updated_at: datetime | None


def _create_tables(connection: sqlite3.Connection) -> None:
    schema = resources.files("oauthclientbridge").joinpath("schema.sql").read_text()
    connection.executescript(schema)


def initialize(database: DatabaseSettings) -> None:
    with _connect(database) as c:
        c.execute("PRAGMA journal_mode=WAL")
        _create_tables(c)


def upgrade(database: DatabaseSettings) -> None:
    with _connect(database) as c:
        columns = {
            row[1].decode("ascii") if isinstance(row[1], bytes) else row[1]
            for row in c.execute("PRAGMA table_info(tokens)").fetchall()
        }
        if "created_at" not in columns:
            c.execute("ALTER TABLE tokens ADD COLUMN created_at INTEGER")
        if "last_updated_at" not in columns:
            c.execute("ALTER TABLE tokens ADD COLUMN last_updated_at INTEGER")
        _create_tables(c)


def is_initialized(database: DatabaseSettings) -> bool:
    """Return whether the configured database has the bridge schema."""
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.CHECK_TOKENS_TABLE,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'tokens'"
        )
        return c.fetchone() is not None


# TODO: Make this internal in favour of always needing to have a cursor
# https://github.com/open-telemetry/opentelemetry-python-contrib/issues/3082
# is the driver for this idea, as connection.execute() is not instrumented.
def _database_connect_args(
    settings: DatabaseSettings,
) -> tuple[str, bool]:
    database = settings.database
    if database == ":memory:":
        return ("file:oauthclientbridge?mode=memory&cache=shared", True)
    return (database, database.startswith("file:"))


def _open_connection(settings: DatabaseSettings) -> sqlite3.Connection:
    database, uri = _database_connect_args(settings)
    connection = sqlite3.connect(
        database,
        timeout=settings.timeout,
        isolation_level=None,
        uri=uri,
    )
    connection.text_factory = _bytes_text_factory
    for pragma in settings.pragmas:
        connection.execute(pragma)
    return connection


@contextlib.contextmanager
def _connect(
    settings: DatabaseSettings,
) -> Generator[sqlite3.Connection, None, None]:
    """Open a connection that is closed when its operation finishes."""

    with contextlib.closing(_open_connection(settings)) as connection:
        yield connection


def _bytes_text_factory(value: bytes) -> bytes:
    return value


def vacuum(database: DatabaseSettings) -> None:
    with _connect(database) as c:
        c.execute("VACUUM")


class ArchiveSchemaRequired(Exception):
    """The database needs upgrading before grants can be archived."""


class LegacyRetentionPending(Exception):
    def __init__(self, count: int) -> None:
        super().__init__(count)
        self.count = count


def _has_archive(c: sqlite3.Cursor) -> bool:
    c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grant_stats'")
    return c.fetchone() is not None


def archive_grants(
    database: DatabaseSettings,
    *,
    lifetime_days: int,
    grace_days: int,
    apply: bool,
    legacy_before: date | None = None,
) -> int:
    """Count eligible grants or atomically replace them with UTC daily totals.

    Count issuance and invalidation on their own dates. A legacy grant can
    have a known invalidation date even when its issue date is unknown.
    """
    if lifetime_days < 1 or grace_days < 0:
        raise ValueError("Expected positive lifetime and nonnegative grace period")
    cutoff = int(time_utils.utcnow().timestamp()) - (lifetime_days + grace_days) * 86400
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.ARCHIVE_GRANTS,
            transaction=apply,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        if not _has_archive(c):
            raise ArchiveSchemaRequired
        if legacy_before is not None:
            # Enforcement did not reset grant age. Only an upper bound on the
            # original authorization date can establish eligibility for all rows.
            bound = datetime.combine(legacy_before, datetime.min.time(), UTC)
            if bound.timestamp() > cutoff:
                c.execute("SELECT COUNT(*) FROM tokens WHERE created_at IS NULL")
                raise LegacyRetentionPending(int(c.fetchone()[0]))
        # A NULL cutoff selects only undated grants; a date selects only dated ones.
        params = {"cutoff": cutoff if legacy_before is None else None}
        if not apply:
            c.execute(
                "SELECT COUNT(*) FROM tokens WHERE created_at <= :cutoff OR created_at IS :cutoff",
                params,
            )
            return int(c.fetchone()[0])

        c.execute(
            """
            INSERT INTO grant_stats (day, grants_issued)
            SELECT date(created_at, 'unixepoch'), COUNT(*)
            FROM tokens WHERE created_at <= :cutoff OR created_at IS :cutoff
            GROUP BY 1
            ON CONFLICT DO UPDATE SET
                grants_issued = grants_issued + excluded.grants_issued
            """,
            params,
        )
        c.execute(
            """
            INSERT INTO grant_stats (day, invalidations_observed)
            SELECT date(last_updated_at, 'unixepoch'), COUNT(*)
            FROM tokens WHERE (created_at <= :cutoff OR created_at IS :cutoff)
                AND token IS NULL
            GROUP BY 1
            ON CONFLICT DO UPDATE SET
                invalidations_observed = invalidations_observed + excluded.invalidations_observed
            """,
            params,
        )
        c.execute(
            "DELETE FROM tokens WHERE created_at <= :cutoff OR created_at IS :cutoff",
            params,
        )
        return c.rowcount


@contextlib.contextmanager
def cursor(
    name: types.DatabaseOperation,
    *,
    connection: sqlite3.Connection,
    database_name: str,
    transaction: bool = False,
) -> Generator[sqlite3.Cursor, None, None]:
    """Get SQLite cursor with automatic commit if no exceptions are raised."""
    start_time = time.monotonic()
    attributes = {
        "db.operation": name,
        "transaction": transaction,
        "db.system": "sqlite",
        "db.name": database_name,
    }
    with tracer.start_as_current_span(
        f"DB {name}", attributes={"transaction": transaction}
    ) as span:
        try:
            with connection as active_connection:
                c = active_connection.cursor()
                with (
                    contextlib.closing(c),
                    telemetry.record_database_latency_metric(name),
                ):
                    try:
                        if transaction:
                            c.execute("BEGIN")
                        yield c
                    except Exception as e:
                        span.record_exception(e)
                        if transaction:
                            active_connection.rollback()
                        raise
                    else:
                        if transaction:
                            active_connection.commit()
        except sqlite3.Error as e:
            telemetry.record_database_error_metric(name, _database_error_label(e))

            attributes["error.type"] = e.__class__.__name__
            raise
        finally:
            duration = time.monotonic() - start_time
            _db_cursor_duration_histogram.record(duration, attributes=attributes)
            _db_cursor_total_counter.add(1, attributes=attributes)


def _database_error_label(error: sqlite3.Error) -> types.DatabaseError:
    for exception_type, label in _DATABASE_ERROR_LABELS:
        if isinstance(error, exception_type):
            return label
    raise AssertionError("Unrecognized sqlite error")


def _prepare_token(token: types.EncryptedToken | None) -> str | None:
    """Convert token to str so it gets stored as text type in sqlite3.

    This is primarily to make it nicer to inspect the DB when debugging as the
    token is base64 encoded, not raw bytes.
    """
    return None if token is None else token.decode("ascii")


def _prepare_timestamp(value: datetime | None) -> int | None:
    return None if value is None else int(value.astimezone(UTC).timestamp())


def _parse_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, bytes):
        value = int(value.decode("ascii"))
    if not isinstance(value, int):
        raise TypeError(f"Unsupported datetime value: {type(value)!r}")
    return datetime.fromtimestamp(value, UTC)


def insert(
    client_id: types.ClientId,
    token: types.EncryptedToken,
    database: DatabaseSettings,
    inserted_fields: tuple[str, ...] | None = None,
    span: trace.Span | None = None,
) -> None:
    """Store encrypted token and return what client_id it was stored under."""

    now = time_utils.utcnow()
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.INSERT_TOKEN,
            transaction=True,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            (
                "INSERT INTO tokens "
                "(client_id, token, created_at, last_updated_at) VALUES (?, ?, ?, ?)"
            ),
            (
                str(client_id),
                _prepare_token(token),
                _prepare_timestamp(now),
                _prepare_timestamp(now),
            ),
        )
        if inserted_fields is not None:
            (span or trace.get_current_span()).add_event(
                "Inserting token", {"inserted_fields": inserted_fields}
            )


def lookup(client_id: types.ClientId, database: DatabaseSettings) -> TokenRecord:
    """Lookup a client_id and return encrypted token plus metadata.

    Raises a LookupError if client_id is not found.
    Returns the encrypted token or None if token is revoked.
    """
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.LOOKUP_TOKEN,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            "SELECT token, created_at, last_updated_at FROM tokens WHERE client_id = ?",
            (str(client_id),),
        )
        row = c.fetchone()

    if row is None:
        raise LookupError("Client not found.")

    token_value = row[0]
    return TokenRecord(
        client_id=client_id,
        encrypted_token=types.EncryptedToken(bytes(token_value))
        if token_value
        else None,
        created_at=_parse_datetime(row[1]),
        last_updated_at=_parse_datetime(row[2]),
    )


def update(
    client_id: types.ClientId,
    token: types.EncryptedToken | None,
    database: DatabaseSettings,
) -> int:
    """Rotate or clear a token. Late responses must not undo or redate invalidation."""

    now = time_utils.utcnow()
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.UPDATE_TOKEN,
            transaction=True,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            "UPDATE tokens SET token = ?, last_updated_at = ? "
            "WHERE client_id = ? AND token IS NOT NULL",
            (_prepare_token(token), _prepare_timestamp(now), str(client_id)),
        )
        trace.get_current_span().add_event("Update result", {"rows": c.rowcount})
        rowcount = int(c.rowcount)

    return rowcount


def token_state_counts(database: DatabaseSettings) -> dict[str, int]:
    """Read retained and archived grants from one SQLite snapshot."""

    with _connect(database) as connection:
        return _token_state_counts(
            connection,
            database_name=database.database,
        )


def _token_state_counts(
    connection: sqlite3.Connection,
    *,
    database_name: str,
) -> dict[str, int]:
    archive = None
    try:
        with cursor(
            name=types.DatabaseOperation.COUNT_TOKEN_STATES,
            transaction=True,
            connection=connection,
            database_name=database_name,
        ) as c:
            c.execute(
                """
                SELECT
                    SUM(CASE WHEN token IS NOT NULL THEN 1 ELSE 0 END) AS present,
                    SUM(CASE WHEN token IS NULL THEN 1 ELSE 0 END) AS revoked
                FROM tokens
                """
            )
            row = c.fetchone()
            if _has_archive(c):
                c.execute(
                    "SELECT SUM(grants_issued), SUM(invalidations_observed) FROM grant_stats"
                )
                archive = c.fetchone()
    except sqlite3.OperationalError as e:
        if str(e) != "no such table: tokens":
            raise
        row = None

    return {
        "present": int(row[0] or 0) if row else 0,
        "revoked": int(row[1] or 0) if row else 0,
        "archived": int(archive[0] or 0) if archive else 0,
        "archived_invalidations": int(archive[1] or 0) if archive else 0,
    }
