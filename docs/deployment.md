# Deploying Open Playlist Sync

OPS is designed to run as one private application instance. The supplied
Compose configuration binds to loopback by default and separates the database
and locally generated security keys into different named volumes. Do not expose
the application port directly to the public internet.

## Before deployment

1. Choose the address where you will open OPS, for example
   `https://ops.example.net` on a private network or behind a VPN.
2. Configure HTTPS in a reverse proxy before making the service available
   outside the host computer. OPS has its own local administrator password,
   but HTTPS is still required to protect that password in transit.
3. Add the matching Spotify redirect address in the Spotify Developer Dashboard:
   `https://ops.example.net/auth/spotify/callback`.
4. Set `OPS_ENVIRONMENT=production` and `OPS_ALLOWED_HOSTS=ops.example.net` when
   OPS is served through HTTPS. Enable **HTTPS mode** in Settings after the proxy
   works, then restart OPS. Alternatively, set `OPS_SESSION_COOKIE_SECURE=true`
   as a deployment-level override that locks the GUI switch on.
5. Set `OPS_TRUSTED_PROXY_IPS` only to the exact address or CIDR of a reverse
   proxy you operate. Do not trust arbitrary forwarded-client headers.
6. Keep the container, database volume, secret volume, and backups private.
   Anyone who gets both data and encryption keys may be able to recover provider
   credentials.

## Docker Compose

1. Install Docker Engine or Docker Desktop on the host.
2. Download this repository and open the directory containing `compose.yaml`.
3. Start OPS:

   ```sh
   docker compose up -d --build
   ```

4. Retrieve the high-entropy one-time setup code from the container console:

   ```sh
   docker compose exec ops python -m ops.security.bootstrap
   ```

5. Open `http://127.0.0.1:8000` on the Docker host, or use the HTTPS address
   configured in your reverse proxy. Enter the setup code, create the local
   administrator password, and store that password in a password manager. The
   setup code is consumed after successful setup.
6. Open **Settings** and follow the Spotify and YouTube Music guides linked from
   each provider title. Provider passwords are entered only on provider pages.

The named `ops-data` volume contains `/data/ops.db`. The named `ops-secrets`
volume contains session, encryption, and temporary bootstrap material. Protect
and back up both, but do not combine or expose them unnecessarily. When upgrading
an older deployment, OPS securely copies legacy key files from `/data` into the
secret volume on first start; retain the old volume until the upgrade is verified.

## Reverse proxy

Use an HTTPS reverse proxy such as Caddy, Nginx Proxy Manager, or Traefik.
Proxy requests to OPS, restrict access to trusted users, and forward the
original host and HTTPS scheme. Keep the direct application port loopback-only
or place it on a private container network. OPS provides a local administrator
password with memory-hard scrypt hashing, signed expiring sessions, atomic
source-based throttling, and bounded verification concurrency. A proxy or VPN
access policy is still recommended as a network boundary.

The Settings **HTTPS mode** switch controls Secure session cookies and HSTS. It
does not terminate TLS or obtain a certificate. Enable it only after the HTTPS
address works, save, and restart the container. If a proxy problem makes the UI
unreachable, set `OPS_SESSION_COOKIE_SECURE=false` as a temporary deployment
override, restart, repair the proxy, then remove the override and re-enable
HTTPS mode.

After the proxy is working, update Spotify's redirect address to the external
HTTPS URL and reconnect Spotify from the OPS interface. Google device-code
authorization does not use a callback address. OPS uses the supported YouTube
Data API v3 for authenticated channel, playlist, and playlist-item operations.
Public catalogue searches use an unauthenticated ytmusicapi client to avoid
spending the Data API's high-cost search quota. No separate YouTube Data API
key is required; the configured Google OAuth client is used for the API calls.

## Backup and restore

Back up the data and secret volumes while OPS is stopped so SQLite and its keys
remain consistent. Resolve the exact volume names with `docker volume ls` before
running backup commands, then store the two archives with restricted access.

```sh
docker compose stop ops
docker run --rm -v openplaylistsync_ops-data:/data:ro -v "$PWD":/backup alpine \
  tar czf /backup/ops-data-backup.tgz -C /data .
docker run --rm -v openplaylistsync_ops-secrets:/secrets:ro -v "$PWD":/backup alpine \
  tar czf /backup/ops-secrets-backup.tgz -C /secrets .
docker compose start ops
```

The volume names may differ by Compose project. The data archive contains
encrypted provider credentials; the secret archive contains the key needed to
decrypt them. Store them separately where practical.

To restore, stop OPS, restore each archive into its corresponding new or empty
volume, then start OPS. The container runs Alembic migrations automatically.
Confirm the administrator login, accounts, pairs, and latest run history before
applying a new sync.

## Updates and rollback

1. Create a volume backup.
2. Run `docker compose pull` if using a published image, or obtain the updated
   source checkout.
3. Run `docker compose up -d --build`.
4. Check `/healthz`, About's installed build/schema, Settings, and the latest
   activity entry. A GitHub merge does not update a running container.
5. If the update fails, stop OPS, restore the volume backup, return to the
   previous image/source version, and start the service again.

For a traceable local image, provide the source revision when building:

```sh
docker build --build-arg OPS_BUILD_REVISION=YOUR_COMMIT_HASH -t open-playlist-sync:local .
docker compose up -d --no-build
```

Use an explicit worktree suffix for an uncommitted preview; do not label it as a
clean released commit. OPS does not fetch available releases automatically.

The UX quality update adds no database migration. New undo/recovery evidence is
stored in existing run summaries; older runs are retained without invented undo
evidence. Undo restores membership only, not original ordering. A rollback to
the immediately preceding image uses the same schema, but always retain a backup.

Migration `0011_ytmusicapi_migration` (the older provider migration) changes mapping evidence and adds a
bounded provider-search cache. Roll back the application and database together;
do not run an older image against a database left at revision
`0011_ytmusicapi_migration`. Before upgrading a real deployment, back up both
named volumes. Reconnect YouTube Music after the upgrade, then review the
paused pairs and save a new baseline before applying any changes.

Run only one OPS container against a SQLite data volume. Multiple replicas can
produce concurrent writes and are not supported.

## Local administrator password recovery

With access to the trusted Docker host, run:

```sh
docker compose exec ops python -m ops.security.operator
```

For a local Python installation, run `uv run python -m ops.security.operator`
from the configured installation environment. The command requires an interactive
terminal and asks for a new password and confirmation without echoing either.
Do not pass passwords as command-line arguments. Existing sessions are invalidated;
provider credentials, encryption keys, playlists and history are retained.
There is no unauthenticated browser reset endpoint.

For initial local-Python setup, retrieve the one-time code with
`uv run python -m ops.security.bootstrap` instead of the Docker command.

## Private restore and UI verification

Test backup restoration into separate volumes, on a distinct loopback-only port,
with the scheduler disabled. Never start a second scheduler on copied real
accounts or connect a test container to the production data volume. Confirm
schema, login and history before discarding a backup; keep encryption keys paired
with the correct database and out of support attachments.

Repository tests use injected providers and do not access real accounts. A
repeatable Linux/Python 3.12 test image is available with:

```sh
docker build -f Dockerfile.qa -t open-playlist-sync:qa .
docker run --rm open-playlist-sync:qa
```

`tests/browser_sync_fixture.py` additionally provides an isolated in-memory
browser scenario. It refuses any database/environment other than its named
disposable test configuration. Do not use its synthetic password or tokens for a
real installation. Check desktop and narrow layouts, fresh/consumed reviews,
confirmation cancellation, Activity and recovery without using real playlists.
