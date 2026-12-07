"""Tests for GET /api/v1/health/scrapers (issue #86, part 1: detection and exposure).

The evaluator itself (app.services.scrape_health) is unit-tested in isolation in
tests/test_scrape_health.py against fixed `now` instants; these tests exercise the
endpoint's own responsibilities instead: wiring real ORM rows through the evaluator,
UTCDateTime serialization, the unauthenticated-endpoint redaction contract, and the
evaluate_staleness=settings.ENABLE_SCHEDULER wiring.
"""

from datetime import datetime, timedelta

import pytest

from app.services.scrape_health_query import RECENT_SCRAPE_LOG_LIMIT
from app.models import MANUAL_SCRAPER_TYPE, ScrapeLog


@pytest.fixture
def make_venue(make_venue):
    """The shared factory defaults to a manual venue, which this endpoint excludes
    (scrape_all never scrapes one), so default to a scraped type here instead."""

    async def _make(**overrides):
        overrides.setdefault("scraper_type", "venuepilot")
        return await make_venue(**overrides)

    return _make


async def test_a_high_frequency_venue_still_sees_its_silent_zero_baseline(
    client, session, make_venue
):
    """The endpoint caps how many ScrapeLog rows it hands the evaluator. If that cap
    spans less wall-clock time than the evaluator's BASELINE_WINDOW_DAYS guard, it
    truncates the input below the history the guard needs -- and the resulting failure
    is silent and *inverted*: the guard concludes "this venue never shows events, so
    its zeros are normal" and reports ok, when the honest verdict was warning.

    This venue is scraped ~6x/day (scheduled runs plus manual POST /api/scrape
    triggers, which write ScrapeLog rows like any other attempt), so its recent zeros
    alone overflow a cap tuned only for the scheduled cadence. Its last healthy scrape
    is 28 days back -- still inside the 30-day baseline window, and so still the truth
    the verdict must reflect.
    """
    venue = await make_venue(slug="high-frequency")
    now = datetime.utcnow()

    # More zero-event successes than the endpoint's row cap, all inside the baseline
    # window, so the capped fetch cannot reach the 28-day baseline row and only the
    # dedicated baseline query can supply it.
    recent_rows = RECENT_SCRAPE_LOG_LIMIT + 10
    spacing = timedelta(days=27) / recent_rows
    for i in range(recent_rows):
        started = now - spacing * i
        session.add(
            ScrapeLog(
                venue_id=venue.id, scraper_type=venue.scraper_type, status="success",
                events_found=0, started_at=started,
                finished_at=started + timedelta(seconds=5),
            )
        )
    # The baseline: a healthy scrape 28 days ago, within BASELINE_WINDOW_DAYS but
    # older than a too-small cap would reach.
    baseline_at = now - timedelta(days=28)
    session.add(
        ScrapeLog(
            venue_id=venue.id, scraper_type=venue.scraper_type, status="success",
            events_found=9, started_at=baseline_at,
            finished_at=baseline_at + timedelta(seconds=5),
        )
    )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "high-frequency")
    assert body["status"] == "warning", (
        "the row cap truncated the history below the 30-day baseline window, so the "
        "silent-zero guard saw no normal activity and inverted the verdict to ok"
    )
    assert body["signal"] == "silent_zero"


async def test_returns_empty_list_on_an_empty_database(client):
    resp = await client.get("/api/v1/health/scrapers")
    assert resp.status_code == 200
    assert resp.json() == []


async def test_a_never_scraped_venue_reports_unknown(client, make_venue):
    venue = await make_venue(slug="never-scraped")
    resp = await client.get("/api/v1/health/scrapers")
    assert resp.status_code == 200
    body = resp.json()
    assert len(body) == 1
    assert body[0]["venue_slug"] == "never-scraped"
    assert body[0]["status"] == "unknown"
    assert body[0]["signal"] is None
    assert body[0]["last_attempt_at"] is None
    assert body[0]["last_success_at"] is None


async def test_a_healthy_venue_reports_ok(client, session, make_venue):
    venue = await make_venue(slug="healthy-venue")
    now = datetime.utcnow()
    for i in range(5):
        session.add(
            ScrapeLog(
                venue_id=venue.id,
                scraper_type=venue.scraper_type,
                status="success",
                events_found=4,
                started_at=now - timedelta(hours=6 * i),
                finished_at=now - timedelta(hours=6 * i) + timedelta(seconds=5),
            )
        )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "healthy-venue")
    assert body["status"] == "ok"
    assert body["signal"] is None
    assert body["last_attempt_at"] is not None
    assert body["last_success_at"] is not None


