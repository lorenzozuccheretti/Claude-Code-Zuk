from datetime import datetime, timezone

from sf_radar.ingestion.google_news import build_params, parse_google_news
from sf_radar.ingestion.rss import parse_feed
from sf_radar.ingestion.trust_api import aggregate_releases, parse_messages, release_key


def test_rss_newsroom_fixture(fixture_bytes):
    items = parse_feed("sf_newsroom", fixture_bytes("newsroom.xml"), limit=10)
    assert len(items) == 3
    first = items[0]
    assert first.url.startswith("https://www.salesforce.com/news/")
    assert first.published_at and first.published_at.tzinfo is not None
    with_body = [i for i in items if i.content]
    assert with_body, "newsroom stories carry their full text"
    assert all("<p>" not in i.content for i in with_body)


def test_google_news_strips_publisher_and_sorts(fixture_bytes):
    items = parse_google_news("gn_sfben", fixture_bytes("google_news_sfben.xml"), limit=10)
    assert len(items) == 5
    assert all(not i.title.endswith("Salesforce Ben") for i in items)
    assert all(i.publisher == "Salesforce Ben" for i in items)
    dates = [i.published_at for i in items]
    assert dates == sorted(dates, reverse=True)
    assert any("Connected Apps Are Being Replaced" in i.title for i in items)


def test_html_page_with_200_is_a_parse_error():
    import pytest

    from sf_radar.ingestion.base import ParseError

    with pytest.raises(ParseError):
        parse_feed("x", b"<html><body>Just a moment...</body></html>", limit=5)
    assert parse_feed("x", b'<?xml version="1.0"?><rss version="2.0"><channel><title>t</title></channel></rss>', 5) == []


def test_google_news_query_window():
    assert build_params("site:x.com", 14)["q"] == "site:x.com when:14d"


def test_trust_messages_fixture(fixture_bytes):
    items = parse_messages("trust_messages", fixture_bytes("trust_messages.json"), limit=10)
    assert len(items) == 3
    assert all(i.url.startswith("https://status.salesforce.com/generalmessages/") for i in items)
    assert all(i.publisher == "Salesforce Trust" for i in items)


def test_release_key_variants():
    assert release_key("Health Cloud - Spring '27 - Major Release") == ("Spring '27", "Health Cloud")
    assert release_key("Spring '27 Major Release") == ("Spring '27", "Core")
    assert release_key("Marketing Cloud Spring '27 Major Release") == ("Spring '27", "Marketing Cloud")
    assert release_key("Network Maintenance") is None


def test_aggregate_releases_window_and_filters():
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    rec = lambda name, s, e, inst, **kw: {  # noqa: E731
        "type": "release", "releaseType": "Major", "name": name,
        "plannedStartTime": s, "plannedEndTime": e, "instanceKeys": inst, **kw,
    }
    records = [
        rec("Spring '27 Major Release", "2027-02-06T03:00:00Z", "2027-02-06T08:00:00Z", ["NA1"]),
        rec("Spring '27 Major Release", "2027-02-20T03:00:00Z", "2027-02-21T08:00:00Z", ["EU5", "NA1"]),
        rec("Winter '26 Major Release", "2025-09-01T00:00:00Z", "2025-09-02T00:00:00Z", ["NA1"]),  # past
        {"type": "maintenance", "releaseType": "Other", "name": "Network Maintenance"},
    ]
    windows = aggregate_releases(records, now)
    assert len(windows) == 1
    w = windows[0]
    assert (w.release_name, w.scope, w.instances) == ("Spring '27", "Core", 2)
    assert w.first_start.day == 6 and w.last_end.day == 21
