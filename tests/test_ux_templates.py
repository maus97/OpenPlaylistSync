"""Synthetic presentation regressions: no provider calls or real writes."""

from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from ops.api.routes import templates
from ops.providers.types import ProviderTrack
from ops.sync.coordinator import PreparedReview, ResolvedAddition
from ops.sync.domain import (
    ActionType,
    ReconciliationAction,
    ReconciliationPlan,
    Side,
    TrackState,
)

ROOT = Path(__file__).resolve().parents[1]


def render(name, **context):
    return templates.get_template(name).render(
        request=SimpleNamespace(
            session={"local_admin_authenticated": True},
            url=SimpleNamespace(path="/pairs"),
            query_params={},
        ),
        csrf_token="synthetic-csrf",
        **context,
    )


def review_context():
    requested = ProviderTrack("source", "Requested acoustic song", ("Artist",), explicit=True)
    selected = ProviderTrack(
        "chosen", "Chosen acoustic upload", ("Artist",), album="Acoustic", explicit=None
    )
    action = ReconciliationAction(
        side=Side.TARGET,
        action=ActionType.ADD_TRACK,
        track=TrackState.from_provider_track(requested),
        reason="Synthetic addition",
    )
    plan = ReconciliationPlan((action,), ())
    review = PreparedReview(
        review_id=1,
        plan=plan,
        unresolved_actions=(),
        approval_token="synthetic-approval",
        status="planned",
        approval_expires_at=datetime(2100, 1, 1, tzinfo=UTC),
        source_track_count=1,
        target_track_count=0,
        source_name="My songs",
        target_name="My songs",
        resolved_additions=(
            ResolvedAddition(0, action, requested, selected, True, (selected,), "youtube_music"),
        ),
    )
    return dict(
        pair=SimpleNamespace(id=1),
        review=review,
        plan=plan,
        candidate_options=(),
        unresolved_tracks=(),
        fingerprint="synthetic-fingerprint",
        approval_token="synthetic-approval",
        error=None,
        destinations={
            "source": {"provider": "Spotify", "name": "My songs"},
            "target": {"provider": "YouTube Music", "name": "My songs"},
        },
    )


def test_actual_selected_recording_survives_in_review_and_is_editable():
    html = render("sync_plan.html", **review_context(), review_state="ready")
    assert "Requested acoustic song" in html
    assert "Chosen acoustic upload" in html
    assert "Chosen manually" in html
    assert "Edit recording choice" in html
    assert "Apply 1 addition(s) and 0 removal(s)" in html
    assert "YouTube Music · My songs" in html
    assert "APPLY DESTRUCTIVE CHANGES" not in html


def test_inverse_review_names_undo_or_redo_and_states_membership_only():
    context = review_context()
    html = render("sync_plan.html", **context, review_state="ready", review_workflow="undo")
    assert "Review undo changes" in html
    assert "Apply undo — 1 addition(s) and 0 removal(s)" in html
    assert "original ordering is not restored" in html
    html = render(
        "sync_plan.html", **context, review_state="ready", review_workflow="undo", is_redo=True
    )
    assert "Review redo changes" in html
    assert "Apply redo — 1 addition(s) and 0 removal(s)" in html


def test_consumed_review_has_no_apply_or_edit_form():
    context = review_context()
    context["approval_token"] = ""
    html = render(
        "sync_plan.html", **context, review_state="applied", review_message="Already applied."
    )
    assert "Already applied" in html
    assert 'action="/sync/apply/' not in html
    assert 'action="/sync/plan/1/candidate"' not in html


def test_saved_id_without_fresh_metadata_is_not_presented_as_verified_audio():
    context = review_context()
    review = context["review"]
    context["review"] = replace(
        review,
        resolved_additions=(
            replace(review.resolved_additions[0], metadata_known=False, candidates=()),
        ),
    )
    html = render("sync_plan.html", **context, review_state="ready")
    assert "Previously saved recording" in html
    assert "Destination metadata is not freshly observed" in html
    assert "Chosen acoustic upload" not in html


def test_confirmation_is_scoped_and_requires_csrf_and_target_token():
    html = render(
        "confirmation.html",
        confirmation=dict(
            title="Delete pairing",
            message="Deletes OPS history; provider playlists remain.",
            details=["Spotify and YouTube Music playlists are not deleted."],
            action="/pairs/1/delete",
            cancel_url="/pairs",
            button_label="Delete pairing and OPS history",
            token="synthetic-target-nonce",
        ),
    )
    assert 'name="confirmation_token" value="synthetic-target-nonce"' in html
    assert 'name="confirmed" value="on"' in html
    assert "Cancel" in html
    assert "APPLY DESTRUCTIVE CHANGES" not in html


