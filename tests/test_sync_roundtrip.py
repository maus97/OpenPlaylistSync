"""Recording identities must survive provider display metadata and retries."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ops.config import Settings
from ops.db import Base
from ops.models import ProviderAccount, SyncBaseline, SyncPair, SyncRun
from ops.providers.spotify import SpotifyProvider
from ops.providers.types import ProviderPlaylist, ProviderTrack
from ops.sync.automatic import automation_binding, run_automatic_pair
from ops.sync.coordinator import SyncCoordinator
from ops.sync.domain import ActionType, Side
from ops.sync.safety import Approval, plan_fingerprint


class PlaylistProvider:
    def __init__(self, name, tracks):
        self.name = name
        self.tracks = list(tracks)
        self.searches = 0
        self.writes = 0

    resolve_search_candidates = staticmethod(SpotifyProvider.resolve_search_candidates)

    def get_playlist(self, playlist_id):
        return ProviderPlaylist(playlist_id, "Synthetic roundtrip", tuple(self.tracks))

    def search_track(self, track):
        self.searches += 1
        return replace(track, provider_track_id=f"{self.name}:resolved-{self.searches}")

    def add_tracks(self, playlist_id, tracks):
        self.writes += len(tracks)
        self.tracks.extend(tracks)

    def remove_tracks(self, playlist_id, tracks, **kwargs):
        self.writes += len(tracks)
        for track in tracks:
            self.tracks.remove(
                next(t for t in self.tracks if t.provider_track_id == track.provider_track_id)
            )


class DelayedVisibilityProvider(PlaylistProvider):
    """Acknowledges writes before its playlist listing catches up."""

    def __init__(self, name, tracks):
        super().__init__(name, tracks)
        self.pending_tracks = []

    def add_tracks(self, playlist_id, tracks):
        self.writes += len(tracks)
        self.pending_tracks.extend(tracks)

    def reveal_pending(self):
        self.tracks.extend(self.pending_tracks)
        self.pending_tracks.clear()


@pytest.fixture
def pair_context():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        accounts = [
            ProviderAccount(provider_name=n, external_account_id=n) for n in ("source", "target")
        ]
        session.add_all(accounts)
        session.flush()
        pair = SyncPair(
            source_account_id=accounts[0].id,
            target_account_id=accounts[1].id,
            source_playlist_id="spotify:source",
            target_playlist_id="youtube_music:target",
        )
        session.add(pair)
        session.commit()
        providers = {
            a.id: PlaylistProvider(n, [])
            for a, n in zip(accounts, ("spotify", "youtube_music"), strict=True)
        }
        coordinator = SyncCoordinator(
            session,
            Settings(credential_encryption_key=Fernet.generate_key().decode()),
            lambda account, _: providers[account.id],
        )
        yield session, pair, coordinator, providers[accounts[0].id], providers[accounts[1].id]
    engine.dispose()


def apply_review(coordinator, pair, review):
    coordinator.apply(
        pair,
        review.plan,
        Approval(
            plan_fingerprint(review.plan),
            "",
            review_id=review.review_id,
            token=review.approval_token,
        ),
    )


def test_synced_track_with_changed_youtube_metadata_is_not_reimported(pair_context):
    session, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks = [
        ProviderTrack("spotify:original", "Afterglow", ("Ed Sheeran",), duration_ms=185000)
    ]
    apply_review(coordinator, pair, coordinator.prepare_review(pair))
    youtube.tracks[0] = replace(
        youtube.tracks[0],
        title="Ed Sheeran - Afterglow (Official Lyric Video)",
        artists=("Ed Sheeran - Topic",),
    )
    review = coordinator.prepare_review(pair)
    assert review.plan.actions == ()
    assert len(spotify.tracks) == len(youtube.tracks) == 1
    assert spotify.writes == spotify.searches == 0
    assert youtube.writes == 1
    assert coordinator.prepare_review(pair).plan.actions == ()


@pytest.mark.parametrize("has_baseline", [False, True])
def test_existing_playlist_recording_precedes_remote_release_search(pair_context, has_baseline):
    session, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks = [
        ProviderTrack("spotify:original", "Afterglow", ("Ed Sheeran",), duration_ms=185000)
    ]
    youtube.tracks = [
        ProviderTrack(
            "youtube_music:existing",
            "Ed Sheeran - Afterglow (Official Lyric Video)",
            ("Ed Sheeran",),
            duration_ms=185000,
        )
    ]
    if has_baseline:
        coordinator.accept_current_state(pair)
        youtube.tracks[0] = replace(youtube.tracks[0], title="Afterglow (Official Audio)")
    before = session.scalar(select(SyncBaseline.snapshot_json))
    review = coordinator.prepare_review(pair)
    assert review.plan.actions == ()
    assert spotify.searches == youtube.searches == 0
    assert spotify.writes == youtube.writes == 0
    assert session.scalar(select(SyncBaseline.snapshot_json)) == before


def test_acoustic_track_is_not_collapsed_into_studio_recording(pair_context):
    _, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks = [
        ProviderTrack("spotify:studio", "Song", ("Artist",), duration_ms=180000, isrc="STUDIO")
    ]
    youtube.tracks = [
        ProviderTrack(
            "youtube_music:acoustic",
            "Song (Acoustic)",
            ("Artist",),
            duration_ms=160000,
            isrc="ACOUSTIC",
        )
    ]
    review = coordinator.prepare_review(pair)
    assert len(review.plan.actions) == 2
    assert {a.side for a in review.plan.actions} == {Side.SOURCE, Side.TARGET}
    assert all(a.action is ActionType.ADD_TRACK for a in review.plan.actions)


def test_mapping_changes_do_not_create_phantom_removals(pair_context):
    session, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks = [
        ProviderTrack("spotify:one", "Afterglow", ("Ed Sheeran",), duration_ms=185000)
    ]
    youtube.tracks = [
        ProviderTrack(
            "youtube_music:one",
            "Ed Sheeran - Afterglow (Official Video)",
            ("Ed Sheeran",),
            duration_ms=185000,
        )
    ]
    coordinator.accept_current_state(pair)
    youtube.tracks[0] = replace(youtube.tracks[0], title="Afterglow (Official Audio)")
    review = coordinator.prepare_review(pair)
    assert review.plan.actions == ()
    # Re-evaluate the same immutable baseline after metadata changes on both sides.
    spotify.tracks[0] = replace(spotify.tracks[0], title="AFTERGLOW")
    youtube.tracks[0] = replace(youtube.tracks[0], title="Afterglow (Official Audio)")
    source, target, _, _ = coordinator._current_state(pair)
    plan, _, _ = coordinator._build_plan(pair, source, target)
    assert plan.actions == ()


def test_delayed_destination_listing_does_not_reverse_add_a_duplicate(pair_context):
    _, pair, coordinator, spotify, _ = pair_context
    youtube = DelayedVisibilityProvider("youtube_music", [])
    coordinator.provider_factory = lambda account, _: (
        spotify if account.id == pair.source_account_id else youtube
    )
    coordinator.accept_current_state(pair)
    spotify.tracks.append(
        ProviderTrack(
            "spotify:aerosmith",
            'I Don\'t Want To Miss A Thing - From "Armageddon" Soundtrack',
            ("Aerosmith",),
            isrc="USSM19801545",
        )
    )
    apply_review(coordinator, pair, coordinator.prepare_review(pair))
    # The API accepted the addition, but its first listing is still stale.
    assert len(youtube.tracks) == 0
    youtube.reveal_pending()
    review = coordinator.prepare_review(pair)
    assert review.plan.actions == ()
    assert len(spotify.tracks) == len(youtube.tracks) == 1


def test_explicit_preference_resolves_an_unknown_clean_explicit_tie(pair_context):
    _, pair, coordinator, spotify, youtube = pair_context

    class ContentPreferenceProvider(PlaylistProvider):
        resolve_explicit_preference = staticmethod(SpotifyProvider.resolve_explicit_preference)

        def search_track(self, track):
            self.searches += 1
            return None

        def close_track_candidates(self, track):
            return (
                ProviderTrack(
                    "spotify:explicit",
                    "Peaches (feat. Daniel Caesar & Giveon)",
                    ("Justin Bieber", "Daniel Caesar", "GIVĒON"),
                    album="Justice",
                    duration_ms=198_081,
                    explicit=True,
                ),
                ProviderTrack(
                    "spotify:clean",
                    "Peaches (feat. Daniel Caesar & Giveon)",
                    ("Justin Bieber", "Daniel Caesar", "GIVĒON"),
                    album="Justice",
                    duration_ms=198_081,
                    explicit=False,
                ),
            )

    preferred_spotify = ContentPreferenceProvider("spotify", [])
    coordinator.provider_factory = lambda account, _: (
        preferred_spotify if account.id == pair.source_account_id else youtube
    )
    coordinator.settings.explicit_preference = "prefer_clean"
    coordinator.accept_current_state(pair)
    youtube.tracks.append(
        ProviderTrack(
            "youtube_music:peaches",
            "Peaches",
            ("Justin Bieber - Topic",),
            duration_ms=199_000,
        )
    )

    review = coordinator.prepare_review(pair)

    assert review.unresolved_actions == ()
    assert review.plan.actions[0].side is Side.SOURCE


@pytest.mark.parametrize("origin", ["spotify", "youtube"])
def test_automatic_add_remove_roundtrip(pair_context, origin):
    _, pair, coordinator, spotify, youtube = pair_context
    for provider in (spotify, youtube):
        provider.tracks = [ProviderTrack(f"{provider.name}:keep", "Keep", ("Artist",))]
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    adding = spotify if origin == "spotify" else youtube
    adding.tracks.append(ProviderTrack(f"{adding.name}:new", "New song", ("Artist",)))
    assert run_automatic_pair(coordinator, pair) == "applied"
    assert len(spotify.tracks) == len(youtube.tracks) == 2
    adding.tracks.pop()
    assert run_automatic_pair(coordinator, pair) == "applied"
    assert len(spotify.tracks) == len(youtube.tracks) == 1
    assert run_automatic_pair(coordinator, pair) == "up to date"


def test_scheduled_sync_recovers_from_old_authorization_error(pair_context, monkeypatch):
    from contextlib import nullcontext

    from ops import main

    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    coordinator.settings.scheduler_enabled = True
    youtube.tracks.append(ProviderTrack("youtube_music:new", "New", ("Artist",)))
    failed_at = datetime.now(UTC) - timedelta(hours=2)
    session.add(
        SyncRun(
            pair_id=pair.id,
            status="authorization_required",
            started_at=failed_at,
            completed_at=failed_at,
        )
    )
    session.commit()
    monkeypatch.setattr(main, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(main, "load_app_settings", lambda _: coordinator.settings)
    monkeypatch.setattr(main, "SyncCoordinator", lambda *_: coordinator)
    main.run_scheduled_sync()
    assert spotify.writes == 1
    main.run_scheduled_sync()
    assert spotify.writes == 1


@pytest.mark.parametrize("side", [Side.SOURCE, Side.TARGET])
def test_manual_replacement_preserves_roundtrip_identity(pair_context, monkeypatch, side):
    _, pair, coordinator, spotify, youtube = pair_context
    for provider in (spotify, youtube):
        provider.tracks = [ProviderTrack(f"{provider.name}:old", "Song", ("Artist",))]
    coordinator.accept_current_state(pair)
    provider = spotify if side is Side.SOURCE else youtube
    replacement = ProviderTrack(f"{provider.name}:alternate", "Song - Live", ("Artist",))
    monkeypatch.setattr(provider, "close_track_candidates", lambda _: (replacement,), raising=False)
    review = coordinator.prepare_replacement(pair, side, f"{provider.name}:old")
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    assert run_automatic_pair(coordinator, pair) == "up to date"
    assert spotify.writes == youtube.writes == 0
    selected = coordinator.select_candidate(
        pair, review.review_id, 0, replacement.provider_track_id
    )
    assert selected.replacement_track == replacement
    assert run_automatic_pair(coordinator, pair) == "up to date"
    assert spotify.writes == youtube.writes == 0
    apply_review(coordinator, pair, replace(selected, approval_token=review.approval_token))
    assert [t.provider_track_id for t in provider.tracks] == [replacement.provider_track_id]
    assert coordinator.prepare_review(pair).plan.actions == ()


def test_replacement_failure_keeps_original(pair_context, monkeypatch):
    from ops.providers.base import TrackUnavailable

    _, pair, coordinator, spotify, youtube = pair_context
    for provider in (spotify, youtube):
        provider.tracks = [ProviderTrack(f"{provider.name}:old", "Song", ("Artist",))]
    coordinator.accept_current_state(pair)
    replacement = ProviderTrack("spotify:alternate", "Song - Live", ("Artist",))
    monkeypatch.setattr(spotify, "close_track_candidates", lambda _: (replacement,), raising=False)
    review = coordinator.prepare_replacement(pair, Side.SOURCE, "spotify:old")
    selected = coordinator.select_candidate(
        pair, review.review_id, 0, replacement.provider_track_id
    )

    def unavailable(*args):
        raise TrackUnavailable("unavailable")

    monkeypatch.setattr(spotify, "add_tracks", unavailable)
    with pytest.raises(Exception, match="previous recording was not removed"):
        apply_review(coordinator, pair, replace(selected, approval_token=review.approval_token))
    assert [t.provider_track_id for t in spotify.tracks] == ["spotify:old"]
    assert spotify.writes == youtube.writes == 0


def test_replacement_rejects_read_only_source(pair_context):
    _, pair, coordinator, _, _ = pair_context
    pair.sync_mode = "source_to_target"
    with pytest.raises(ValueError, match="read-only"):
        coordinator.prepare_replacement(pair, Side.SOURCE, "spotify:old")


def test_replacement_rejects_unselected_and_changed_state(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    for provider in (spotify, youtube):
        provider.tracks = [ProviderTrack(f"{provider.name}:old", "Song", ("Artist",))]
    coordinator.accept_current_state(pair)
    alternate = ProviderTrack("spotify:alternate", "Song - Live", ("Artist",))
    monkeypatch.setattr(spotify, "close_track_candidates", lambda _: (alternate,), raising=False)
    review = coordinator.prepare_replacement(pair, Side.SOURCE, "spotify:old")
    with pytest.raises(ValueError, match="Choose a replacement"):
        apply_review(coordinator, pair, review)
    with pytest.raises(ValueError, match="not part of this review"):
        coordinator.select_candidate(pair, review.review_id, 0, "spotify:forged")
    selected = coordinator.select_candidate(pair, review.review_id, 0, alternate.provider_track_id)
    spotify.tracks.append(ProviderTrack("spotify:external", "External edit", ("Artist",)))
    with pytest.raises(ValueError, match="provider state changed"):
        apply_review(coordinator, pair, replace(selected, approval_token=review.approval_token))
    assert spotify.writes == youtube.writes == 0


def test_automatic_requires_pair_consent_and_baseline(pair_context):
    _, pair, coordinator, spotify, youtube = pair_context
    assert run_automatic_pair(coordinator, pair) == "disabled"
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    assert run_automatic_pair(coordinator, pair) == "manual first sync required"
    pair.target_playlist_id = "youtube_music:different"
    assert run_automatic_pair(coordinator, pair) == "disabled"
    assert spotify.writes == youtube.writes == 0


def test_automatic_cannot_empty_destination(pair_context):
    _, pair, coordinator, spotify, youtube = pair_context
    for provider in (spotify, youtube):
        provider.tracks = [ProviderTrack(f"{provider.name}:keep", "Keep", ("Artist",))]
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    youtube.tracks.clear()
    assert run_automatic_pair(coordinator, pair) == "manual review required for bulk removals"
    assert len(spotify.tracks) == 1
    assert spotify.writes == youtube.writes == 0


@pytest.mark.parametrize("status", ["failed", "partially_applied", "applying"])
def test_automatic_blocks_uncertain_writes(pair_context, status):
    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    session.add(SyncRun(pair_id=pair.id, status=status, started_at=datetime.now(UTC)))
    session.commit()
    assert (
        run_automatic_pair(coordinator, pair) == "manual recovery required after incomplete apply"
    )
    assert spotify.writes == youtube.writes == 0


def test_automatic_revalidates_live_state(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks.append(ProviderTrack("spotify:new", "New", ("Artist",)))
    prepare = coordinator.prepare_review

    def changed_after_review(pair):
        review = prepare(pair)
        youtube.tracks.append(ProviderTrack("youtube_music:edit", "Concurrent edit", ("Artist",)))
        return review

    monkeypatch.setattr(coordinator, "prepare_review", changed_after_review)
    with pytest.raises(ValueError, match="provider state changed"):
        run_automatic_pair(coordinator, pair)
    assert spotify.writes == youtube.writes == 0


def test_automatic_skips_only_unmatched_track_and_advances_baseline(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks.append(ProviderTrack("spotify:keep", "Keep", ("Artist",)))
    youtube.tracks.append(ProviderTrack("youtube_music:keep", "Keep", ("Artist",)))
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks.extend(
        (
            ProviderTrack("spotify:missing", "Missing", ("Artist",)),
            ProviderTrack("spotify:available", "Available", ("Artist",)),
        )
    )
    original_search = youtube.search_track
    monkeypatch.setattr(
        youtube,
        "search_track",
        lambda track: None if track.title == "Missing" else original_search(track),
    )

    assert run_automatic_pair(coordinator, pair) == "applied with 1 unmatched track skipped"
    completed = coordinator.session.scalar(select(SyncRun).order_by(SyncRun.id.desc()).limit(1))
    assert completed is not None
    assert completed.status == "applied_with_skips"
    assert '"baseline_advanced": true' in (completed.summary_json or "")
    assert '"title": "Missing"' in (completed.summary_json or "")
    assert [track.title for track in youtube.tracks] == ["Keep", "Available"]
    assert youtube.writes == 1
    assert run_automatic_pair(coordinator, pair) == "up to date"


def test_automatic_uses_ambiguous_best_matches_and_keeps_manual_correction(pair_context):
    _, pair, coordinator, spotify, youtube = pair_context

    class AmbiguousDestination(PlaylistProvider):
        resolve_search_candidates = staticmethod(SpotifyProvider.resolve_search_candidates)
        best_available_match = staticmethod(SpotifyProvider.best_available_match)

        @staticmethod
        def _slug(track):
            return track.title.casefold().replace(" ", "-")

        def search_track(self, track):
            self.searches += 1
            return None

        def close_track_candidates(self, track):
            slug = self._slug(track)
            return (
                ProviderTrack(
                    f"youtube_music:z-{slug}",
                    track.title,
                    track.artists,
                    duration_ms=(track.duration_ms or 180_000) + 1_000,
                ),
                ProviderTrack(
                    f"youtube_music:y-{slug}",
                    track.title,
                    track.artists,
                    duration_ms=(track.duration_ms or 180_000) + 2_000,
                ),
            )

    youtube = AmbiguousDestination("youtube_music", [])
    coordinator.provider_factory = lambda account, _: (
        spotify if account.id == pair.source_account_id else youtube
    )
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks.extend(
        (
            ProviderTrack("spotify:one", "First Song", ("Artist",), duration_ms=180_000),
            ProviderTrack("spotify:two", "Second Song", ("Artist",), duration_ms=200_000),
        )
    )

    assert run_automatic_pair(coordinator, pair) == "applied; 2 best-available matches recorded"
    assert [track.provider_track_id for track in youtube.tracks] == [
        "youtube_music:z-first-song",
        "youtube_music:z-second-song",
    ]
    completed = coordinator.session.scalar(
        select(SyncRun).where(SyncRun.status == "applied").order_by(SyncRun.id.desc()).limit(1)
    )
    assert completed is not None
    assert (completed.summary_json or "").count('"matching_score"') >= 2
    assert '"auto_matches"' in (completed.summary_json or "")
    assert run_automatic_pair(coordinator, pair) == "up to date"

    replacement = coordinator.prepare_replacement(pair, Side.TARGET, "youtube_music:z-first-song")
    selected = coordinator.select_candidate(
        pair,
        replacement.review_id,
        0,
        "youtube_music:y-first-song",
    )
    apply_review(coordinator, pair, replace(selected, approval_token=replacement.approval_token))
    assert [track.provider_track_id for track in youtube.tracks] == [
        "youtube_music:z-second-song",
        "youtube_music:y-first-song",
    ]
    assert coordinator.prepare_review(pair).plan.actions == ()


def test_scheduled_tick_applies_only_after_enabled(pair_context, monkeypatch):
    from contextlib import nullcontext

    from ops import main

    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    youtube.tracks.append(ProviderTrack("youtube_music:new", "New", ("Artist",)))
    monkeypatch.setattr(main, "SessionLocal", lambda: nullcontext(session))
    monkeypatch.setattr(main, "load_app_settings", lambda _: coordinator.settings)
    monkeypatch.setattr(main, "SyncCoordinator", lambda *_: coordinator)
    main.run_scheduled_sync()
    assert spotify.writes == 0
    coordinator.settings.scheduler_enabled = True
    main.run_scheduled_sync()
    assert spotify.writes == 1
    main.run_scheduled_sync()
    assert spotify.writes == 1


@pytest.mark.parametrize("adapter_name", ["spotify", "youtube_music"])
@pytest.mark.parametrize(
    "source_title,candidate_title,source_rating,candidate_rating",
    [
        ("Song", "Song", True, False),
        ("Song", "Song", False, True),
        ("Song", "Song (Live)", None, None),
        ("Song (Acoustic)", "Song", None, None),
        ("Song (Remix)", "Song", None, None),
        ("Song", "Song (Cover)", None, None),
        ("Song", "Song (Instrumental)", None, None),
        ("Song", "Song (Karaoke)", None, None),
        ("Song", "Song (Sped up)", None, None),
    ],
)
def test_automatic_full_path_skips_known_contradiction_only(
    pair_context, adapter_name, source_title, candidate_title, source_rating, candidate_rating
):
    from ops.providers.youtube_music import YTMusicApiProvider

    _, pair, coordinator, spotify, _ = pair_context
    adapter = SpotifyProvider if adapter_name == "spotify" else YTMusicApiProvider
    contradiction = ProviderTrack(
        "youtube_music:alternate",
        candidate_title,
        ("Artist",),
        duration_ms=180_000,
        explicit=candidate_rating,
    )

    class Destination(PlaylistProvider):
        resolve_search_candidates = staticmethod(adapter.resolve_search_candidates)
        best_available_match = staticmethod(adapter.best_available_match)

        def search_track(self, track):
            self.searches += 1
            if track.title == "Unrelated safe addition":
                return replace(track, provider_track_id="youtube_music:safe")
            return adapter.resolve_search_candidates(track, (contradiction,))

        def close_track_candidates(self, track):
            return (contradiction,)

    destination = Destination("youtube_music", [])
    coordinator.provider_factory = lambda account, _: (
        spotify if account.id == pair.source_account_id else destination
    )
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks.extend(
        [
            ProviderTrack(
                "spotify:requested",
                source_title,
                ("Artist",),
                duration_ms=180_000,
                explicit=source_rating,
            ),
            ProviderTrack("spotify:safe", "Unrelated safe addition", ("Artist",)),
        ]
    )
    assert run_automatic_pair(coordinator, pair) == "applied with 1 unmatched track skipped"
    assert [track.provider_track_id for track in destination.tracks] == ["youtube_music:safe"]
    assert run_automatic_pair(coordinator, pair) == "up to date"
    pending = coordinator.pending_skipped_items(pair)
    assert len(pending) == 1
    assert pending[0]["title"] == source_title


def test_selected_recording_can_be_revised_without_writes(pair_context, monkeypatch):
    import json

    _, pair, coordinator, spotify, youtube = pair_context
    spotify.tracks = [ProviderTrack("spotify:song", "Requested song", ("Artist",), explicit=True)]
    first = ProviderTrack(
        "youtube_music:first", "Requested song (Live)", ("Artist",), explicit=False
    )
    second = replace(
        first, provider_track_id="youtube_music:second", title="Requested song (Remix)"
    )
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    monkeypatch.setattr(youtube, "close_track_candidates", lambda _: (first, second), raising=False)
    review = coordinator.prepare_review(pair)
    selected = coordinator.select_candidate(pair, review.review_id, 0, first.provider_track_id)
    assert selected.unresolved_actions == ()
    assert selected.resolved_additions[0].requested.title == "Requested song"
    assert selected.resolved_additions[0].selected == first
    assert selected.resolved_additions[0].manual
    assert selected.resolved_additions[0].candidates == (first, second)
    revised = coordinator.select_candidate(pair, review.review_id, 0, second.provider_track_id)
    assert revised.resolved_additions[0].selected == second
    assert youtube.writes == spotify.writes == 0
    apply_review(coordinator, pair, replace(revised, approval_token=review.approval_token))
    assert youtube.tracks[0].provider_track_id == second.provider_track_id
    assert coordinator.prepare_review(pair).plan.actions == ()
    run = coordinator.session.get(SyncRun, review.review_id)
    assert json.loads(run.summary_json)["manual_choice_indices"] == [0]


def test_skipped_queue_retry_ignore_and_source_safety(pair_context, monkeypatch):
    from ops.sync.coordinator import ReviewNotApplicable

    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks = [ProviderTrack("spotify:missing", "Missing", ("Artist",))]
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    assert run_automatic_pair(coordinator, pair) == "applied with 1 unmatched track skipped"
    item = coordinator.pending_skipped_items(pair)[0]
    coordinator.set_skipped_ignored(pair, item["run_id"], item["action_index"], ignored=True)
    assert coordinator.pending_skipped_items(pair)[0]["ignored"]
    coordinator.set_skipped_ignored(pair, item["run_id"], item["action_index"], ignored=False)
    assert not coordinator.pending_skipped_items(pair)[0]["ignored"]
    candidate = ProviderTrack("youtube_music:found", "Missing", ("Artist",))
    monkeypatch.setattr(youtube, "search_track", lambda _: candidate)
    baseline_count = len(list(session.scalars(select(SyncBaseline))))
    retry = coordinator.prepare_skipped_retry(
        pair, item["run_id"], item["action_index"], refresh_search=True
    )
    assert retry.resolved_additions[0].selected == candidate
    assert len(list(session.scalars(select(SyncBaseline)))) == baseline_count
    assert youtube.writes == 0
    apply_review(coordinator, pair, retry)
    assert youtube.tracks == [candidate]
    assert coordinator.pending_skipped_items(pair) == ()
    assert coordinator.prepare_review(pair).plan.actions == ()
    with pytest.raises(ReviewNotApplicable, match="already linked"):
        coordinator.prepare_skipped_retry(pair, item["run_id"], item["action_index"])


def test_retry_rejects_source_removal_and_duplicate_source(pair_context, monkeypatch):
    from ops.sync.coordinator import ReviewNotApplicable

    _, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    song = ProviderTrack("spotify:missing", "Missing", ("Artist",))
    spotify.tracks = [song]
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    run_automatic_pair(coordinator, pair)
    item = coordinator.pending_skipped_items(pair)[0]
    spotify.tracks = []
    with pytest.raises(ReviewNotApplicable):
        coordinator.prepare_skipped_retry(pair, item["run_id"], 0)
    spotify.tracks = [song, song]
    coordinator.accept_current_state(pair)
    with pytest.raises(ReviewNotApplicable, match="repeated copies"):
        coordinator.prepare_skipped_retry(pair, item["run_id"], 0)
    assert youtube.writes == spotify.writes == 0


def test_apply_never_researches_or_promotes_an_unresolved_review(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks = [ProviderTrack("spotify:song", "Song", ("Artist",), explicit=True)]
    wrong = ProviderTrack("youtube_music:wrong", "Song", ("Artist",), explicit=False)
    searches = []

    def search(track):
        searches.append(track)
        return wrong

    monkeypatch.setattr(youtube, "search_track", search)
    assert run_automatic_pair(coordinator, pair) == "applied with 1 unmatched track skipped"
    assert len(searches) == 1
    assert youtube.writes == 0
    assert youtube.tracks == []


def test_repeated_retry_reuses_negative_evidence_within_cooldown(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    spotify.tracks = [ProviderTrack("spotify:missing", "Missing", ("Artist",))]
    searches = []

    def search(track):
        searches.append(track)
        return None

    monkeypatch.setattr(youtube, "search_track", search)
    run_automatic_pair(coordinator, pair)
    item = coordinator.pending_skipped_items(pair)[0]
    coordinator.prepare_skipped_retry(pair, item["run_id"], 0, refresh_search=True)
    coordinator.prepare_skipped_retry(pair, item["run_id"], 0, refresh_search=True)
    assert len(searches) == 2  # initial + one explicit retry, never repeated quota spending
    assert youtube.writes == 0


def test_retry_follows_either_source_without_writing_to_read_only_origin(pair_context, monkeypatch):
    from ops.sync.coordinator import ReviewNotApplicable

    _, pair, coordinator, spotify, youtube = pair_context
    pair.source_account_id, pair.target_account_id = pair.target_account_id, pair.source_account_id
    pair.source_playlist_id, pair.target_playlist_id = (
        pair.target_playlist_id,
        pair.source_playlist_id,
    )
    pair.sync_mode = "source_to_target"
    coordinator.session.commit()
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    youtube.tracks = [ProviderTrack("youtube_music:requested", "Requested", ("Artist",))]
    monkeypatch.setattr(spotify, "search_track", lambda _: None)
    run_automatic_pair(coordinator, pair)
    item = coordinator.pending_skipped_items(pair)[0]
    candidate = ProviderTrack("spotify:found", "Requested", ("Artist",))
    monkeypatch.setattr(spotify, "search_track", lambda _: candidate)
    review = coordinator.prepare_skipped_retry(pair, item["run_id"], 0, refresh_search=True)
    assert review.plan.actions[0].side is Side.TARGET
    apply_review(coordinator, pair, review)
    assert spotify.tracks == [candidate]
    assert youtube.writes == 0
    with pytest.raises(ReviewNotApplicable):
        coordinator.prepare_skipped_retry(pair, item["run_id"], 0)


def test_saved_mapping_display_uses_observed_metadata_without_changing_identity(
    pair_context, monkeypatch
):
    _, pair, coordinator, spotify, youtube = pair_context
    requested = ProviderTrack("spotify:requested", "Song", ("Artist",), explicit=True)
    chosen = ProviderTrack(
        "youtube_music:chosen",
        "Song (Live)",
        ("Artist",),
        album="Live album",
        duration_ms=201_000,
        explicit=False,
    )
    spotify.tracks = [requested]
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    monkeypatch.setattr(youtube, "close_track_candidates", lambda _: (chosen,), raising=False)
    review = coordinator.prepare_review(pair)
    selected = coordinator.select_candidate(pair, review.review_id, 0, chosen.provider_track_id)
    apply_review(coordinator, pair, replace(selected, approval_token=review.approval_token))
    spotify.tracks.append(requested)
    second = coordinator.prepare_review(pair)
    assert len(second.resolved_additions) == 1
    evidence = second.resolved_additions[0]
    assert evidence.selected.title == "Song (Live)"
    assert evidence.selected.explicit is False
    assert evidence.selected.album == "Live album"
    assert evidence.metadata_known
    assert evidence.provenance == "saved_mapping"
    assert evidence.action.track.key == second.plan.actions[0].track.key
    apply_review(coordinator, pair, second)
    assert len(youtube.tracks) == 2
    assert coordinator.prepare_review(pair).plan.actions == ()


def test_saved_mapping_display_flags_unobserved_destination_metadata(pair_context, monkeypatch):
    _, pair, coordinator, spotify, youtube = pair_context
    pair.sync_mode = "source_to_target"
    coordinator.session.commit()
    requested = ProviderTrack("spotify:requested", "Song", ("Artist",), explicit=True)
    chosen = ProviderTrack("youtube_music:chosen", "Song (Live)", ("Artist",), explicit=False)
    spotify.tracks = [requested]
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    monkeypatch.setattr(youtube, "close_track_candidates", lambda _: (chosen,), raising=False)
    review = coordinator.prepare_review(pair)
    selected = coordinator.select_candidate(pair, review.review_id, 0, chosen.provider_track_id)
    apply_review(coordinator, pair, replace(selected, approval_token=review.approval_token))
    youtube.tracks = []
    repair = coordinator.prepare_review(pair)
    assert repair.resolved_additions[0].selected.provider_track_id == chosen.provider_track_id
    assert not repair.resolved_additions[0].metadata_known
    assert repair.resolved_additions[0].provenance == "saved_mapping"
    assert (
        coordinator.load_review(pair, repair.review_id).resolved_additions[0].metadata_known
        is False
    )
    assert youtube.writes == 1


def test_skipped_queue_keeps_quiet_old_items_beyond_history_page(pair_context, monkeypatch):
    import json

    from ops.storage.repositories import SyncActionRepository, SyncRunRepository
    from ops.sync.domain import ReconciliationAction, ReconciliationPlan, TrackState
    from ops.sync.serialization import encode_plan

    session, pair, coordinator, spotify, youtube = pair_context
    coordinator.accept_current_state(pair)
    coordinator.settings.automatic_sync_bindings = [automation_binding(pair)]
    requested = ProviderTrack("spotify:missing", "Missing", ("Artist",))
    spotify.tracks = [requested]
    monkeypatch.setattr(youtube, "search_track", lambda _: None)
    run_automatic_pair(coordinator, pair)
    old = coordinator.pending_skipped_items(pair)[0]
    for index in range(501):
        stale = replace(
            TrackState.from_provider_track(requested),
            source_provider_track_id=f"spotify:gone-{index}",
        )
        run = SyncRunRepository(session).start(pair_id=pair.id)
        run.status = "applied_with_skips"
        run.plan_json = encode_plan(
            ReconciliationPlan(
                (
                    ReconciliationAction(
                        Side.TARGET, ActionType.ADD_TRACK, stale, "Historical skip"
                    ),
                ),
                (),
            )
        )
        run.summary_json = (
            "not-json" if index % 2 else json.dumps({"ignored_skipped_indices": None})
        )
        journal = SyncActionRepository(session).plan(run, 0, "target", "add_track", stale.key)
        journal.status = "skipped"
    session.commit()
    pending = coordinator.pending_skipped_items(pair)
    assert len(pending) == 1
    assert pending[0]["run_id"] == old["run_id"]
    original = session.get(SyncRun, old["run_id"])
    original.summary_json = json.dumps({"ignored_skipped_indices": [None, {}, "0", True]})
    session.commit()
    assert not coordinator.pending_skipped_items(pair)[0]["ignored"]
    assert youtube.writes == 0
