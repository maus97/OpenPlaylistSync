# Open Playlist Sync (OPS)

Open Playlist Sync is an open-source, privacy-first, self-hosted service for
bidirectional playlist synchronization. The initial provider targets are
Spotify and YouTube Music.

This repository contains a runnable, operator-assisted application. Provider
credentials and sync settings can be entered from the local web UI; playlist
pairs can be selected in the browser. Writes require a fresh manual review or
separately authorized automatic synchronization, with server-side safety checks.

## Design commitments

- Provider-neutral synchronization engine with Spotify and YouTube Music behind
  a common interface.
- SQLite persistence through SQLAlchemy and Alembic.
- Docker-first deployment with persistent volume support.
- No telemetry and no hardcoded credentials.
- Credentials encrypted at rest before they are persisted.
- First-run local administrator password, signed sessions, and brute-force lockout.
- Non-destructive initial synchronization.
- Three-way reconciliation against the previous successful baseline.
- Explicit safety checks before destructive actions.
- Mockable provider APIs and synthetic synchronization tests.
- Operator-assisted OAuth boundaries for Spotify and YouTube Music.
- Server-rendered dashboard and synchronization-run history.

Read the [implementation architecture](docs/architecture.md) for the module
boundaries, data model direction, reconciliation model, deployment approach,
and decisions that remain open. The
[technical completion guide](docs/technical-completion-guide.md) provides the
ordered roadmap, release gates, and definition of done for taking the current
milestone to dependable real-world synchronization.

For browser setup instructions, open **Settings** in OPS and select a provider
title for its detailed guide. For server and Docker deployment instructions,
read the [deployment guide](docs/deployment.md).

## Local development

The target runtime is Python 3.12. The commands below use `uv` to create and
manage the project environment:

```powershell
uv sync --extra dev
uv run uvicorn ops.main:app --reload
```

The application exposes a health endpoint:

```text
http://127.0.0.1:8000/healthz
```

Run the quality checks with:

```powershell
uv run ruff format --check .
uv run ruff check .
uv run pytest
```

## Database

Copy `.env.example` to `.env` for local configuration. The default database is
`data/ops.db`, which is ignored by Git. Apply the initial schema with:

```powershell
uv run alembic upgrade head
```

The migration establishes the persistence boundary, encrypted credential
storage, and encrypted GUI configuration storage. Provider authentication is
started from `/settings` and `/pairs`. Initial synchronization requires review;
later checks can apply verified changes if automatic additions/removals have
been explicitly authorized for the pair.

## Docker

Build and run the service with:

```powershell
docker compose up --build
```

The Compose file stores SQLite data in the named `ops-data` volume and exposes
port `8000`. The container runs as a non-root user.

For a normal server, change the public hostname and redirect address in the
provider dashboards before connecting accounts. See the deployment guide for
the reverse-proxy, HTTPS, backup, and update steps.

## Repository status

Implemented:

- FastAPI application factory and `/healthz`.
- SQLAlchemy base, initial persistence models, and Alembic configuration.
- Provider-neutral contracts plus Spotify and YouTube Music adapter seams.
- Pure three-way reconciliation plans with conflict and destructive-action
  safety checks.
- Fernet credential encryption boundary and SQLAlchemy repositories.
- Provider adapters with guarded writes and operator-assisted authentication flows.
- APScheduler lifecycle boundary and a server-rendered operator dashboard with
  playlist-pair configuration, plan review, and explicit approval flows.
- First-sync choices for merge, source-led, target-led, or accept-as-is setup;
  all initial convergence actions are additions only.
- Occurrence-aware snapshots, provider paging, confidence-gated destination
  searches, access-token refresh, and exact YouTube Music `setVideoId` removals.
- Durable plan/action journal, CSRF-protected browser forms, and pair
  pause/delete/disconnect controls.
- A simple browser UI for provider setup, account connections, playlist creation,
  pairing, plan review, and run history.
- Python packaging, pytest, Ruff, Docker, Compose, environment template, and
  GitHub Actions CI.

Before using valuable real playlists:

- Complete the browser-based provider setup below and test with disposable
  playlists first.
- Check auto-matched recordings in Activity or Matches when useful. OPS uses the
  highest-ranked viable result and lets you replace an incorrect version later;
  tracks with no viable result are skipped individually.
- Keep remote deployments behind authenticated HTTPS access; OPS is designed
  for local or trusted-network use by default.

## Production setup

For real providers, open `/settings`; the Spotify and YouTube Music titles link
to detailed first-time setup guides. OPS creates local session and encryption
keys in its protected secret directory when deployment values are not supplied.
The optional `.env` file is intended for deployment overrides, not normal
operator setup. On a fresh installation, retrieve the one-time setup code from
the server with `docker compose exec ops python -m ops.security.bootstrap` and
enter it only on the first-run password page.

