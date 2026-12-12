"""Eligibility checks must precede ranking in strict and closest-match paths."""

from dataclasses import replace

import pytest

from ops.providers.recording import automatically_viable, recording_variants
from ops.providers.spotify import SpotifyProvider
from ops.providers.types import ProviderTrack
from ops.providers.youtube_music import YTMusicApiProvider
from ops.sync.matching import best_available_match


@pytest.mark.parametrize("adapter", [SpotifyProvider, YTMusicApiProvider])
@pytest.mark.parametrize("rating", [True, False])
def test_strict_and_fallback_exclude_known_opposite_rating(adapter, rating):
    requested = ProviderTrack(
        "source:track", "Song", ("Artist",), duration_ms=180_000, explicit=rating
    )
    wrong = replace(requested, provider_track_id="target:wrong", explicit=not rating)
    unknown = replace(wrong, provider_track_id="target:unknown", explicit=None)
    assert adapter.resolve_search_candidates(requested, (wrong,)) is None
    assert adapter.best_available_match(requested, (wrong,)) is None
    assert adapter.resolve_search_candidates(requested, (wrong, unknown)) == unknown
    assert best_available_match(requested, (wrong,)) is None


@pytest.mark.parametrize("adapter", [SpotifyProvider, YTMusicApiProvider])
@pytest.mark.parametrize(
    "variant",
    [
        "Live",
        "Acoustic",
        "Unplugged",
        "Remix",
        "Cover",
        "Karaoke",
        "Instrumental",
        "Sped up",
        "Piano version",
    ],
)
def test_strict_and_fallback_never_promote_labelled_wrong_version(adapter, variant):
    requested = ProviderTrack("source:track", "Song", ("Artist",), duration_ms=180_000)
    alternative = replace(requested, provider_track_id="target:wrong", title=f"Song ({variant})")
    assert adapter.resolve_search_candidates(requested, (alternative,)) is None
    assert adapter.best_available_match(requested, (alternative,)) is None


def test_unknown_feature_metadata_is_not_a_known_solo_contradiction():
    duet = ProviderTrack("source:duet", "Perfect Duet (feat. Beyoncé)", ("Ed Sheeran", "Beyoncé"))
    incomplete = ProviderTrack("target:duet", "Perfect Duet", ("Ed Sheeran",))
    unexpected_guest = replace(incomplete, title="Perfect Duet (feat. Andrea Bocelli)")
    assert automatically_viable(duet, incomplete)
    assert not automatically_viable(duet, unexpected_guest)
    assert YTMusicApiProvider.best_available_match(duet, (unexpected_guest,)) is None


def test_unknown_feature_credits_can_be_enriched_without_implying_wrong_version():
    incomplete = ProviderTrack("source:peaches", "Peaches", ("Justin Bieber",))
    credited = ProviderTrack(
        "target:peaches",
        "Peaches (feat. Daniel Caesar & Giveon)",
        ("Justin Bieber", "Daniel Caesar", "Giveon"),
    )
    assert automatically_viable(incomplete, credited)


def test_variant_words_in_song_names_do_not_become_hard_version_contradictions():
    assert recording_variants("Long Live") == frozenset()
    assert recording_variants("Acoustic Heart") == frozenset()
    assert recording_variants("Live and Let Die") == frozenset()
    assert recording_variants("Artist - Live Wire") == frozenset()
    assert recording_variants("Artist - Long Live") == frozenset()
    assert recording_variants("Song (Live at Wembley)") == {"live"}
    assert recording_variants("Song - Acoustic") == {"acoustic"}
    assert recording_variants("Song (2019 Remaster)") == frozenset()
