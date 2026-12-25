# ESPN Fantasy Football Manager

Django service for observing an ESPN fantasy league and, in later phases, proposing
roster decisions. Phases 1–4 provide environment configuration, database models,
read-only administration, ESPN synchronization, and shadow lineup recommendations.

Manual lineup changes are available through **My Team → Edit lineup**, with a
preview and explicit confirmation. ESPN writes default to disabled. Autopilot
defaults to off; shadow recommendations never execute changes. Pickups, drops,
waivers, and trades are not implemented. New MCP connections include lineup
access by default; submitting a move still requires the manager's lineup
permission and approval of the exact preview in the signed-in web app.

When schedule evidence is enabled, shadow recommendations retain starters whose
games have begun and optimize only the remaining open slots; started bench players
are excluded. Missing or conflicting schedule evidence still blocks evaluation.
This behavior is advisory and has not been verified against live ESPN lock flags.

## Local setup

Use Python 3.14 (the repository pin), or supported Python 3.13, and `uv`:

```bash
uv sync --all-groups
cp .env.example .env
uv run python -c 'import secrets; print(secrets.token_urlsafe(64))'
```

Put the generated value in `.env` as `SECRET_KEY`. Set `ESPN_LEAGUE_ID`,
`ESPN_TEAM_ID`, and `ESPN_SEASON` to your league, team, and season. For a private
league, set both `ESPN_S2` and `ESPN_SWID` using your ESPN account cookies. Keep
cookies in `.env` locally or deployment secrets; never commit them or paste them
into reports. A public league can be read without cookies.

```bash
uv run python manage.py migrate
uv run python manage.py sync_espn_league --check-auth
uv run python manage.py sync_espn_league
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

`--check-auth` verifies access to the configured league without writing to the
local database. Access to a public league does not prove that cookies are valid.
Use `/fantasy-backend/` to inspect models and `/health/` for a database readiness check.
All domain administration is view-only in this milestone.

The sync command prints the league, ESPN scoring type, selected roster, weekly
projections, injury status, and opponent team IDs. Full scoring rules, lineup
rules, acquisition budgets, waiver rank, and team transaction counters are stored
for later interpretation. A missing projection stays unknown rather than becoming
zero. This is an observation report, not a lineup recommendation engine.

Optional arguments:

```bash
uv run python manage.py sync_espn_league --week 1 --free-agent-limit 100
```

An explicit scoring week is mapped through the league's matchup-period settings;
a matchup period may span multiple weeks. The free-agent snapshot is a bounded
sample (default 100, maximum 1,000) including waiver players, not an exhaustive
pool. Recent transactions are limited to those ESPN exposes for the scoring
period. Missing transaction data is treated as no visible transactions.

## Data and failure behavior

League and team identities are unique within a season; player identities use
ESPN IDs, including negative IDs for team defenses. Every successful sync creates
new roster, matchup, and free-agent observations and an audit event. Repeated
syncs intentionally retain history, while keeping one league/team/player identity.
Roster slots preserve observed injury status and eligible positions alongside
points, so later player updates do not rewrite those historical observations.

All HTTP requests complete before the database transaction begins. Missing team
or roster data, invalid payloads, and failed requests abort the sync. Database
changes are atomic. Existing team preferences and manager policies survive syncs.
Manual and scheduled syncs share a database lease per league and season. Overlapping
runs are rejected; a lease expires after 15 minutes, and an expired owner cannot
persist its fetched data. Scheduled runs prune observations older than 30 days
(configurable with `SNAPSHOT_RETENTION_DAYS`). The latest roster per team, latest
free-agent sample, latest observation per matchup, decision evidence, and audit
events are retained. Decision evidence and audits therefore continue to grow.

The HTTP client uses fixed read endpoints, bounded timeouts, and at most three
attempts for transport failures, HTTP 429, and server errors. Authentication
failures and redirects are not retried. Errors omit response bodies and cookies.
Do not enable HTTP wire logging in production. Database snapshots contain league
and owner information and should be treated as private application data.

ESPN does not offer a supported public management API. Request shapes were checked
against the [espn-api implementation](https://github.com/cwendt94/espn-api/blob/master/espn_api/football/league.py).
Fixtures in `tests/fixtures` are synthetic and contain no real account data.
Live access still needs verification with the configured league and credentials.

## Validation

Tests use isolated in-memory SQLite settings and mock HTTP; no ESPN access or
credentials are required:

```bash
uv run pytest -q
uv run ruff check .
uv run python manage.py check --settings=config.test_settings
uv run python manage.py makemigrations --check --dry-run --settings=config.test_settings
```

## Production / Dokku preparation

See [the deployment guide](docs/dokku.md) for the `fantasy` app on
`fantasy.home`, including server setup, SSH access, TLS, and deployment commands.

Set `DEBUG=false`, a random `SECRET_KEY` of at least 50 characters, explicit
`ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, PostgreSQL `DATABASE_URL`, and Redis
`REDIS_URL`. The application requires an explicit database URL outside debug
mode. HTTPS redirect, secure session/CSRF cookies, and HSTS default on. Enable
`TRUST_PROXY_SSL_HEADER=true` only when the trusted reverse proxy replaces the
forwarded protocol header. `/health/` follows the same HTTPS policy.
`check --deploy` reports W005/W021 until you opt into
`SECURE_HSTS_INCLUDE_SUBDOMAINS=true` and `SECURE_HSTS_PRELOAD=true`; leave those
off until the domain and all affected subdomains are ready for that commitment.

