# Open Playlist Sync implementation architecture

## Scope

OPS is a self-hosted service that will keep playlists synchronized in both
directions between supported music providers. The first providers are Spotify
and YouTube Music. The design prioritizes local control, recoverability, and
safe behavior when the two providers disagree.

This document describes the implementation boundary for the runnable
operator-assisted milestone. Provider authentication is initiated from the
local UI, while synchronization remains reviewable and safety-gated.

The [technical completion guide](technical-completion-guide.md) records the
audited gaps, implementation sequence, release tests, and production definition
of done for the work beyond this milestone.

## Goals and non-goals

### Goals

1. Keep synchronization policy independent of provider SDKs and HTTP details.
2. Persist enough state to explain, retry, and safely reconcile a synchronization
   run.
3. Make the first synchronization non-destructive and make all later deletes
   explicit, reviewable, and guarded.
4. Run on a normal Python host or Docker without host-specific dependencies.
5. Keep credentials local, encrypted at rest, and absent from logs and source.
6. Make provider behavior replaceable with fakes in tests.

### Remaining non-goals for this milestone

- Running unattended synchronization without operator approval.
- Guaranteeing provider API behavior before live-account verification.
- Adding telemetry, hosted services, or a cloud control plane.

## Component boundaries

```mermaid
flowchart TD
    browser["Authenticated operator browser"] --> web["FastAPI + Jinja2"]
    bootstrap["One-time setup token"] --> web
    web --> app["Application services"]
    scheduler["APScheduler"] --> app
    app --> sync["Provider-neutral sync engine"]
    sync --> reconcile["Three-way reconciliation"]
    sync --> provider["Provider interface"]
    provider --> spotify["Spotify adapter"]
    provider --> youtube["YouTube Music adapter / Data API + ytmusicapi search"]
    app --> storage["SQLAlchemy repositories"]
    storage --> sqlite["SQLite"]
    secrets["Separate secret volume"] --> credential["Credential encryption boundary"]
    credential --> storage
```

### `src/ops/api/`

HTTP routes, request/response schemas, and dependency wiring. The API layer
must not contain provider-specific reconciliation rules.

Every browser route except the health check and local sign-in/setup boundary is
protected by the single-operator session middleware. First-run password creation
requires a high-entropy setup token retrieved out of band from the container or
host terminal. State-changing browser actions use session-bound CSRF tokens.

The `/settings` route is the operator configuration boundary. It never renders
saved client secrets and persists submitted values through the encrypted
configuration repository.

### `src/ops/configuration.py`

This service overlays encrypted GUI settings on deployment defaults. Provider
OAuth values and scheduler preferences take effect on the next request; the
scheduler is reconfigured immediately after a settings save.

### `src/ops/providers/`

The common provider contract and provider adapters. An adapter translates
provider-specific playlist and track representations into the neutral domain
types. HTTP clients and authentication details stay here. The adapter boundary
must accept injected clients or transport fakes.

The YouTube Music adapter is `YTMusicApiProvider`. It keeps public catalogue
searches on a separate unauthenticated ytmusicapi client, while authenticated
account, playlist, and track-list operations use the supported YouTube Data API
v3 with the encrypted Google OAuth access token. YouTube Music's private
InnerTube endpoint currently rejects OAuth Bearer tokens with HTTP 400, so OPS
does not use its authenticated ytmusicapi path. No ytmusicapi `oauth.json` file
is created. Account identity uses the stable Data API channel ID; the legacy
injected ytmusicapi seam still has a privacy-preserving metadata/token fallback
for tests and older integrations. No token value is stored as the account key.

A review is initiated by a CSRF-protected POST, bounded in size/provider
lookups, and persisted with the complete ordered source and target state hashes.
Apply consumes a short-lived one-time approval, re-fetches both playlists,
rejects state drift, and holds a database-backed per-pair lease. Destructive
actions additionally require an explicit confirmation phrase.

Snapshots preserve playlist occurrences rather than collapsing duplicate songs.
Spotify positions and YouTube Music `setVideoId` values remain attached to an
occurrence so a reviewed removal can target one exact provider item. Initial
synchronization has an explicit persisted policy: merge, source-led,
target-led, or accept-as-is. The first three modes add only; no initial policy
can infer a deletion.

