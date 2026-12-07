"""
Scrape-health alerts sent at the end of every POST /api/scrape run (issue #86 part 2).

Role: Production never runs the in-app APScheduler (ENABLE_SCHEDULER is false in
cloudbuild.yaml, backend/.env.example and config.py). GCP Cloud Scheduler job
``triangle-shows-scrape`` calls ``POST /api/scrape`` on ``0 */6 * * *`` UTC, so the end
of that request is the one place that runs on the production cadence. When a run's
scrape result is in hand, ``app.main.trigger_scrape`` calls ``alert_after_scrape``, which:

1. evaluates every judged venue with the same shared query and pure evaluator
   ``GET /api/v1/health/scrapers`` uses (``app.services.scrape_health_query``);
2. records each venue's broken/not-broken state in ``scrape_health_states`` and alerts
   on the venues whose state this run flipped (BROKE / RECOVERED);
3. on the first run of the market calendar day, claims that day in
   ``scrape_health_digests`` and sends the digest: a count by status plus every venue
   that is currently warning or critical.

Persisted state, not a replay or an in-memory flag, because both questions have to
survive overlapping runs (a hand-triggered scrape during Cloud Scheduler's, or two
instances) and restarts (Cloud Run scales to zero between runs). Each answer is one
atomic statement: a conditional UPDATE that only the flipping run matches, and an
INSERT ... ON CONFLICT DO NOTHING on the day's primary key that only one run lands.

"Broken" is warning or critical. ``unknown`` (a venue with no scrape history yet) is
deliberately on the not-broken side: never-scraped is not broken, and grouping it with
broken would page once for every venue added to venues.toml in the window before its
first scrape. A venue whose scrapes actually fail is unaffected, because failed
attempts are visible rows and it reaches critical on the consecutive-failure signal.

Every alert line uses the evaluator's ``detail``, which is already scrubbed of any
query string (``scrub_error_message``) — never ``ScrapeLog.error_message`` itself — and
``send_alert`` redacts again on the way out.

Requires: an async session factory (``app.database.async_session``), app.models
(ScrapeHealthState, ScrapeHealthDigest), app.market_time, app.observability.send_alert.
"""

import asyncio
import logging
from collections import Counter
from datetime import date, datetime
from typing import Callable, Optional, Sequence

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.market_time import market_date_of
from app.models import ScrapeHealthDigest, ScrapeHealthState
from app.observability import report_error, send_alert
from app.services.scrape_health import ScrapeHealthVerdict
from app.services.scrape_health_query import evaluate_scrape_health
from app.site_config import load_site_config

logger = logging.getLogger(__name__)

# --- Constants ---

BROKEN_STATUSES = frozenset({"warning", "critical"})

# The whole alert step (evaluation, state writes, up to two webhook posts) is cut off
# after this long. It runs inline, after the scrape result is computed and before the
# response is returned, rather than as a background task: Cloud Run throttles a
# container's CPU once its response is sent, so work scheduled after the response may
# stall until the next request, which here is six hours away. Typical cost is a few
# milliseconds of queries; the ceiling is two webhook posts at send_alert's own 10 s
# timeout, so 20 s bounds the worst case against a scrape that already runs for minutes
# under Cloud Run's 300 s request limit.
ALERT_TIMEOUT_SECONDS = 20.0

_STATUS_ORDER = ("ok", "warning", "critical", "unknown")


# --- State ---


def _is_broken(verdict: ScrapeHealthVerdict) -> bool:
    return verdict.status in BROKEN_STATUSES


async def record_transitions(
    session: AsyncSession, verdicts: Sequence[ScrapeHealthVerdict], *, now: datetime
) -> tuple[list[ScrapeHealthVerdict], list[ScrapeHealthVerdict]]:
    """Record each verdict's broken/not-broken state; return (broke, recovered).

    A venue with no stored state is recorded as a baseline and reported as neither:
    there is nothing to compare it with, and the daily digest already covers standing
    breakage. Otherwise the UPDATE matches only when the stored state differs, and
    Postgres re-checks that condition after waiting on a concurrent writer's row lock,
    so when two runs race only the one whose write flips the row sees it returned.

    Does not commit: the caller commits once, before sending anything.
    """
    broke: list[ScrapeHealthVerdict] = []
    recovered: list[ScrapeHealthVerdict] = []
    for verdict in verdicts:
        broken = _is_broken(verdict)
        inserted = await session.execute(
            insert(ScrapeHealthState)
            .values(venue_slug=verdict.venue_slug, is_broken=broken, changed_at=now)
            .on_conflict_do_nothing(index_elements=[ScrapeHealthState.venue_slug])
            .returning(ScrapeHealthState.venue_slug)
        )
        if inserted.first() is not None:
            continue
        flipped = await session.execute(
            update(ScrapeHealthState)
            .where(
                ScrapeHealthState.venue_slug == verdict.venue_slug,
                ScrapeHealthState.is_broken != broken,
            )
            .values(is_broken=broken, changed_at=now)
            .returning(ScrapeHealthState.venue_slug)
        )
        if flipped.first() is not None:
            (broke if broken else recovered).append(verdict)
    return broke, recovered