The Procfile defines Gunicorn, Celery worker, and database-backed Celery beat.
Install the opt-in schedule as described below. Run exactly one beat instance. The Dockerfile installs production dependencies from `uv.lock`. `app.json` runs
migrations and static collection before deployment, starts one web, worker, and beat process,
and checks database readiness. The web service, scheduled synchronization, and
saved shadow decisions were verified on `fantasy.marvn.app` on September 4, 2026.

```bash
uv run python manage.py migrate
uv run python manage.py collectstatic --noinput
uv run python manage.py check --deploy
```

WhiteNoise serves collected static files. Verify host/proxy configuration,
database backups, and deployment secrets against the
[Django deployment checklist](https://docs.djangoproject.com/en/5.2/howto/deployment/checklist/).
The old development secret has been removed from settings; never reuse it.

## Phase 4: shadow recommendations and scheduling

### Sign in and review decisions

Use `/accounts/login/` to sign in with an existing Django account (including
your admin account). The home page links to sign-in, and successful login opens
`/decisions/`. This page lists saved decisions, newest first; open a decision
to see projections, lineup positions, proposed moves, and warnings.

Superusers have access automatically. Other accounts need the Django
`decisions.view_decision` permission, which grants access to all saved decisions
in this single-manager application. There is no public account registration or
per-team account ownership. Sign-out uses a CSRF-protected POST form.

### Update now

The decisions page has an **Update now** button. Superusers can use it immediately;
other accounts need both `decisions.view_decision` and `leagues.request_sync`
("Can request a league update"). The button sends a CSRF-protected POST and
queues a Celery job for the configured ESPN league/team. It never fetches ESPN
data in the web request. The page polls local status and refreshes when the new
decision is ready.

Web requests and the beat dispatcher share a database reservation per league and
season. Only one queued or running update is allowed, including requests from
different tabs or accounts. The button also waits when the configured interval
schedule is due within a minute, for a short grace period around beat dispatch,
or while a manual ESPN sync holds its lease. Every completion or failure has a
one-minute cooldown. These checks are enforced server-side, not just by disabling
the button.

Queued reservations and their Celery messages expire after five minutes. Running
reservations expire after fifteen minutes; the worker has an eleven-minute soft
and twelve-minute hard time limit. This lets an abandoned job recover without
allowing its expired token to run later. Broker failures invalidate an unclaimed
reservation and throttle retries. If the worker has already claimed a message,
an uncertain broker response does not release its running reservation.

Deploy migration `leagues.0004_syncrequest` with the updated web, worker, and beat
code. It redirects the existing "ESPN shadow sync" schedule to the shared
dispatcher while preserving its enabled state and interval. No schedule reset is
needed. Redis and a running Celery worker are required for button updates.

### Evaluate and schedule

After deploying and migrating, evaluate an existing snapshot:

```bash
uv run python manage.py recommend_lineup
```

This saves a `Decision` visible under Decisions in `/fantasy-backend/`, including
starter assignments, proposed slot changes, projected totals, and warnings.
Evaluation uses ESPN lineup slot counts and player eligibility, optimizing all
starter positions together (including flex). OUT, doubtful, suspended, and IR
players are excluded; players in the IR roster slot are not promoted. Missing
projections or eligibility, stale snapshots over two hours, and impossible lineups
produce a blocked decision. Zero projections and injury designations are flagged.
Free schedule enrichment checks byes and kickoff times as described below.
ESPN roster locks and confirmed inactives still require review in ESPN. These are projection comparisons, not executable plans.
Policy flags cannot turn recommendations into ESPN writes. Re-evaluating a snapshot returns
its existing decision; sync again to get a fresh evaluation.

### Free schedule and player context

New decisions use free public ESPN NFL schedules and the documented Sleeper API
by default (`FREE_DATA_ENABLED=true`). No API key or paid subscription is needed.
ESPN remains the sole numerical projection source; no FantasyPros sample data is
used. Sleeper is supplemental context, not a second projection model.

The evaluator excludes explicit schedule byes and blocks if any non-IR roster
player's schedule is unknown or conflicting. It retains starters whose games have
begun in their observed slots and excludes started bench players while optimizing
the remaining lineup. A missing game is not treated as a bye. This local behavior
is advisory, is not yet verified against live ESPN lock flags, and may not be in
the deployed app until the release is rolled out.

Decision details show schedule checks, Sleeper injury/practice context, source
retrieval times, and a waiver watch. Sleeper source-update times are not supplied
by this adapter, so its injury information only produces review warnings and
never overrides ESPN eligibility. Player matching uses explicit ESPN IDs. When Sleeper omits an ESPN ID, the
weekly [DynastyProcess ID dataset](https://github.com/dynastyprocess/data) fills it
through the Sleeper ID. Conflicting or ambiguous mappings are skipped, Sleeper's
own IDs take priority, and each match records its source. Decision details report
individual-player mapping coverage separately from team defenses and feed status. Decision details distinguish missing ESPN-ID
matches, duplicate IDs, unavailable player data, and team defenses (which have
no individual injury report). Sleeper placeholders `NA` and `N/A` are displayed
as "Not reported" and do not generate injury warnings. These changes apply to
new decisions, including evaluations using existing cached player data.

A public-feed check on September 4, 2026 confirmed missing ESPN IDs for Michael
Wilson, Javonte Williams, Khalil Shakir, Jayden Daniels, Zay Flowers, Parker
Washington, Kenneth Walker (Sleeper ID 8151), Will Reichard, Jacory Croskey-Merritt,
Rachaad White, and De'Zhaun Stribling. Sleeper also contains a different Kenneth
Walker (ID 4634) with an ESPN ID; name-only matching would risk incorrect context.
Feed availability therefore does not establish complete player matching coverage.

Trending adds are matched only against the
saved, bounded ESPN free-agent/waiver sample. They are not add recommendations or
a guarantee of current availability. An empty watch does not mean no free agents.

Public schedule responses are cached for 15 minutes, Sleeper players for one day,
and trending adds for one hour. Expired cache entries are not reused after a
failed refresh. Schedule failure blocks evaluation; Sleeper failure is recorded
and leaves the ESPN-based evaluation available. Requests have bounded timeouts
and retries. All source requests occur before the decision transaction and use
no private ESPN cookies. Each decision retains its source evidence and evaluator
version even when the shared cache changes.

Deploy both new migrations before starting the updated processes. Then let the
next scheduled ESPN sync create a fresh roster and decision. Existing decisions
are unchanged; older roster slots have no historical NFL team ID and need a fresh
sync for schedule checks. To disable enrichment and restore the original
projection-only behavior, set `FREE_DATA_ENABLED=false` and restart the processes.

Source references: [Sleeper API and noncommercial usage terms](https://docs.sleeper.com/),
[ESPN schedule adapter reference](https://github.com/cwendt94/espn-api/blob/master/espn_api/requests/espn_requests.py).

Enable the schedule explicitly (defaults to every 30 minutes, minimum five):

```bash
uv run python manage.py configure_sync_schedule --minutes 30
```

Each scheduled run fetches a new observation, saves a shadow decision, and prunes
old unreferenced observations. Failures record a sanitized `sync.failed` audit
entry; the next scheduled run tries again. The HTTP client retains its bounded
request retries. No notifications are sent in this phase.

For the deployed Dokku app, after pushing the code and running migrations:

```bash
dokku run fantasy python manage.py configure_sync_schedule --minutes 30
dokku ps:scale fantasy
dokku logs fantasy --tail
```

`app.json` controls process counts: deployment starts one web, worker, and beat
process. `dokku ps:scale fantasy` displays those counts; changing counts through
that command is disabled while `formation` is present. Edit `app.json` and
redeploy to change them.

Redis must be configured via `REDIS_URL`. Confirm a new `espn.sync` audit and a
`shadow_lineup` decision appear after the first interval. Disable scheduling with:

```bash
dokku run fantasy python manage.py configure_sync_schedule --disable
```

Disabling prevents future dispatches; a task already queued may finish.

## Roadmap

See [ROADMAP.md](ROADMAP.md) for completed phases, Phase 4 verification, and
planned milestones.

### Pending trades and ChatGPT MCP

Each ESPN sync reads the private `mPendingTransactions` view and saves pending
trade offers separately from completed league activity. `/trades/` displays the
latest active offers with resolved team and player names, ESPN projections, and
injury status. Missing offers are treated as an empty observation; offers that
disappear on a later successful sync are retained as inactive history.

The deployed OAuth-protected MCP server is at
`https://fantasy.marvn.app/mcp`. This source version provides trade, roster,
league-team, league-roster, available ESPN projection, sync-status, and optional
lineup tools. The MCP lineup tools have not yet been deployed or live-verified;
the production endpoint remains on its current read/sync capabilities until this
version is released. `trigger_sync` requests a background refresh of saved ESPN
data. When deployed, MCP lineup changes require the `league:lineup` scope, which
is included in new connections' initial grant; all other lineup and transaction
writes remain unavailable. Set the
canonical external URL before deployment:

```sh
dokku config:set --no-restart fantasy PUBLIC_BASE_URL=https://fantasy.marvn.app
```

To connect it in ChatGPT, enable Developer mode under **Settings → Security and
login**, add an MCP connection using `https://fantasy.marvn.app/mcp`, sign in to
the manager, and authorize `league:read` plus `league:lineup` by default. New
connections request lineup access up front; each lineup change still requires
the signed-in manager's permissions and approval of the exact preview in Marvn.
Existing clients registered with only `league:read` must be removed and
registered again after deployment to request lineup access. To request refreshes,
explicitly authorize `league:sync` as well; the signed-in account also needs
`decisions.view_decision` and `leagues.request_sync`, the same permissions as the
**Update now** button.

To enable MCP lineup changes, the initial grant includes `league:lineup` with
`league:read`. The signed-in account needs `decisions.view_decision` and
`roster_actions.execute_lineup`. Ask for a preview using the `snapshot_id` from
`get_my_roster` and explicit player-ID-to-slot-ID moves. Review the exact players,
week, and destinations in its Marvn approval link; approval records consent only
and does not write to ESPN. Then ask MCP to submit that action once. The existing
five-minute freshness, ESPN lock/schedule checks, one-attempt execution, and live
read-back still apply. Poll `get_lineup_action_status`; for an uncertain result,
check ESPN and do not resubmit.

`get_sync_status` reports the latest successful league sync, manager roster
capture, ages, saved scoring periods, and current queue state. `trigger_sync`
only queues a refresh; a queued response does not mean ESPN data has been
refreshed. Poll `get_sync_status` and rely on the saved observation timestamps
before using updated data. Confirm live offers and make transactions only in ESPN.


### Matchups and schedules

Open **Matchups** in the signed-in navigation to see your opponent, both saved
starting lineups, weekly projections and actual points, league matchups, and the
season schedule. Choose a scoring week to inspect saved lineups for that week.
Matchup scores cover the entire matchup period, including multiweek playoffs.
Missing projections and unsaved lineups remain unavailable; future opponents can change.

League sync now saves the complete ESPN schedule. Apply migrations with
`python manage.py migrate`, then run the normal league update to populate it.
Existing current-matchup snapshots remain readable before that first update.

The authenticated MCP endpoint also exposes:
- `preview_lineup_changes(snapshot_id, moves)`: permission- and `league:lineup`-gated
  preview using explicit moved player IDs and destination slot IDs; it creates no ESPN write.
- `submit_lineup(action_id)`: submits only after browser approval of the exact preview.
- `get_lineup_action_status(action_id)`: reports approval, verification, expiry, or uncertainty;
  an uncertain result must not be retried.
- `get_sync_status()`: successful sync and manager roster observation times, ages,
  saved scoring periods, and update queue state.
- `trigger_sync()`: permission- and scope-gated background refresh request; poll
  `get_sync_status()` because queue acceptance is not refresh completion.
- `get_my_matchup(week=None)`: your opponent and both starting lineups.
- `get_league_matchups(week=None)`: every matchup and saved lineup for a scoring week.
- `get_league_schedule(team_id=None)`: the saved season schedule, optionally filtered
  by ESPN team ID.

Omitting the week selects the latest synced scoring period. Results include
observation timestamps and explicit schedule/lineup availability.

- `get_league_transactions(team_id=None, player_id=None, limit=50)`: saved pickups,
  drops, and trades with player names, sending/receiving teams, ESPN status, and
  timestamps. Returns newest first, deduplicates repeated sync observations, and
  supports limits from 1 to 200. Filters preserve all players in a matching trade.
  Coverage is limited to saved sync history; no database migration is needed.

### NFL kickoffs and player decision planning

- `get_nfl_schedule(week=None, timezone_name="America/New_York")` reads ESPN's
  public NFL scoreboard for a regular-season week (1–18).
- `get_player_schedule(week=None, team_id=None, player_id=None,
  timezone_name="America/New_York")` joins those games to the latest saved roster,
  defaulting to your team. It returns first/next kickoff, opponents, game status,
  and a suggested review time 90 minutes before scheduled kickoff.

Examples: “When is my first kickoff this week?”, “Which bench alternatives play
  before my questionable starter?”, and “When should I review my lineup?”

Times are refreshed from ESPN on each call; roster and injury information retain
  their saved observation timestamps. Review times are planning suggestions, not
  confirmed inactive announcements or league lock deadlines. Confirm league rules
  and player availability in ESPN. Missing games do not establish a bye. Future
  weeks use the latest saved roster. No new migration or sync is required.

### Manual lineup editing

Apply migration `roster_actions.0002_alter_rosteraction_options`, then open
**My Team → Edit lineup**. Superusers have access; other users need both
`decisions.view_decision` and `roster_actions.execute_lineup`. Select destinations
for every roster player (including both sides of a swap), preview the changes,
and confirm within five minutes. IR is offered only when ESPN eligibility lists
that slot. Only the configured manager team and current scoring week are supported.

Set `ESPN_LINEUP_WRITES_ENABLED=true` and restart the web service to enable the final
confirmation button. Both ESPN account cookies are required, and the SWID must
match an ESPN owner of the configured team. Default-disabled writes still allow
saved previews. `AUTOPILOT_ENABLED` and `SHADOW_MODE` do not trigger manual execution.
The Django admin remains view-only. MCP lineup writes require the `league:lineup` scope
and approval of the exact preview in the signed-in browser; `league:sync` remains optional.

Player drops use a separate environment flag, `ESPN_DROPS_ENABLED=false`.
Enabling `ESPN_LINEUP_WRITES_ENABLED` enables only starter/bench/IR moves.
The drop flag is reserved for future execution; setting it does not implement
player drops in this release. Future standalone drops, pickups with a drop, and
waiver claims with a conditional drop must all enforce the drop gate and require
separate drop permission and explicit player-release confirmation.
The previous generic `ESPN_WRITES_ENABLED` name is no longer used.

Confirmation acquires the league's shared sync lease, fetches the live roster and
rules, rejects changes since the preview, and validates destination capacity and
eligibility. Each moved player must have an explicit false
`playerPoolEntry.lineupLocked` flag and fresh, unambiguous schedule evidence with
an upcoming kickoff or an explicit bye. Unchanged locked players stay in place.
Missing lock flags, unknown schedules, conflicting schedules, and started games
block a manual move. Shadow recommendations remain advisory and use schedule
evidence to preserve started starters rather than performing a live lock check.

The transport sends one `ROSTER` transaction containing all `LINEUP` moves, with
league-manager override disabled. POST requests are never retried. Completion
requires reading back the exact resulting roster; a verified lineup creates a
new local snapshot. Timeouts, read lag, worker interruption, or failed read-back
leave an unverified action that cannot be replayed. Check the actual lineup in
ESPN before creating another preview. Audit entries exclude cookies and response
bodies. The confirmation currently performs bounded network requests in the web
request; a proxy timeout can occur while the server completes verification.

The unofficial transport shape and nested lock flag were cross-checked against
[the reference implementation](https://github.com/tlo1216/espn-fantasy-mcp/blob/master/src/espn/writes.ts)
and [its roster adapter](https://github.com/tlo1216/espn-fantasy-mcp/blob/master/src/espn/reads.ts).
ESPN documents [individual lineup lock times](https://support.espn.com/hc/en-us/articles/4669673089940-Lineup-and-Roster-Lock-Times).
Mocked tests do not establish live write compatibility. Deployment and a real
ESPN lineup-write verification remain pending; no live roster was changed during
implementation.