When OPS successfully adds a resolved track to the other provider, it stores
that destination provider ID, source provider ID/ISRC, canonical sync key, and
pair that established the evidence in `provider_track_mappings`. Later
snapshots reuse direct source-ID mappings first, then ISRC and canonical
metadata mappings. `provider_search_cache` stores bounded, per-account search
evidence by a metadata fingerprint: 14 days for an automatic match and 12 hours
for an unresolved result. A destination rejection invalidates the related
mapping and cache entry before the next review. Identity rules are versioned;
an older baseline must be explicitly re-established before new rules can
produce writes. This prevents cross-pair cache poisoning and unsafe deletions
during identity migrations.

### `src/ops/sync/`

The provider-neutral orchestration boundary. It will load a previous successful
baseline, obtain current snapshots from both provider adapters, create a
reconciliation plan, apply only approved changes, and record a new baseline
after a successful run. It must not make irreversible provider calls while
constructing a plan.

### `src/ops/db.py`, `src/ops/models.py`, and `src/ops/storage/`

The current scaffold keeps the SQLAlchemy base, engine, and initial models in
`db.py` and `models.py`; the `storage/` package is reserved for repositories.
Those boundaries are backed by SQLite. Alembic is the only schema-change
mechanism. The database path is configuration-driven so the same code works
with a local file or a Docker volume.

`app_configuration` stores the operator-entered provider client settings and
scheduler preferences as Fernet ciphertext. Deployment defaults can still come
from environment variables, but values saved through `/settings` take
precedence without requiring a shell or container rebuild.

### Templates and static assets

The UI will be server-rendered with Jinja2. HTMX should be used for focused
partial updates rather than introducing a separate frontend build system.
The current UI provides provider connection entry points, pair configuration,
encrypted settings management, run history, and a synchronization-plan review
screen. Applying a plan first
re-fetches both provider playlists and rejects stale fingerprints.
It also provides a dedicated setup guide and a create-playlist step within the
pairing flow, so normal configuration stays in the browser.

## Provider-neutral contract

The common provider interface should expose operations in terms of neutral
playlist and track types:

- list playlists;
- read a playlist snapshot;
- create a playlist;
- add tracks;
- remove tracks;
- rename or update playlist metadata;
- reorder an exact playlist occurrence where the provider supports it.

Provider IDs remain opaque strings. The synchronization engine must never infer
that a Spotify ID and a YouTube Music ID are interchangeable. Track matching
needs a normalized identity with an explicit viability policy. The highest-ranked
viable result is recorded for retrospective review; a track with no viable result
is explicitly skipped rather than guessed.

## Three-way reconciliation model

Each synchronization pair has a previous successful baseline `B`, a current
source snapshot `S`, and a current target snapshot `T`:

```text
change on source = S - B
change on target = T - B
```

The engine combines those changes into a plan:

- a change on one side only can be proposed for the other side;
- the same change on both sides is already converged;
- incompatible changes are conflicts and require an explicit policy or user
  decision;
- a deletion is never inferred as safe solely because an item is absent from a
  fresh provider response;
- the initial run has no trusted baseline, so it must produce a non-destructive
  preview/import plan.

The baseline is advanced after all selected operations succeed and the resulting
snapshots are persisted. A controlled, explicitly journaled no-match skip may
also be baselined so one unavailable catalogue item does not retry forever.
Failed or uncertain partially applied runs remain visible and must not become
the next baseline.

The execution path records a `sync_run` and one `sync_action` entry per provider
operation before the first write. An action is marked complete immediately after
its provider call. A failed action leaves the run and its completed predecessors
visible for review; OPS never advances the baseline for that run.

When strict matching cannot distinguish several viable recordings, OPS uses the
provider's existing ranking to select the highest-scoring candidate. The selected
ID, score, alternatives, providers and ambiguity reason remain in run history;
the saved provider mapping can be replaced later through Matches. Candidates
that fail the provider's title/artist identity checks are not selected. If none
is viable, only that action is skipped and journaled while unrelated actions
continue. An optional manual choice is still validated against the persisted,
bounded candidate set.

## Persistence direction

The initial migration establishes these conceptual records:

- `app_configuration`: encrypted operator settings and scheduler preferences;
- `provider_accounts`: stable provider identity, display label, and encrypted credential
  ciphertext;
- `sync_pairs`: the two provider accounts and playlist IDs being synchronized;
- `provider_track_mappings`: pair-scoped, provenance-labelled identity evidence;
- `sync_baselines`: the last successful normalized snapshot and identity version;
- `sync_runs`: status, exact reviewed plan/state hashes, one-time approval state,
  timestamps, and a diagnostic summary for each attempt;
