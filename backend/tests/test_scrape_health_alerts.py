"""Tests for the scrape-health alerts POST /api/scrape sends when a run ends (issue #86 part 2).

Production never runs the in-app scheduler (ENABLE_SCHEDULER is false everywhere): GCP
Cloud Scheduler calls POST /api/scrape every six hours, so the end of that request is
where health transitions are detected and alerted, and the first run of each market
calendar day also sends the daily digest.

Three things are pinned here:

* transitions are detected against persisted per-venue state, once per transition, even
  when two runs overlap;
* the daily digest is claimed atomically, once per market day, even when two runs race;
* nothing in the alert path can fail, or materially slow, the scrape response.
"""

import asyncio
import time
from datetime import date, datetime, timedelta

import pytest

import app.services.scrape_health_alerts as alerts
from app.market_time import market_date_of
from app.models import ScrapeLog
from app.services.scrape_health import ScrapeHealthVerdict
from tests.conftest import FAKE_KEY, TM_URL

# --- Fixtures and helpers ---


@pytest.fixture
def make_venue(make_venue):
    """The shared factory defaults to a manual venue, which scrape-health never judges
    (scrape_all never scrapes one), so default to a scraped type here instead."""

    async def _make(**overrides):
        overrides.setdefault("scraper_type", "venuepilot")
        return await make_venue(**overrides)

    return _make


@pytest.fixture
def sent(monkeypatch):
    """Capture every alert text instead of posting it."""
    texts: list[str] = []

    async def _capture(text: str) -> None:
        texts.append(text)

    monkeypatch.setattr(alerts, "send_alert", _capture)
    return texts


def _add_log(session, venue, *, started_at, status="success", events_found=5, error_message=None):
    session.add(
        ScrapeLog(
            venue_id=venue.id,
            scraper_type=venue.scraper_type,
            status=status,
            events_found=events_found,
            error_message=error_message,
            started_at=started_at,
            finished_at=started_at + timedelta(seconds=5),
        )
    )


def _verdict(slug: str, status: str, signal=None, detail=None) -> ScrapeHealthVerdict:
    return ScrapeHealthVerdict(
        venue_slug=slug,
        status=status,
        signal=signal,
        detail=detail,
        last_success_at=None,
        last_attempt_at=None,
    )


@pytest.fixture
def scrape_endpoint(monkeypatch, _sessionmaker):
    """POST /api/scrape with the scrapers stubbed out and app.database.async_session
    pointed at the test database, so a test controls ScrapeLog directly and the request
    exercises only the endpoint's own end-of-run work."""
    from app.scrapers.manager import ScrapeManager

    async def _no_scrape(self, scraper_types=None):
        self.last_reclassify = None
        return [{"venue": "stub", "status": "success"}]

    monkeypatch.setattr(ScrapeManager, "scrape_all", _no_scrape)
    monkeypatch.setattr("app.database.async_session", _sessionmaker)


# --- Market day boundary ---


@pytest.mark.parametrize(
    ("utc_instant", "market_day"),
    [
        # Triangle is America/New_York: 04:59 UTC on Dec 8 is still Dec 7 in Chapel Hill.
        (datetime(2026, 12, 8, 4, 59), date(2026, 12, 7)),
        (datetime(2026, 12, 8, 5, 0), date(2026, 12, 8)),
        # Daylight time moves the boundary to 04:00 UTC.
        (datetime(2026, 7, 8, 3, 59), date(2026, 7, 7)),
        (datetime(2026, 7, 8, 4, 0), date(2026, 7, 8)),
    ],
)
def test_market_date_of_reads_naive_utc_in_the_market_zone(utc_instant, market_day):
    assert market_date_of(utc_instant) == market_day


# --- Transition detection ---


async def test_a_venue_seen_for_the_first_time_sets_a_baseline_without_alerting(session):
    """The first evaluation after deploy (or after a venue is added) has nothing to
    compare against. Alerting on it would page once for every already-broken venue on
    the day this ships; the daily digest is where standing breakage is reported."""
    broke, recovered = await alerts.record_transitions(
        session,
        [_verdict("a", "critical", "consecutive_failures", "boom"), _verdict("b", "ok")],
        now=datetime(2026, 12, 7, 12),
    )
    await session.commit()

    assert (broke, recovered) == ([], [])


async def test_only_a_change_between_broken_and_not_broken_is_a_transition(session):
    now = datetime(2026, 12, 7, 12)
    await alerts.record_transitions(
        session,
        [_verdict("breaks", "ok"), _verdict("recovers", "warning"), _verdict("stays", "critical")],
        now=now,
    )
    await session.commit()

    broke, recovered = await alerts.record_transitions(
        session,
        [
            _verdict("breaks", "critical", "consecutive_failures", "boom"),
            _verdict("recovers", "unknown"),
            # warning -> critical is still broken: no new page.
            _verdict("stays", "warning", "silent_zero"),
        ],
        now=now + timedelta(hours=6),
    )
    await session.commit()

    assert [v.venue_slug for v in broke] == ["breaks"]
    assert [v.venue_slug for v in recovered] == ["recovers"]

    # Recorded: the same verdicts again are not a transition a second time.
    assert await alerts.record_transitions(
        session,
        [_verdict("breaks", "critical"), _verdict("recovers", "ok"), _verdict("stays", "critical")],
        now=now + timedelta(hours=12),
    ) == ([], [])


