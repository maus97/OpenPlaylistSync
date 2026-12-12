"""Read-only recovery evidence and explicitly reviewed inverse workflows."""

from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from ops.api.routes import settings, templates
from ops.config import Settings
from ops.db import get_db
from ops.models import ProviderAccount, ProviderIncident, SyncAction, SyncPair, SyncRun
from ops.providers.base import ProviderError
from ops.providers.errors import MESSAGES, diagnostic
from ops.security.csrf import require_csrf
from ops.storage.repositories import SyncActionRepository, SyncRunRepository
from ops.sync.coordinator import SyncCoordinator
from ops.sync.domain import ActionType, ReconciliationAction, ReconciliationPlan, Side
from ops.sync.leases import PairOperationBusy, acquire_pair_lease
from ops.sync.recovery import (
    RecoveryUnavailable,
    compare_current,
    duplicate_groups,
    inverse_plan,
    metadata,
)

router = APIRouter()

# Only exact scheduler decisions are review holds. Provider error text must not
# be inferred to be a hold or copied into browser notifications.
REVIEW_HOLDS = {
    "manual first sync required",
    "manual recovery required after incomplete apply",
    "manual baseline review required",
    "manual conflict review required",
    "manual review required for bulk removals",
    "Manual recovery review waiting for approval; automatic checks continue",
}


def _require_complete_write_history(session, pair, baseline, operation):
    """Never turn a custom review into an implicit retry of uncertain writes."""
    if (
        baseline is None
        or session.scalar(
            select(SyncRun.id)
            .join(SyncAction, SyncAction.run_id == SyncRun.id)
            .where(
                SyncRun.pair_id == pair.id,
                SyncRun.status.in_(("failed", "partially_applied", "applying", "interrupted")),
                SyncRun.started_at >= baseline.synchronized_at,
            )
            .limit(1)
        )
        is not None
    ):
        raise RecoveryUnavailable(f"Resolve incomplete writes before preparing {operation}.")


