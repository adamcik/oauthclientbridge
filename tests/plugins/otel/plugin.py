from collections.abc import Generator

import pytest
from opentelemetry import metrics, trace
from pytest_otel_capture import (
    InMemoryLogRecordExporter,
    InMemoryMetricReader,
    InMemorySpanExporter,
    OTelMocker,
    reset_otel_once,
)

from oauthclientbridge import execution, telemetry
from oauthclientbridge.settings import TelemetryComponent, TelemetrySettings


@pytest.fixture(name="reset_otel_once")
def fixture_reset_otel_once() -> Generator[None, None, None]:
    """Reset provider singleton guards around tests that replace providers."""
    reset_otel_once()
    try:
        yield
    finally:
        reset_otel_once()


@pytest.fixture(name="otel_mock")
def fixture_otel_mock(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[OTelMocker, None, None]:
    settings = TelemetrySettings(
        components={
            TelemetryComponent.TRACING,
            TelemetryComponent.METRICS,
        },
        service_name="tests",
        service_namespace="oauthclientbridge",
        service_version="1.2.3",
        deployment_environment="testing",
        oauth_provider="spotify",
        service_instance_id="tests-spotify-testing",
        vcs_revision="abc1234",
    )

    log_exporter = InMemoryLogRecordExporter()
    span_exporter = InMemorySpanExporter()
    metric_reader = InMemoryMetricReader()

    with OTelMocker(log_exporter, span_exporter, metric_reader) as mocker:
        telemetry.init_metrics(settings, metric_reader)
        telemetry.init_tracing(settings, mocker.span_processor)
        # Each test installs a provider; cached tracers otherwise export to an
        # earlier test's span processor instead of this test's exporter.
        monkeypatch.setattr(execution, "tracer", trace.get_tracer(execution.__name__))
        yield mocker


@pytest.fixture(name="tracer")
def fixture_tracer(otel_mock: OTelMocker) -> trace.Tracer:
    _ = otel_mock
    return trace.get_tracer("tests")


@pytest.fixture(name="meter")
def fixture_meter(otel_mock: OTelMocker) -> metrics.Meter:
    _ = otel_mock
    return metrics.get_meter("tests")


@pytest.fixture
def instrumented(otel_mock: OTelMocker) -> Generator[None, None, None]:
    _ = otel_mock
    telemetry.instrument()
    try:
        yield
    finally:
        telemetry.uninstrument()