Settings includes an **HTTPS mode** switch for reverse-proxy deployments. It
enables Secure cookies and HSTS after a restart; the reverse proxy is still
responsible for certificates and TLS termination.

After saving settings, open `/pairs`, connect Spotify and YouTube Music, choose
playlists, select an initial-sync policy, and review the first non-destructive
plan. OPS saves the baseline only after the reviewed initial state is complete.
Review later changes manually, or separately enable scheduled automatic additions
and removals. Impossible matches remain in **Needs matching**, where a single
song can be retried, chosen manually or ignored without resetting the pair.

### Inspecting and recovering changes

**Activity** supports pair/status/date/search filters and individual run details.
**Matches** shows the Spotify and YouTube Music recordings alongside each other;
you can search and correct a saved choice without changing its origin identity.
New successful runs record before/after membership evidence for **Prepare undo**
and **Prepare redo**. These create fresh reviews, not immediate writes. Later
playlist edits and ambiguous duplicate occurrences block an unsafe inverse;
original ordering is not restored. Older runs without evidence remain historical.

After an uncertain provider write, use **Recovery** to compare the journal with
fresh playlist contents. OPS does not blindly replay a timed-out write. Accepting
the current state deliberately saves a new baseline without finishing the old
plan or altering either playlist. **Duplicate inspection** is read-only until
you request an occurrence-safe reviewed removal. Identical Spotify duplicates
require manual correction because its API cannot safely target one occurrence.

Optional browser notifications are off by default and operate locally while OPS
is open. They do not send playlist contents to an external notification service.
Google External/Testing refresh tokens may expire after seven days; the Google
guide explains the separate Cloud publishing and reauthorization steps.

Forgotten local OPS passwords can be reset only by an operator with server access.
See the deployment guide; never delete the database or encryption keys to recover
access. About shows the installed version, supplied build revision and schema.

### Provider access setup

The same instructions are available from the provider titles on the **Settings**
page. No provider passwords are entered into OPS; the provider authorization
pages handle account approval.

#### Spotify

1. Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard)
   and create an app.
2. In the app settings, add this exact redirect URI:
   `http://127.0.0.1:8000/auth/spotify/callback`.
3. Copy the app's Client ID and Client Secret into OPS Settings.
4. Save the settings, open Pairs, choose **Connect Spotify**, and approve the
   requested access.

OPS requests `user-read-private`, `playlist-read-private`,
`playlist-read-collaborative`, `playlist-modify-private`, and
`playlist-modify-public` so it can search the Spotify catalogue and read or
write private, public, and collaborative playlists. Spotify requires the
loopback URI to match exactly and uses `127.0.0.1`, not `localhost`; see the
[redirect URI rules](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)
and [playlist scopes](https://developer.spotify.com/documentation/web-api/concepts/scopes).

#### YouTube Music

1. In [Google Cloud Console](https://console.cloud.google.com/projectcreate),
   create or select a project.
2. Enable [YouTube Data API v3](https://console.cloud.google.com/apis/library/youtube.googleapis.com)
   in that project so OPS can read and update playlists.
3. Configure the OAuth consent screen and add your Google account as a test user
   if the app is in Testing mode.
4. In [Credentials](https://console.cloud.google.com/apis/credentials), create
   an OAuth client ID and choose **TVs and Limited Input devices**.
5. Copy the client ID and secret into OPS Settings and save.
6. Open Pairs and choose **Connect YouTube Music**. OPS will show a Google
   verification URL and one-time code. Complete the approval, return to OPS,
   and choose **I completed authorization**.

OPS uses ytmusicapi's Google device-authorization flow with
`https://www.googleapis.com/auth/youtube`. Authenticated account, playlist,
track-list, and playlist-write operations use the supported YouTube Data API
v3 with that OAuth token. Public song catalogue searches use an unauthenticated
[ytmusicapi](https://ytmusicapi.readthedocs.io/) client so ordinary matching does
not spend the Data API's expensive search quota. A Google OAuth client is still
required; no separate Data API key is needed.

YouTube Music's private InnerTube endpoint currently rejects OAuth Bearer
tokens with HTTP 400, so OPS does not use ytmusicapi's authenticated library
path. ytmusicapi remains an unofficial catalogue interface and YouTube changes
can require an OPS update. OPS stores the refreshable OAuth token only as
encrypted application data; it does not create an `oauth.json` file. Existing
connections from the older Data API adapter can continue using the same OAuth
token shape; reconnect only when the UI reports an expired or invalid token.

## License

OPS is distributed under the [GNU Affero General Public License v3 or later](LICENSE).

AGPL keeps modified versions open and requires source access for users interacting with modified network deployments. It does not prohibit selling copies or charging for hosting or support; a no-commercial-use restriction would not meet the open-source definition.
