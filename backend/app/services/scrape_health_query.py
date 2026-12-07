"""
The ScrapeLog fetch behind every scrape-health verdict.

Role: the database half of scrape-health, shared by ``GET /api/v1/health/scrapers``
(``app/api/v1.py``) and the alerts ``POST /api/scrape`` sends when a run ends
(``app/services/scrape_health_alerts.py``). One implementation is how the two surfaces
judge the same venues from the same rows with the same staleness gate; it is a leaf
beside ``app.services.events_query`` so neither caller imports the other. The pure
evaluator in ``app.services.scrape_health`` stays database-free.

Requires: an async SQLAlchemy session (``app.database``), app.config, ``app.models``
(ScrapeLog, Venue), ``app.services.scrape_health``, ``CRON_HOURS`` (``app.cadence``).
"""

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.cadence import CRON_HOURS
from app.config import settings
from app.models import MANUAL_SCRAPER_TYPE, ScrapeLog, Venue
from app.services.scrape_health import (
    BASELINE_WINDOW_DAYS,
    ScrapeHealthVerdict,
    evaluate_venue_health,
)

# --- Row cap for the per-venue recent fetch ---

# Derived from the cadence table rather than hand-set, so it can't become a second copy of
# cadence knowledge -- the exact drift app/cadence.py exists to prevent, where adding one
# hour to CRON_HOURS["indie"] would quietly make a fixed literal the binding constraint on
# how far back the evaluator can see.
#
# What the cap bounds is how far back the recency signals and last_success_at can reach,
# which degrades gracefully -- a too-small cap costs a last_success_at timestamp, not a
# flipped verdict. It cannot carry the silent-zero baseline (fetch_venue_scrape_logs).
#
# SCRAPE_LOG_FETCH_HEADROOM covers attempts the cron table doesn't predict -- the startup
# scrape on every redeploy, and manual POST /api/scrape triggers, both of which write
# ScrapeLog rows like any other attempt.
SCRAPE_LOG_FETCH_HEADROOM = 2
_MAX_SCHEDULED_RUNS_PER_DAY = max(len(hours) for hours in CRON_HOURS.values())
RECENT_SCRAPE_LOG_LIMIT = (
    BASELINE_WINDOW_DAYS * _MAX_SCHEDULED_RUNS_PER_DAY * SCRAPE_LOG_FETCH_HEADROOM
)


async def fetch_venue_scrape_logs(
    session: AsyncSession, venue_id: int, *, now: datetime
) -> list[ScrapeLog]:
    """The ScrapeLog rows ``evaluate_venue_health`` needs for one venue, as of ``now``.

    Two queries, not one, and the split is load-bearing.

    The first is recent history, ordered ``started_at`` DESC (matching the
    ``ix_scrape_logs_venue_id_started_at`` composite index) and capped at
    RECENT_SCRAPE_LOG_LIMIT rows with **no lower time bound**. That is what makes row 0
    always the true most recent attempt however old it is, so a venue silent for months
    still resolves to a real "stale"/"critical" verdict instead of misreporting "unknown";
    a ``started_at >= cutoff`` filter would return nothing at all for precisely the venue
    that most needs the alarm. The cap is a safety valve on result size, never the thing
    deciding which window the evaluator sees.

    The second fetches the venue's most recent nonzero-events success inside the baseline
    window directly, because the row cap cannot promise to reach it: unscheduled attempts
    are unbounded (RUN_STARTUP_SCRAPE writes a full round on every redeploy, and POST
    /api/scrape is unauthenticated), so any fixed row count can be pushed past by churn.
    It is fetched rather than inferred because the failure it prevents is the inverted
    one -- a truncated history reads as "this venue never shows events, so its zeros are
    normal" and reports ok for a venue sitting behind a fresh bot wall.

    ``now`` bounds both queries (``started_at <= now``), so a caller evaluating as of an
    earlier instant is handed a row set the evaluator's own ``started_at > now``
    exclusion can work over consistently.
    """
    logs = list(
        (
            await session.execute(
                select(ScrapeLog)
                .where(ScrapeLog.venue_id == venue_id, ScrapeLog.started_at <= now)
                .order_by(ScrapeLog.started_at.desc())
                .limit(RECENT_SCRAPE_LOG_LIMIT)
            )
        ).scalars().all()
    )

    baseline_cutoff = now - timedelta(days=BASELINE_WINDOW_DAYS)
    baseline_row = (
        await session.execute(
            select(ScrapeLog)
            .where(
                ScrapeLog.venue_id == venue_id,
                ScrapeLog.status == "success",
                ScrapeLog.events_found > 0,
                ScrapeLog.started_at >= baseline_cutoff,
                ScrapeLog.started_at <= now,
            )
            .order_by(ScrapeLog.started_at.desc())
            .limit(1)
        )
    ).scalars().first()
    # Identity, not equality: both queries run in one session, so SQLAlchemy's identity
    # map returns the same object for a row the capped fetch already had. Appending a
    # duplicate would corrupt the consecutive-window slice.
    if baseline_row is not None and not any(row is baseline_row for row in logs):
        logs.append(baseline_row)
    return logs


