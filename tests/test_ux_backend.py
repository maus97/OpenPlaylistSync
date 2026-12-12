"""Read-only evidence, confirmation and device-flow UX regression tests."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from itsdangerous import TimestampSigner
from sqlalchemy import select
from test_security_boundaries import _complete_setup, _csrf, _isolated_client

from ops.api import routes
from ops.api.presentation import activity_item, safe_track_url
from ops.auth.youtube_music import YouTubeMusicOAuthError, _safe_oauth_error
from ops.models import LocalAdministrator, ProviderAccount, SyncAction, SyncPair, SyncRun
from ops.security.local_auth import create_administrator, verify_password
from ops.security.operator import reset_operator_password
from ops.sync.domain import ActionType, ReconciliationAction, ReconciliationPlan, Side, TrackState
from ops.sync.serialization import encode_plan


def pair_fixture(factory):
    with factory() as session:
        spotify = ProviderAccount(provider_name="spotify", external_account_id="synthetic")
        youtube = ProviderAccount(provider_name="youtube_music", external_account_id="synthetic")
        session.add_all((spotify, youtube))
        session.flush()
        pair = SyncPair(
            source_account_id=spotify.id,
            target_account_id=youtube.id,
            source_playlist_id="spotify:one",
            target_playlist_id="youtube_music:two",
        )
        session.add(pair)
        session.commit()
        return pair.id


def test_activity_cursor_reaches_old_changes_after_many_noop_runs(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    with factory() as session:
        session.add(SyncRun(status="applied", summary_json=json.dumps({"note": "older result"})))
        session.add_all(
            SyncRun(status="planned", plan_json=encode_plan(ReconciliationPlan((), ())))
            for _ in range(600)
        )
        session.commit()
    response = client.get("/runs")
    assert not response.context["activity"]
    assert response.context["next_url"]
    older = client.get(response.context["next_url"])
    assert [item["run"].id for item in older.context["activity"]] == [1]
    assert client.get("/runs/1").context["run_detail"]
    assert client.get("/runs?include_no_changes=true").context["activity"]


def test_activity_filters_and_truthful_journal_outcomes(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_id = pair_fixture(factory)
    track = TrackState("song-key", "A recording", ("Artist",), "spotify:track")
    plan = ReconciliationPlan(
        (
            ReconciliationAction(Side.TARGET, ActionType.ADD_TRACK, track, "test"),
            ReconciliationAction(Side.TARGET, ActionType.REMOVE_TRACK, track, "test"),
        ),
        (),
    )
    with factory() as session:
        run = SyncRun(pair_id=pair_id, status="partially_applied", plan_json=encode_plan(plan))
        session.add(run)
        session.flush()
        session.add_all(
            SyncAction(
                run_id=run.id,
                ordinal=i,
                provider_name="youtube_music",
                operation="add_track" if i == 0 else "remove_track",
                track_key="song-key",
                status=state,
            )
            for i, state in enumerate(("completed", "started"))
        )
        session.commit()
        item = activity_item(session, run)
        assert item["events"][0]["operation"] == "Added to"
        assert item["events"][1]["outcome"] == "Outcome uncertain"
        assert item["counts"]["YouTube Music"] == {"added": 1, "removed": 0}
        journal = session.scalar(
            select(SyncAction).where(SyncAction.run_id == run.id, SyncAction.ordinal == 1)
        )
        journal.status = "failed"
        session.commit()
        assert activity_item(session, run)["events"][1]["outcome"] == "Outcome uncertain"
        journal.status = "skipped"
        session.commit()
        assert activity_item(session, run)["events"][1]["outcome"] == "Skipped"
    result = client.get(f"/runs?pair_id={pair_id}&status=partially_applied&q=A+recording")
    assert len(result.context["activity"]) == 1
    assert not client.get("/runs?status=applied").context["activity"]
    assert client.get("/runs?since=not-a-date").context["filter_error"]


def test_delete_pair_requires_scoped_button_confirmation(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_id = pair_fixture(factory)
    csrf = _csrf(client.get("/settings").text)
    action = f"/pairs/{pair_id}/delete"
    response = client.post(action, data={"csrf_token": csrf}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == action
    with factory() as session:
        assert session.get(SyncPair, pair_id)
    confirmation = client.get(action)
    token = confirmation.context["confirmation"]["token"]
    assert "Both playlists remain" in " ".join(confirmation.context["confirmation"]["details"])
    response = client.post(
        action,
        data={"csrf_token": csrf, "confirmed": "on", "confirmation_token": token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    with factory() as session:
        assert session.get(SyncPair, pair_id) is None
        assert len(list(session.scalars(select(ProviderAccount)))) == 2


def test_disconnect_retains_history_and_requires_confirmation(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_id = pair_fixture(factory)
    with factory() as session:
        account = session.scalar(
            select(ProviderAccount).where(ProviderAccount.provider_name == "youtube_music")
        )
        account.credentials_ciphertext = "synthetic-ciphertext"
        session.add(SyncRun(pair_id=pair_id, status="applied"))
        session.commit()
    csrf = _csrf(client.get("/settings").text)
    action = "/accounts/youtube_music/disconnect"
    client.post(action, data={"csrf_token": csrf}, follow_redirects=False)
    with factory() as session:
        assert session.scalar(
            select(ProviderAccount).where(ProviderAccount.provider_name == "youtube_music")
        ).credentials_ciphertext
    confirmation = client.get(action)
    client.post(
        action,
        data={
            "csrf_token": csrf,
            "confirmed": "on",
            "confirmation_token": confirmation.context["confirmation"]["token"],
        },
        follow_redirects=False,
    )
    with factory() as session:
        assert not session.get(SyncPair, pair_id).enabled
        assert session.scalar(select(SyncRun)) is not None


def set_session(client, settings, values):
    encoded = base64.b64encode(json.dumps(values).encode("utf-8"))
    cookie = TimestampSigner(settings.session_secret).sign(encoded).decode("ascii")
    client.cookies.clear()
    client.cookies.set("ops_session", cookie)


def test_google_pending_and_slowdown_keep_code_until_terminal_error(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch, ytmusic_configured=True)
    _complete_setup(client, settings)
    csrf = _csrf(client.get("/settings").text)
    failures = iter(("authorization_pending", "slow_down", "access_denied"))
    calls = []

    class Service:
        def __init__(self, *_args):
            pass

        def exchange_device_code(self, code):
            calls.append(code)
            raise _safe_oauth_error({"error": next(failures)})

    monkeypatch.setattr(routes, "YouTubeMusicAuthService", Service)
    now = datetime.now(UTC).timestamp()
    values = {
        "local_admin_authenticated": True,
        "local_admin_session_generation": 1,
        "csrf_token": csrf,
        "ytmusic_device_code": "synthetic-device-code",
        "ytmusic_device_flow": {
            "user_code": "ABC",
            "verification_url": "https://www.google.com/device",
            "interval": 5,
            "expires_at": now + 100,
            "next_check_at": now - 1,
        },
    }
    for expected in ("authorization_pending", "slow_down", "access_denied"):
        set_session(client, settings, values)
        response = client.post("/auth/youtube_music/complete", data={"csrf_token": csrf})
        assert response.status_code == 200
        assert response.context["auth_code"]["state"] == expected
        assert response.context["terminal"] == (expected == "access_denied")
        encoded = response.headers["set-cookie"].split("ops_session=", 1)[1].split(";", 1)[0]
        signed = TimestampSigner(settings.session_secret).unsign(encoded)
        persisted = json.loads(base64.b64decode(signed))
        assert ("ytmusic_device_code" in persisted) == (expected != "access_denied")
        if expected == "slow_down":
            assert response.context["auth_code"]["interval"] == 10
    assert len(calls) == 3


def test_google_polling_interval_does_not_contact_provider_prematurely(tmp_path, monkeypatch):
    client, _, settings = _isolated_client(tmp_path, monkeypatch, ytmusic_configured=True)
    _complete_setup(client, settings)
    csrf = _csrf(client.get("/settings").text)
    now = datetime.now(UTC).timestamp()
    set_session(
        client,
        settings,
        {
            "local_admin_authenticated": True,
            "local_admin_session_generation": 1,
            "csrf_token": csrf,
            "ytmusic_device_code": "synthetic",
            "ytmusic_device_flow": {
                "interval": 5,
                "expires_at": now + 100,
                "next_check_at": now + 20,
            },
        },
    )
    response = client.post("/auth/youtube_music/complete", data={"csrf_token": csrf})
    assert response.status_code == 200
    assert "Waiting for Google" in response.context["auth_code"]["message"]


def test_operator_reset_preserves_accounts_and_revokes_sessions(tmp_path, monkeypatch):
    _, factory, _ = _isolated_client(tmp_path, monkeypatch)
    with factory() as session:
        admin = create_administrator(session, "A long original password!")
        session.add(
            ProviderAccount(
                provider_name="spotify",
                external_account_id="synthetic",
                credentials_ciphertext="retained-ciphertext",
            )
        )
        session.commit()
        generation = admin.session_generation
        reset_operator_password(
            session, "A new long recovery password!", "A new long recovery password!"
        )
        assert verify_password("A new long recovery password!", admin.password_hash)
        assert admin.session_generation == generation + 1
        assert (
            session.scalar(select(ProviderAccount)).credentials_ciphertext == "retained-ciphertext"
        )
        assert session.get(LocalAdministrator, 1)
        with pytest.raises(ValueError, match="match"):
            reset_operator_password(session, "Other new password!", "Not the same password!")


def test_expired_and_consumed_reviews_are_not_approvable(tmp_path, monkeypatch):
    _, factory, _ = _isolated_client(tmp_path, monkeypatch)
    pair_id = pair_fixture(factory)
    with factory() as session:
        pair = session.get(SyncPair, pair_id)
        review = SimpleNamespace(
            plan=ReconciliationPlan((), ()),
            review_id=1,
            status="applied",
            approval_expires_at=datetime.now(UTC) + timedelta(minutes=5),
            source_name="One",
            target_name="Two",
            unresolved_actions=(),
            candidate_options=(),
        )
        context = routes._review_context(pair, review, session, "synthetic-approval")
        assert context["review_state"] == "applied" and not context["approval_token"]
        review.status = "planned"
        review.approval_expires_at = datetime.now(UTC) - timedelta(seconds=1)
        assert routes._review_context(pair, review, session, "token")["review_state"] == "expired"


def test_safe_provider_links_reject_metadata_urls_and_oauth_errors_are_structured():
    assert safe_track_url("spotify", "spotify:" + "a" * 22).startswith("https://open.spotify.com/")
    assert safe_track_url("youtube_music", "youtube_music:abcdEFGH_12").startswith(
        "https://music.youtube.com/"
    )
    assert safe_track_url("youtube_music", "javascript:alert(1)") is None
    assert safe_track_url("spotify", "https://attacker.example/") is None
    error = _safe_oauth_error({"error": "slow_down", "error_description": "sensitive"})
    assert isinstance(error, YouTubeMusicOAuthError) and error.retryable
    assert "sensitive" not in str(error)


def test_confirmation_is_bound_to_target_and_active_jobs_prevent_deletion(tmp_path, monkeypatch):
    from ops.sync.leases import acquire_pair_lease

    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_id = pair_fixture(factory)
    csrf = _csrf(client.get("/settings").text)
    confirmation = client.get(f"/pairs/{pair_id}/delete")
    token = confirmation.context["confirmation"]["token"]
    response = client.post(
        "/accounts/youtube_music/disconnect",
        data={
            "csrf_token": csrf,
            "confirmed": "on",
            "confirmation_token": token,
        },
        follow_redirects=False,
    )
    assert response.headers["location"] == "/accounts/youtube_music/disconnect"
    with factory() as session:
        lease = acquire_pair_lease(session, pair_id, kind="automatic")
    try:
        blocked = client.post(
            f"/pairs/{pair_id}/delete",
            data={
                "csrf_token": csrf,
                "confirmed": "on",
                "confirmation_token": token,
            },
            follow_redirects=False,
        )
        assert blocked.headers["location"] == "/pairs?operation_error=busy"
        with factory() as session:
            assert session.get(SyncPair, pair_id)
    finally:
        lease.release()


def test_https_pending_state_survives_query_and_repeat_save(tmp_path, monkeypatch):
    from ops.configuration import save_app_settings

    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    with factory() as session:
        save_app_settings(session, {"session_cookie_secure": True}, settings)
        session.commit()
    client.app.dependency_overrides.pop(routes.settings)
    monkeypatch.setattr(
        routes,
        "load_app_settings",
        lambda session: settings.model_copy(update={"session_cookie_secure": True}),
    )
    response = client.get("/settings")
    assert response.context["https_restart_pending"]
    assert not response.context["active_https_mode"]


def test_new_playlist_defaults_to_other_name_and_cancel_retains_choices(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_fixture(factory)
    monkeypatch.setattr(routes, "load_app_settings", lambda _: settings)
    monkeypatch.setattr(
        routes,
        "provider_for_account",
        lambda *_: SimpleNamespace(
            get_playlist=lambda _: SimpleNamespace(name="The source name 🩷")
        ),
    )
    csrf = _csrf(client.get("/settings").text)
    response = client.post(
        "/pairs",
        data={
            "csrf_token": csrf,
            "source_selection": "1|spotify:one",
            "target_selection": "new:2",
            "sync_mode": "source_to_target",
            "initial_sync_policy": "merge",
        },
    )
    assert response.context["suggested_name"] == "The source name 🩷"
    assert "sync_mode=source_to_target" in response.context["cancel_url"]
    assert "target_selection=new%3A2" in response.context["cancel_url"]
    invalid = client.post(
        "/playlists",
        data={
            "csrf_token": csrf,
            "account_id": "2",
            "side": "target",
            "other_selection": "1|spotify:one",
            "initial_sync_policy": "merge",
            "name": "",
        },
    )
    assert invalid.status_code == 400
    assert invalid.context["other_selection"] == "1|spotify:one"
    assert invalid.context["error"]


def test_reverse_pair_creation_does_not_duplicate_an_existing_pair(tmp_path, monkeypatch):
    client, factory, settings = _isolated_client(tmp_path, monkeypatch)
    _complete_setup(client, settings)
    pair_id = pair_fixture(factory)
    csrf = _csrf(client.get("/settings").text)
    response = client.post(
        "/pairs",
        data={
            "csrf_token": csrf,
            "source_selection": "2|youtube_music:two",
            "target_selection": "1|spotify:one",
        },
        follow_redirects=False,
    )
    assert response.headers["location"] == f"/pairs?operation_error=pair_exists#pair-{pair_id}"
    with factory() as session:
        assert len(list(session.scalars(select(SyncPair)))) == 1
