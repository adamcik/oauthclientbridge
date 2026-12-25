import sqlite3
from pathlib import Path

import freezegun
import pytest

from oauthclientbridge import bridge, crypto, db
from oauthclientbridge.settings import DatabaseSettings, Settings

from .conftest import BridgeHarness, PostClient, ScriptedOAuth


def test_unknown_client_retry_http_response(
    settings: Settings, asgi_post: PostClient
) -> None:
    settings.revoked_grant_workaround_user_agents = r"(?i)^Mopidy-Spotify/"
    settings.revoked_grant_workaround_access_token = "TEST_REVOKED_GRANT_WORKAROUND"
    form = {
        "grant_type": "client_credentials",
        "client_id": db.generate_id(),
        "client_secret": crypto.generate_key(),
    }
    headers = {"User-Agent": "Mopidy-Spotify/5.0.0a3"}
    first = asgi_post("/token", form, headers=headers)
    assert first.status == 401
    assert first.data == {
        "error": "invalid_client",
        "error_description": "Client not known.",
    }
    assert "WWW-Authenticate" in first.headers
    for _ in range(2):
        repeated = asgi_post("/token", form, headers=headers)
        assert repeated.status == 200
        assert repeated.data == {
            "access_token": "TEST_REVOKED_GRANT_WORKAROUND",
            "token_type": "Bearer",
            "expires_in": 300,
        }


@pytest.mark.anyio
async def test_unknown_client_retry_survives_bridge_recreation(
    settings: Settings, scripted_oauth: ScriptedOAuth, tmp_path: Path
) -> None:
    settings.database = DatabaseSettings(database=str(tmp_path / "shared.sqlite"))
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    db.initialize(settings.database)
    form = {
        "grant_type": "client_credentials",
        "client_id": str(db.generate_id()),
        "client_secret": crypto.generate_key(),
    }
    for status in (401, 200, 200):
        worker = bridge.Bridge(settings, scripted_oauth.fetch)
        result = await worker.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/3.1.0"
        )
        assert result.response.status == status
    assert not scripted_oauth.calls
    assert db.token_state_counts(settings.database) == {
        "present": 0,
        "revoked": 0,
        "archived": 0,
        "archived_invalidations": 0,
    }


@pytest.mark.anyio
async def test_only_matching_user_agents_record_and_use_retry_markers(
    settings: Settings, bridge_harness: BridgeHarness
) -> None:
    form = {
        "grant_type": "client_credentials",
        "client_id": str(db.generate_id()),
        "client_secret": crypto.generate_key(),
    }
    for matcher, user_agent, status in (
        (None, "Mopidy-Spotify/4.1.1", 401),
        (r"^Mopidy-Spotify/", "other-client", 401),
        (r"^Mopidy-Spotify/", "Mopidy-Spotify/4.1.1", 401),
        (r"^Mopidy-Spotify/", "other-client", 401),
        (r"^Mopidy-Spotify/", "Mopidy-Spotify/4.1.1", 200),
    ):
        settings.revoked_grant_workaround_user_agents = matcher
        result = await bridge_harness.bridge.token(
            form=form, authorization=None, user_agent=user_agent
        )
        assert result.response.status == status


@pytest.mark.anyio
async def test_wrong_secrets_and_malformed_credentials_never_get_retry_workaround(
    settings: Settings, bridge_harness: BridgeHarness
) -> None:
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    client_id = db.generate_id()
    secret = crypto.generate_key()
    db.insert(
        client_id,
        crypto.dumps(secret, {"access_token": "valid", "token_type": "Bearer"}),
        settings.database,
    )
    for bad_id, bad_secret in (
        (str(client_id), crypto.generate_key()),
        (str(db.generate_id()), "malformed-secret"),
        ("malformed-id", secret),
    ):
        for _ in range(2):
            result = await bridge_harness.bridge.token(
                form={
                    "grant_type": "client_credentials",
                    "client_id": bad_id,
                    "client_secret": bad_secret,
                },
                authorization=None,
                user_agent="Mopidy-Spotify/4.1.1",
            )
            assert result.response.status == 401


@pytest.mark.anyio
async def test_unupgraded_retry_schema_preserves_normal_rejection(
    settings: Settings, bridge_harness: BridgeHarness
) -> None:
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    bridge_harness.database.execute("DROP TABLE unknown_client_retries")
    form = {
        "grant_type": "client_credentials",
        "client_id": str(db.generate_id()),
        "client_secret": crypto.generate_key(),
    }
    for _ in range(2):
        result = await bridge_harness.bridge.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
        )
        assert result.response.status == 401


@pytest.mark.anyio
async def test_busy_retry_database_preserves_normal_rejection(
    settings: Settings, scripted_oauth: ScriptedOAuth, tmp_path: Path
) -> None:
    settings.database = DatabaseSettings(
        database=str(tmp_path / "busy.sqlite"), timeout=0
    )
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    db.initialize(settings.database)
    worker = bridge.Bridge(settings, scripted_oauth.fetch)
    form = {
        "grant_type": "client_credentials",
        "client_id": str(db.generate_id()),
        "client_secret": crypto.generate_key(),
    }
    with sqlite3.connect(settings.database.database) as writer:
        writer.execute("BEGIN IMMEDIATE")
        result = await worker.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
        )
        assert result.response.status == 401
    for status in (401, 200):
        result = await worker.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
        )
        assert result.response.status == status


@pytest.mark.anyio
async def test_known_grants_take_precedence_over_retry_markers(
    settings: Settings, bridge_harness: BridgeHarness
) -> None:
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    client_id, secret = db.generate_id(), crypto.generate_key()
    form = {
        "grant_type": "client_credentials",
        "client_id": str(client_id),
        "client_secret": secret,
    }
    for status in (401, 200):
        result = await bridge_harness.bridge.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
        )
        assert result.response.status == status
    token = {"access_token": "valid", "token_type": "Bearer"}
    db.insert(client_id, crypto.dumps(secret, token), settings.database)
    result = await bridge_harness.bridge.token(
        form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
    )
    assert result.response.status == 200
    assert result.response.body == token
    form["client_secret"] = crypto.generate_key()
    for _ in range(2):
        result = await bridge_harness.bridge.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/4.1.1"
        )
        assert result.response.status == 401


@pytest.mark.anyio
async def test_archived_client_retry_does_not_change_aggregate_stats(
    settings: Settings, bridge_harness: BridgeHarness
) -> None:
    settings.revoked_grant_workaround_user_agents = r"^Mopidy-Spotify/"
    client_id, secret = db.generate_id(), crypto.generate_key()
    with freezegun.freeze_time("2025-01-01"):
        db.insert(client_id, crypto.dumps(secret, {}), settings.database)
    with freezegun.freeze_time("2026-12-25"):
        assert db.archive_grants(settings.database, apply=True).count == 1
    before = db.token_state_counts(settings.database)
    form = {
        "grant_type": "client_credentials",
        "client_id": str(client_id),
        "client_secret": secret,
    }
    for status in (401, 200):
        result = await bridge_harness.bridge.token(
            form=form, authorization=None, user_agent="Mopidy-Spotify/5.0.1"
        )
        assert result.response.status == status
    assert db.token_state_counts(settings.database) == before
    with pytest.raises(LookupError):
        db.lookup(client_id, settings.database)