async def fetch_judged_venues(session: AsyncSession) -> list[Venue]:
    """Every venue whose scrape history is judged, ordered by city then name.

    Manual (promoter) venues are left out: they are never scraped -- ``scrape_all``
    excludes them -- so they have no history to judge and would only ever read
    "unknown" (or "stale"). Leaving them out here rather than in each caller is what
    keeps the endpoint and the alerts judging the same set of venues.
    """
    return list(
        (
            await session.execute(
                select(Venue)
                .where(Venue.scraper_type != MANUAL_SCRAPER_TYPE)
                .order_by(Venue.city, Venue.name)
            )
        ).scalars().all()
    )


async def evaluate_scrape_health(
    session: AsyncSession, *, now: datetime
) -> list[ScrapeHealthVerdict]:
    """The scrape-health verdict of every judged venue as of ``now``.

    Staleness is evaluated only when settings.ENABLE_SCHEDULER is on: it is meaningful
    only when something is scheduled to keep venues fresh, and a freshly seeded dev
    database or a region not yet switched on would otherwise read every venue
    "critical". The setting is read here, once for both callers, so an alert can never
    call a venue broken while the endpoint calls it ok.

    One query pair per venue, not one windowed query over all of them. Issue #86 asks
    for "one query over the recent log window"; that wording is not followed, because
    both single-query forms are worse here -- measured on a 21-venue database at 11K and
    110K scrape_logs rows:

    - A *time*-windowed single query breaks the staleness signal: bounding by
      ``started_at >= now - 30d`` returns nothing for a venue last scraped 45 days ago,
      so the evaluator reports "unknown" for precisely the venue that should read
      "critical/stale".
    - A window-function single query (``row_number() OVER (PARTITION BY venue_id)``)
      keeps the semantics but reads the whole table: 2929 shared buffers vs 727 for the
      equivalent LATERAL, growing with scrape_logs, which is never pruned.

    The loop costs one round trip per query, each flat under table growth: the
    per-venue index scan measured 0.115ms at 11K rows and 0.182ms at 110K, since the
    composite (venue_id, started_at DESC) index makes the cost index depth plus the row
    cap. End to end over loopback at 110K rows, 22 round trips took a median 4.47ms
    against 3.64ms for a single LATERAL query; the baseline query since doubles the round
    trips (43 for 21 venues). If venue count ever makes that matter, the fix is
    ``venues JOIN LATERAL (SELECT ... WHERE venue_id = v.id ORDER BY started_at DESC
    LIMIT n) ON true``, which EXPLAIN shows performs the identical per-venue index scans
    in one round trip.
    """
    verdicts = []
    for venue in await fetch_judged_venues(session):
        logs = await fetch_venue_scrape_logs(session, venue.id, now=now)
        verdicts.append(
            evaluate_venue_health(
                venue, logs, now=now, evaluate_staleness=settings.ENABLE_SCHEDULER
            )
        )
    return verdicts
