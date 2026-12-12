"""Exact occurrence repair is read-only until the ordinary reviewed Apply."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_security_boundaries import _complete_setup, _csrf, _isolated_client
from test_sync_roundtrip import PlaylistProvider

from ops.api import routes
from ops.models import (
    ProviderAccount,
    ProviderIncident,
    SyncAction,
    SyncBaseline,
    SyncPair,
    SyncRun,
)
from ops.providers.types import ProviderTrack
from ops.sync.coordinator import SyncCoordinator
from ops.sync.domain import ActionType, Side
from ops.sync.serialization import decode_plan


@pytest.fixture
def duplicate_context(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    tracks = [
        ProviderTrack("youtube_music:abcdefghijk", "Example", ("Artist",), occurrence_id="entry-1"),
        ProviderTrack("youtube_music:abcdefghijk", "Example", ("Artist",), occurrence_id="entry-2"),
    ]
    with factory() as session:
        # Unknown names intentionally bypass real OAuth in the injectable seam.
        source = ProviderAccount(provider_name="source", external_account_id="synthetic-source")
        target = ProviderAccount(provider_name="target", external_account_id="synthetic-target")
        session.add_all((source, target))
        session.flush()
        pair = SyncPair(
            source_account_id=source.id,
            target_account_id=target.id,
            source_playlist_id="spotify:fixture",
            target_playlist_id="youtube_music:fixture",
        )
        session.add(pair)
        session.commit()
        pair_id, source_id = pair.id, source.id
    providers = {
        source_id: PlaylistProvider("spotify", []),
        source_id + 1: PlaylistProvider("youtube_music", tracks),
    }

    def provider_factory(account, _credentials):
        return providers[account.id]

    monkeypatch.setattr(routes, "create_provider", provider_factory)
    monkeypatch.setattr(routes, "load_app_settings", lambda _: settings)
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        SyncCoordinator(session, settings, provider_factory).accept_current_state(pair)
    csrf = _csrf(client.get("/settings").text)
    return client, factory, settings, pair_id, providers, csrf


def request_repair(
    context, *, side="target", track_id="youtube_music:abcdefghijk", occurrence_id="entry-2"
):
    client, _, _, pair_id, _, csrf = context
    return client.post(
        f"/pairs/{pair_id}/duplicates/review",
        data={
            "csrf_token": csrf,
            "side": side,
            "track_id": track_id,
            "occurrence_id": occurrence_id,
        },
        follow_redirects=False,
    )


def test_duplicate_inspection_and_review_never_write_provider(duplicate_context):
    client, factory, _, pair_id, providers, _ = duplicate_context
    inspected = client.get(f"/pairs/{pair_id}/duplicates")
    assert inspected.status_code == 200
    assert inspected.context["groups"][0]["count"] == 2
    assert all(provider.writes == 0 for provider in providers.values())
    reviewed = request_repair(duplicate_context)
    assert reviewed.status_code == 303
    review_id = int(reviewed.headers["location"].split("review_id=", 1)[1])
    with factory() as session:
        run = session.get(SyncRun, review_id)
        action = decode_plan(run.plan_json).actions[0]
        assert action.action == ActionType.REMOVE_TRACK and action.side == Side.TARGET
        assert action.track.occurrence_id == "entry-2"
        assert action.track.source_provider_track_id == "youtube_music:abcdefghijk"
        assert run.approval_token_hash and run.approval_expires_at
        assert '"manual_workflow": "duplicate_repair"' in run.summary_json
    assert all(provider.writes == 0 for provider in providers.values())


@pytest.mark.parametrize("run_status", ["failed", "partially_applied", "applying", "interrupted"])
def test_uncertain_writes_hold_duplicate_repair(duplicate_context, run_status):
    _, factory, _, pair_id, providers, _ = duplicate_context
    with factory() as session:
        baseline = session.scalar(select(SyncBaseline).where(SyncBaseline.pair_id == pair_id))
        run = SyncRun(
            pair_id=pair_id,
            status=run_status,
            started_at=baseline.synchronized_at + timedelta(seconds=1),
        )
        session.add(run)
        session.flush()
        session.add(
            SyncAction(
                run_id=run.id,
                ordinal=0,
                provider_name="youtube_music",
                operation="add_track",
                track_key="key",
                status="failed",
            )
        )
        session.commit()
    rejected = request_repair(duplicate_context)
    assert rejected.status_code == 409
    assert "Resolve incomplete writes" in rejected.context["error"]
    assert all(provider.writes == 0 for provider in providers.values())


def test_protected_source_and_spotify_duplicates_cannot_be_repaired(duplicate_context):
    _, factory, _, pair_id, providers, _ = duplicate_context
    source_provider = providers[1]
    source_provider.name = "youtube_music"
    source_provider.tracks = list(providers[2].tracks)
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        pair.sync_mode = "source_to_target"
        session.commit()
        SyncCoordinator(session, duplicate_context[2], routes.create_provider).accept_current_state(
            pair
        )
    rejected = request_repair(duplicate_context, side="source")
    assert rejected.status_code == 409
    assert all(provider.writes == 0 for provider in providers.values())
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        pair.sync_mode = "two_way"
        session.commit()
    providers[2].name = "spotify"
    rejected = request_repair(duplicate_context)
    assert rejected.status_code == 409
    assert "exact occurrence" in rejected.context["error"]
    assert all(provider.writes == 0 for provider in providers.values())


@pytest.mark.parametrize(
    "status,state", [("partially_applied", "recovery_required"), ("applying", "running")]
)
def test_existing_review_shows_recovery_or_running_and_cannot_apply(
    duplicate_context, status, state
):
    client, factory, _, _, _, _ = duplicate_context
    reviewed = request_repair(duplicate_context)
    review_url = reviewed.headers["location"]
    review_id = int(review_url.split("review_id=", 1)[1])
    with factory() as session:
        run = session.get(SyncRun, review_id)
        run.status = status
        run.approval_consumed_at = datetime.now(UTC)
        session.commit()
    response = client.get(review_url)
    assert response.context["review_state"] == state
    assert not response.context["approval_token"]
    assert "Applying reviewed changes" not in response.text


@pytest.mark.parametrize("redo", [False, True])
def test_inverse_review_labels_undo_and_redo(duplicate_context, redo):
    client, factory, _, pair_id, _, _ = duplicate_context
    reviewed = request_repair(duplicate_context)
    url = reviewed.headers["location"]
    review_id = int(url.split("review_id=", 1)[1])
    with factory() as session:
        original = SyncRun(
            pair_id=pair_id,
            status="applied",
            summary_json=json.dumps({"undo_of": 123}) if redo else "{}",
        )
        session.add(original)
        session.flush()
        run = session.get(SyncRun, review_id)
        summary = json.loads(run.summary_json)
        summary.update(manual_workflow="undo", undo_of=original.id)
        run.summary_json = json.dumps(summary)
        session.commit()
    response = client.get(url)
    assert response.context["review_workflow"] == "undo"
    assert response.context["is_redo"] is redo
    assert f"Review {'redo' if redo else 'undo'} changes" in response.text


def test_attention_review_events_are_authenticated_deduplicated_and_generic(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    assert client.get("/system/attention", follow_redirects=False).status_code == 303
    _complete_setup(client, settings)
    with factory() as session:
        source = ProviderAccount(
            provider_name="spotify",
            external_account_id="private-account-identifier",
            display_name="Private account name",
            credentials_ciphertext="private-ciphertext",
        )
        target = ProviderAccount(provider_name="youtube_music", external_account_id="private")
        session.add_all((source, target))
        session.flush()
        pair = SyncPair(
            source_account_id=source.id,
            target_account_id=target.id,
            source_playlist_id="private-playlist-id",
            target_playlist_id="other-private-playlist-id",
            automatic_checked_at=datetime.now(UTC),
            automatic_outcome="manual recovery required after incomplete apply",
        )
        session.add(pair)
        session.flush()
        for _ in range(2):
            session.add(
                ProviderIncident(
                    account_id=source.id,
                    pair_id=pair.id,
                    category="authorization",
                    operation="private-operation",
                    resource="private-resource",
                    occurred_at=datetime.now(UTC),
                    retry_at=datetime.now(UTC),
                )
            )
        session.commit()
        pair_id = pair.id
    response = client.get("/system/attention")
    assert "private" not in response.text.lower()
    events = response.json()["events"]
    assert len(events) == 2
    assert len({event["key"] for event in events}) == 2
    hold = next(event for event in events if event["category"] == "review_required")
    assert hold["state"] == "active" and "needs review" in hold["message"]
    assert client.get("/system/attention").json() == response.json()
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        pair.automatic_outcome = "up to date"
        session.commit()
    events = client.get("/system/attention").json()["events"]
    recovered = next(event for event in events if event["category"] == "review_required")
    assert recovered["key"] == hold["key"] and recovered["state"] == "recovered"
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        pair.automatic_outcome = "Provider unavailable; contains manual arbitrary text"
        session.commit()
    assert all(
        event["category"] != "review_required"
        for event in client.get("/system/attention").json()["events"]
    )
