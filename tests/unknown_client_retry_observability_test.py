import sqlite3
import threading

import freezegun
import pytest
from prometheus_client import parser
from starlette.testclient import TestClient

from oauthclientbridge import crypto, db, telemetry
from oauthclientbridge.asgi import create_app
from oauthclientbridge.settings import Settings

from .conftest import PostClient, ScriptedOAuth
from .plugins import otel


def metric_value(settings: Settings, name: str, labels: dict[str, str]) -> float:
    text = telemetry.export_metrics(settings.prometheus).decode()
    for family in parser.text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.name == name and sample.labels == labels:
                return sample.value
    return 0


@pytest.mark.usefixtures("initialized_database")
def test_retry_metrics_count_checks_and_committed_removals_once(
    settings: Settings,
) -> None:
    checks = "oauth_unknown_client_retry_checks_total"
    removals = "oauth_unknown_client_retry_removals_total"
    first_before = metric_value(settings, checks, {"outcome": "first_seen"})
    repeat_before = metric_value(settings, checks, {"outcome": "repeat"})
    expired_before = metric_value(settings, removals, {"reason": "expired"})
    capacity_before = metric_value(settings, removals, {"reason": "capacity"})
    settings.database.unknown_client_retry_ttl_seconds = 60
    settings.database.unknown_client_retry_max_entries = 2
    first = db.generate_id()
    with freezegun.freeze_time("2026-12-25") as clock:
        assert not db.track_unknown_client_retry(first, settings.database)
        assert db.track_unknown_client_retry(first, settings.database)
        clock.tick(1)
        assert not db.track_unknown_client_retry(db.generate_id(), settings.database)
        clock.tick(1)
        assert not db.track_unknown_client_retry(db.generate_id(), settings.database)
        clock.tick(60)
        assert not db.track_unknown_client_retry(db.generate_id(), settings.database)

    assert metric_value(settings, checks, {"outcome": "first_seen"}) == first_before + 4
    assert metric_value(settings, checks, {"outcome": "repeat"}) == repeat_before + 1
    assert metric_value(settings, removals, {"reason": "expired"}) == expired_before + 2
    assert (
        metric_value(settings, removals, {"reason": "capacity"}) == capacity_before + 1
    )


@pytest.mark.usefixtures("initialized_database")
def test_failed_tracking_counts_error_but_not_rolled_back_eviction(
    settings: Settings,
) -> None:
    settings.database.unknown_client_retry_max_entries = 1
    first = db.generate_id()
    assert not db.track_unknown_client_retry(first, settings.database)
    checks = "oauth_unknown_client_retry_checks_total"
    removals = "oauth_unknown_client_retry_removals_total"
    errors_before = metric_value(settings, checks, {"outcome": "error"})
    first_before = metric_value(settings, checks, {"outcome": "first_seen"})
    capacity_before = metric_value(settings, removals, {"reason": "capacity"})
    with sqlite3.connect(settings.database.database, uri=True) as connection:
        connection.execute(
            "CREATE TRIGGER reject_retry BEFORE INSERT ON unknown_client_retries "
            "BEGIN SELECT RAISE(ABORT, 'retry insert failed'); END"
        )
    with pytest.raises(db.Error, match="retry insert failed"):
        db.track_unknown_client_retry(db.generate_id(), settings.database)

    assert metric_value(settings, checks, {"outcome": "error"}) == errors_before + 1
    assert metric_value(settings, checks, {"outcome": "first_seen"}) == first_before
    assert metric_value(settings, removals, {"reason": "capacity"}) == capacity_before
    assert db.track_unknown_client_retry(first, settings.database)


