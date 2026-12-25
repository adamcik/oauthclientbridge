import logging
import os
import sys
from collections.abc import Callable
from datetime import date
from enum import IntEnum, StrEnum
from http import HTTPStatus
from importlib.metadata import PackageNotFoundError, metadata, version
from pathlib import Path
from typing import Literal, Self, cast

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SecretsSettingsSource,
    SettingsConfigDict,
)

from oauthclientbridge.errors import OAuthError


class _CredentialSettings(BaseSettings):
    """Read systemd credential files as a fallback to explicit and environment values.

    Each category keeps its normal prefix, so OAuth's client secret is the file
    OAUTH_CLIENT_SECRET inside CREDENTIALS_DIRECTORY. Resolve the directory when
    constructing settings, not when importing this module.
    """

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        if (
            isinstance(file_secret_settings, SecretsSettingsSource)
            and file_secret_settings.secrets_dir is None
        ):
            # Keep the per-construction source's other options and explicit directory.
            file_secret_settings.secrets_dir = (
                os.environ.get("CREDENTIALS_DIRECTORY") or None
            )
        return init_settings, env_settings, dotenv_settings, file_secret_settings


def _settings_factory[T: BaseSettings](
    settings_type: type[T],
) -> Callable[[], T]:
    # BaseSettings reads required values from its configured sources.
    return cast(Callable[[], T], settings_type)


class OAuthSettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="OAUTH_")

    client_id: str
    """Client ID provided by upstream OAuth provider."""

    client_secret: SecretStr
    """Client secret provided by upstream OAuth provider."""

    grant_type: str = "refresh_token"
    """Type of grant to request from upstream."""

    scopes: set[str] = Field(default_factory=set)
    """Default OAuth scopes to request from the upstream provider."""

    allowed_scopes: set[str] | None = None
    """Allowed requested OAuth scopes. None permits dynamic requested scopes."""

    authorization_uri: str
    """Upstream authorization URI to redirect users to."""

    token_uri: str
    """Upstream token URI."""

    refresh_uri: str | None = None
    """Upstream refresh URI. Will fallback to the token URI if not set."""

    redirect_uri: str = "http://localhost:5000/callback"
    """
    Bridge callback URI to send users back to. Should exactly match URI
    registered with the upstream provider.
    """

    def upstream_origin(self) -> str:
        """Require both token exchanges to use one credential-free HTTPS origin."""
        origins: list[httpx.URL] = []
        for uri in (self.token_uri, self.refresh_uri or self.token_uri):
            try:
                url = httpx.URL(uri)
            except httpx.InvalidURL:
                raise ValueError(
                    "prepared transport requires valid OAuth endpoint URIs"
                ) from None
            if url.scheme != "https" or not url.host or url.userinfo:
                raise ValueError(
                    "prepared transport requires HTTPS token/refresh URIs without userinfo"
                )
            origins.append(url.copy_with(path="/", query=None, fragment=None))
        if origins[0] != origins[1]:
            raise ValueError("prepared transport requires one token/refresh origin")
        return str(origins[0])


class FetchSettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="FETCH_")

    versions: tuple[Literal["HTTP/2", "HTTP/1.1"], ...] = ("HTTP/2",)
    """TLS ALPN preference/allowlist, not a retry or downgrade sequence."""

    max_streams: int = Field(4, ge=1)
    """Local H2 lease limit, not reserved peer credit. H1 admits one.

    Each worker owns one admitting connection and at most one preparing/draining
    replacement. Unavailable or saturated admission fails immediately. Every
    permitted retry uses a different connection from its preceding attempt.
    """

    max_admission_age: float = Field(60, gt=0, allow_inf_nan=False)
    """Seconds since preparation starts before a connection stops admitting work.

    This is an age cap, not an idle timeout. Existing response leases drain
    separately; failed replacement never permits admission beyond this cap.
    """

    prepare_ahead: float = Field(10, gt=0, allow_inf_nan=False)
    """Begin replacement this many seconds before the admission-age cap.

    Must be less than max_admission_age. This headroom lets preparation retry
    while the preceding healthy connection can still admit work.
    """

    total_timeout: float = 20.0
    """Overall allowed timeout across all retires, backoff and retry-after time."""

    timeout: float = 5.0
    """
    Number of seconds to wait for initial connection and subsequent reads to
    upstream OAuth endpoint for a single fetch attempt.
    """

    total_attempts: int = Field(3, ge=1)
    """Maximum initial and retry attempts for fetching OAuth data."""

    retry_refresh_transport_errors: bool = False
    """Allow one replay of a refresh POST after a remote close or read failure.

    Opt in per provider only when availability outweighs ambiguous replay risk:
    the provider may have consumed or rotated the refresh token before losing
    the response. Authorization-code exchanges, timeouts, TLS verification
    failures, and admission failures are never replayed by this option. The replay
    uses a different connection and shares the attempt, deadline, and retry budget.
    """

    retry_budget_capacity: int = 8
    """Per-process maximum number of outgoing retries held in budget."""

    retry_budget_refill_per_initial: float = 0.25
    """How much retry budget each initial outgoing request replenishes."""

    retry_status_codes: tuple[HTTPStatus, ...] = Field(
        (
            HTTPStatus.TOO_MANY_REQUESTS,
            HTTPStatus.BAD_GATEWAY,
            HTTPStatus.SERVICE_UNAVAILABLE,
            HTTPStatus.GATEWAY_TIMEOUT,
        ),
    )
    """Status codes that should be considered retryable for oauth."""

    unavailable_status_codes: tuple[HTTPStatus, ...] = Field(
        (
            HTTPStatus.TOO_MANY_REQUESTS,
            HTTPStatus.BAD_GATEWAY,
            HTTPStatus.SERVICE_UNAVAILABLE,
            HTTPStatus.GATEWAY_TIMEOUT,
        )
    )
    """
    Status codes to treat as temporarily_unavailable when we can't decode the
    response. Remaining status codes treated as server_error.
    """

    error_types: dict[str, OAuthError] = Field(
        default_factory=lambda: {"errorTransient": OAuthError.TEMPORARILY_UNAVAILABLE},
    )
    """Non-standard oauth errors and what standard errors to translate them to."""

    backoff_factor: float = 0.1
    """Backoff factor to use for not hammering the oauth server too much."""

    backoff_jitter_min: float = 0.75
    """Lower multiplier bound for retry backoff jitter.

    Values below 1.0 allow some retries to happen sooner than the nominal
    backoff delay so jitter spreads clients around that base delay instead of
    only delaying them longer. `Retry-After` still acts as a floor when the
    provider supplies one.
    """

    backoff_jitter_max: float = 1.25
    """Upper multiplier bound for retry backoff jitter around the base delay."""

    @model_validator(mode="after")
    def validate_versions(self) -> Self:
        if not self.versions or len(set(self.versions)) != len(self.versions):
            raise ValueError("versions must be nonempty and unique")
        return self

    @model_validator(mode="after")
    def validate_preparation_window(self) -> Self:
        if self.prepare_ahead >= self.max_admission_age:
            raise ValueError("prepare_ahead must be less than max_admission_age")
        return self


def parse_legacy_before(value: str) -> date:
    """Reject timestamp coercion: a numeric zero would permit immediate deletion."""
    bound = date.fromisoformat(value)
    if bound.isoformat() != value:
        raise ValueError("Expected YYYY-MM-DD")
    return bound


class DatabaseSettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="DB_")

    database: str = "./sqlite.db"
    """SQLite3 database to store tokens information in."""

    lifetime_days: int = Field(default=180, ge=1)
    """Fixed lifetime of a grant from authorization, in days."""

    grace_days: int = Field(default=30, ge=0)
    """Additional days to retain expired grants before archival."""

    legacy_before: date | None = None
    """All undated grants must predate this UTC date. Omit to retain them."""

    unknown_client_retry_ttl_seconds: int = Field(default=3600, ge=1)
    """Remember unknown clients for this long so retries can receive the workaround.

    Shared by workers using this database. Repeated requests do not extend expiry;
    expired markers are removed when another marker is recorded.
    """

    unknown_client_retry_max_entries: int = Field(default=10000, ge=1)
    """Maximum retry markers; recording a new client evicts the earliest expiry."""

    timeout: float = 5
    """SQlite3 database timeout to use at "connection" time."""

    pragmas: list[str] = Field(
        default_factory=lambda: ["PRAGMA journal_mode = WAL"],
    )
    """ SQlite3 database PRAGMAs to run at connection time for database.
    Note, this is JSON formatted in the ENV."""

    @field_validator("legacy_before", mode="before")
    @classmethod
    def validate_legacy_before(cls, value: object) -> date | None:
        if value is None or isinstance(value, date):
            return value
        if isinstance(value, str):
            return parse_legacy_before(value)
        raise ValueError("Expected YYYY-MM-DD")


class SentrySettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="SENTRY_")

    enabled: bool = False
    """Whether to enable Sentry."""

    dsn: SecretStr | None = None
    """Sentry DSN."""

    release: str = Field(
        default_factory=lambda: f"oauthclientbridge@{_current_package_version()}",
    )
    """Release name sent to Sentry. Override with SENTRY_RELEASE when deploying."""

    sample_rate: float = 1.0
    """The sample rate for error events."""

    traces_sample_rate: float = 1.0
    """The sample rate for performance monitoring traces."""

    traces_sample_rate_overrides: dict[str, float] = Field(default_factory=dict)
    """Per-path performance trace sample-rate overrides."""

    @model_validator(mode="after")
    def check_dsn_if_enabled(self) -> "SentrySettings":
        if self.enabled and self.dsn is None:
            raise ValueError("SENTRY_DSN must be set if SENTRY_ENABLED is True")
        return self


class TelemetryExporter(StrEnum):
    OTLP_HTTP = "otlp_http"
    CONSOLE = "console"


class TelemetryComponent(StrEnum):
    TRACING = "tracing"
    METRICS = "metrics"


class TelemetrySettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="TELEMETRY_")

    components: set[TelemetryComponent] = Field(
        default_factory=lambda: {TelemetryComponent.TRACING}
    )
    """Set of OpenTelemetry components to enable (e.g., TRACING, METRICS)."""

    exporters: set[TelemetryExporter] = Field(
        default_factory=set,
    )
    """Set of OpenTelemetry exporters to use (e.g., OTLP_HTTP, CONSOLE)."""

    endpoint: str | None = "http://localhost:4318"
    """OpenTelemetry collector endpoint."""

    service_name: str = "oauthclientbridge"
    """Service name for OpenTelemetry traces and metrics."""

    service_namespace: str = "oauthclientbridge"
    """Service namespace for OpenTelemetry resource attributes."""

    service_version: str = Field(
        default_factory=lambda: _current_package_version(),
    )
    """Service version for OpenTelemetry resources and Prometheus build info."""

    deployment_environment: str = "unknown"
    """Deployment environment for telemetry data (e.g., production, staging)."""

    oauth_provider: str | None = None
    """OAuth provider identifier for telemetry resource attributes."""

    service_instance_id: str | None = None
    """Stable service instance identifier for telemetry resource attributes."""

    vcs_revision: str | None = None
    """VCS revision (e.g., git commit SHA) for telemetry data."""

    @model_validator(mode="after")
    def default_vcs_revision_from_package_metadata(self) -> "TelemetrySettings":
        if self.vcs_revision is None:
            self.vcs_revision = _current_package_revision()
        return self

    metric_export_interval_seconds: float = 60.0
    """Interval in seconds for exporting metrics."""

    @model_validator(mode="after")
    def check_endpoint_if_otlp_http(self) -> "TelemetrySettings":
        if TelemetryExporter.OTLP_HTTP in self.exporters and self.endpoint is None:
            raise ValueError(
                "TELEMETRY_ENDPOINT must be set if OTLP_HTTP is in TELEMETRY_EXPORTERS"
            )
        return self


class PrometheusSettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="PROMETHEUS_")

    multiproc_dir: Path | None = None
    """Directory for prometheus-client multiprocess mode files."""


class LogLevel(IntEnum):
    CRITICAL = logging.CRITICAL
    ERROR = logging.ERROR
    WARNING = logging.WARNING
    INFO = logging.INFO
    DEBUG = logging.DEBUG


class LogSettings(_CredentialSettings):
    model_config = SettingsConfigDict(env_prefix="LOG_")

    level: LogLevel = LogLevel.INFO
    """Default log level to use for all events."""

    json_output: bool = Field(default_factory=lambda: not sys.stdout.isatty())
    """Whether to output logs in JSON format."""

    colors: bool = Field(default_factory=sys.stdout.isatty)
    """Whether to use colors in console output."""

    access_log_format: str = '{client.address} "{http.request.method} {url.path} {network.protocol.version}" {http.response.status_code} {http.response.body.size} "{user_agent.original}"'
    """Format string to use for access logs."""


