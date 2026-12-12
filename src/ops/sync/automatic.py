"""Explicit pair-scoped automation using the normal state-bound apply pipeline."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from ops.models import SyncPair, SyncRun
from ops.providers.health import retry_pending
from ops.storage.repositories import SyncBaselineRepository
from ops.sync.coordinator import SyncCoordinator
from ops.sync.domain import Side
from ops.sync.safety import Approval, plan_fingerprint
from ops.sync.serialization import decode_baseline


def automation_binding(pair: SyncPair) -> str:
    """Consent cannot silently transfer to a changed account or playlist pair."""
    identity = [
        pair.id,
        str(pair.created_at),
        pair.source_account_id,
        pair.target_account_id,
        pair.source_playlist_id,
        pair.target_playlist_id,
        pair.sync_mode,
    ]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def authorization_retry_pending(run: SyncRun | None) -> bool:
    """Back off failed authorization without permanently disabling recovery."""
    if run is None or run.status != "authorization_required":
        return False
    failed_at = run.completed_at or run.started_at
    if failed_at.tzinfo is None:
        failed_at = failed_at.replace(tzinfo=UTC)
    return datetime.now(UTC) < failed_at + timedelta(hours=1)


def run_automatic_pair(coordinator: SyncCoordinator, pair: SyncPair) -> str:
    """Fail closed on first sync, uncertain prior writes, and unusually large removals."""
    if (
        not pair.enabled
        or automation_binding(pair) not in coordinator.settings.automatic_sync_bindings
    ):
        return "disabled"
    latest = coordinator.session.scalar(
        select(SyncRun)
        .where(SyncRun.pair_id == pair.id)
        .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
        .limit(1)
    )
    if retry_pending(coordinator.session, pair, latest):
        return "provider retry pending"
    if latest and latest.status == "planned" and latest.approval_expires_at:
        expiry = latest.approval_expires_at
        if expiry.tzinfo is None:
            expiry = expiry.replace(tzinfo=UTC)
        try:
            metadata = json.loads(latest.summary_json or "{}")
        except (ValueError, TypeError):
            metadata = {}
        if (
            isinstance(metadata, dict)
            and (metadata.get("manual_workflow") or metadata.get("custom_review"))
            and expiry > datetime.now(UTC)
        ):
            return "Manual recovery review waiting for approval; automatic checks continue"
    baseline = SyncBaselineRepository(coordinator.session).latest_for_pair(pair.id)
    if baseline is None:
        return "manual first sync required"
    uncertain = coordinator.session.scalar(
        select(SyncRun.id)
        .where(
            SyncRun.pair_id == pair.id,
            SyncRun.status.in_(("failed", "partially_applied", "applying")),
            SyncRun.started_at >= baseline.synchronized_at,
        )
        .limit(1)
    )
    if uncertain is not None:
        return "manual recovery required after incomplete apply"
    review = coordinator.prepare_review(pair)
    if review.baseline_upgrade_required or review.plan.initial_sync:
        return "manual baseline review required"
    if review.plan.conflicts:
        return "manual conflict review required"
    if not review.plan.actions:
        return "up to date"
    before = decode_baseline(baseline.snapshot_json)
    for side, state in ((Side.SOURCE, before.source), (Side.TARGET, before.target)):
        removed = sum(a.side is side for a in review.plan.destructive_actions)
        if removed and (
            removed >= len(state.tracks) or removed > min(10, max(1, len(state.tracks) // 4))
        ):
            return "manual review required for bulk removals"
    coordinator.apply(
        pair,
        review.plan,
        Approval(
            plan_fingerprint(review.plan),
            "",
            review_id=review.review_id,
            token=review.approval_token,
        ),
        # A missing catalogue result is a track-level outcome. It must not
        # prevent unrelated verified additions/removals from being applied.
        skip_unresolved=True,
    )
    if review.unresolved_actions:
        count = len(review.unresolved_actions)
        return f"applied with {count} unmatched track{'s' if count != 1 else ''} skipped"
    if review.auto_matches:
        count = len(review.auto_matches)
        return f"applied; {count} best-available match{'es' if count != 1 else ''} recorded"
    return "applied"
