"""The one-off corners/cards availability check."""

from datetime import datetime, timedelta, timezone

import httpx
import respx
from typer.testing import CliRunner

from src.agent.settings import AgentSettings, get_agent_settings
from src.cli.app import app

API = "https://api.the-odds-api.com/v4"
QUOTA = {"x-requests-used": "10", "x-requests-remaining": "300", "x-requests-last": "2"}


@respx.mock
def test_markets_check_lists_books_and_prices(tmp_path, monkeypatch):
    s = AgentSettings(_env_file=None, db_path=tmp_path / "m.duckdb", odds_api_key="k")
    monkeypatch.setattr("src.cli.agent_app.get_agent_settings", lambda: s)
    kick = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    respx.get(f"{API}/sports/soccer_epl/events").mock(return_value=httpx.Response(200, headers=QUOTA, json=[
        {"id": "e1", "sport_key": "soccer_epl", "commence_time": kick, "home_team": "Arsenal", "away_team": "Chelsea"}]))
    respx.get(f"{API}/sports/soccer_epl/events/e1/markets").mock(return_value=httpx.Response(200, headers=QUOTA, json={
        "id": "e1", "bookmakers": [
            {"key": "pinnacle", "markets": [{"key": "h2h"}, {"key": "alternate_totals_corners"}]},
            {"key": "williamhill", "markets": [{"key": "h2h"}]}]}))
    odds = respx.get(f"{API}/sports/soccer_epl/events/e1/odds").mock(return_value=httpx.Response(200, headers=QUOTA, json={
        "id": "e1", "bookmakers": [{"key": "pinnacle", "markets": [{"key": "alternate_totals_corners", "outcomes": [
            {"name": "Over", "price": 1.9, "point": 9.5}, {"name": "Under", "price": 1.95, "point": 9.5}]}]}]}))
    r = CliRunner().invoke(app, ["agent", "markets-check", "--sports", "soccer_epl"])
    assert r.exit_code == 0, r.output
    assert "pinnacle" in r.output and "YES alternate_totals_corners" in r.output
    assert "O 9.5@1.9" in r.output and odds.called and "Credits left: 300" in r.output
    get_agent_settings.cache_clear()