async def test_two_overlapping_runs_report_one_transition_once(_sessionmaker):
    """Cloud Scheduler plus a hand-triggered scrape, or two instances, can finish at the
    same moment. The conditional UPDATE serializes them on the venue's row, so only the
    run whose write actually flips the state reports it."""
    now = datetime(2026, 12, 7, 12)
    async with _sessionmaker() as setup:
        await alerts.record_transitions(setup, [_verdict("v", "ok")], now=now)
        await setup.commit()

    async def _run():
        async with _sessionmaker() as run_session:
            result = await alerts.record_transitions(
                run_session, [_verdict("v", "critical", "stale", "x")], now=now
            )
            await run_session.commit()
            return result

    first, second = await asyncio.gather(_run(), _run())
    assert sorted([len(first[0]), len(second[0])]) == [0, 1]


# --- Daily digest claim ---


async def test_the_digest_is_claimed_once_per_market_day(session):
    evening = datetime(2026, 12, 8, 1, 0)  # Dec 7, 20:00 EST
    assert await alerts.claim_daily_digest(session, now=evening) is True
    await session.commit()

    # Still Dec 7 in the market zone, though Dec 8 in UTC.
    assert await alerts.claim_daily_digest(session, now=datetime(2026, 12, 8, 4, 30)) is False
    # First run after market midnight.
    assert await alerts.claim_daily_digest(session, now=datetime(2026, 12, 8, 6, 0)) is True
    await session.commit()


async def test_two_concurrent_runs_claim_the_digest_exactly_once(_sessionmaker):
    """The claim is the table's primary key, not an in-memory flag, so two runs racing
    (two instances, or a restart mid-run) cannot both win, and a restart cannot forget
    that today's digest already went out."""
    now = datetime(2026, 12, 7, 12)

    async def _claim():
        async with _sessionmaker() as run_session:
            claimed = await alerts.claim_daily_digest(run_session, now=now)
            await run_session.commit()
            return claimed

    results = await asyncio.gather(*(_claim() for _ in range(4)))
    assert sorted(results) == [False, False, False, True]


# --- End of POST /api/scrape ---


async def test_the_first_scrape_of_the_day_sends_the_digest_and_later_ones_do_not(
    client, session, make_venue, sent, scrape_endpoint
):
    venue = await make_venue(slug="motorco", name="Motorco")
    now = datetime.utcnow()
    for hours_ago in (18, 12, 6):
        _add_log(session, venue, started_at=now - timedelta(hours=hours_ago))
    await session.commit()

    first = await client.post("/api/scrape")
    assert first.status_code == 200
    assert first.json()["results"] == [{"venue": "stub", "status": "success"}]
    assert len(sent) == 1
    assert "digest" in sent[0] and "1 ok" in sent[0]

    second = await client.post("/api/scrape")
    assert second.status_code == 200
    assert len(sent) == 1, "a second run on the same market day must not resend the digest"


async def test_a_venue_that_breaks_between_runs_is_alerted_with_the_scrubbed_detail(
    client, session, make_venue, sent, scrape_endpoint
):
    venue = await make_venue(slug="red-hat", name="Red Hat", scraper_type="ticketmaster")
    now = datetime.utcnow()
    for hours_ago in (18, 12, 6):
        _add_log(session, venue, started_at=now - timedelta(hours=hours_ago, minutes=1))
    await session.commit()

    await client.post("/api/scrape")  # baseline + the day's digest
    sent.clear()

    for minutes_ago in (3, 2, 1):
        _add_log(
            session,
            venue,
            started_at=now - timedelta(minutes=minutes_ago),
            status="failed",
            error_message=f"Client error '401 Unauthorized' for url '{TM_URL}'",
        )
    await session.commit()

    response = await client.post("/api/scrape")

    assert response.status_code == 200
    assert len(sent) == 1
    assert "BROKE: red-hat" in sent[0]
    assert "401 Unauthorized" in sent[0]
    assert FAKE_KEY not in sent[0], "alerts must use the evaluator's scrubbed detail"


async def test_a_failing_alert_path_never_fails_the_scrape(
    client, monkeypatch, scrape_endpoint
):
    async def _explode(*args, **kwargs):
        raise RuntimeError("database went away")

    monkeypatch.setattr(alerts, "collect_scrape_health_alerts", _explode)

    response = await client.post("/api/scrape")

    assert response.status_code == 200
    assert response.json()["results"] == [{"venue": "stub", "status": "success"}]