- `sync_actions`: a durable per-operation journal for recovery and review.

The JSON snapshot columns are intentionally a staging choice. Before the first
production release, evaluate whether large playlists need normalized child
tables, content hashes, or compression. Any migration must preserve the ability
to reconstruct the previous successful baseline.

## Security and privacy

- Deployment configuration is read from environment variables or an optional
  local `.env` file that is ignored by Git. Operator settings are entered from
  the GUI and stored encrypted in SQLite.
- No credential values are present in source, tests, logs, URLs, or exception
  messages.
- The credential service encrypts provider tokens before SQLAlchemy persistence
  and decrypts only inside the provider adapter boundary.
- If deployment does not provide secrets, OPS generates a session secret and a
  Fernet key in the separate persistent secret directory on first start. A
  legacy same-volume key is copied for a non-destructive migration and should be
  removed after the upgraded deployment is verified and backed up.
- SQLite connections enable foreign-key enforcement and private file permissions
  are applied where the host supports POSIX modes.
- The service has no telemetry endpoint, analytics dependency, or outbound
  call except provider operations initiated by the operator.
- Destructive operations need a dry-run plan, explicit confirmation, and a
  second check that the target version still matches the planned version.

## Deployment

Docker is the primary packaging target. The container runs as a non-root user,
stores SQLite data on `/data`, stores runtime keys on a distinct secret volume,
and binds its HTTP port to loopback by default. The production Compose profile
drops Linux capabilities, prevents privilege escalation, uses a read-only root
filesystem with a temporary `/tmp`, and applies process/resource limits. Remote
access uses an operator-managed HTTPS reverse proxy and explicit host/proxy
allowlists.

## Testing strategy

- Unit tests will exercise reconciliation with synthetic provider snapshots.
- Provider adapters will be tested against injected HTTP/client fakes, never
  live accounts.
- Persistence tests will use temporary SQLite databases.
- API tests will use FastAPI's test client and an isolated settings/database
  dependency.
- CI will run formatting, linting, and the full test suite on Python 3.12.
- The container image is built in a separate CI job.

## Recording identity during review

Before remote search, the coordinator reuses the destination playlist as a
candidate set under the provider's normal recording/version matching rules.
When a resolved recording is already present with a different canonical key,
OPS records the verified cross-provider equivalence and rebuilds reconciliation.
Only exact destination IDs or matching ISRCs establish this equivalence; raw
title similarity alone never merges identities. Real occurrence-count gaps
remain additions, so intentional duplicate occurrences are preserved.

Verified aliases are also applied to an in-memory reading of the immutable
baseline. The persisted baseline is never rewritten during review. This avoids
turning an identity correction into a phantom removal or a returning addition.
Apply checks all pending mapping identities before any provider write and rejects
older reviews that would add an already-present recording under a different key.
Failed initial runs with excess receiving-side copies pause recovery review
instead of automatically propagating those copies.

After an accepted addition, a provider playlist listing can briefly be stale.
OPS retains that exact acknowledged provider recording in the next baseline only
when the immediate re-read has omitted it. The verified provider-ID mapping then
recognizes the occurrence when it becomes visible. This prevents an eventual
listing from being misclassified as a new reverse-direction addition. It does
not merge distinct recordings or discard intentional duplicate occurrences.

## Opt-in automatic synchronization

Scheduling defaults to disabled; enabled pairs remain preview-only unless the
operator explicitly opts them into automatic additions and removals in Settings.
Consent is an encrypted configuration binding to the pair creation time, account
IDs and playlist IDs, not just a reusable numeric pair ID. No schema change is
required. Source and target are labels, not permanent authority: later changes
reconcile bidirectionally against the successful baseline.

Automatic work uses normal prepare/apply, one-time plan tokens, pair leases,
state-hash revalidation, provider-ranked viable resolution, occurrence guards,
and action journals. First sync and baseline upgrades remain manual. Ambiguous
viable matches are applied and marked for optional retrospective review. A track
with no viable result is skipped individually and recorded; conflicts still block
the batch. Uncertain writes since the last baseline require manual recovery rather
than blind retries. Per-side removals exceeding 10 tracks
or 25% of the baseline (one-track minimum), and removals emptying a side, require
manual review. Failures on one pair do not stop checks for other pairs. The
Activity review and sanitized scheduler logs provide investigation evidence.

## Decisions requiring future attention

