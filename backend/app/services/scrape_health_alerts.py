"""
Scrape-health alerts sent at the end of every scrape run (issue #86 part 2).

Role: Every scrape trigger (the startup scrape, the in-app APScheduler jobs and
``POST /api/scrape``) goes through ``app.services.scrape_run.scrape_and_alert``. Which
trigger runs on a deployment's cadence is configuration: upstream's production calls
``POST /api/scrape`` from Cloud Scheduler on ``0 */6 * * *`` UTC with the in-app scheduler
off, while a deployment without an external scheduler scrapes on startup and on the
in-app schedule. When a run ends, successfully or not, ``scrape_and_alert`` calls
``alert_after_scrape``, which:

1. evaluates every judged venue with the same shared query, pure evaluator and
   staleness setting ``GET /api/v1/health/scrapers`` uses
   (``app.services.scrape_health_query``), so the two surfaces never disagree;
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

"Broken" is ``ScrapeHealthVerdict.is_broken`` (warning or critical; never-scraped
``unknown`` is deliberately not broken -- see ``BROKEN_STATUSES``).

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
from app.services.scrape_health import STATUSES, ScrapeHealthVerdict
from app.services.scrape_health_query import evaluate_scrape_health
from app.site_config import load_site_config

logger = logging.getLogger(__name__)

# --- Constants ---

# The alert step runs inline, after the scrape result is computed and before the
# response is returned, rather than as a background task: Cloud Run throttles a
# container's CPU once its response is sent, so work scheduled after the response may
# stall until the next request, which here is six hours away. Its usual cost is a few
# milliseconds of queries. The queries are bounded here; each webhook post is bounded
# by send_alert itself (10 s), so the worst case is 30 s against a scrape that already
# runs for minutes under Cloud Run's 300 s request limit. Bounding the posts one by
# one, not under a shared deadline, keeps a slow transition post from cancelling the
# digest after it, whose claim is already committed.
QUERY_TIMEOUT_SECONDS = 10.0


# --- State ---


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
        broken = verdict.is_broken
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


async def claim_daily_digest(session: AsyncSession, *, now: datetime) -> Optional[date]:
    """Claim the digest for ``now``'s market calendar day. Returns that day for exactly
    one caller and None for every other.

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
    return claimed.scalar_one_or_none()


# --- Formatting ---


def _detail(verdict: ScrapeHealthVerdict) -> str:
    # detail is None when a failed attempt stored no error message.
    return verdict.detail or "no error message recorded"


def _line(verdict: ScrapeHealthVerdict) -> str:
    return f"{verdict.venue_slug} [{verdict.status}/{verdict.signal}] {_detail(verdict)}"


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
    summary = ", ".join(f"{counts[status]} {status}" for status in STATUSES)
    lines = [f"{site_name} scrape-health digest for {day.isoformat()}: {summary}"]
    broken = sorted(
        (v for v in verdicts if v.is_broken), key=lambda v: v.status != "critical"
    )
    lines += [_line(v) for v in broken]
    return "\n".join(lines)


# --- Entry points ---


async def collect_scrape_health_alerts(
    session_factory: Callable[[], AsyncSession], *, now: Optional[datetime] = None
) -> list[str]:
    """Evaluate, record transitions, claim the digest and commit; return the messages
    to send (the transition alert first, then the digest), possibly none. Raises on
    any failure.

    Staleness follows settings.ENABLE_SCHEDULER, read inside evaluate_scrape_health
    for both this and GET /api/v1/health/scrapers, so the two never disagree.
    """
    now = now or datetime.utcnow()
    site_name = load_site_config().site.name
    async with session_factory() as session:
        verdicts = await evaluate_scrape_health(session, now=now)
        broke, recovered = await record_transitions(session, verdicts, now=now)
        digest_day = await claim_daily_digest(session, now=now)
        await session.commit()

    messages = []
    if broke or recovered:
        messages.append(format_transitions(site_name, broke, recovered))
    if digest_day is not None:
        messages.append(format_digest(site_name, digest_day, verdicts))
    return messages


async def alert_after_scrape(session_factory: Callable[[], AsyncSession]) -> None:
    """Collect this run's messages under QUERY_TIMEOUT_SECONDS and send them (each
    post bounded by send_alert). Never raises.

    Nothing here may turn the scrape's result into a failure: an exception is reported
    and swallowed, a timeout is logged and swallowed. State is committed before any
    message is sent, so a send that fails or is cut off is not retried (at-most-once);
    GET /api/v1/health/scrapers remains the system of record.
    """
    try:
        messages = await asyncio.wait_for(
            collect_scrape_health_alerts(session_factory), QUERY_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        logger.warning("[scrape-health] evaluation cut off after %.0fs", QUERY_TIMEOUT_SECONDS)
        return
    except Exception as exc:
        report_error(exc, where="services.scrape_health_alerts")
        return

    for text in messages:
        await send_alert(text)