async def test_timestamps_are_serialized_with_an_explicit_utc_offset(client, session, make_venue):
    venue = await make_venue(slug="offset-check")
    now = datetime.utcnow()
    session.add(
        ScrapeLog(
            venue_id=venue.id,
            scraper_type=venue.scraper_type,
            status="success",
            events_found=2,
            started_at=now,
            finished_at=now,
        )
    )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "offset-check")
    assert body["last_attempt_at"].endswith(("Z", "+00:00"))
    assert body["last_success_at"].endswith(("Z", "+00:00"))


async def test_consecutive_failures_report_critical_with_a_scrubbed_detail(client, session, make_venue):
    """Raw error_message must never leave the read boundary unredacted -- this is an
    unauthenticated endpoint, and ScrapeLog.error_message can embed the Ticketmaster
    API key as a query parameter."""
    venue = await make_venue(slug="broken-venue", scraper_type="ticketmaster")
    now = datetime.utcnow()
    credential_url = (
        "Client error '401 Unauthorized' for url "
        "'https://app.ticketmaster.com/discovery/v2/events.json?apikey=LIVESECRETVALUE&city=Raleigh'"
    )
    for i in range(3):
        session.add(
            ScrapeLog(
                venue_id=venue.id,
                scraper_type=venue.scraper_type,
                status="failed",
                error_message=credential_url,
                started_at=now - timedelta(hours=6 * i),
                finished_at=now - timedelta(hours=6 * i) + timedelta(seconds=1),
            )
        )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "broken-venue")
    assert body["status"] == "critical"
    assert body["signal"] == "consecutive_failures"
    assert "LIVESECRETVALUE" not in body["detail"]
    assert "apikey" not in body["detail"]
    assert "LIVESECRETVALUE" not in resp.text


async def test_scraper_type_is_not_in_the_response(client, make_venue):
    await make_venue(slug="no-scraper-type-leak", scraper_type="ticketmaster")
    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "no-scraper-type-leak")
    assert "scraper_type" not in body


async def test_staleness_is_not_evaluated_when_the_scheduler_is_disabled(client, session, make_venue, monkeypatch):
    """settings.ENABLE_SCHEDULER defaults to False (dev/tests/a region not yet
    switched on); a venue whose only scrape is long in the past must not read
    "critical" purely because nothing was ever scheduled to keep it fresh."""
    import app.api.v1 as v1_module

    assert v1_module.settings.ENABLE_SCHEDULER is False

    venue = await make_venue(slug="old-but-fine")
    session.add(
        ScrapeLog(
            venue_id=venue.id,
            scraper_type=venue.scraper_type,
            status="success",
            events_found=2,
            started_at=datetime.utcnow() - timedelta(days=10),
            finished_at=datetime.utcnow() - timedelta(days=10),
        )
    )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "old-but-fine")
    assert body["status"] == "ok"


async def test_a_venue_stale_far_beyond_the_baseline_window_still_reports_stale(
    client, session, make_venue, monkeypatch
):
    """A venue whose last (and only) attempt is far older than the 30-day baseline
    window must still resolve its true last attempt -- ORDER BY started_at DESC
    always puts the true most-recent row first regardless of age, so a long-dead
    venue reads "critical"/"stale", not the misleading "unknown" a naive
    time-windowed query would produce."""
    from app.config import settings

    monkeypatch.setattr(settings, "ENABLE_SCHEDULER", True)

    venue = await make_venue(slug="long-dead", scraper_type="ticketmaster")
    old = datetime.utcnow() - timedelta(days=60)
    session.add(
        ScrapeLog(
            venue_id=venue.id,
            scraper_type=venue.scraper_type,
            status="success",
            events_found=3,
            started_at=old,
            finished_at=old,
        )
    )
    await session.commit()

    resp = await client.get("/api/v1/health/scrapers")
    body = next(v for v in resp.json() if v["venue_slug"] == "long-dead")
    assert body["status"] == "critical"
    assert body["signal"] == "stale"


async def test_a_manual_venue_is_not_reported(client, make_venue):
    """scrape_all never scrapes a manual (promoter) venue, so it has no scrape history
    to judge. Reporting it would show a permanent "unknown" (or "stale", once it had
    history from before it became manual) and expose a promoter the public venue list
    hides."""
    await make_venue(slug="a-promoter", scraper_type=MANUAL_SCRAPER_TYPE)
    await make_venue(slug="a-scraped-venue")

    resp = await client.get("/api/v1/health/scrapers")

    assert resp.status_code == 200
    assert [v["venue_slug"] for v in resp.json()] == ["a-scraped-venue"]