def test_recording_metadata_is_escaped():
    html = templates.get_template("_ui.html").module.recording(
        ProviderTrack("safe", "<script>not markup</script>", ("<svg>",), explicit=False)
    )
    assert "&lt;script&gt;" in html
    assert "&lt;svg&gt;" in html
    assert "Clean" in html


def test_keyboard_loading_and_mobile_controls_are_present():
    base = (ROOT / "templates/base.html").read_text(encoding="utf-8")
    script = (ROOT / "static/app.js").read_text(encoding="utf-8")
    styles = (ROOT / "static/style.css").read_text(encoding="utf-8")
    assert "Skip to content" in base
    assert 'aria-current="page"' in base
    assert ".inert = true" in script and ".inert = false" in script
    assert "pageshow" in script and "Elapsed:" in script
    assert "prefers-reduced-motion" in styles
    assert ":focus-visible" in styles
    assert ".match-table td::before" in styles
    assert ".button.secondary { background: var(--pink); color: #130810; }" in styles


def test_new_playlist_keeps_suggested_name_and_return_selection():
    html = render(
        "create_playlist.html",
        account=SimpleNamespace(id=2, provider_name="youtube_music"),
        side="target",
        other_selection="1|spotify-source",
        initial_sync_policy="merge",
        sync_mode="two_way",
        suggested_name="Emma & Matt",
        cancel_url="/pairs?source_selection=1%7Cspotify-source#create-pair",
    )
    assert 'value="Emma &amp; Matt"' in html
    assert 'name="other_selection" value="1|spotify-source"' in html
    assert "/pairs?source_selection=1%7Cspotify-source#create-pair" in html


def test_settings_distinguishes_active_transport_from_pending_preference():
    html = render(
        "settings.html",
        active_https_mode=False,
        https_mode_enabled=True,
        https_restart_pending=True,
        automatic_pairs=(),
    )
    assert "Active transport policy: <strong>HTTP</strong>" in html
    assert "Saved preference: <strong>HTTPS</strong>" in html
    assert "Awaiting restart" in html
    assert "No explicit / clean preference" in html
    assert "does not create a certificate" in html


def test_recovered_activity_preserves_error_as_history_not_current_instruction():
    html = render(
        "runs.html",
        run_detail=True,
        activity=[
            dict(
                run=SimpleNamespace(
                    id=1,
                    pair_id=1,
                    started_at=None,
                    completed_at=None,
                    status="authorization_required",
                ),
                pair_name="Test pair",
                events=(),
                auto_matches=(),
                unmatched_tracks=(),
                error=dict(
                    error="Reconnect Google now",
                    provider="youtube_music",
                    category="authentication",
                    resolution="Resolved",
                ),
            )
        ],
    )
    assert "Recovered · earlier failure" in html
    assert "Original failure message" in html
    assert "Reconnect Google now" in html
    assert "connection problem is now resolved" in html


def test_skipped_queue_retry_prepares_review_and_ignore_is_reversible():
    item = dict(
        run_id=9,
        action_index=0,
        title="Skipped song",
        artists=("Artist",),
        source_provider="youtube_music",
        destination_provider="spotify",
        reason="No viable recording",
        attempted_at=None,
        ignored=False,
        duplicate_source=False,
        read_only_destination=False,
    )
    html = render("unmatched.html", pair=SimpleNamespace(id=1), pair_name="Test", items=[item])
    assert 'action="/pairs/1/unmatched/retry"' in html
    assert "Nothing changes until Apply" in html
    assert 'name="ignored" value="on"' in html
    item["ignored"] = True
    html = render("unmatched.html", pair=SimpleNamespace(id=1), pair_name="Test", items=[item])
    assert "Restore to matching queue" in html
    assert 'action="/pairs/1/unmatched/retry"' not in html


def test_about_uses_installed_build_context_without_remote_checks():
    html = render("about.html", build=dict(version="1.2.3", revision="abc123", schema="0010"))
    assert "1.2.3" in html
    assert "abc123" in html
    assert "0010" in html
    assert "does not check remote releases" in html