@pytest.mark.usefixtures("initialized_database")
def test_retry_occupancy_distinguishes_expired_markers_without_cleaning_them(
    settings: Settings,
) -> None:
    settings.database.unknown_client_retry_ttl_seconds = 60
    with freezegun.freeze_time("2026-12-25") as clock:
        assert db.unknown_client_retry_counts(settings.database) == {
            "active": 0,
            "expired": 0,
        }
        assert not db.track_unknown_client_retry(db.generate_id(), settings.database)
        clock.tick(30)
        assert not db.track_unknown_client_retry(db.generate_id(), settings.database)
        clock.tick(30)
        for _ in range(2):
            counts = db.unknown_client_retry_counts(settings.database)
            assert counts == {"active": 1, "expired": 1}
        telemetry.set_unknown_client_retry_counts_metric(counts)
        for state in ("active", "expired"):
            assert (
                metric_value(
                    settings, "oauth_unknown_client_retry_records", {"state": state}
                )
                == 1
            )


@pytest.mark.usefixtures("initialized_database")
def test_runtime_publishes_retry_occupancy_without_queries_on_scrapes(
    settings: Settings,
    scripted_oauth: ScriptedOAuth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    published = threading.Event()
    original_counts = db.unknown_client_retry_counts
    original_publish = telemetry.set_unknown_client_retry_counts_metric
    calls = 0
    assert not db.track_unknown_client_retry(db.generate_id(), settings.database)

    def counts(database):
        nonlocal calls
        calls += 1
        return original_counts(database)

    def publish(snapshot):
        original_publish(snapshot)
        published.set()

    monkeypatch.setattr(db, "unknown_client_retry_counts", counts)
    monkeypatch.setattr(telemetry, "set_unknown_client_retry_counts_metric", publish)
    app = create_app(settings, fetch=scripted_oauth.fetch, initialize_runtime=False)
    with TestClient(app) as client:
        assert published.wait(5)
        for _ in range(2):
            response = client.get("/metrics")
            assert response.status_code == 200
            assert (
                b'oauth_unknown_client_retry_records{state="active"} 1.0'
                in response.content
            )
        assert calls == 1


@pytest.mark.usefixtures("initialized_database")
def test_failed_background_snapshot_preserves_previous_retry_counts(
    settings: Settings,
    scripted_oauth: ScriptedOAuth,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempted = threading.Event()
    telemetry.set_unknown_client_retry_counts_metric({"active": 7, "expired": 3})

    def fail_counts(database):
        attempted.set()
        raise db.Error("snapshot unavailable")

    monkeypatch.setattr(db, "unknown_client_retry_counts", fail_counts)
    app = create_app(settings, fetch=scripted_oauth.fetch, initialize_runtime=False)
    with TestClient(app) as client:
        assert attempted.wait(5)
        response = client.get("/metrics")
        assert response.status_code == 200
        assert (
            b'oauth_unknown_client_retry_records{state="active"} 7.0'
            in response.content
        )
        assert (
            b'oauth_unknown_client_retry_records{state="expired"} 3.0'
            in response.content
        )


def test_retry_traces_distinguish_first_repeat_and_failure(
    settings: Settings, asgi_post: PostClient, otel_mock: otel.OTelMocker
) -> None:
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    form = {
        "grant_type": "client_credentials",
        "client_id": db.generate_id(),
        "client_secret": crypto.generate_key(),
    }
    headers = {"User-Agent": "Mopidy-Spotify/5.0.0a3"}
    assert asgi_post("/token", form, headers=headers).status == 401
    assert asgi_post("/token", form, headers=headers).status == 200
    with sqlite3.connect(settings.database.database, uri=True) as connection:
        connection.execute("DROP TABLE unknown_client_retries")
    assert asgi_post("/token", form, headers=headers).status == 401

    spans = otel_mock.get_finished_spans()
    checks = [s for s in spans if s.name == "THREAD db.track_unknown_client_retry"]
    assert [s.attributes["oauth.unknown_client_retry.outcome"] for s in checks] == [
        "first_seen",
        "repeat",
        "error",
    ]
    for span in checks:
        events = [e for e in span.events if e.name == "Unknown client retry check"]
        assert len(events) == 1
        assert events[0].attributes == {
            "outcome": span.attributes["oauth.unknown_client_retry.outcome"],
            "expired": 0,
            "evicted": 0,
        }
    assert any(
        e.name == "Served unknown client retry workaround token"
        for s in spans
        for e in s.events
    )