1. **Credential key rotation and recovery:** Fernet authenticated encryption is
   implemented for the current milestone; define key rotation, recovery, and
   behavior when the key is unavailable.
2. **HTTPS ownership:** OPS enforces secure cookies and HSTS when configured for
   production, but certificate issuance and reverse-proxy policy remain an
   operator deployment responsibility.
3. **Track identity and matching policy:** monitor real-world ranking quality,
   viability thresholds, retrospective corrections, and unavailable-track trends.
4. **Conflict policy:** decide whether conflicts pause a run, create a review
   queue, or allow a per-playlist preference.
5. **Spotify duplicate deletion:** the current Spotify API cannot target a
   reviewed duplicate occurrence by position; OPS refuses ambiguous duplicate
   removals and asks the operator to resolve the occurrence manually.
6. **Baseline storage scale:** validate JSON snapshots with realistic playlist
   sizes before committing to normalized tables or a hybrid schema.
7. **Scheduler behavior:** opt-in automatic ticks, scoped retry backoff and
   fail-closed interrupted-write recovery are implemented. OPS must stay running
   for scheduled checks to happen; durable notifications remain future work.

## Provider health and historical runs

Sync-run status is historical evidence, not current connection health. Account
verification timestamps and scoped provider incidents persist independently of runs.
Authentication recovery resolves only that account's older authentication incidents;
resource permissions require a successful operation on the same resource. Legacy
unattributed auth failures require both bound accounts verified after the failure.
Scheduled retries consult unresolved incidents and their persisted retry deadlines.
Recovery never queues work: the next configured scheduler tick uses the existing
pair lease. Refresh uses an account lease and a ciphertext compare-and-swap so a
concurrent reconnect cannot be overwritten by an old token refresh.

## Automatic scheduler reliability

### UX review and recovery evidence

New Apply runs retain normalized before/after playlist membership in the existing
safe summary JSON, alongside their pair/account/direction binding. No credential
or authorization header is included. Reviewed undo creates a new state-bound
plan using these exact IDs; older history without evidence cannot be undone.
Later edits, changed bindings, ambiguous Spotify duplicate removals and protected
one-way sources block inverse operations. Redo is a fresh inverse of the undo,
not replay of an old API request. Original ordering is not restored. Custom
manual workflows are never selected for automatic Apply.

The recovery screen shows journal outcomes and fresh membership differences.
Unknown write outcomes are not inferred from count changes. The operator may
deliberately accept the current playlists as a new baseline, without writes,
after inspecting them. This does not complete an uncertain old plan.

Per-cycle preparation starts have a configurable budget (300 seconds by default)
and pairs are ordered by oldest check first. A started write is never interrupted
to meet the budget. The next tick considers untouched pairs first; existing
leases, provider limits and consent remain enforced. Browser notifications are
local and opt-in, announce condition transitions rather than repeated failures,
and do not run when the OPS browser is closed. No third-party destination exists.

Skipped retry and new recovery evidence use existing run JSON. No schema
migration is required for this UX update. Treat summary snapshots as private
playlist data when backing up or sharing diagnostics.

Each scheduler tick enumerates pairs independently, then uses a fresh transaction
per pair. The automatic-job lease spans review and Apply; the existing operation
lease excludes concurrent manual mutations. All lease releases are conditional on
ownership. Expired owners cannot renew or send the next write. Interrupted reviews
are retryable; interrupted Apply with a write journal remains explicitly blocked
because a provider may have accepted an unacknowledged request. Never replay that
journal blindly or advance the baseline to conceal uncertainty.

Nullable automatic_* fields on sync_pairs preserve check/attempt/success times,
outcomes and next-evaluation estimates across restarts. Ambiguous matches are not
pair-level holds; their best viable results are applied and recorded. Conflicts,
bulk removals and uncertain writes can still intentionally prevent Apply. These
holds remain visible while scheduled reviews continue at the normal interval.
Recovery clears only relevant incidents, not run history or safety holds.

APScheduler retains the recurring timer after job exceptions. A separate watchdog
restores missing/paused timers without launching duplicate work. Monotonic heartbeat
age detects stalled cycles independently of timezone changes. /healthz fails only
for local scheduler liveness loss, not ordinary provider errors; Docker's health
status alone does not automatically restart an unhealthy container. The authenticated
/system/scheduler endpoint reports the real next timer and completed heartbeat.
The CSRF-protected check-now control advances the existing timer and does not change
the configured interval, provider retry deadlines, consent or safety checks.