class Settings(_CredentialSettings):
    """
    Application settings for oauthclientbridge.
    """

    model_config = SettingsConfigDict(env_prefix="BRIDGE_")

    auth_realm: str = "oauthclientbridge"
    """Realm to present for basic auth."""

    metrics_enabled: bool = True
    """Whether to expose the Prometheus metrics endpoint."""

    metrics_token: SecretStr | None = None
    """Optional bearer token required to access the metrics endpoint."""

    session_secret: SecretStr | None = None
    """Secret used to sign the browser session cookie in every runtime."""

    session_cookie_secure: bool = True
    """Only send the browser session cookie over HTTPS."""

    session_cookie_domain: str | None = None
    """Optional domain scope for the browser session cookie."""

    session_cookie_path: str = "/"
    """Path scope for the browser session cookie."""

    callback_template: str = """{% if error %}
  {{ error }}{% if description %}: {{ description }}{% endif %}
{% else %}
  <form action="token" method="POST">
    Client ID: <input name="client_id" value="{{ client_id }}" />
    Client Secret: <input name="client_secret" value="{{ client_secret }}" />
    Grant type: <input name="grant_type" value="client_credentials" />
    <button>Fetch token</button>
  </form>
{% endif %}
"""
    """
    Sandboxed, autoescaped Jinja2 template for the callback page. Context values are:
    error, description, client_id, client_secret. Should be setup to give the
    client_id and client_secret to the user. Either directly or passing the
    value back to the parent window if this is being run in a pop-up window.
    The reserved csp_nonce value authorizes trusted inline scripts or styles when
    also included in callback_content_security_policy.
    """

    callback_template_file: Path | None = None
    """Optional path to file containing callback_template."""

    callback_content_security_policy: str | None = (
        "default-src 'none'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    )
    """Sandboxed Jinja2 CSP template with only csp_nonce in its context.
    Unknown variables raise errors. No globals, filters, tests, or loader are provided.
    HTML escaping is disabled so policy syntax is preserved.
    Set to None to omit the header.
    """

    error_levels: dict[str, LogLevel] = Field(
        default_factory=lambda: {
            "access_denied": LogLevel.INFO,
            "invalid_state": LogLevel.WARNING,
            "invalid_request": LogLevel.WARNING,
            "temporarily_unavailable": LogLevel.INFO,
        }
    )
    """Log levels to use for errors in callback flow."""

    revoked_grant_workaround_user_agents: str | None = None
    """
    User-Agent matcher controlling the revoked-grant workaround. When a request
    to /token is for a client whose stored token is already locally revoked,
    and the request User-Agent matches this regular expression, the bridge
    returns a synthetic bearer token instead of 400 invalid_grant. Unknown
    clients receive 401 invalid_client first, then the same synthetic token on
    repeat requests while their SQLite retry marker remains. Only matching
    User-Agents record markers; malformed credentials and wrong secrets for
    retained grants never qualify. Existing databases need upgradedb first.
    This deliberately provokes an upstream 401 from the provider API so affected
    clients stop retrying refresh failures against the bridge. Empty or unset
    disables the workaround.
    """

    revoked_grant_workaround_access_token: str = (
        "OAUTHCLIENTBRIDGE_REVOKED_GRANT_WORKAROUND"
    )
    """
    Synthetic access token returned by the revoked-grant workaround. This must
    remain an obvious sentinel value and must not be a real provider token.
    """

    revoked_grant_workaround_expires_in: int = 300
    """
    Expiry in seconds for synthetic access tokens returned by the revoked-grant
    workaround. It should be long enough for affected clients to make a
    follow-up API request, observe an upstream 401, and enter their local
    backoff path instead of hammering the bridge.
    """

    oauth: OAuthSettings = Field(default_factory=_settings_factory(OAuthSettings))
    fetch: FetchSettings = Field(default_factory=_settings_factory(FetchSettings))
    database: DatabaseSettings = Field(
        default_factory=_settings_factory(DatabaseSettings)
    )
    sentry: SentrySettings = Field(default_factory=_settings_factory(SentrySettings))
    log: LogSettings = Field(default_factory=_settings_factory(LogSettings))
    otel: TelemetrySettings = Field(
        default_factory=_settings_factory(TelemetrySettings)
    )
    prometheus: PrometheusSettings = Field(
        default_factory=_settings_factory(PrometheusSettings)
    )

    @model_validator(mode="after")
    def validate_upstream_origin(self) -> Self:
        self.oauth.upstream_origin()
        return self

    @model_validator(mode="after")
    def load_callback_template_file(self) -> "Settings":
        if self.callback_template_file:
            self.callback_template = self.callback_template_file.read_text()
        return self


def _current_package_version() -> str:
    try:
        return version("oauthclientbridge")
    except PackageNotFoundError:
        return "unknown"


def _current_package_revision() -> str | None:
    try:
        pkg_metadata = metadata("oauthclientbridge")
    except PackageNotFoundError:
        return None

    revision = pkg_metadata.get("Vcs-Revision")
    if revision:
        return revision

    return None
