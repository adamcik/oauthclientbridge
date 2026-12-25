import contextlib
import sqlite3
import time
import uuid
from collections.abc import Generator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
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


@dataclass(frozen=True)
class ArchiveResult:
    """One batch. When legacy rows are excluded, report up to one batch retained."""

    count: int
    cutoff: datetime
    legacy_count: int
    legacy_eligible_on: date | None
    includes_legacy: bool


MAX_ARCHIVE_BATCH = 1000


def _has_archive(c: sqlite3.Cursor) -> bool:
    c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='grant_stats'")
    return c.fetchone() is not None


def archive_grants(
    database: DatabaseSettings,
    *,
    apply: bool = False,
    limit: int = MAX_ARCHIVE_BATCH,
) -> ArchiveResult:
    """Count eligible grants or atomically replace them with UTC daily totals.

    Count issuance and invalidation on their own dates. A legacy grant can
    have a known invalidation date even when its issue date is unknown.
    """
    if not 1 <= limit <= MAX_ARCHIVE_BATCH:
        raise ValueError("Invalid archive batch size")
    retention = timedelta(days=database.lifetime_days + database.grace_days)
    now = time_utils.utcnow().replace(microsecond=0)
    cutoff = now - retention
    eligible_on = database.legacy_before + retention if database.legacy_before else None
    include_legacy = eligible_on is not None and now.date() >= eligible_on
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.ARCHIVE_GRANTS,
            transaction=True,
            immediate=apply,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        if not _has_archive(c):
            raise ArchiveSchemaRequired
        # Freeze one batch for both counters and deletion. Separate index ranges
        # avoid scanning undated rows when their issue dates are unknown.
        c.execute(
            """
            CREATE TEMP TABLE archive_batch AS
            SELECT rowid AS id, created_at FROM tokens WHERE created_at <= ?
            UNION ALL
            SELECT rowid, created_at FROM tokens WHERE ? AND created_at IS NULL
            LIMIT ?
        """,
            (int(cutoff.timestamp()), include_legacy, limit),
        )
        c.execute("SELECT COUNT(*), COUNT(*) - COUNT(created_at) FROM archive_batch")
        count, legacy_count = c.fetchone()
        if not include_legacy:
            c.execute(
                "SELECT COUNT(*) FROM (SELECT 1 FROM tokens WHERE created_at IS NULL LIMIT ?)",
                (limit,),
            )
            legacy_count = c.fetchone()[0]
        result = ArchiveResult(count, cutoff, legacy_count, eligible_on, include_legacy)
        if not apply or not count:
            return result

        c.execute(
            """
            INSERT INTO grant_stats (day, grants_issued)
            SELECT date(created_at, 'unixepoch'), COUNT(*)
            FROM archive_batch
            GROUP BY 1
            ON CONFLICT DO UPDATE SET
                grants_issued = grants_issued + excluded.grants_issued
            """,
        )
        c.execute(
            """
            INSERT INTO grant_stats (day, invalidations_observed)
            SELECT date(last_updated_at, 'unixepoch'), COUNT(*)
            FROM tokens WHERE rowid IN (SELECT id FROM archive_batch) AND token IS NULL
            GROUP BY 1
            ON CONFLICT DO UPDATE SET
                invalidations_observed = invalidations_observed + excluded.invalidations_observed
            """,
        )
        c.execute("DELETE FROM tokens WHERE rowid IN (SELECT id FROM archive_batch)")
        return result


