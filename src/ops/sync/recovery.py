"""Exact membership evidence and fail-closed, reviewed inverse operations.

This is not a provider-call replay. Only newly evidenced successful runs may be
undone, and any later playlist edit requires a new human decision. Old runs keep
their history but cannot gain occurrence evidence retroactively.
"""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass

from ops.providers.types import ProviderTrack
from ops.sync.domain import (
    ActionType,
    BaselineState,
    PlaylistState,
    ReconciliationAction,
    ReconciliationPlan,
    Side,
    TrackState,
)
from ops.sync.serialization import decode_baseline, encode_baseline, playlist_state_hash


class RecoveryUnavailable(ValueError):
    """Evidence is insufficient for a safe inverse review."""


def metadata(run) -> dict:
    try:
        value = json.loads(run.summary_json or "{}")
    except (ValueError, TypeError):
        return {}
    return value if isinstance(value, dict) else {}


def capture_before(run, source: PlaylistState, target: PlaylistState) -> None:
    value = metadata(run)
    value["recovery_before"] = encode_baseline(BaselineState(source, target))
    run.summary_json = json.dumps(value, sort_keys=True)


def capture_after(value: dict, source: PlaylistState, target: PlaylistState) -> dict:
    value["recovery_after"] = encode_baseline(BaselineState(source, target))
    return value


def as_provider_track(track: TrackState) -> ProviderTrack:
    return ProviderTrack(
        track.source_provider_track_id,
        track.title,
        track.artists,
        track.album,
        track.duration_ms,
        track.isrc,
        track.occurrence_id,
        track.position,
        track.explicit,
    )


def _inverse_side(before, after, side, provider_name):
    before_counts = Counter(t.source_provider_track_id for t in before.tracks)
    after_counts = Counter(t.source_provider_track_id for t in after.tracks)
    actions = []
    resolved = {}
    for identifier, count in (after_counts - before_counts).items():
        candidates = [t for t in after.tracks if t.source_provider_track_id == identifier]
        if after_counts[identifier] > 1:
            if provider_name == "spotify":
                raise RecoveryUnavailable(
                    "Spotify cannot safely target one duplicate occurrence. "
                    "Correct that duplicate in Spotify before making a new review."
                )
            previous_occurrences = {t.occurrence_id for t in before.tracks}
            candidates = [
                t
                for t in candidates
                if t.occurrence_id and t.occurrence_id not in previous_occurrences
            ]
        if len(candidates) < count:
            raise RecoveryUnavailable("Exact added occurrence evidence is unavailable.")
        for track in candidates[:count]:
            actions.append(
                ReconciliationAction(
                    side, ActionType.REMOVE_TRACK, track, "Undo an evidenced addition"
                )
            )
    for identifier, count in (before_counts - after_counts).items():
        candidates = [t for t in before.tracks if t.source_provider_track_id == identifier]
        for track in candidates[:count]:
            resolved[len(actions)] = as_provider_track(track)
            actions.append(
                ReconciliationAction(
                    side, ActionType.ADD_TRACK, track, "Restore an evidenced removal"
                )
            )
    return actions, resolved


def inverse_plan(run, pair, source, target, source_provider, target_provider):
    """Reject later edits/account swaps; return membership-only inverse + exact IDs."""
    value = metadata(run)
    if run.status not in {"applied", "applied_with_skips"}:
        raise RecoveryUnavailable("Only a successful, completed run can be undone.")
    if not value.get("recovery_before") or not value.get("recovery_after"):
        raise RecoveryUnavailable("This older run has no exact before/after evidence for undo.")
    before = decode_baseline(value["recovery_before"])
    after = decode_baseline(value["recovery_after"])
    if (source.playlist_id, target.playlist_id) != (
        before.source.playlist_id,
        before.target.playlist_id,
    ):
        raise RecoveryUnavailable("The paired playlists changed after this run.")
    if playlist_state_hash(source) != playlist_state_hash(after.source) or playlist_state_hash(
        target
    ) != playlist_state_hash(after.target):
        raise RecoveryUnavailable(
            "A playlist changed after this run. Undo is blocked to preserve later edits; "
            "inspect the current playlists and create a fresh review instead."
        )
    actions = []
    resolutions = {}
    for side, old, current, provider in (
        (Side.SOURCE, before.source, after.source, source_provider),
        (Side.TARGET, before.target, after.target, target_provider),
    ):
        part, selected = _inverse_side(old, current, side, provider.name)
        if pair.sync_mode == "source_to_target" and side == Side.SOURCE and part:
            raise RecoveryUnavailable("Undo would write to the protected source playlist.")
        offset = len(actions)
        resolutions.update({offset + i: t for i, t in selected.items()})
        actions.extend(part)
    return ReconciliationPlan(tuple(actions), ()), resolutions


@dataclass(frozen=True)
class MembershipComparison:
    side: str
    name: str
    before_count: int | None
    current_count: int
    added_since: int | None
    removed_since: int | None


def compare_current(run, source, target):
    """Read-only comparison. Counts do not claim which uncertain write succeeded."""
    value = metadata(run)
    prior = decode_baseline(value["recovery_before"]) if value.get("recovery_before") else None
    comparisons = []
    for side, current in (("source", source), ("target", target)):
        old = getattr(prior, side) if prior else None
        old_ids = Counter(t.source_provider_track_id for t in old.tracks) if old else None
        current_ids = Counter(t.source_provider_track_id for t in current.tracks)
        comparisons.append(
            MembershipComparison(
                side,
                current.name,
                len(old.tracks) if old else None,
                len(current.tracks),
                sum((current_ids - old_ids).values()) if old_ids is not None else None,
                sum((old_ids - current_ids).values()) if old_ids is not None else None,
            )
        )
    return comparisons


def duplicate_groups(source, target):
    """Repeated IDs and alternative mapped IDs are evidence, not cleanup instructions."""
    result = []
    for side, state in (("source", source), ("target", target)):
        by_id, by_key = defaultdict(list), defaultdict(list)
        for track in state.tracks:
            by_id[track.source_provider_track_id].append(track)
            by_key[track.key].append(track)
        for identifier, tracks in by_id.items():
            if len(tracks) > 1:
                result.append(
                    {
                        "side": side,
                        "name": state.name,
                        "tracks": tracks,
                        "count": len(tracks),
                        "kind": "Repeated recording",
                        "identifier": identifier,
                    }
                )
        for tracks in by_key.values():
            if len({t.source_provider_track_id for t in tracks}) > 1:
                result.append(
                    {
                        "side": side,
                        "name": state.name,
                        "tracks": tracks,
                        "count": len(tracks),
                        "kind": "Versions sharing a saved identity",
                        "identifier": None,
                    }
                )
    return result
