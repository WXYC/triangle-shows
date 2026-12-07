"""Every scrape trigger runs the scrape-health alerts, once per run.

A deployment can scrape three ways: the startup scrape (RUN_STARTUP_SCRAPE), the in-app
APScheduler jobs (ENABLE_SCHEDULER) and POST /api/scrape. Alerts first rode on the
endpoint alone, so a deployment that scrapes only on startup or on the in-app schedule
(the WXYC fork on Railway calls nothing on POST /api/scrape) never sent one. All three
now go through app.services.scrape_run.scrape_and_alert, and these tests pin that each
of them reaches the alert step exactly once per run, on the failure path too.

The scrape and the alert evaluation are both stubbed: ScrapeManager.scrape_all records
the call, and collect_scrape_health_alerts (which alert_after_scrape looks up at call
time) counts the alert step and returns no messages, so nothing is sent.
"""

import asyncio

import pytest

import app.main as app_main
from app import scheduler as scheduler_module
from app.scrapers.manager import ScrapeManager
from app.services import scrape_health_alerts


async def _run_startup(client):
    await app_main._startup_scrape()  # swallows a failed scrape by design


async def _run_ticketmaster_job(client):
    await scheduler_module.scrape_ticketmaster_job()


async def _run_indie_job(client):
    await scheduler_module.scrape_indie_job()


async def _run_endpoint(client):
    response = await client.post("/api/scrape")
    if response.status_code != 200:
        raise RuntimeError(f"POST /api/scrape returned {response.status_code}")


TRIGGERS = {
    "startup": (_run_startup, False),
    "scheduler-ticketmaster": (_run_ticketmaster_job, True),
    "scheduler-indie": (_run_indie_job, True),
    "post-api-scrape": (_run_endpoint, True),
}


@pytest.fixture
def calls(monkeypatch, _sessionmaker):
    """Stub the scrape and the alert evaluation, and point every trigger's session
    factory at the test database. Returns the shared call log."""
    log: dict[str, list] = {"scrape": [], "alert": [], "fail": [False]}

    async def _scrape_all(self, scraper_types=None, exclude_scraper_types=None):
        log["scrape"].append((scraper_types, exclude_scraper_types))
        if log["fail"][0]:
            raise RuntimeError("scrape exploded")
        return []

    async def _collect(session_factory, *, now=None):
        log["alert"].append(session_factory)
        return []

    monkeypatch.setattr(ScrapeManager, "scrape_all", _scrape_all)
    monkeypatch.setattr(scrape_health_alerts, "collect_scrape_health_alerts", _collect)
    monkeypatch.setattr(app_main, "async_session", _sessionmaker)
    monkeypatch.setattr(scheduler_module, "async_session", _sessionmaker)
    monkeypatch.setattr("app.database.async_session", _sessionmaker)
    monkeypatch.setattr(app_main, "report_error", lambda exc, **kw: None)
    return log


@pytest.mark.parametrize("trigger", TRIGGERS)
@pytest.mark.parametrize("scrape_fails", [False, True], ids=["scrape-ok", "scrape-raises"])
async def test_each_trigger_runs_the_alert_step_once_per_scrape(
    client, calls, trigger, scrape_fails
):
    run, propagates_failure = TRIGGERS[trigger]
    calls["fail"][0] = scrape_fails

    if scrape_fails and propagates_failure:
        with pytest.raises(RuntimeError, match="scrape exploded|returned 500"):
            await run(client)
    else:
        await run(client)

    assert len(calls["scrape"]) == 1, "the trigger should scrape exactly once"
    assert len(calls["alert"]) == 1, (
        f"{trigger} must run the scrape-health alert step exactly once per scrape"
    )


@pytest.mark.parametrize(
    "run, expected",
    [
        (_run_ticketmaster_job, (["ticketmaster"], None)),
        (_run_indie_job, (None, ["ticketmaster"])),
        (_run_startup, (None, None)),
        (_run_endpoint, (None, None)),
    ],
    ids=["scheduler-ticketmaster", "scheduler-indie", "startup", "post-api-scrape"],
)
async def test_each_trigger_keeps_its_venue_selection(client, calls, run, expected):
    """Routing through one shared run must not change which venues a trigger scrapes."""
    await run(client)

    assert calls["scrape"] == [expected]


async def test_a_cancelled_scrape_skips_the_alert_step(calls, _sessionmaker, monkeypatch):
    """Shutdown cancels an in-flight startup scrape. A cancelled run is not judged: the
    alert step would commit state for a half-done run and then try to post from a
    process that is exiting, where a lost post is never re-sent (at-most-once)."""
    from app.services.scrape_run import scrape_and_alert

    started = asyncio.Event()

    async def _hang(self, scraper_types=None, exclude_scraper_types=None):
        started.set()
        await asyncio.sleep(3600)

    monkeypatch.setattr(ScrapeManager, "scrape_all", _hang)

    task = asyncio.create_task(scrape_and_alert(_sessionmaker))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert calls["alert"] == []