@contextlib.contextmanager
def cursor(
    name: types.DatabaseOperation,
    *,
    connection: sqlite3.Connection,
    database_name: str,
    transaction: bool = False,
    immediate: bool = False,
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
                            c.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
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


def track_unknown_client_retry(
    client_id: types.ClientId, database: DatabaseSettings
) -> bool:
    """Remember a first rejection across workers, without storing client secrets.

    Hits are read-only and do not extend retention. Serialize misses, eviction,
    and insertion so concurrent workers agree on which request is the first.
    False means a first-observation marker was committed. This table is a
    bounded compatibility cache, not evidence of a grant.
    """
    try:
        result = _track_unknown_client_retry(client_id, database)
    except Error:
        telemetry.record_unknown_client_retry("error")
        raise
    telemetry.record_unknown_client_retry(
        "repeat" if result.repeated else "first_seen",
        expired=result.expired,
        evicted=result.evicted,
    )
    return result.repeated


def unknown_client_retry_counts(database: DatabaseSettings) -> dict[str, int]:
    """Read cache occupancy without deleting markers or counting them as grants."""
    now = int(time_utils.utcnow().timestamp())
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.COUNT_UNKNOWN_CLIENT_RETRIES,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            "SELECT COALESCE(SUM(expires_at > ?), 0), "
            "COALESCE(SUM(expires_at <= ?), 0) FROM unknown_client_retries",
            (now, now),
        )
        active, expired = c.fetchone()
    return {"active": int(active), "expired": int(expired)}


@dataclass(frozen=True)
class _UnknownClientRetryResult:
    """The committed outcome; counters must not count rolled-back removals."""

    repeated: bool
    expired: int = 0
    evicted: int = 0


def _track_unknown_client_retry(
    client_id: types.ClientId, database: DatabaseSettings
) -> _UnknownClientRetryResult:
    with (
        _connect(database) as connection,
        cursor(
            name=types.DatabaseOperation.LOOKUP_UNKNOWN_CLIENT_RETRY,
            connection=connection,
            database_name=database.database,
        ) as c,
    ):
        c.execute(
            "SELECT expires_at FROM unknown_client_retries WHERE client_id = ?",
            (str(client_id),),
        )
        row = c.fetchone()
        now = int(time_utils.utcnow().timestamp())
        if row is not None and int(row[0]) > now:
            return _UnknownClientRetryResult(repeated=True)

        with cursor(
            name=types.DatabaseOperation.TRACK_UNKNOWN_CLIENT_RETRY,
            transaction=True,
            immediate=True,
            connection=connection,
            database_name=database.database,
        ) as writer:
            writer.execute(
                "SELECT expires_at FROM unknown_client_retries WHERE client_id = ?",
                (str(client_id),),
            )
            row = writer.fetchone()
            now = int(time_utils.utcnow().timestamp())
            if row is not None and int(row[0]) > now:
                return _UnknownClientRetryResult(repeated=True)

            writer.execute(
                "DELETE FROM unknown_client_retries WHERE expires_at <= ?", (now,)
            )
            expired = writer.rowcount
            writer.execute("SELECT COUNT(*) FROM unknown_client_retries")
            count = int(writer.fetchone()[0])
            remove = count - database.unknown_client_retry_max_entries + 1
            evicted = 0
            if remove > 0:
                writer.execute(
                    "DELETE FROM unknown_client_retries WHERE client_id IN "
                    "(SELECT client_id FROM unknown_client_retries "
                    "ORDER BY expires_at, rowid LIMIT ?)",
                    (remove,),
                )
                evicted = writer.rowcount
            writer.execute(
                "INSERT INTO unknown_client_retries (client_id, expires_at) VALUES (?, ?)",
                (str(client_id), now + database.unknown_client_retry_ttl_seconds),
            )
    return _UnknownClientRetryResult(repeated=False, expired=expired, evicted=evicted)


def update(
    client_id: types.ClientId,
    token: types.EncryptedToken | None,
    database: DatabaseSettings,
    expected_token: types.EncryptedToken | None = None,
) -> int:
    """Refresh responses must match the ciphertext read before the upstream call."""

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
        # Legacy rows store bytes as BLOBs; newer rows use base64 TEXT.
        c.execute(
            "UPDATE tokens SET token = ?, last_updated_at = ? "
            "WHERE client_id = ? AND token IS NOT NULL "
            "AND (? IS NULL OR CAST(token AS BLOB) = ?)",
            (
                _prepare_token(token),
                _prepare_timestamp(now),
                str(client_id),
                expected_token,
                expected_token,
            ),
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
