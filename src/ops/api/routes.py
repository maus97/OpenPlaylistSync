"""HTTP routes for health, operator flows, and the safety-first UI."""

import logging
import os
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, delete, inspect, or_, select, text, update
from sqlalchemy.orm import Session

from ops.api.presentation import (
    activity_item,
    json_object,
    pair_name,
    provider_label,
    safe_track_url,
    utc,
)
from ops.auth.credentials import credentials_for, enable_refresh
from ops.auth.spotify import SpotifyOAuthConfig, SpotifyOAuthService
from ops.auth.youtube_music import (
    YOUTUBE_MUSIC_AUTH_SCHEME,
    YouTubeMusicAuthService,
    YouTubeMusicOAuthError,
)
from ops.config import Settings, get_settings
from ops.configuration import load_app_settings, load_saved_settings, save_app_settings
from ops.db import get_db
from ops.models import (
    LocalAdministrator,
    ProviderAccount,
    ProviderIncident,
    ProviderSearchCache,
    ProviderTrackMapping,
    SyncAction,
    SyncBaseline,
    SyncPair,
    SyncRun,
)
from ops.providers.base import ProviderError
from ops.providers.factory import create_provider
from ops.providers.health import (
    ObservedProvider,
    pair_health,
    record_failure,
    verified,
)
from ops.providers.youtube_music import YTMusicApiProvider
from ops.security.bootstrap import (
    BootstrapAuthorizationError,
    consume_bootstrap_token,
    verify_bootstrap_token,
)
from ops.security.crypto import CredentialCipher, CredentialEncryptionError
from ops.security.csrf import csrf_context, require_csrf
from ops.security.local_auth import (
    PasswordPolicyError,
    PasswordVerificationBusy,
    administrator,
    change_password,
    create_administrator,
    password_verification_slot,
    record_success,
    reserve_login_attempt,
    source_key,
    verify_password,
)
from ops.security.network import client_address
from ops.storage.repositories import (
    ProviderAccountRepository,
    SyncBaselineRepository,
    SyncPairRepository,
    SyncRunRepository,
)
from ops.sync.automatic import automation_binding
from ops.sync.coordinator import (
    AmbiguousSpotifyRemoval,
    PartialSyncRecoveryRequired,
    ReviewExpired,
    ReviewNotApplicable,
    SyncCoordinator,
    TrackMappingConflict,
)
from ops.sync.domain import InitialSyncPolicy, Side, SyncMode
from ops.sync.executor import PlanExecutionError
from ops.sync.leases import PairOperationBusy, acquire_pair_lease
from ops.sync.safety import Approval, DestructiveActionApprovalError, plan_fingerprint
from ops.sync.serialization import decode_baseline
from ops.version import build_info

router = APIRouter()
logger = logging.getLogger(__name__)
SUPPORTED_PROVIDERS = frozenset({"spotify", "youtube_music"})
NEW_PLAYLIST_PREFIX = "new:"
templates = Jinja2Templates(
    directory=os.environ.get(
        "OPS_TEMPLATES_DIR", str(Path(__file__).resolve().parents[3] / "templates")
    )
)
templates.context_processors.append(csrf_context)
templates.env.globals["provider_track_url"] = safe_track_url


def settings(session: Annotated[Session, Depends(get_db)]) -> Settings:
    return load_app_settings(session)


def _authenticated_session(request: Request, record: LocalAdministrator) -> None:
    request.session.clear()
    request.session["local_admin_authenticated"] = True
    request.session["local_admin_session_generation"] = record.session_generation


