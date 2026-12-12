"""Read-only, safe presentation of persisted run and recording evidence."""

import json
import re
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from ops.models import (
    ProviderAccount,
    ProviderIncident,
    SyncAction,
    SyncBaseline,
    SyncPair,
    SyncRun,
)
from ops.providers.health import legacy_unresolved
from ops.sync.serialization import decode_baseline, decode_plan


def provider_label(name: str) -> str:
    return {"spotify": "Spotify", "youtube_music": "YouTube Music"}.get(name, "Unknown service")


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def safe_track_url(provider: str, track_id: str) -> str | None:
    """Construct links from validated IDs, never trust external metadata URLs."""
    raw = track_id.split(":", 1)[-1]
    if provider == "spotify" and re.fullmatch(r"[A-Za-z0-9]{22}", raw):
        return f"https://open.spotify.com/track/{quote(raw)}"
    if provider == "youtube_music" and re.fullmatch(r"[A-Za-z0-9_-]{11}", raw):
        return f"https://music.youtube.com/watch?v={quote(raw)}"
    return None


def json_object(value: str | None) -> dict[str, Any]:
    try:
        result = json.loads(value or "{}")
    except (ValueError, TypeError):
        return {}
    return result if isinstance(result, dict) else {}


def pair_name(session: Session, pair: SyncPair | None) -> str:
    if pair is None:
        return "Pair no longer available"
    baseline = session.scalar(
        select(SyncBaseline)
        .where(SyncBaseline.pair_id == pair.id)
        .order_by(SyncBaseline.synchronized_at.desc(), SyncBaseline.id.desc())
        .limit(1)
    )
    if baseline:
        try:
            state = decode_baseline(baseline.snapshot_json)
            arrow = "→" if pair.sync_mode == "source_to_target" else "↔"
            return f"{state.source.name} {arrow} {state.target.name}"
        except (TypeError, ValueError, KeyError):
            pass
    return f"Pair {pair.id}"


def activity_item(session: Session, run: SyncRun) -> dict[str, Any]:
    """Differentiate actual writes from previews, skips and uncertain outcomes."""
    pair = session.get(SyncPair, run.pair_id) if run.pair_id else None
    journals = {
        action.ordinal: action
        for action in session.scalars(select(SyncAction).where(SyncAction.run_id == run.id))
    }
    summary = json_object(run.summary_json)
    resolutions = json_object(run.resolution_json)
    events = []
    counts: dict[str, dict[str, int]] = {}
    plan = None
    try:
        plan = decode_plan(run.plan_json) if run.plan_json else None
    except (TypeError, ValueError, KeyError):
        pass
    if plan:
        for ordinal, action in enumerate(plan.actions):
            account_id = (
                (
                    pair.source_account_id
                    if action.side.value == "source"
                    else pair.target_account_id
                )
                if pair
                else None
            )
            account = session.get(ProviderAccount, account_id) if account_id else None
            provider = account.provider_name if account else "unknown"
            journal = journals.get(ordinal)
            # Old successful records predate the journal. Other records never
            # imply completion merely from the existence of a planned action.
            status = (
                journal.status
                if journal
                else ("completed" if run.status == "applied" else "planned")
            )
            verb = "addition" if action.action.value == "add_track" else "removal"
            if status == "completed":
                operation = "Added to" if verb == "addition" else "Removed from"
                outcome = "Completed"
            elif status in {"started", "uncertain", "failed"}:
                operation, outcome = f"{verb.title()} on", "Outcome uncertain"
            elif status == "skipped":
                operation, outcome = f"Skipped {verb} to", "Skipped"
            elif run.status in {
                "failed",
                "partially_applied",
                "interrupted",
                "interrupted_review",
                "review_failed",
            }:
                operation, outcome = f"Unsent {verb} to", "Not sent"
            else:
                operation, outcome = f"Planned {verb} to", "Planned"
            selected = resolutions.get(str(ordinal))
            selected = selected if isinstance(selected, dict) else {}
            track = selected.get("title") or action.track.title
            artists = selected.get("artists") or action.track.artists
            track_id = selected.get("provider_track_id") or action.track.source_provider_track_id
            events.append(
                {
                    "operation": operation,
                    "destination": provider_label(provider),
                    "track": track,
                    "artists": ", ".join(artists),
                    "status": status,
                    "outcome": outcome,
                    "provider_url": safe_track_url(provider, track_id),
                }
            )
            bucket = counts.setdefault(provider_label(provider), {"added": 0, "removed": 0})
            if status == "completed":
                bucket["added" if verb == "addition" else "removed"] += 1
    error = dict(summary) if summary.get("error") else {}
    incident_id = error.get("incident_id")
    incident = session.get(ProviderIncident, incident_id) if isinstance(incident_id, int) else None
    resolution = (
        ("Resolved" if incident.resolved_at else "Unresolved")
        if incident
        else (
            "Superseded after connection verification"
            if pair
            and run.status == "authorization_required"
            and not legacy_unresolved(session, pair, run)
            else "Historical"
        )
    )
    error["resolution"] = resolution
    error["provider_label"] = provider_label(str(error.get("provider", "unknown")))
    error["display_message"] = (
        f"{error['provider_label']} connection recovered; this earlier run did not sync."
        if error and resolution in {"Resolved", "Superseded after connection verification"}
        else error.get("error", "")
    )

    def evidence(key: str) -> list[dict[str, Any]]:
        values = summary.get(key, ())
        return (
            [item for item in values if isinstance(item, dict)]
            if isinstance(values, (tuple, list))
            else []
        )

    auto_matches = evidence("auto_matches")
    for match in auto_matches:
        selected = match.get("selected", {})
        track_id = selected.get("provider_track_id", "") if isinstance(selected, dict) else ""
        if pair:
            match["matches_url"] = f"/pairs/{pair.id}/matches#track-{quote(str(track_id), safe='')}"
    return {
        "run": run,
        "pair_name": pair_name(session, pair),
        "events": events,
        "counts": counts,
        "error": error,
        "auto_matches": auto_matches,
        "unmatched_tracks": evidence("unmatched_tracks"),
        "detail_url": f"/runs/{run.id}",
        "is_no_change": run.status == "planned"
        and plan is not None
        and not plan.actions
        and not plan.conflicts,
        "has_undo_evidence": bool(summary.get("recovery_after")),
        "undo_of": summary.get("undo_of"),
    }