async def claim_daily_digest(session: AsyncSession, *, now: datetime) -> bool:
    """Claim the digest for ``now``'s market calendar day; True for exactly one caller.

    The day boundary is the region's market timezone (site.timezone, the same zone
    app.cadence's cron hours are read in), not UTC, which rolls over mid-evening in
    the Triangle. Does not commit.
    """
    claimed = await session.execute(
        insert(ScrapeHealthDigest)
        .values(digest_date=market_date_of(now), claimed_at=now)
        .on_conflict_do_nothing(index_elements=[ScrapeHealthDigest.digest_date])
        .returning(ScrapeHealthDigest.digest_date)
    )
    return claimed.first() is not None


# --- Formatting ---


def _line(verdict: ScrapeHealthVerdict) -> str:
    return f"{verdict.venue_slug} [{verdict.status}/{verdict.signal}] {verdict.detail}"


def format_transitions(
    site_name: str,
    broke: Sequence[ScrapeHealthVerdict],
    recovered: Sequence[ScrapeHealthVerdict],
) -> str:
    """The text of one run's transition alert, prefixed with site.name so several
    regions can share one ops channel."""
    lines = [f"{site_name} scrape health: {len(broke) + len(recovered)} change(s)"]
    lines += [f"BROKE: {_line(v)}" for v in broke]
    lines += [f"RECOVERED: {v.venue_slug} (now {v.status})" for v in recovered]
    return "\n".join(lines)


def format_digest(site_name: str, day: date, verdicts: Sequence[ScrapeHealthVerdict]) -> str:
    """The daily digest: a count by status, then every broken venue, worst first.

    Sent every day, even when nothing is broken, so its absence is itself a signal
    that scrapes (or alerting) stopped.
    """
    counts = Counter(v.status for v in verdicts)
    summary = ", ".join(f"{counts[status]} {status}" for status in _STATUS_ORDER)
    lines = [f"{site_name} scrape-health digest for {day.isoformat()}: {summary}"]
    for status in ("critical", "warning"):
        lines += [
            f"{status}: {v.venue_slug} [{v.signal}] {v.detail}"
            for v in verdicts
            if v.status == status
        ]
    return "\n".join(lines)


# --- Entry points ---


async def send_scrape_health_alerts(
    session_factory: Callable[[], AsyncSession], *, now: Optional[datetime] = None
) -> None:
    """Evaluate, record, claim, commit, then send. Raises on any failure.

    Staleness is evaluated (True), unlike the endpoint, which passes
    settings.ENABLE_SCHEDULER: this runs at the end of a scrape, so something is
    evidently scheduling scrapes, and in production that something is Cloud
    Scheduler rather than the in-app scheduler the setting describes.
    """
    now = now or datetime.utcnow()
    site_name = load_site_config().site.name
    async with session_factory() as session:
        verdicts = await evaluate_scrape_health(session, now=now, evaluate_staleness=True)
        broke, recovered = await record_transitions(session, verdicts, now=now)
        digest_claimed = await claim_daily_digest(session, now=now)
        await session.commit()

    if broke or recovered:
        await send_alert(format_transitions(site_name, broke, recovered))
    if digest_claimed:
        await send_alert(format_digest(site_name, market_date_of(now), verdicts))


async def alert_after_scrape(session_factory: Callable[[], AsyncSession]) -> None:
    """Run send_scrape_health_alerts under ALERT_TIMEOUT_SECONDS. Never raises.

    The scrape's own result is already computed when this runs, and nothing here may
    turn it into a failure: an exception is reported and swallowed, a timeout is
    logged and swallowed. A cancelled run after its commit loses that run's alerts
    (and, on a digest run, that day's digest); the endpoint
    GET /api/v1/health/scrapers remains the system of record.
    """
    try:
        await asyncio.wait_for(send_scrape_health_alerts(session_factory), ALERT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.warning("[scrape-health] alerts cut off after %.0fs", ALERT_TIMEOUT_SECONDS)
    except Exception as exc:
        report_error(exc, where="services.scrape_health_alerts")
