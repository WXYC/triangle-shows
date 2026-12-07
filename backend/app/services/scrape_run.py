"""
One scrape run followed by the scrape-health alerts: the single path every trigger uses.

Role: A deployment can scrape three ways, and which ones it uses is configuration:
the startup scrape (``RUN_STARTUP_SCRAPE``, ``app.main._startup_scrape``), the in-app
APScheduler jobs (``ENABLE_SCHEDULER``, ``app.scheduler``) and ``POST /api/scrape``
(``app.main.trigger_scrape``, driven by an external scheduler such as Cloud Scheduler).
All three call ``scrape_and_alert``, so whichever of them a deployment runs, every scrape
is followed by ``alert_after_scrape`` exactly once. Alerting used to live in the endpoint
alone, which left a deployment that only scrapes on startup or on the in-app schedule
without a single alert or digest.

The alert step runs when the scrape ends, after the scrape's own session has closed, and
on its failure path too: a scrape that raises wholesale still gets judged and still sends
the day's digest. A cancelled run skips it (see scrape_and_alert). ``alert_after_scrape`` never raises, so the scrape's outcome, a result
or an exception, reaches the caller unchanged; each caller keeps its own error handling.

Requires: an async session factory (``app.database.async_session`` or a test's), passed
by the caller so each trigger keeps its own patchable reference.
"""

from typing import Awaitable, Callable, NamedTuple, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.scrapers.manager import ScrapeManager
from app.services.scrape_health_alerts import alert_after_scrape


class ScrapeRun(NamedTuple):
    """What a scrape run produced: the per-venue results and the reclassify pass."""

    results: list[dict]
    reclassified: Optional[dict]


async def scrape_and_alert(
    session_factory: Callable[[], AsyncSession],
    scrape: Optional[Callable[[ScrapeManager], Awaitable[list[dict]]]] = None,
) -> ScrapeRun:
    """Run ``scrape`` on a fresh ScrapeManager, then the scrape-health alerts.

    ``scrape`` picks the venues: every venue by default (``ScrapeManager.scrape_all``),
    or a narrower entry point such as ``ScrapeManager.scrape_indie``, so the
    venue-selection rules stay in ScrapeManager. Raises whatever the scrape raises,
    after the alerts have run.

    A cancelled run (shutdown cancelling the startup scrape) skips the alerts:
    CancelledError is not an Exception, so neither alert call below runs for it.
    Judging a half-done run from an exiting process would commit its state and then
    risk losing the post, which is never re-sent.
    """
    try:
        async with session_factory() as session:
            manager = ScrapeManager(session)
            results = await (scrape(manager) if scrape else manager.scrape_all())
            run = ScrapeRun(results, manager.last_reclassify)
    except Exception:  # not `finally`: a cancelled run must skip the alerts
        await alert_after_scrape(session_factory)
        raise
    await alert_after_scrape(session_factory)
    return run