@router.get(
    "/auth/setup", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def local_administrator_setup(
    request: Request, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse | RedirectResponse:
    """Show the one-time local administrator password setup page."""

    if administrator(session) is not None:
        return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="local_auth_setup.html")


@router.post(
    "/auth/setup", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def save_local_administrator(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    bootstrap_code: Annotated[str, Form()],
    password: Annotated[str, Form()],
    password_confirmation: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse | RedirectResponse:
    if administrator(session) is not None:
        return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)
    try:
        verify_bootstrap_token(app_settings, bootstrap_code)
    except BootstrapAuthorizationError as exc:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_setup.html",
            context={"error": str(exc)},
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if password != password_confirmation:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_setup.html",
            context={"error": "The passwords do not match."},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    try:
        record = create_administrator(session, password)
    except (PasswordPolicyError, ValueError) as exc:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_setup.html",
            context={"error": str(exc)},
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    consume_bootstrap_token(app_settings)
    _authenticated_session(request, record)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.get(
    "/auth/login", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def local_administrator_login(
    request: Request, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse | RedirectResponse:
    record = administrator(session)
    if record is None:
        return RedirectResponse("/auth/setup", status_code=status.HTTP_303_SEE_OTHER)
    if (
        request.session.get("local_admin_authenticated")
        and request.session.get("local_admin_session_generation") == record.session_generation
    ):
        return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)
    return templates.TemplateResponse(request=request, name="local_auth_login.html")


@router.post(
    "/auth/login", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def authenticate_local_administrator(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    password: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse | RedirectResponse:
    record = administrator(session)
    if record is None:
        return RedirectResponse("/auth/setup", status_code=status.HTTP_303_SEE_OTHER)
    key = source_key(client_address(request, app_settings))
    reservation = reserve_login_attempt(session, key)
    if not reservation.allowed:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_login.html",
            context={"error": "Too many sign-in attempts. Please wait and try again."},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": str(reservation.retry_after_seconds)},
        )
    try:
        with password_verification_slot():
            verified = verify_password(password, record.password_hash)
    except PasswordVerificationBusy:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_login.html",
            context={"error": "Sign-in is busy. Please wait a moment and try again."},
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            headers={"Retry-After": "1"},
        )
    if not verified:
        return templates.TemplateResponse(
            request=request,
            name="local_auth_login.html",
            context={"error": "Incorrect password."},
            status_code=status.HTTP_401_UNAUTHORIZED,
        )
    record_success(session, record, key, password=password)
    _authenticated_session(request, record)
    return RedirectResponse("/", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/auth/logout", response_class=RedirectResponse, include_in_schema=False)
def logout_local_administrator(
    request: Request, _: Annotated[None, Depends(require_csrf)] = None
) -> RedirectResponse:
    request.session.clear()
    return RedirectResponse("/auth/login", status_code=status.HTTP_303_SEE_OTHER)


def provider_for_account(session: Session, app_settings: Settings, account: ProviderAccount) -> Any:
    """Create an adapter using the same renewal path as scheduled synchronization."""
    services = {"spotify_service": SpotifyOAuthService, "youtube_service": YouTubeMusicAuthService}
    credentials = credentials_for(session, app_settings, account, **services)
    return enable_refresh(
        create_provider(account, credentials), session, app_settings, account, **services
    )


@router.get("/", response_class=HTMLResponse, include_in_schema=False)
def index(
    request: Request,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
) -> Response:
    if session.scalar(select(SyncPair.id).limit(1)) is not None:
        return RedirectResponse("/pairs", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={"app_name": app_settings.app_name, "environment": app_settings.environment},
    )


@router.get("/setup", response_class=RedirectResponse, include_in_schema=False)
def setup_page() -> RedirectResponse:
    """Keep the old setup URL pointing at the merged settings screen."""

    return RedirectResponse("/settings", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/setup/spotify", response_class=HTMLResponse, include_in_schema=False)
def spotify_setup_guide(
    request: Request, app_settings: Annotated[Settings, Depends(settings)]
) -> HTMLResponse:
    """Show detailed first-time Spotify developer setup instructions."""

    return templates.TemplateResponse(
        request=request,
        name="setup_spotify.html",
        context={"redirect_uri": app_settings.spotify_redirect_uri},
    )


@router.get("/setup/youtube_music", response_class=HTMLResponse, include_in_schema=False)
def youtube_music_setup_guide(request: Request) -> HTMLResponse:
    """Show detailed first-time Google Cloud and YouTube Music setup instructions."""

    return templates.TemplateResponse(request=request, name="setup_youtube_music.html")


@router.get("/about", response_class=HTMLResponse, include_in_schema=False)
def about_page(request: Request, session: Annotated[Session, Depends(get_db)]) -> HTMLResponse:
    """Explain OPS's purpose, design motivation, and license."""

    build = build_info()
    build["schema_revision"] = (
        ", ".join(
            str(revision)
            for revision in session.scalars(text("SELECT version_num FROM alembic_version"))
        )
        if inspect(session.get_bind()).has_table("alembic_version")
        else "Not recorded"
    )
    return templates.TemplateResponse(request=request, name="about.html", context={"build": build})


def automation_choices(session: Session, app_settings: Settings) -> list[dict[str, Any]]:
    choices = []
    for pair in SyncPairRepository(session).all():
        baseline = SyncBaselineRepository(session).latest_for_pair(pair.id)
        name = f"Pair {pair.id} (first sync required)"
        if baseline is not None:
            snapshot = decode_baseline(baseline.snapshot_json)
            arrow = "→" if pair.sync_mode == SyncMode.SOURCE_TO_TARGET.value else "↔"
            name = f"{snapshot.source.name} {arrow} {snapshot.target.name} (pair {pair.id})"
        choices.append(
            {
                "id": pair.id,
                "name": name,
                "active": automation_binding(pair) in app_settings.automatic_sync_bindings,
                "direction": "Follow source"
                if pair.sync_mode == SyncMode.SOURCE_TO_TARGET.value
                else "Two-way",
            }
        )
    return choices


@router.get("/settings", response_class=HTMLResponse, include_in_schema=False)
def settings_page(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    saved: str | None = None,
    restart_required: str | None = None,
) -> HTMLResponse:
    """Render the operator configuration screen without revealing secrets."""

    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "saved": saved == "1",
            "restart_required": (
                app_settings.https_mode_enabled != request.app.state.security_mode.https_enabled
            ),
            "active_https_mode": request.app.state.security_mode.https_enabled,
            "https_restart_pending": (
                app_settings.https_mode_enabled != request.app.state.security_mode.https_enabled
            ),
            "spotify_client_id": app_settings.spotify_client_id or "",
            "spotify_redirect_uri": app_settings.spotify_redirect_uri,
            "spotify_secret_saved": bool(app_settings.spotify_client_secret),
            "ytmusic_client_id": app_settings.ytmusic_client_id or "",
            "ytmusic_secret_saved": bool(app_settings.ytmusic_client_secret),
            "scheduler_enabled": app_settings.scheduler_enabled,
            "automatic_pairs": automation_choices(session, app_settings),
            "sync_interval_minutes": app_settings.sync_interval_minutes,
            "explicit_preference": app_settings.explicit_preference,
            "https_mode_enabled": app_settings.https_mode_enabled,
            "https_mode_locked": get_settings().session_cookie_secure is not None,
        },
    )


@router.post("/settings/automation", response_class=RedirectResponse, include_in_schema=False)
def save_automation_route(
    session: Annotated[Session, Depends(get_db)],
    pair_ids: Annotated[list[int] | None, Form()] = None,
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    """Store explicit, identity-bound consent without changing provider credentials."""
    pair_ids = pair_ids or []
    base_settings = get_settings()
    pairs = SyncPairRepository(session).all()
    if set(pair_ids) - {p.id for p in pairs}:
        raise HTTPException(status_code=400, detail="unknown playlist pair")
    save_app_settings(
        session,
        {
            **load_saved_settings(session, base_settings),
            "automatic_sync_bindings": [automation_binding(p) for p in pairs if p.id in pair_ids],
        },
        base_settings,
    )
    session.commit()
    return RedirectResponse("/settings?saved=1", status_code=303)


@router.post("/settings", response_class=RedirectResponse, include_in_schema=False)
def save_settings_route(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    spotify_client_id: Annotated[str, Form()] = "",
    spotify_client_secret: Annotated[str, Form()] = "",  # nosec B107
    spotify_redirect_uri: Annotated[str, Form()] = "",
    clear_spotify_secret: Annotated[str | None, Form()] = None,
    ytmusic_client_id: Annotated[str, Form()] = "",
    ytmusic_client_secret: Annotated[str, Form()] = "",  # nosec B107
    clear_ytmusic_secret: Annotated[str | None, Form()] = None,
    scheduler_enabled: Annotated[str | None, Form()] = None,
    https_mode_enabled: Annotated[str | None, Form()] = None,
    sync_interval_minutes: Annotated[int, Form()] = 60,
    explicit_preference: Annotated[
        Literal["no_preference", "prefer_explicit", "prefer_clean"], Form()
    ] = "no_preference",
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    """Encrypt and save provider and scheduler settings submitted by the UI."""

    base_settings = get_settings()
    saved = load_saved_settings(session, base_settings)
    current_settings = load_app_settings(session, base_settings)

    def existing_secret(key: str) -> str:
        if key in saved:
            return str(saved[key] or "")
        return str(getattr(base_settings, key) or "")

    values = {
        "spotify_client_id": spotify_client_id.strip(),
        "spotify_client_secret": (
            ""
            if clear_spotify_secret is not None
            else spotify_client_secret.strip() or existing_secret("spotify_client_secret")
        ),
        "spotify_redirect_uri": spotify_redirect_uri.strip() or base_settings.spotify_redirect_uri,
        "ytmusic_client_id": ytmusic_client_id.strip(),
        "ytmusic_client_secret": (
            ""
            if clear_ytmusic_secret is not None
            else ytmusic_client_secret.strip() or existing_secret("ytmusic_client_secret")
        ),
        "scheduler_enabled": scheduler_enabled is not None,
        "automatic_sync_bindings": current_settings.automatic_sync_bindings,
        "sync_interval_minutes": max(1, min(sync_interval_minutes, 1440)),
        "explicit_preference": explicit_preference,
    }
    restart_required = False
    if base_settings.session_cookie_secure is None:
        requested_https_mode = https_mode_enabled is not None
        values["session_cookie_secure"] = requested_https_mode
        restart_required = requested_https_mode != request.app.state.security_mode.https_enabled
    elif "session_cookie_secure" in saved:
        values["session_cookie_secure"] = bool(saved["session_cookie_secure"])
    save_app_settings(session, values, base_settings)
    session.commit()

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None:
        scheduler.reconfigure(load_app_settings(session, base_settings))
    target = "/settings?saved=1"
    if restart_required:
        target += "&restart_required=1"
    return RedirectResponse(target, status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/settings/password", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def change_local_administrator_password(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    current_password: Annotated[str, Form()],
    new_password: Annotated[str, Form()],
    password_confirmation: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse | RedirectResponse:
    """Change the local password after proving knowledge of the current password."""

    record = session.get(LocalAdministrator, 1)
    error: str | None = None
    try:
        with password_verification_slot():
            current_password_valid = bool(
                record and verify_password(current_password, record.password_hash)
            )
    except PasswordVerificationBusy:
        current_password_valid = False
        error = "Password verification is busy. Please wait a moment and try again."
    if error is None and not current_password_valid:
        error = "Current password is incorrect."
    if error is None and new_password != password_confirmation:
        error = "The new passwords do not match."
    if error is None and record is None:
        error = "The local administrator account is unavailable."
    if error is None and record is not None:
        try:
            change_password(session, record, new_password)
        except PasswordPolicyError as exc:
            error = str(exc)
    if error:
        app_settings = load_app_settings(session)
        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context={
                "password_error": error,
                "spotify_client_id": app_settings.spotify_client_id or "",
                "spotify_redirect_uri": app_settings.spotify_redirect_uri,
                "spotify_secret_saved": bool(app_settings.spotify_client_secret),
                "ytmusic_client_id": app_settings.ytmusic_client_id or "",
                "ytmusic_secret_saved": bool(app_settings.ytmusic_client_secret),
                "scheduler_enabled": app_settings.scheduler_enabled,
                "automatic_pairs": automation_choices(session, app_settings),
                "sync_interval_minutes": app_settings.sync_interval_minutes,
                "explicit_preference": app_settings.explicit_preference,
                "https_mode_enabled": app_settings.https_mode_enabled,
                "https_mode_locked": get_settings().session_cookie_secure is not None,
                "active_https_mode": request.app.state.security_mode.https_enabled,
                "https_restart_pending": (
                    app_settings.https_mode_enabled != request.app.state.security_mode.https_enabled
                ),
            },
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    _authenticated_session(request, record)
    return RedirectResponse("/settings?password_changed=1", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/healthz", tags=["system"])
def healthz(request: Request) -> dict[str, str]:
    """Return a cheap process health response without requiring provider access."""

    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler is not None and not scheduler.snapshot()["healthy"]:
        raise HTTPException(status_code=503, detail="background scheduler needs attention")
    return {"status": "ok", "service": "open-playlist-sync"}


@router.get("/system/scheduler", include_in_schema=False)
def scheduler_status(request: Request) -> dict:
    """Authenticated process diagnostics; no credentials or provider calls."""
    scheduler = getattr(request.app.state, "scheduler", None)
    return scheduler.snapshot() if scheduler else {"state": "not started", "healthy": False}


@router.post("/system/scheduler/check", include_in_schema=False)
def scheduler_check(
    request: Request, _: Annotated[None, Depends(require_csrf)] = None
) -> RedirectResponse:
    scheduler = getattr(request.app.state, "scheduler", None)
    if scheduler:
        scheduler.request_check()
    return RedirectResponse("/pairs", status_code=303)


@router.post("/auth/spotify/start", include_in_schema=False)
def spotify_start(
    request: Request,
    app_settings: Annotated[Settings, Depends(settings)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    if not all(
        (
            app_settings.session_secret,
            app_settings.spotify_client_id,
            app_settings.spotify_client_secret,
        )
    ):
        return RedirectResponse("/pairs?connection_error=spotify_configuration", status_code=303)
    service = SpotifyOAuthService(
        SpotifyOAuthConfig(
            client_id=app_settings.spotify_client_id,
            client_secret=app_settings.spotify_client_secret,
            redirect_uri=app_settings.spotify_redirect_uri,
        )
    )
    code_verifier, code_challenge = service.pkce_pair()
    authorization_url, state = service.authorization_url(code_challenge=code_challenge)
    request.session["spotify_oauth_state"] = state
    request.session["spotify_pkce_verifier"] = code_verifier
    return RedirectResponse(authorization_url, status_code=status.HTTP_303_SEE_OTHER)


@router.get("/auth/spotify/callback", include_in_schema=False)
def spotify_callback(
    request: Request,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    if error:
        request.session.pop("spotify_oauth_state", None)
        return RedirectResponse(
            f"/pairs?connection_error=spotify_{error}", status_code=status.HTTP_303_SEE_OTHER
        )
    expected_state = request.session.pop("spotify_oauth_state", None)
    code_verifier = request.session.pop("spotify_pkce_verifier", None)
    if (
        not code
        or not state
        or not expected_state
        or not code_verifier
        or not secrets.compare_digest(state, expected_state)
    ):
        raise HTTPException(status_code=400, detail="invalid Spotify OAuth state")
    if not all(
        (
            app_settings.spotify_client_id,
            app_settings.spotify_client_secret,
            app_settings.credential_encryption_key,
        )
    ):
        raise HTTPException(status_code=503, detail="Spotify credential storage is not configured")
    service = SpotifyOAuthService(
        SpotifyOAuthConfig(
            client_id=app_settings.spotify_client_id,
            client_secret=app_settings.spotify_client_secret,
            redirect_uri=app_settings.spotify_redirect_uri,
        )
    )
    token = service.exchange_code(code, code_verifier=code_verifier)
    token["expires_at"] = (
        datetime.now(UTC) + timedelta(seconds=int(token.get("expires_in", 3600)))
    ).isoformat()
    verification_started = datetime.now(UTC)
    profile = service.current_user(token["access_token"])
    account_repo = ProviderAccountRepository(
        session, CredentialCipher(app_settings.credential_encryption_key)
    )
    connected_other = session.scalar(
        select(ProviderAccount).where(
            ProviderAccount.provider_name == "spotify",
            ProviderAccount.credentials_ciphertext.is_not(None),
            ProviderAccount.external_account_id != profile["id"],
        )
    )
    if connected_other is not None:
        return RedirectResponse(
            "/pairs?connection_error=spotify_account_change",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    account = account_repo.get_by_external_id("spotify", profile["id"])
    if account is None:
        account = ProviderAccount(provider_name="spotify", external_account_id=profile["id"])
    account.display_name = str(profile.get("display_name") or profile["id"])
    account_repo.save_credentials(account, token)
    verified(session, account.id, verification_started, operation="reconnect")
    session.commit()
    return RedirectResponse("/pairs?connected=spotify", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/auth/youtube_music/start", response_class=HTMLResponse, include_in_schema=False)
def youtube_music_start(
    request: Request,
    app_settings: Annotated[Settings, Depends(settings)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse:
    if not all(
        (
            app_settings.session_secret,
            app_settings.ytmusic_client_id,
            app_settings.ytmusic_client_secret,
        )
    ):
        return templates.TemplateResponse(
            request=request,
            name="youtube_music_auth.html",
            context={
                "auth_code": {},
                "error": "Add the Google client ID and secret in Settings first.",
                "terminal": True,
            },
            status_code=503,
        )
    service = YouTubeMusicAuthService(
        app_settings.ytmusic_client_id,
        app_settings.ytmusic_client_secret,
    )
    try:
        auth_code = service.request_code()
    except YouTubeMusicOAuthError as exc:
        return templates.TemplateResponse(
            request=request,
            name="youtube_music_auth.html",
            context={"auth_code": {}, "error": str(exc), "terminal": True},
            status_code=503,
        )
    now = datetime.now(UTC)
    try:
        interval = max(5, min(int(auth_code.get("interval", 5)), 300))
        lifetime = max(1, min(int(auth_code.get("expires_in", 1800)), 3600))
    except (ValueError, TypeError):
        interval, lifetime = 5, 1800
    request.session["ytmusic_device_code"] = auth_code["device_code"]
    request.session["ytmusic_device_flow"] = {
        "user_code": auth_code["user_code"],
        "verification_url": auth_code["verification_url"],
        "interval": interval,
        "expires_at": (now + timedelta(seconds=lifetime)).timestamp(),
        "next_check_at": (now + timedelta(seconds=interval)).timestamp(),
        "state": "pending",
    }
    return _device_flow_response(request)


def _device_flow_response(
    request: Request, *, message: str = "", terminal: bool = False
) -> HTMLResponse:
    flow = dict(request.session.get("ytmusic_device_flow", {}))
    flow["remaining_seconds"] = max(
        0, int(flow.get("expires_at", 0) - datetime.now(UTC).timestamp())
    )
    flow["message"] = message
    return templates.TemplateResponse(
        request=request,
        name="youtube_music_auth.html",
        context={"auth_code": flow, "error": message if terminal else None, "terminal": terminal},
    )


@router.post("/auth/youtube_music/complete", include_in_schema=False)
def youtube_music_complete(
    request: Request,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> Response:
    device_code = request.session.get("ytmusic_device_code")
    flow = request.session.get("ytmusic_device_flow", {})
    if not device_code:
        return _device_flow_response(
            request,
            message="No pending approval. Start connecting YouTube Music again.",
            terminal=True,
        )
    now = datetime.now(UTC).timestamp()
    if flow and now >= flow.get("expires_at", 0):
        request.session.pop("ytmusic_device_code", None)
        flow["state"] = "expired"
        request.session["ytmusic_device_flow"] = flow
        return _device_flow_response(
            request,
            message="The Google approval code expired. Start connecting again for a new code.",
            terminal=True,
        )
    if flow and now < flow.get("next_check_at", 0):
        wait = max(1, int(flow["next_check_at"] - now) + 1)
        return _device_flow_response(
            request, message=f"Waiting for Google. Check approval again in {wait} seconds."
        )
    if not all(
        (
            app_settings.ytmusic_client_id,
            app_settings.ytmusic_client_secret,
            app_settings.credential_encryption_key,
        )
    ):
        raise HTTPException(
            status_code=503, detail="YouTube Music credential storage is not configured"
        )
    service = YouTubeMusicAuthService(
        app_settings.ytmusic_client_id,
        app_settings.ytmusic_client_secret,
    )
    try:
        token = service.exchange_device_code(device_code)
    except YouTubeMusicOAuthError as exc:
        if exc.retryable:
            interval = max(5, int(flow.get("interval", 5)))
            if exc.code == "slow_down":
                interval = min(interval + 5, 300)
            flow.update(interval=interval, next_check_at=now + interval, state=exc.code)
            request.session["ytmusic_device_flow"] = flow
            return _device_flow_response(request, message=str(exc))
        request.session.pop("ytmusic_device_code", None)
        flow["state"] = exc.code
        request.session["ytmusic_device_flow"] = flow
        return _device_flow_response(request, message=str(exc), terminal=True)
    request.session.pop("ytmusic_device_code", None)
    request.session.pop("ytmusic_device_flow", None)
    if not token.get("access_token"):
        return RedirectResponse(
            "/pairs?connection_error=youtube_music", status_code=status.HTTP_303_SEE_OTHER
        )
    identity = YTMusicApiProvider(
        token,
        client_id=app_settings.ytmusic_client_id,
        client_secret=app_settings.ytmusic_client_secret,
    )
    try:
        verification_started = datetime.now(UTC)
        external_account_id, display_name = identity.account_identity()
    except ProviderError as exc:
        cause = exc.__cause__
        logger.warning(
            "YouTube Music account identity check failed (provider=%s, cause=%s, status=%s)",
            type(exc).__name__,
            type(cause).__name__ if cause is not None else "none",
            YTMusicApiProvider._status_code(cause) if cause is not None else None,
        )
        return RedirectResponse(
            "/pairs?connection_error=youtube_music_identity",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    account_repo = ProviderAccountRepository(
        session, CredentialCipher(app_settings.credential_encryption_key)
    )
    all_youtube_accounts = list(
        session.scalars(
            select(ProviderAccount).where(
                ProviderAccount.provider_name == "youtube_music",
            )
        )
    )
    connected_accounts = [
        candidate
        for candidate in all_youtube_accounts
        if candidate.credentials_ciphertext is not None
    ]
    current_accounts = [
        candidate
        for candidate in connected_accounts
        if account_repo.load_credentials(candidate).get("auth_scheme") == YOUTUBE_MUSIC_AUTH_SCHEME
    ]
    connected_other = next(
        (
            candidate
            for candidate in current_accounts
            if candidate.external_account_id != external_account_id
        ),
        None,
    )
    if connected_other is not None:
        return RedirectResponse(
            "/pairs?connection_error=youtube_music_account_change",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    account = account_repo.get_by_external_id("youtube_music", external_account_id)
    if account is None:
        account = account_repo.get_by_external_id("youtube_music", "default")
    legacy_accounts = [
        candidate
        for candidate in connected_accounts
        if account_repo.load_credentials(candidate).get("auth_scheme") != YOUTUBE_MUSIC_AUTH_SCHEME
    ]
    if legacy_accounts and account is not None:
        # A newly connected account can coexist with stale records
        # only after an interrupted prior upgrade. Those pairs must remain
        # paused because the legacy credential format cannot safely run.
        session.execute(
            update(SyncPair)
            .where(
                (SyncPair.source_account_id.in_([candidate.id for candidate in legacy_accounts]))
                | (SyncPair.target_account_id.in_([candidate.id for candidate in legacy_accounts]))
            )
            .values(enabled=False)
        )
    if account is None and len(legacy_accounts) == 1:
        # An experimental adapter exposed a channel handle while this adapter
        # uses the stable Data API channel ID. Preserve the encrypted account record and pair IDs,
        # but pause every pair until the operator reviews the new provider view.
        account = legacy_accounts[0]
        account.external_account_id = external_account_id
        session.execute(
            update(SyncPair)
            .where(
                (SyncPair.source_account_id == account.id)
                | (SyncPair.target_account_id == account.id)
            )
            .values(enabled=False)
        )
    elif account is None and len(legacy_accounts) > 1:
        return RedirectResponse(
            "/pairs?connection_error=youtube_music_account_change",
            status_code=status.HTTP_303_SEE_OTHER,
        )
    if account is None and not connected_accounts:
        disconnected_accounts = [
            candidate
            for candidate in all_youtube_accounts
            if candidate.credentials_ciphertext is None
        ]
        if len(disconnected_accounts) == 1:
            # A user may have deliberately disconnected the legacy adapter
            # before upgrading. Reuse its pair references only when there is
            # exactly one unambiguous disconnected YouTube account.
            account = disconnected_accounts[0]
            account.external_account_id = external_account_id
            session.execute(
                update(SyncPair)
                .where(
                    (SyncPair.source_account_id == account.id)
                    | (SyncPair.target_account_id == account.id)
                )
                .values(enabled=False)
            )
    if account is None:
        account = ProviderAccount(
            provider_name="youtube_music",
            external_account_id=external_account_id,
            display_name=display_name,
        )
    elif account.external_account_id == "default":
        account.external_account_id = external_account_id
        session.execute(
            update(SyncPair)
            .where(
                (SyncPair.source_account_id == account.id)
                | (SyncPair.target_account_id == account.id)
            )
            .values(enabled=False)
        )
    account.display_name = display_name
    account_repo.save_credentials(account, token)
    verified(session, account.id, verification_started, operation="reconnect")
    session.commit()
    return RedirectResponse("/pairs?connected=youtube_music", status_code=status.HTTP_303_SEE_OTHER)


@router.get("/runs", response_class=HTMLResponse, include_in_schema=False)
def recent_runs(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    pair_id: str = "",
    run_status: str = "",
    q: str = "",
    since: str = "",
    until: str = "",
    before: int | None = None,
    include_no_changes: bool = False,
) -> HTMLResponse:
    # ID cursors are stable when newer scheduled runs arrive between pages.
    # Scan a bounded batch, but always provide a continuation even when all
    # records were filtered out. Old history can never become unreachable.
    selected_status = request.query_params.get("status", run_status)[:32]
    pair_filter_error = None
    try:
        selected_pair_id = int(pair_id) if pair_id else None
    except ValueError:
        selected_pair_id = None
        pair_filter_error = "Choose an existing pairing for the Activity filter."
    filters = {
        "pair_id": selected_pair_id,
        "status": selected_status,
        "q": q[:200],
        "since": since,
        "until": until,
        "include_no_changes": include_no_changes,
    }
    statement = select(SyncRun)
    if selected_pair_id is not None:
        statement = statement.where(SyncRun.pair_id == selected_pair_id)
    if selected_status:
        statement = statement.where(SyncRun.status == selected_status)
    if before is not None:
        statement = statement.where(SyncRun.id < before)
    date_error = pair_filter_error
    for value, is_end in ((since, False), (until, True)):
        if value:
            try:
                date = datetime.fromisoformat(value)
                if is_end and len(value) == 10:
                    date += timedelta(days=1)
                statement = statement.where(
                    SyncRun.started_at < date if is_end else SyncRun.started_at >= date
                )
            except ValueError:
                date_error = "Choose a valid date for the Activity filter."
    records = list(session.scalars(statement.order_by(SyncRun.id.desc()).limit(501)))
    activity = []
    last_examined = None
    examined = 0
    for run in records[:500]:
        item = activity_item(session, run)
        last_examined = run.id
        examined += 1
        if not include_no_changes and item["is_no_change"]:
            continue
        searchable = " ".join((item["pair_name"], run.summary_json or "", run.plan_json or ""))
        if q and q[:200].casefold() not in searchable.casefold():
            continue
        activity.append(item)
        if len(activity) == 25:
            break
    next_url = None
    if last_examined and examined < len(records):
        next_filters = {
            key: value for key, value in filters.items() if value not in (None, "", False)
        }
        next_filters["before"] = last_examined
        next_url = f"/runs?{urlencode(next_filters)}"
    return templates.TemplateResponse(
        request=request,
        name="runs.html",
        context={
            "activity": activity,
            "filters": filters,
            "next_url": next_url,
            "filter_error": date_error,
            "pair_options": [
                {"id": pair.id, "name": pair_name(session, pair)}
                for pair in SyncPairRepository(session).all()
            ],
        },
    )


@router.get("/runs/{run_id}", response_class=HTMLResponse, include_in_schema=False)
def run_details(
    request: Request, run_id: int, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse:
    run = session.get(SyncRun, run_id)
    if run is None:
        raise HTTPException(404, "Sync run not found")
    return templates.TemplateResponse(
        request=request,
        name="runs.html",
        context={
            "activity": [activity_item(session, run)],
            "run_detail": True,
            "back_url": f"/runs?pair_id={run.pair_id}" if run.pair_id else "/runs",
            "filters": {},
            "pair_options": [],
            "next_url": None,
        },
    )


@router.get("/pairs", response_class=HTMLResponse, include_in_schema=False)
def pairs(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    connected: str | None = None,
    connection_error: str | None = None,
    playlist_created: str | None = None,
    source_selection: str | None = None,
    target_selection: str | None = None,
    initial_sync_policy: str | None = None,
    sync_mode: str | None = None,
    result_run: int | None = None,
    operation_error: str | None = None,
) -> HTMLResponse:
    app_settings = load_app_settings(session)
    saved_accounts = list(
        session.scalars(
            select(ProviderAccount)
            .where(ProviderAccount.provider_name.in_(SUPPORTED_PROVIDERS))
            .order_by(ProviderAccount.id)
        )
    )
    accounts: list[ProviderAccount] = []
    provider_errors: dict[int, str] = {}
    cipher = CredentialCipher(app_settings.credential_encryption_key or "")
    account_repo = ProviderAccountRepository(session, cipher)
    for account in saved_accounts:
        try:
            credentials = account_repo.load_credentials(account)
        except CredentialEncryptionError:
            provider_errors[account.id] = (
                "Saved authorization could not be read; reconnect the account"
            )
            continue
        if not credentials.get("access_token"):
            provider_errors[account.id] = "Authorization did not complete; reconnect the account"
            continue
        accounts.append(account)
    provider_status = {
        "spotify": {
            "configured": all(
                (
                    app_settings.session_secret,
                    app_settings.credential_encryption_key,
                    app_settings.spotify_client_id,
                    app_settings.spotify_client_secret,
                )
            ),
            "connected": any(account.provider_name == "spotify" for account in accounts),
        },
        "youtube_music": {
            "configured": all(
                (
                    app_settings.session_secret,
                    app_settings.credential_encryption_key,
                    app_settings.ytmusic_client_id,
                    app_settings.ytmusic_client_secret,
                )
            ),
            "connected": any(account.provider_name == "youtube_music" for account in accounts),
        },
    }
    for name, state in provider_status.items():
        saved_account = next(
            (account for account in saved_accounts if account.provider_name == name), None
        )
        state.update(
            {
                "requires_reconnect": bool(saved_account and saved_account.id in provider_errors),
                "health_state": "disconnected",
                "account_name": saved_account.display_name if saved_account else None,
                "verified_at": saved_account.verified_at if saved_account else None,
                "health_label": provider_errors.get(saved_account.id, "Not connected")
                if saved_account
                else "Not connected",
            }
        )
    connection_message = {
        "spotify": "Spotify is connected. Choose playlists below.",
        "youtube_music": "YouTube Music is connected. Choose playlists below.",
    }.get(connected)
    if connection_error:
        connection_message = {
            "spotify_configuration": "Add the Spotify client ID and secret in Settings "
            "before connecting.",
            "spotify_account_change": "A different Spotify account is already connected. "
            "Disconnect it before changing accounts.",
            "youtube_music_identity": "Google authorized OPS, but its YouTube channel could not "
            "be read. Check that YouTube Data API v3 is enabled and this account has a channel.",
            "youtube_music_account_change": "A different YouTube account is already connected. "
            "Disconnect it before changing accounts.",
        }.get(connection_error, "The connection was cancelled or rejected. Try again when ready.")
    if playlist_created:
        connection_message = "Playlist created. Choose both playlists, then create the pair."
    playlist_options = []
    for account in accounts:
        try:
            provider = ObservedProvider(
                provider_for_account(session, app_settings, account), session, account.id
            )
            playlists = provider.list_playlists()
            session.commit()
        except (ProviderError, ValueError) as exc:
            playlists = ()
            session.rollback()
            exc.account_id = account.id
            exc.provider = account.provider_name
            info = record_failure(session, exc)
            session.commit()
            provider_errors[account.id] = info["error"]
        playlist_options.append({"account": account, "playlists": playlists})
    for account in accounts:
        active = list(
            session.scalars(
                select(ProviderIncident)
                .where(
                    ProviderIncident.account_id == account.id,
                    ProviderIncident.resolved_at.is_(None),
                )
                .order_by(ProviderIncident.occurred_at.desc())
            )
        )
        auth_problem = any(i.category == "authentication" for i in active)
        provider_status[account.provider_name].update(
            {
                "health_state": "attention"
                if active
                else "healthy"
                if account.verified_at
                else "unverified",
                "requires_reconnect": auth_problem,
                "account_name": account.display_name or provider_label(account.provider_name),
                "verified_at": account.verified_at,
            }
        )
        provider_status[account.provider_name]["health_label"] = (
            "requires reconnection"
            if auth_problem
            else "connected; sync access needs attention"
            if active
            else "connected and verified"
            if account.verified_at
            else "connected; not yet verified"
        )
    account_by_id = {account.id: account for account in saved_accounts}
    playlist_names = {
        (group["account"].id, playlist.provider_playlist_id): playlist.name
        for group in playlist_options
        for playlist in group["playlists"]
    }
    scheduler = getattr(request.app.state, "scheduler", None)
    scheduler_state = (
        scheduler.snapshot() if scheduler else {"state": "not started", "next_tick": None}
    )
    configured_pairs = []
    for pair in SyncPairRepository(session).all():
        source_account = account_by_id.get(pair.source_account_id)
        target_account = account_by_id.get(pair.target_account_id)
        if source_account is None or target_account is None:
            continue
        latest = SyncRunRepository(session).latest_for_pair(pair.id)
        baseline = SyncBaselineRepository(session).latest_for_pair(pair.id)
        try:
            state = decode_baseline(baseline.snapshot_json) if baseline else None
        except (TypeError, ValueError, KeyError):
            state = None
        last_success = session.scalar(
            select(SyncRun)
            .where(
                SyncRun.pair_id == pair.id,
                SyncRun.status.in_(("applied", "applied_with_skips", "baseline_saved")),
            )
            .order_by(SyncRun.id.desc())
            .limit(1)
        )
        pair_status = "Ready" if pair.enabled else "Paused"
        pair_detail = ""
        if pair.enabled:
            health = pair_health(session, pair, latest)
            if health:
                pair_status, pair_detail = health
            elif latest and latest.status in {
                "failed",
                "partially_applied",
                "review_failed",
                "conflict",
            }:
                pair_status = "Review needed"
                pair_detail = "Open Activity or create a new review for details."
            elif latest and latest.status in {"preparing", "applying"}:
                pair_status = "Working"
        automatic = automation_binding(pair) in app_settings.automatic_sync_bindings
        if automatic and pair.enabled and not pair_health(session, pair, latest):
            if pair.automatic_outcome and pair.automatic_outcome.startswith("manual"):
                pair_status = "Review needed"
                pair_detail = pair.automatic_outcome.replace("manual", "Manual", 1)
        schedule_detail = (
            "Scheduled checks off"
            if not app_settings.scheduler_enabled
            else "Automatic sync enabled"
            if automatic
            else "Scheduled reviews only"
        )
        configured_pairs.append(
            {
                "id": pair.id,
                "enabled": pair.enabled,
                "source_name": playlist_names.get(
                    (source_account.id, pair.source_playlist_id),
                    state.source.name if state else pair.source_playlist_id,
                ),
                "source_provider": source_account.provider_name,
                "target_name": playlist_names.get(
                    (target_account.id, pair.target_playlist_id),
                    state.target.name if state else pair.target_playlist_id,
                ),
                "target_provider": target_account.provider_name,
                "sync_mode": pair.sync_mode,
                "status": pair_status,
                "status_detail": pair_detail,
                "schedule_detail": schedule_detail,
                "automatic_outcome": pair.automatic_outcome,
                "automatic_attempted_at": pair.automatic_attempted_at,
                "automatic_succeeded_at": pair.automatic_succeeded_at,
                "automatic_checked_at": pair.automatic_checked_at,
                "source_count": len(state.source.tracks) if state else None,
                "target_count": len(state.target.tracks) if state else None,
                "count_observed_at": baseline.synchronized_at if baseline else None,
                "last_success_at": last_success.completed_at
                if last_success
                else pair.automatic_succeeded_at,
                "last_run_url": f"/runs/{latest.id}" if latest else None,
                "next_check_at": scheduler_state.get("next_tick"),
                "next_retry_at": pair.automatic_next_at,
                "interval_minutes": app_settings.sync_interval_minutes,
                "automatic": automatic,
                "unmatched_count": sum(
                    not item["ignored"]
                    for item in SyncCoordinator(
                        session, app_settings, create_provider
                    ).pending_skipped_items(pair)
                ),
            }
        )
    result = session.get(SyncRun, result_run) if result_run else None
    return templates.TemplateResponse(
        request=request,
        name="pairs.html",
        context={
            "accounts": accounts,
            "scheduler_state": scheduler_state,
            "pairs": configured_pairs,
            "playlist_options": playlist_options,
            "provider_status": provider_status,
            "connection_message": connection_message,
            "provider_errors": provider_errors,
            "selected_source": source_selection or "",
            "selected_target": target_selection or "",
            "selected_policy": initial_sync_policy or InitialSyncPolicy.MERGE.value,
            "selected_sync_mode": sync_mode or SyncMode.TWO_WAY.value,
            "result": activity_item(session, result)
            if result and result.status in {"applied", "applied_with_skips"}
            else None,
            "operation_error": "Another operation is running. Wait for it to finish and try again."
            if operation_error == "busy"
            else "These playlists are already paired. Open the existing pairing instead."
            if operation_error == "pair_exists"
            else None,
            "connection_error": bool(connection_error),
        },
    )


def _existing_playlist_selection(selection: str) -> tuple[int, str]:
    try:
        account_raw, playlist_id = selection.split("|", 1)
        return int(account_raw), playlist_id
    except (ValueError, TypeError) as exc:
        raise HTTPException(status_code=400, detail="invalid playlist selection") from exc


def _new_playlist_account(session: Session, selection: str) -> ProviderAccount:
    try:
        account_id = int(selection.removeprefix(NEW_PLAYLIST_PREFIX))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid new playlist selection") from exc
    account = session.get(ProviderAccount, account_id)
    if account is None or account.provider_name not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=404, detail="provider account not found")
    return account


@router.post("/pairs", response_class=HTMLResponse, response_model=None, include_in_schema=False)
def create_pair(
    request: Request,
    source_selection: Annotated[str, Form()],
    target_selection: Annotated[str, Form()],
    session: Annotated[Session, Depends(get_db)],
    initial_sync_policy: Annotated[str, Form()] = InitialSyncPolicy.MERGE.value,
    sync_mode: Annotated[str, Form()] = SyncMode.TWO_WAY.value,
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse | RedirectResponse:
    try:
        policy = InitialSyncPolicy(initial_sync_policy)
        mode = SyncMode(sync_mode)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail="invalid initial synchronization policy"
        ) from exc
    new_selections = [
        ("source", source_selection, target_selection),
        ("target", target_selection, source_selection),
    ]
    requested_new = [entry for entry in new_selections if entry[1].startswith(NEW_PLAYLIST_PREFIX)]
    if requested_new:
        if len(requested_new) != 1:
            raise HTTPException(status_code=400, detail="create one new playlist at a time")
        side, selection, other_selection = requested_new[0]
        account = _new_playlist_account(session, selection)
        other_account_id, other_playlist_id = _existing_playlist_selection(other_selection)
        other_account = session.get(ProviderAccount, other_account_id)
        if account.id == other_account_id:
            raise HTTPException(
                status_code=400,
                detail="choose different services for the two sides of a pair",
            )
        if other_account is None or other_account.provider_name == account.provider_name:
            raise HTTPException(400, "Choose a playlist on the other service.")
        suggested_name = ""
        try:
            suggested_name = (
                provider_for_account(session, load_app_settings(session), other_account)
                .get_playlist(other_playlist_id)
                .name
            )
        except (ProviderError, ValueError):
            # Naming is optional; do not block creation on an unavailable preview.
            pass
        cancel_url = "/pairs?" + urlencode(
            {
                "source_selection": source_selection,
                "target_selection": target_selection,
                "initial_sync_policy": policy.value,
                "sync_mode": mode.value,
            }
        )
        return templates.TemplateResponse(
            request=request,
            name="create_playlist.html",
            context={
                "account": account,
                "side": side,
                "other_selection": other_selection,
                "initial_sync_policy": policy.value,
                "sync_mode": mode.value,
                "suggested_name": suggested_name,
                "cancel_url": cancel_url,
            },
        )

    source_account_id, source_playlist_id = _existing_playlist_selection(source_selection)
    target_account_id, target_playlist_id = _existing_playlist_selection(target_selection)
    if source_account_id == target_account_id:
        raise HTTPException(status_code=400, detail="source and target accounts must differ")
    source_account = session.get(ProviderAccount, source_account_id)
    target_account = session.get(ProviderAccount, target_account_id)
    if (
        source_account is None
        or target_account is None
        or source_account.provider_name not in SUPPORTED_PROVIDERS
        or target_account.provider_name not in SUPPORTED_PROVIDERS
    ):
        raise HTTPException(status_code=404, detail="provider account not found")
    if source_account.provider_name == target_account.provider_name:
        raise HTTPException(400, "Choose different services for the two playlists.")
    existing = session.scalar(
        select(SyncPair).where(
            or_(
                and_(
                    SyncPair.source_account_id == source_account_id,
                    SyncPair.target_account_id == target_account_id,
                    SyncPair.source_playlist_id == source_playlist_id,
                    SyncPair.target_playlist_id == target_playlist_id,
                ),
                and_(
                    SyncPair.source_account_id == target_account_id,
                    SyncPair.target_account_id == source_account_id,
                    SyncPair.source_playlist_id == target_playlist_id,
                    SyncPair.target_playlist_id == source_playlist_id,
                ),
            )
        )
    )
    if existing:
        return RedirectResponse(
            f"/pairs?operation_error=pair_exists#pair-{existing.id}", status_code=303
        )
    session.add(
        SyncPair(
            source_account_id=source_account_id,
            target_account_id=target_account_id,
            source_playlist_id=source_playlist_id,
            target_playlist_id=target_playlist_id,
            sync_mode=mode.value,
            initial_sync_policy=policy.value,
        )
    )
    session.commit()
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


@router.post(
    "/playlists", response_class=HTMLResponse, response_model=None, include_in_schema=False
)
def create_playlist(
    request: Request,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    account_id: Annotated[int, Form()],
    side: Annotated[str, Form()],
    other_selection: Annotated[str, Form()],
    initial_sync_policy: Annotated[str, Form()],
    name: Annotated[str, Form()] = "",
    description: Annotated[str, Form()] = "",
    sync_mode: Annotated[str, Form()] = SyncMode.TWO_WAY.value,
    _: Annotated[None, Depends(require_csrf)] = None,
) -> Response:
    """Create a private playlist on a connected provider, then return to pairing."""

    if side not in {"source", "target"}:
        raise HTTPException(status_code=400, detail="invalid playlist side")
    account = session.get(ProviderAccount, account_id)
    if account is None or account.provider_name not in SUPPORTED_PROVIDERS:
        raise HTTPException(status_code=404, detail="provider account not found")

    def form_error(message: str, code: int = 400) -> HTMLResponse:
        selections = {
            "source_selection": f"new:{account.id}" if side == "source" else other_selection,
            "target_selection": f"new:{account.id}" if side == "target" else other_selection,
            "initial_sync_policy": initial_sync_policy,
            "sync_mode": sync_mode,
        }
        return templates.TemplateResponse(
            request=request,
            name="create_playlist.html",
            context={
                "account": account,
                "side": side,
                "other_selection": other_selection,
                "initial_sync_policy": initial_sync_policy,
                "sync_mode": sync_mode,
                "suggested_name": name,
                "description": description,
                "error": message,
                "cancel_url": f"/pairs?{urlencode(selections)}",
            },
            status_code=code,
        )

    try:
        policy = InitialSyncPolicy(initial_sync_policy)
        mode = SyncMode(sync_mode)
    except ValueError:
        return form_error("Choose a valid synchronization direction and first-sync policy.")
    playlist_name = name.strip()
    if not 1 <= len(playlist_name) <= 100:
        return form_error("Use a playlist name between 1 and 100 characters.")
    other_account_id, _ = _existing_playlist_selection(other_selection)
    if account.id == other_account_id:
        return form_error("Choose a playlist on the other service.")
    try:
        playlist = provider_for_account(session, app_settings, account).create_playlist(
            playlist_name, description.strip() or None
        )
    except (ProviderError, ValueError) as exc:
        return form_error(str(exc), 503)
    created_selection = f"{account.id}|{playlist.provider_playlist_id}"
    selections = (
        {"source_selection": created_selection, "target_selection": other_selection}
        if side == "source"
        else {"source_selection": other_selection, "target_selection": created_selection}
    )
    selections.update(
        {
            "initial_sync_policy": policy.value,
            "sync_mode": mode.value,
            "playlist_created": "1",
        }
    )
    return RedirectResponse(
        f"/pairs?{urlencode(selections)}", status_code=status.HTTP_303_SEE_OTHER
    )


def matched_track_rows(groups: list[dict[str, Any]]) -> list[list[Any]]:
    """Align saved identities, retaining unmatched and duplicate occurrences."""
    from collections import defaultdict, deque

    if not groups:
        return []
    right = defaultdict(deque)
    for index, track in enumerate(groups[1]["tracks"] if len(groups) > 1 else ()):
        right[track.key].append((index, track))
    used = set()
    rows = []
    for track in groups[0]["tracks"]:
        match = right[track.key].popleft() if right[track.key] else None
        if match:
            used.add(match[0])
        rows.append([track, match[1] if match else None])
    if len(groups) > 1:
        rows.extend(
            [None, track] for index, track in enumerate(groups[1]["tracks"]) if index not in used
        )
    return rows


@router.get("/pairs/{pair_id}/matches", response_class=HTMLResponse, include_in_schema=False)
def saved_matches(
    request: Request, pair_id: int, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    baseline = SyncBaselineRepository(session).latest_for_pair(pair.id)
    groups = []
    track_metadata = {}
    duplicate_groups = []
    if baseline:
        state = decode_baseline(baseline.snapshot_json)
        for side, playlist, account_id in (
            ("source", state.source, pair.source_account_id),
            ("target", state.target, pair.target_account_id),
        ):
            account = session.get(ProviderAccount, account_id)
            mappings = {
                mapping.provider_track_id: mapping
                for mapping in session.scalars(
                    select(ProviderTrackMapping).where(
                        ProviderTrackMapping.pair_id == pair.id,
                        ProviderTrackMapping.account_id == account_id,
                    )
                )
            }
            other_account_id = (
                pair.target_account_id if side == "source" else pair.source_account_id
            )
            other_account = session.get(ProviderAccount, other_account_id)
            for track in playlist.tracks:
                mapping = mappings.get(track.source_provider_track_id)
                metadata = {
                    "provider_url": safe_track_url(
                        account.provider_name, track.source_provider_track_id
                    ),
                    "provenance": mapping.provenance.replace("_", " ")
                    if mapping
                    else "baseline recording",
                    "origin": provider_label(other_account.provider_name)
                    if mapping and mapping.source_provider_track_id and other_account
                    else "Origin not recorded",
                    "provider_track_id": track.source_provider_track_id,
                    "album": track.album,
                    "duration_ms": track.duration_ms,
                    "explicit": track.explicit,
                    "occurrence_id": track.occurrence_id,
                    "position": track.position,
                }
                track_metadata[f"{side}|{track.source_provider_track_id}"] = metadata
            for key, occurrences in playlist.grouped_by_key().items():
                if len(occurrences) > 1:
                    duplicate_groups.append(
                        {
                            "provider": provider_label(account.provider_name),
                            "key": key,
                            "tracks": occurrences,
                            "count": len(occurrences),
                            "message": "Repeated occurrences may be intentional; "
                            "inspect before changing.",
                        }
                    )
            groups.append(
                {
                    "side": side,
                    "name": playlist.name,
                    "provider": "Spotify"
                    if account.provider_name == "spotify"
                    else "YouTube Music",
                    "editable": not (side == "source" and pair.sync_mode == "source_to_target"),
                    "tracks": playlist.tracks,
                }
            )
    groups.sort(key=lambda group: group["provider"] != "Spotify")
    return templates.TemplateResponse(
        request=request,
        name="matches.html",
        context={
            "pair": pair,
            "pair_name": pair_name(session, pair),
            "groups": groups,
            "rows": matched_track_rows(groups),
            "track_metadata": track_metadata,
            "duplicate_groups": duplicate_groups,
        },
    )


@router.get("/pairs/{pair_id}/unmatched", response_class=HTMLResponse, include_in_schema=False)
def unmatched_queue(
    request: Request, pair_id: int, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    items = SyncCoordinator(
        session, load_app_settings(session), create_provider
    ).pending_skipped_items(pair)
    return templates.TemplateResponse(
        request=request,
        name="unmatched.html",
        context={
            "pair": pair,
            "pair_name": pair_name(session, pair),
            "items": items,
        },
    )


@router.post("/pairs/{pair_id}/unmatched/retry", response_model=None, include_in_schema=False)
def retry_unmatched_track(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    run_id: Annotated[int, Form()],
    action_index: Annotated[int, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> Response:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    try:
        review = SyncCoordinator(session, app_settings, create_provider).prepare_skipped_retry(
            pair, run_id, action_index
        )
    except (ValueError, ProviderError, PairOperationBusy, ReviewNotApplicable) as exc:
        response = unmatched_queue(request, pair_id, session)
        response.context["error"] = str(exc)
        return templates.TemplateResponse(
            request=request, name="unmatched.html", context=response.context, status_code=409
        )
    request.session[f"sync_review_token:{review.review_id}"] = review.approval_token
    return RedirectResponse(f"/sync/plan/{pair.id}?review_id={review.review_id}", status_code=303)


@router.post("/pairs/{pair_id}/unmatched/ignore", include_in_schema=False)
def ignore_unmatched_track(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    run_id: Annotated[int, Form()],
    action_index: Annotated[int, Form()],
    ignored: Annotated[str | None, Form()] = None,
    _: Annotated[None, Depends(require_csrf)] = None,
) -> Response:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    try:
        SyncCoordinator(session, load_app_settings(session), create_provider).set_skipped_ignored(
            pair, run_id, action_index, ignored=ignored is not None
        )
    except (ValueError, PairOperationBusy, ReviewNotApplicable) as exc:
        response = unmatched_queue(request, pair_id, session)
        response.context["error"] = str(exc)
        return templates.TemplateResponse(
            request=request, name="unmatched.html", context=response.context, status_code=409
        )
    return RedirectResponse(f"/pairs/{pair.id}/unmatched", status_code=303)


@router.post(
    "/pairs/{pair_id}/matches",
    response_class=HTMLResponse,
    response_model=None,
    include_in_schema=False,
)
def change_saved_match(
    request: Request,
    pair_id: int,
    side: Annotated[str, Form()],
    track_id: Annotated[str, Form()],
    session: Annotated[Session, Depends(get_db)],
    app_settings: Annotated[Settings, Depends(settings)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse | RedirectResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Pair not found")
    try:
        review = SyncCoordinator(session, app_settings, create_provider).prepare_replacement(
            pair, Side(side), track_id
        )
    except (ValueError, ProviderError, PlanExecutionError, PairOperationBusy) as exc:
        response = saved_matches(request, pair_id, session)
        # Keep the pair's table and context when an expected correction fails.
        response.context["error"] = str(exc)
        return templates.TemplateResponse(
            request=request, name="matches.html", context=response.context, status_code=400
        )
    request.session[f"sync_review_token:{review.review_id}"] = review.approval_token
    return RedirectResponse(f"/sync/plan/{pair.id}?review_id={review.review_id}", status_code=303)


@router.post("/pairs/{pair_id}/toggle", response_class=RedirectResponse, include_in_schema=False)
def toggle_pair(
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    pair.enabled = not pair.enabled
    session.commit()
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/pairs/{pair_id}/mode", response_class=RedirectResponse, include_in_schema=False)
def set_pair_sync_mode(
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    sync_mode: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    """Change propagation direction without changing either playlist."""

    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    try:
        mode = SyncMode(sync_mode).value
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="invalid sync direction") from exc
    try:
        lease = acquire_pair_lease(session, pair.id)
    except PairOperationBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    try:
        if pair.sync_mode != mode:
            pair.sync_mode = mode
            session.execute(
                update(SyncRun)
                .where(
                    SyncRun.pair_id == pair.id,
                    SyncRun.status.in_(("planned", "conflict", "baseline_upgrade")),
                )
                .values(status="stale", approval_token_hash=None)
            )
            session.commit()
    finally:
        lease.release()
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


def _confirmation(
    request: Request,
    *,
    action: str,
    title: str,
    message: str,
    details: list[str],
    button_label: str,
) -> HTMLResponse:
    token = secrets.token_urlsafe(24)
    request.session[f"confirmation:{action}"] = token
    return templates.TemplateResponse(
        request=request,
        name="confirmation.html",
        context={
            "confirmation": {
                "title": title,
                "message": message,
                "details": details,
                "action": action,
                "cancel_url": "/pairs",
                "button_label": button_label,
                "token": token,
            }
        },
    )


def _confirmed(request: Request, action: str, confirmed: str | None, token: str) -> bool:
    expected = request.session.get(f"confirmation:{action}")
    return bool(confirmed == "on" and expected and secrets.compare_digest(str(expected), token))


@router.get("/pairs/{pair_id}/delete", response_class=HTMLResponse, include_in_schema=False)
def confirm_pair_deletion(
    request: Request, pair_id: int, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(404, "Sync pair not found")
    return _confirmation(
        request,
        action=f"/pairs/{pair.id}/delete",
        title="Delete pairing?",
        message=f"Delete {pair_name(session, pair)} and its OPS history?",
        details=[
            "Both playlists remain on Spotify and YouTube Music; no songs are removed.",
            "OPS will remove this pairing's reviews, history, "
            "saved baseline and recording mappings.",
            "Automatic synchronization for this pairing will stop.",
        ],
        button_label="Delete pairing and OPS history",
    )


@router.post("/pairs/{pair_id}/delete", response_class=RedirectResponse, include_in_schema=False)
def delete_pair(
    request: Request,
    pair_id: int,
    session: Annotated[Session, Depends(get_db)],
    confirmed: Annotated[str | None, Form()] = None,
    # Empty means no confirmation was submitted, not an embedded secret.
    confirmation_token: Annotated[str, Form()] = "",  # nosec B107
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    action = f"/pairs/{pair_id}/delete"
    if not _confirmed(request, action, confirmed, confirmation_token):
        return RedirectResponse(action, status_code=303)
    leases = []
    try:
        leases.append(acquire_pair_lease(session, pair.id, kind="automatic"))
        leases.append(acquire_pair_lease(session, pair.id))
    except PairOperationBusy:
        for lease in leases:
            lease.release()
        return RedirectResponse("/pairs?operation_error=busy", status_code=303)
    try:
        baseline_ids = select(SyncBaseline.id).where(SyncBaseline.pair_id == pair.id)
        run_ids = select(SyncRun.id).where(
            (SyncRun.pair_id == pair.id) | (SyncRun.baseline_id.in_(baseline_ids))
        )
        session.execute(delete(SyncAction).where(SyncAction.run_id.in_(run_ids)))
        session.execute(delete(SyncRun).where(SyncRun.id.in_(run_ids)))
        session.execute(delete(SyncBaseline).where(SyncBaseline.pair_id == pair.id))
        session.execute(delete(ProviderTrackMapping).where(ProviderTrackMapping.pair_id == pair.id))
        session.execute(delete(ProviderIncident).where(ProviderIncident.pair_id == pair.id))
        session.delete(pair)
        session.commit()
        request.session.pop(f"confirmation:{action}", None)
    finally:
        for lease in leases:
            lease.release()
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


@router.get(
    "/accounts/{provider_name}/disconnect", response_class=HTMLResponse, include_in_schema=False
)
def confirm_provider_disconnection(
    request: Request, provider_name: str, session: Annotated[Session, Depends(get_db)]
) -> HTMLResponse:
    accounts = list(
        session.scalars(
            select(ProviderAccount).where(ProviderAccount.provider_name == provider_name)
        )
    )
    if provider_name not in SUPPORTED_PROVIDERS or not accounts:
        raise HTTPException(404, "Provider account not found")
    ids = [account.id for account in accounts]
    affected = list(
        session.scalars(
            select(SyncPair).where(
                (SyncPair.source_account_id.in_(ids)) | (SyncPair.target_account_id.in_(ids))
            )
        )
    )
    return _confirmation(
        request,
        action=f"/accounts/{provider_name}/disconnect",
        title=f"Disconnect {provider_label(provider_name)}?",
        message="Remove this service's saved authorization from OPS?",
        details=[
            f"{len(affected)} pairing(s) will be paused; recording mappings and history remain.",
            "No songs or provider playlists are deleted.",
            "Reconnect the same account, review its pairings and resume when ready.",
        ],
        button_label=f"Disconnect {provider_label(provider_name)}",
    )


@router.post(
    "/accounts/{provider_name}/disconnect",
    response_class=RedirectResponse,
    include_in_schema=False,
)
def disconnect_provider(
    request: Request,
    provider_name: str,
    session: Annotated[Session, Depends(get_db)],
    confirmed: Annotated[str | None, Form()] = None,
    # Empty means no confirmation was submitted, not an embedded secret.
    confirmation_token: Annotated[str, Form()] = "",  # nosec B107
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    accounts = list(
        session.scalars(
            select(ProviderAccount).where(ProviderAccount.provider_name == provider_name)
        )
    )
    if not accounts:
        raise HTTPException(status_code=404, detail="provider account not found")
    action = f"/accounts/{provider_name}/disconnect"
    if not _confirmed(request, action, confirmed, confirmation_token):
        return RedirectResponse(action, status_code=303)
    account_ids = [account.id for account in accounts]
    affected = list(
        session.scalars(
            select(SyncPair)
            .where(
                (SyncPair.source_account_id.in_(account_ids))
                | (SyncPair.target_account_id.in_(account_ids))
            )
            .order_by(SyncPair.id)
        )
    )
    leases = []
    try:
        for pair in affected:
            leases.append(acquire_pair_lease(session, pair.id, kind="automatic"))
            leases.append(acquire_pair_lease(session, pair.id))
    except PairOperationBusy:
        for lease in leases:
            lease.release()
        return RedirectResponse("/pairs?operation_error=busy", status_code=303)
    try:
        for account in accounts:
            # Do not erase authorization during another request's refresh.
            if account.refresh_lock_until and utc(account.refresh_lock_until) > datetime.now(UTC):
                return RedirectResponse("/pairs?operation_error=busy", status_code=303)
        for account in accounts:
            account.credentials_ciphertext = None
            account.credential_key_id = None
        # Search evidence is account-specific listening metadata, not a secret,
        # but should not survive an explicit disconnect.
        session.execute(
            delete(ProviderSearchCache).where(ProviderSearchCache.account_id.in_(account_ids))
        )
        session.execute(
            update(SyncPair)
            .where(
                (SyncPair.source_account_id.in_(account_ids))
                | (SyncPair.target_account_id.in_(account_ids))
            )
            .values(enabled=False)
        )
        session.commit()
        request.session.pop(f"confirmation:{action}", None)
    finally:
        for lease in leases:
            lease.release()
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


# Missing approval is the safe default, not an embedded secret.
def _review_context(  # nosec B107
    pair: SyncPair, review: Any, session: Session, token: str = "", error: str | None = None
) -> dict[str, Any]:
    plan = review.plan if review else None
    review_state = "ready"
    message = None
    if review:
        if review.status in {"applied", "applied_with_skips"}:
            review_state, message, token = (
                "applied",
                "This review has already been applied. View its recorded result in Activity.",
                "",
            )
        elif review.status in {"partially_applied", "interrupted", "interrupted_review"}:
            review_state, message, token = (
                "recovery_required",
                "Some writes may have completed. Inspect Activity and recovery evidence "
                "before retrying; do not replay the old plan.",
                "",
            )
        elif review.status in {"applying", "preparing"}:
            review_state, message, token = (
                "running",
                "This operation is still running. Wait for its recorded outcome.",
                "",
            )
        elif review.status == "stale":
            review_state, message, token = (
                "stale",
                "This review no longer matches the playlists or pair settings. "
                "Create a fresh review.",
                "",
            )
        elif review.approval_expires_at and utc(review.approval_expires_at) <= datetime.now(UTC):
            review_state, message, token = (
                "expired",
                "This review expired. Create a fresh review before applying changes.",
                "",
            )
        elif not token:
            review_state, message = (
                "approval_unavailable",
                "Create a fresh review in this browser to approve changes.",
            )
    source = session.get(ProviderAccount, pair.source_account_id)
    target = session.get(ProviderAccount, pair.target_account_id)
    review_workflow, is_redo = "", False
    if review:
        run = session.get(SyncRun, review.review_id)
        summary = json_object(run.summary_json) if run and run.pair_id == pair.id else {}
        workflow = summary.get("manual_workflow")
        if workflow in {"undo", "duplicate_repair", "retry_skipped", "replacement"}:
            review_workflow = workflow
        undo_of = summary.get("undo_of")
        if review_workflow == "undo" and type(undo_of) is int:
            previous = session.get(SyncRun, undo_of)
            is_redo = bool(
                previous
                and previous.pair_id == pair.id
                and type(json_object(previous.summary_json).get("undo_of")) is int
            )
    destinations = {
        "source": {
            "provider": provider_label(source.provider_name),
            "name": review.source_name if review else pair.source_playlist_id,
        },
        "target": {
            "provider": provider_label(target.provider_name),
            "name": review.target_name if review else pair.target_playlist_id,
        },
    }
    return {
        "pair": pair,
        "plan": plan,
        "review": review,
        "fingerprint": plan_fingerprint(plan) if plan else "",
        "approval_token": token,
        "error": error,
        "review_state": review_state,
        "review_message": message,
        "review_workflow": review_workflow,
        "is_redo": is_redo,
        "destinations": destinations,
        "unresolved_tracks": review.unresolved_actions if review else (),
        "candidate_options": review.candidate_options if review else (),
    }


@router.get("/sync/plan/{pair_id}", response_class=HTMLResponse, include_in_schema=False)
def sync_plan(
    request: Request,
    pair_id: int,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    review_id: int | None = None,
) -> HTMLResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    try:
        review = SyncCoordinator(session, app_settings, create_provider).load_review(
            pair, review_id
        )
    except ReviewNotApplicable as exc:
        return templates.TemplateResponse(
            request=request,
            name="sync_plan.html",
            context=_review_context(pair, None, session, error=str(exc)),
            status_code=404,
        )
    token = request.session.get(f"sync_review_token:{review.review_id}", "") if review else ""
    return templates.TemplateResponse(
        request=request,
        name="sync_plan.html",
        context=_review_context(
            pair,
            review,
            session,
            token,
            None if review else "Create a review to check both playlists.",
        ),
    )


@router.post("/sync/plan/{pair_id}", response_class=RedirectResponse, include_in_schema=False)
def create_sync_review(
    request: Request,
    pair_id: int,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> Response:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    try:
        review = SyncCoordinator(session, app_settings, create_provider).prepare_review(pair)
    except (
        ValueError,
        CredentialEncryptionError,
        ProviderError,
        PairOperationBusy,
        PartialSyncRecoveryRequired,
        TrackMappingConflict,
    ) as exc:
        return templates.TemplateResponse(
            request=request,
            name="sync_plan.html",
            context={"pair": pair, "plan": None, "review": None, "error": str(exc)},
            status_code=409
            if isinstance(exc, (TrackMappingConflict, PartialSyncRecoveryRequired))
            else 503,
        )
    for key in tuple(request.session):
        if str(key).startswith("sync_review_token:"):
            request.session.pop(key, None)
    request.session[f"sync_review_token:{review.review_id}"] = review.approval_token
    return RedirectResponse(
        f"/sync/plan/{pair_id}?review_id={review.review_id}",
        status_code=status.HTTP_303_SEE_OTHER,
    )


@router.post("/sync/plan/{pair_id}/candidate", include_in_schema=False)
def select_sync_candidate(
    request: Request,
    pair_id: int,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    review_id: Annotated[int, Form()],
    action_index: Annotated[int, Form()],
    candidate_id: Annotated[str, Form()],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    """Save an explicit close-match choice without performing a provider write."""

    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    if not request.session.get(f"sync_review_token:{review_id}"):
        return RedirectResponse(f"/sync/plan/{pair_id}?review_id={review_id}", status_code=303)
    try:
        SyncCoordinator(session, app_settings, create_provider).select_candidate(
            pair, review_id, action_index, candidate_id
        )
    except (ReviewExpired, ReviewNotApplicable, PairOperationBusy) as exc:
        review = SyncCoordinator(session, app_settings, create_provider).load_review(
            pair, review_id
        )
        return templates.TemplateResponse(
            request=request,
            name="sync_plan.html",
            context=_review_context(pair, review, session, error=str(exc)),
            status_code=409,
        )
    return RedirectResponse(
        f"/sync/plan/{pair_id}?review_id={review_id}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.post("/sync/baseline/{pair_id}", response_class=RedirectResponse, include_in_schema=False)
def establish_sync_baseline(
    pair_id: int,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    _: Annotated[None, Depends(require_csrf)] = None,
) -> RedirectResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    try:
        SyncCoordinator(session, app_settings, create_provider).accept_current_state(pair)
    except (ValueError, CredentialEncryptionError, ProviderError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return RedirectResponse("/pairs", status_code=status.HTTP_303_SEE_OTHER)


@router.post("/sync/apply/{pair_id}", response_class=HTMLResponse, include_in_schema=False)
def apply_sync_plan(
    request: Request,
    pair_id: int,
    app_settings: Annotated[Settings, Depends(settings)],
    session: Annotated[Session, Depends(get_db)],
    fingerprint: Annotated[str, Form()] = "",
    review_id: Annotated[int | None, Form()] = None,
    approval_token: Annotated[str, Form()] = "",  # nosec B107
    skip_unresolved: Annotated[str | None, Form()] = None,
    _: Annotated[None, Depends(require_csrf)] = None,
) -> HTMLResponse:
    pair = SyncPairRepository(session).get(pair_id)
    if pair is None:
        raise HTTPException(status_code=404, detail="sync pair not found")
    review = None
    plan = None
    error = None
    try:
        coordinator = SyncCoordinator(session, app_settings, create_provider)
        if review_id is None:
            raise ReviewNotApplicable("create a fresh review before applying changes")
        review = coordinator.load_review(pair, review_id)
        if review is None:
            raise ReviewNotApplicable("the selected review is no longer available")
        plan = review.plan
        coordinator.apply(
            pair,
            plan,
            Approval(
                plan_fingerprint=fingerprint,
                confirmation="",
                review_id=review_id,
                token=approval_token,
            ),
            skip_unresolved=skip_unresolved is not None,
        )
    except (
        ValueError,
        CredentialEncryptionError,
        DestructiveActionApprovalError,
        ReviewExpired,
        ReviewNotApplicable,
        PairOperationBusy,
        AmbiguousSpotifyRemoval,
        TrackMappingConflict,
        PlanExecutionError,
        ProviderError,
    ) as exc:
        error = str(exc)
    if review_id is not None:
        request.session.pop(f"sync_review_token:{review_id}", None)
    if error is None:
        return RedirectResponse(
            f"/pairs?result_run={review_id}", status_code=status.HTTP_303_SEE_OTHER
        )
    return templates.TemplateResponse(
        request=request,
        name="sync_plan.html",
        context=_review_context(pair, review, session, error=error),
    )