@router.get("/pairs/{pair_id}/duplicates", response_class=HTMLResponse, include_in_schema=False)
def inspect_duplicates(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
):
    pair = session.get(SyncPair, pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    context = {"pair": pair, "groups": [], "error": None, "providers": {}}
    lease = None
    try:
        from ops.api.routes import create_provider

        lease = acquire_pair_lease(session, pair.id)
        source, target, sp, tp = SyncCoordinator(
            session, app_settings, create_provider
        )._current_state(pair)
        context["groups"] = duplicate_groups(source, target)
        context["providers"] = {"source": sp.name, "target": tp.name}
        session.commit()
    except PairOperationBusy:
        context["error"] = "Another operation is running. Inspect duplicates after it finishes."
    except ProviderError as exc:
        session.rollback()
        context["error"] = diagnostic(exc)["error"]
    finally:
        if lease:
            lease.release()
    return templates.TemplateResponse(request=request, name="duplicates.html", context=context)


@router.post("/pairs/{pair_id}/duplicates/review", include_in_schema=False)
def review_duplicate(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    side: Annotated[str, Form()],
    track_id: Annotated[str, Form()],
    occurrence_id: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)],
):
    pair = session.get(SyncPair, pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    from ops.api.routes import create_provider

    coordinator = SyncCoordinator(session, app_settings, create_provider)
    try:
        selected_side = Side(side)

        def builder(source, target, sp, tp, baseline):
            _require_complete_write_history(session, pair, baseline, "duplicate repair")
            plan, _, upgrade = coordinator._build_plan(pair, source, target)
            if baseline is None or upgrade or plan.actions or plan.conflicts:
                raise RecoveryUnavailable("Finish the current sync review before duplicate repair.")
            destination = source if selected_side == Side.SOURCE else target
            provider = sp if selected_side == Side.SOURCE else tp
            same = [t for t in destination.tracks if t.source_provider_track_id == track_id]
            exact = [t for t in same if t.occurrence_id and t.occurrence_id == occurrence_id]
            if provider.name == "spotify" or len(same) < 2 or len(exact) != 1:
                raise RecoveryUnavailable(
                    "This entry cannot be safely removed by exact occurrence."
                )
            action = ReconciliationAction(
                selected_side,
                ActionType.REMOVE_TRACK,
                exact[0],
                "Manually repair one repeated occurrence",
            )
            return ReconciliationPlan((action,), ()), {}, {}

        review = coordinator.prepare_custom_review(
            pair, builder, {"manual_workflow": "duplicate_repair"}
        )
        request.session[f"sync_review_token:{review.review_id}"] = review.approval_token
        return RedirectResponse(
            f"/sync/plan/{pair.id}?review_id={review.review_id}", status_code=303
        )
    except (ValueError, PairOperationBusy) as exc:
        session.rollback()
        error = (
            str(exc)
            if isinstance(exc, RecoveryUnavailable)
            else ("Safe duplicate repair is unavailable. Inspect the current playlists first.")
        )
    except ProviderError as exc:
        session.rollback()
        error = diagnostic(exc)["error"]
    return templates.TemplateResponse(
        request=request,
        name="duplicates.html",
        context={"pair": pair, "groups": [], "providers": {}, "error": error},
        status_code=409,
    )


@router.get("/system/attention", include_in_schema=False)
def attention(session: Annotated[Session, Depends(get_db)]):
    """Local browser-only notifications; no secrets or playlist contents."""
    rows = session.execute(
        select(ProviderIncident, ProviderAccount.provider_name)
        .join(ProviderAccount, ProviderAccount.id == ProviderIncident.account_id)
        .order_by(ProviderIncident.id.desc())
        .limit(100)
    ).all()
    labels = {"spotify": "Spotify", "youtube_music": "YouTube Music"}
    grouped = {}
    for incident, provider in rows:
        key = (incident.account_id, incident.category)
        previous = grouped.get(key)
        # Repeat failures of the same active condition are one notification.
        if previous is None or (previous[0].resolved_at and not incident.resolved_at):
            grouped[key] = (incident, provider)
    events = [
        {
            "key": f"account:{i.account_id}:{i.category}",
            "provider": labels.get(provider, "Provider"),
            "category": i.category,
            "state": "recovered" if i.resolved_at else "active",
            "at": (i.resolved_at or i.occurred_at).isoformat(),
            "message": "Connection recovered; scheduled checks continue."
            if i.resolved_at
            else MESSAGES.get(i.category, MESSAGES["internal"]),
        }
        for i, provider in grouped.values()
    ]
    pairs = session.scalars(
        select(SyncPair)
        .where(SyncPair.automatic_checked_at.is_not(None))
        .order_by(SyncPair.automatic_checked_at.desc(), SyncPair.id.desc())
        .limit(100)
    )
    for pair in pairs:
        outcome = pair.automatic_outcome or ""
        held = outcome in REVIEW_HOLDS
        successful = outcome in {
            "up to date",
            "applied",
            "Scheduled review completed; automatic changes not authorized",
        } or outcome.startswith(("applied with ", "applied; "))
        if not held and not successful:
            continue
        events.append(
            {
                "key": f"pair:{pair.id}:review",
                "provider": "Playlist sync",
                "category": "review_required",
                "state": "active" if held else "recovered",
                "at": pair.automatic_checked_at.isoformat(),
                "message": (
                    "Playlist sync needs review. Open OPS to inspect the proposed changes "
                    "or recovery evidence; scheduled checks continue."
                    if held
                    else "Playlist review hold cleared; scheduled checks continue."
                ),
            }
        )
    return {"events": sorted(events, key=lambda event: event["at"], reverse=True)[:100]}


def recovery_context(session, pair, run=None):
    journal = SyncActionRepository(session).for_run(run.id) if run else []
    return {
        "pair": pair,
        "run": run,
        "journal": journal,
        "has_undo_evidence": bool(run and metadata(run).get("recovery_after")),
        "comparison": [],
        "error": None,
    }


@router.get("/pairs/{pair_id}/recovery", response_class=HTMLResponse, include_in_schema=False)
def recovery_page(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    run_id: int | None = None,
):
    pair = session.get(SyncPair, pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    run = (
        session.get(SyncRun, run_id)
        if run_id
        else SyncRunRepository(session).latest_for_pair(pair.id)
    )
    if run_id and (run is None or run.pair_id != pair.id):
        raise HTTPException(404, "Run not found for this pair")
    context = recovery_context(session, pair, run)
    lease = None
    try:
        from ops.api.routes import create_provider

        lease = acquire_pair_lease(session, pair.id)
        source, target, _, _ = SyncCoordinator(
            session, app_settings, create_provider
        )._current_state(pair)
        context["comparison"] = compare_current(run, source, target) if run else []
        session.commit()
    except PairOperationBusy:
        context["error"] = "Another operation is running. Wait for it to finish before recovering."
    except ProviderError as exc:
        session.rollback()
        context["error"] = diagnostic(exc)["error"]
    finally:
        if lease:
            lease.release()
    return templates.TemplateResponse(request=request, name="recovery.html", context=context)


@router.get("/runs/{run_id}/recovery", response_class=HTMLResponse, include_in_schema=False)
def run_recovery_page(
    request: Request,
    run_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
):
    run = session.get(SyncRun, run_id)
    if run is None or run.pair_id is None:
        raise HTTPException(404, "Run or pair not found")
    return recovery_page(request, run.pair_id, session, app_settings, run_id)


@router.post("/runs/{run_id}/undo", response_class=HTMLResponse, include_in_schema=False)
def prepare_undo(
    request: Request,
    run_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    _: Annotated[None, Depends(require_csrf)],
):
    run = session.get(SyncRun, run_id)
    pair = session.get(SyncPair, run.pair_id) if run and run.pair_id else None
    if pair is None:
        raise HTTPException(404, "Run or pair not found")
    from ops.api.routes import create_provider

    coordinator = SyncCoordinator(session, app_settings, create_provider)
    context = recovery_context(session, pair, run)
    try:
        if metadata(run).get("pair_binding") != coordinator._pair_binding(pair):
            raise RecoveryUnavailable(
                "This run has no current account/direction binding for safe undo."
            )

        def builder(source, target, source_provider, target_provider, baseline):
            _require_complete_write_history(session, pair, baseline, "undo")
            plan, resolved = inverse_plan(
                run, pair, source, target, source_provider, target_provider
            )
            if not plan.actions:
                raise RecoveryUnavailable("This run has no changed membership to undo.")
            return plan, resolved, {}

        review = coordinator.prepare_custom_review(
            pair, builder, metadata={"manual_workflow": "undo", "undo_of": run.id}
        )
        request.session[f"sync_review_token:{review.review_id}"] = review.approval_token
        return RedirectResponse(
            f"/sync/plan/{pair.id}?review_id={review.review_id}", status_code=303
        )
    except (RecoveryUnavailable, ValueError, PairOperationBusy) as exc:
        session.rollback()
        context["error"] = (
            str(exc)
            if isinstance(exc, RecoveryUnavailable)
            else ("A safe inverse could not be prepared. Review the current playlists instead.")
        )
    except ProviderError as exc:
        session.rollback()
        context["error"] = diagnostic(exc)["error"]
    return templates.TemplateResponse(
        request=request, name="recovery.html", context=context, status_code=409
    )
