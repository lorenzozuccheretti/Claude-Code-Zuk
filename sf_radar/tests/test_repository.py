from datetime import datetime, timedelta, timezone

from sf_radar.config import SourceConfig
from sf_radar.models import RawItem
from sf_radar.storage.repository import InsertResult

NOW = datetime(2026, 12, 11, 12, tzinfo=timezone.utc)


def _setup(repo):
    repo.sync_sources([
        SourceConfig(id="a", name="A", kind="rss", url="https://a.example/feed"),
        SourceConfig(id="b", name="B", kind="google_news", query="site:b.example"),
    ])


def item(source="a", guid="1", url="https://a.example/p/1", title="Workflow Rules retire", days_ago=0):
    return RawItem(source_id=source, guid=guid, url=url, title=title, published_at=NOW - timedelta(days=days_ago))


def test_same_url_or_guid_is_seen_once(repo):
    _setup(repo)
    assert repo.insert_item(item(), now=NOW) is InsertResult.NEW
    assert repo.insert_item(item(guid="other"), now=NOW) is InsertResult.SEEN  # same url
    assert repo.insert_item(item(url="https://a.example/p/1/?utm_source=x"), now=NOW) is InsertResult.SEEN
    assert repo.insert_item(item(url="https://a.example/p/2"), now=NOW) is InsertResult.SEEN  # same guid
    assert repo.item_counts() == {"new": 1}


def test_same_headline_from_another_source_is_duplicate(repo):
    _setup(repo)
    repo.insert_item(item(), now=NOW)
    res = repo.insert_item(
        item(source="b", guid="g", url="https://news.google.com/x", title="Workflow  RULES retire!"), now=NOW
    )
    assert res is InsertResult.DUPLICATE
    dup = repo.items_by_status("duplicate")[0]
    assert dup["duplicate_of"] == repo.items_by_status("new")[0]["id"]


def test_old_headline_outside_window_is_new_again(repo):
    _setup(repo)
    repo.insert_item(item(days_ago=100), now=NOW)
    res = repo.insert_item(item(source="b", guid="g", url="https://news.google.com/x"), now=NOW)
    assert res is InsertResult.NEW


def test_source_health_counters(repo):
    _setup(repo)
    assert repo.record_source_failure("a", "HTTP 403") == 1
    assert repo.record_source_failure("a", "HTTP 403") == 2
    repo.record_source_success("a", not_modified=False, etag='"e1"', last_modified=None)
    state = repo.source_state("a")
    assert state.consecutive_failures == 0 and state.etag == '"e1"' and state.last_status == "ok"