async def test_a_slow_evaluation_is_cut_off_at_its_timeout(client, monkeypatch, scrape_endpoint):
    async def _hang(*args, **kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(alerts, "collect_scrape_health_alerts", _hang)
    monkeypatch.setattr(alerts, "QUERY_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    response = await client.post("/api/scrape")

    assert response.status_code == 200
    assert time.monotonic() - started < 5


async def test_a_hanging_webhook_post_does_not_starve_the_next_one(monkeypatch):
    """Each message has its own bound. httpx's 10 s timeout is per phase (connect,
    write, read), so one slow post can take well past 10 s; under a single shared
    deadline it would cancel the digest that follows it, after the day's claim was
    already committed."""

    async def _collect(session_factory, *, now=None):
        return ["transitions", "digest"]

    delivered: list[str] = []

    async def _send(text):
        if text == "transitions":
            await asyncio.sleep(30)
        delivered.append(text)

    monkeypatch.setattr(alerts, "collect_scrape_health_alerts", _collect)
    monkeypatch.setattr(alerts, "send_alert", _send)
    monkeypatch.setattr(alerts, "SEND_TIMEOUT_SECONDS", 0.2)

    started = time.monotonic()
    await alerts.alert_after_scrape(lambda: None)

    assert delivered == ["digest"]
    assert time.monotonic() - started < 5


async def test_a_failed_scrape_still_runs_the_alert_path(
    client, session, make_venue, monkeypatch, sent, _sessionmaker
):
    """A scrape that raises wholesale (a scraper import error, say) still gets judged
    and still sends the day's digest, so a run of failures does not also silence the
    one daily message whose absence would otherwise be the only clue. The response is
    still the scrape's 500."""
    from app.scrapers.manager import ScrapeManager

    await make_venue(slug="motorco")
    await session.commit()

    async def _boom(self, scraper_types=None):
        raise RuntimeError("scraper import failed")

    monkeypatch.setattr(ScrapeManager, "scrape_all", _boom)
    monkeypatch.setattr("app.database.async_session", _sessionmaker)
    monkeypatch.setattr("app.main.report_error", lambda exc, **kw: None)

    response = await client.post("/api/scrape")

    assert response.status_code == 500
    assert len(sent) == 1 and "digest" in sent[0]


@pytest.mark.parametrize("scheduler_enabled", [True, False])
async def test_staleness_follows_the_same_setting_as_the_endpoint(
    client, session, make_venue, monkeypatch, sent, scheduler_enabled
):
    """The alerts and GET /api/v1/health/scrapers must agree: an alert saying a venue
    broke while the endpoint reports it ok leaves an operator unable to tell which is
    wrong. So staleness is gated by the same setting on both surfaces."""
    from app.config import settings

    monkeypatch.setattr(settings, "ENABLE_SCHEDULER", scheduler_enabled)
    venue = await make_venue(slug="forgotten")
    _add_log(session, venue, started_at=datetime.utcnow() - timedelta(days=10))
    await session.commit()

    endpoint = (await client.get("/api/v1/health/scrapers")).json()
    await alerts.alert_after_scrape(alerts_session_factory(session))

    expected = "critical" if scheduler_enabled else "ok"
    assert endpoint[0]["status"] == expected
    assert f"1 {expected}" in sent[0]


# --- Message formatting ---


def test_the_digest_lists_every_broken_venue_and_counts_the_rest():
    text = alerts.format_digest(
        "Triangle Shows",
        date(2026, 12, 7),
        [
            _verdict("cats-cradle", "ok"),
            _verdict("motorco", "critical", "consecutive_failures", "HTTP 403"),
            _verdict("local-506", "warning", "silent_zero", "possible bot wall or markup change"),
            _verdict("new-venue", "unknown", None, "no scrape has ever run for this venue"),
        ],
    )

    assert text.splitlines()[0] == (
        "Triangle Shows scrape-health digest for 2026-12-07: "
        "1 ok, 1 warning, 1 critical, 1 unknown"
    )
    assert "critical: motorco [consecutive_failures] HTTP 403" in text
    assert "warning: local-506 [silent_zero] possible bot wall or markup change" in text
    assert "cats-cradle" not in text and "new-venue" not in text


def alerts_session_factory(session):
    """A session factory handing out the test's own session, for calling the alert
    path directly without going through POST /api/scrape."""
    import contextlib

    @contextlib.asynccontextmanager
    async def _factory():
        yield session

    return _factory


def test_a_failure_with_no_stored_message_does_not_render_none():
    verdict = _verdict("cats-cradle", "critical", "consecutive_failures", None)

    transitions = alerts.format_transitions("Triangle Shows", [verdict], [])
    digest = alerts.format_digest("Triangle Shows", date(2026, 12, 7), [verdict])

    for text in (transitions, digest):
        assert "None" not in text
        assert "no error message recorded" in text


def test_the_transition_alert_names_each_venue_and_direction():
    text = alerts.format_transitions(
        "Triangle Shows",
        [_verdict("motorco", "critical", "stale", "venue not being scraped at all")],
        [_verdict("local-506", "ok")],
    )

    assert text.splitlines() == [
        "Triangle Shows scrape health: 2 change(s)",
        "BROKE: motorco [critical/stale] venue not being scraped at all",
        "RECOVERED: local-506 (now ok)",
    ]
