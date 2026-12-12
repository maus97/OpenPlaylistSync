"""Synthetic membership-only undo: no external providers or real playlists."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from test_sync_roundtrip import apply_review
from test_sync_roundtrip import pair_context as pair_context

from ops.sync.domain import ActionType, PlaylistState, Side, TrackState
from ops.sync.recovery import (
    RecoveryUnavailable,
    capture_after,
    capture_before,
    compare_current,
    inverse_plan,
)
from ops.version import build_info


def state(provider, *tracks):
    return PlaylistState(provider, f"{provider}:fixture", provider, tuple(tracks))


def track(identifier, occurrence=None):
    return TrackState(
        f"text:{identifier}", "Example", ("Artist",), identifier, occurrence_id=occurrence
    )


def recorded(before_source, before_target, after_source, after_target):
    run = SimpleNamespace(status="applied", summary_json="{}")
    capture_before(run, before_source, before_target)
    run.summary_json = json.dumps(
        capture_after(json.loads(run.summary_json), after_source, after_target)
    )
    return run


def undo(run, source, target, mode="two_way"):
    return inverse_plan(
        run,
        SimpleNamespace(sync_mode=mode),
        source,
        target,
        SimpleNamespace(name="spotify"),
        SimpleNamespace(name="youtube_music"),
    )


def test_inverse_restores_exact_provider_id_and_removes_exact_new_occurrence():
    before_source = state("spotify", track("original"))
    before_target = state("youtube_music")
    source = state("spotify")
    target = state("youtube_music", track("receiving", "unique-entry"))
    plan, resolved = undo(recorded(before_source, before_target, source, target), source, target)
    assert len(plan.actions) == 2
    assert plan.actions[0].action == ActionType.ADD_TRACK
    assert resolved[0].provider_track_id == "original"
    assert plan.actions[1].action == ActionType.REMOVE_TRACK
    assert plan.actions[1].track.occurrence_id == "unique-entry"


def test_later_manual_edit_blocks_inverse_instead_of_overwriting_it():
    empty = state("spotify")
    after = state("youtube_music", track("first"))
    run = recorded(empty, state("youtube_music"), empty, after)
    with pytest.raises(RecoveryUnavailable, match="later edits"):
        undo(run, empty, replace(after, tracks=after.tracks + (track("external"),)))


def test_protected_source_never_written_by_inverse():
    before = state("spotify")
    after = state("spotify", track("new"))
    target = state("youtube_music")
    with pytest.raises(RecoveryUnavailable, match="protected source"):
        undo(recorded(before, target, after, target), after, target, "source_to_target")


def test_old_history_and_uncertain_runs_cannot_be_undone():
    with pytest.raises(RecoveryUnavailable, match="older run"):
        undo(
            SimpleNamespace(status="applied", summary_json="{}"),
            state("spotify"),
            state("youtube_music"),
        )
    with pytest.raises(RecoveryUnavailable, match="completed run"):
        undo(
            SimpleNamespace(status="failed", summary_json="{}"),
            state("spotify"),
            state("youtube_music"),
        )


def test_ambiguous_spotify_duplicate_is_not_removed():
    old = state("spotify", track("same"))
    new = state("spotify", track("same"), track("same"))
    target = state("youtube_music")
    with pytest.raises(RecoveryUnavailable, match="duplicate occurrence"):
        undo(recorded(old, target, new, target), new, target)


def test_youtube_duplicate_inverse_requires_exact_new_entry():
    source = state("spotify")
    old = state("youtube_music", track("same", "old-entry"))
    new = state("youtube_music", track("same", "old-entry"), track("same", "new-entry"))
    plan, _ = undo(recorded(source, old, source, new), source, new)
    assert plan.actions[0].side == Side.TARGET
    assert plan.actions[0].track.occurrence_id == "new-entry"
    no_ids = state("youtube_music", track("same"), track("same"))
    with pytest.raises(RecoveryUnavailable, match="evidence"):
        undo(recorded(source, old, source, no_ids), source, no_ids)


def test_recovery_comparison_does_not_claim_unknown_write_outcome():
    before = state("spotify", track("removed"))
    current = state("spotify", track("external"))
    target = state("youtube_music")
    run = SimpleNamespace(summary_json="{}")
    capture_before(run, before, target)
    result = compare_current(run, current, target)
    assert result[0].added_since == result[0].removed_since == 1
    assert "token" not in run.summary_json


def test_build_info_is_sanitized_without_any_network_call(monkeypatch):
    monkeypatch.setenv("OPS_BUILD_REVISION", "ux-quality-abc123")
    assert build_info()["revision"] == "ux-quality-abc123"
    monkeypatch.setenv("OPS_BUILD_REVISION", "<unsafe>private/input")
    assert build_info()["revision"] == "unknown"


def test_reviewed_undo_and_redo_use_normal_apply_and_cannot_auto_apply(pair_context):
    from ops.models import SyncRun
    from ops.providers.types import ProviderTrack
    from ops.sync.automatic import automation_binding, run_automatic_pair

    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    spotify.tracks.append(ProviderTrack("spotify:example", "Example", ("Artist",)))
    review = coordinator.prepare_review(pair)
    apply_review(coordinator, pair, review)
    original = session.get(SyncRun, review.review_id)
    assert "recovery_before" in original.summary_json

    def prepare(run):
        def builder(source, target, sp, yt, baseline):
            plan, resolved = inverse_plan(run, pair, source, target, sp, yt)
            return plan, resolved, {}

        return coordinator.prepare_custom_review(
            pair, builder, {"manual_workflow": "undo", "undo_of": run.id}
        )

    undo_review = prepare(original)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    before_writes = youtube.writes
    assert "waiting for approval" in run_automatic_pair(coordinator, pair)
    assert youtube.writes == before_writes
    apply_review(coordinator, pair, undo_review)
    assert len(spotify.tracks) == 1 and youtube.tracks == []
    assert not coordinator.prepare_review(pair).plan.actions
    undo_run = session.get(SyncRun, undo_review.review_id)
    redo_review = prepare(undo_run)
    apply_review(coordinator, pair, redo_review)
    assert len(spotify.tracks) == len(youtube.tracks) == 1
    assert not coordinator.prepare_review(pair).plan.actions


def test_new_local_quality_routes_require_auth_and_csrf(tmp_path, monkeypatch):
    from test_security_boundaries import _complete_setup, _isolated_client

    client, _, settings = _isolated_client(tmp_path, monkeypatch)
    assert client.get("/system/attention", follow_redirects=False).status_code == 303
    _complete_setup(client, settings)
    assert client.get("/system/attention").json() == {"events": []}
    assert client.post("/runs/1/undo", data={}, follow_redirects=False).status_code == 403
