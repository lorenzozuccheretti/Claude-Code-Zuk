"""Serie A referees: parsing the published appointments and tying them to matches."""

from datetime import date, datetime

import pandas as pd

from src.data import referees
from src.data.database import upsert_df

POST = """<p>Ecco tutte le designazioni.</p>
<h3 class="x">Cagliari &#8211; Genoa: arbitra Crezzini</h3><figure><img alt="x"/></figure>
<p><strong>Sabato 02/01 · ore 12:30</strong></p>
<ul><li><strong>Arbitro:</strong> CREZZINI (Siena)</li><li><strong>VAR:</strong> MERAVIGLIA (Prato)</li></ul>
<h3>Inter &#8211; Sassuolo: arbitra Di Bello</h3><p><strong>Domenica 03/01 · ore 20:45</strong></p>
<ul><li><strong>Arbitro:</strong> DI BELLO (Brindisi)</li></ul>
<h3>Roma &#8211; Como: rinviata</h3><p>Data da definire</p>"""


def test_parse_post_reads_matches_and_crosses_the_new_year():
    a, b = referees.parse_post(POST, datetime(2026, 12, 30, 11))
    assert (a.match_date, a.home, a.away, a.referee) == (date(2027, 1, 2), "Cagliari", "Genoa", "CREZZINI")
    assert (b.match_date, b.home, b.referee) == (date(2027, 1, 3), "Inter", "DI BELLO")


def test_full_name_needs_a_single_match():
    known = ["Marco Di Bello", "Fabio Maresca", "Luca Rossi", "Paolo Rossi", "Simone Sozza"]
    assert referees.full_name("DI BELLO", known) == "Marco Di Bello"
    assert referees.full_name("ROSSI", known) == "Rossi" and referees.full_name("BELLO", ["Ugo Dibello"]) == "Bello"


def test_appointments_cover_moved_matches_and_join_by_season(con):
    upsert_df(con, "match_referees", pd.DataFrame([
        {"league": "I1", "match_date": date(2027, 1, 2), "home_team": "Cagliari", "away_team": "Genoa", "referee": "New One"}]))
    kick = datetime(2027, 1, 4, 19, 45)  # moved by two days
    assert referees.appointed(con, "I1", "Cagliari", "Genoa", kick) == "New One"
    assert referees.appointed(con, "I1", "Genoa", "Cagliari", kick) is None
    assert referees.appointed(con, "I1", "Cagliari", "Genoa", datetime(2027, 2, 20)) is None
    games = pd.DataFrame({"event_id": ["a", "b", "c"], "league": "I1", "home_team": "Cagliari", "away_team": "Genoa",
                          "kickoff": pd.to_datetime(["2025-11-01", "2027-01-04", "2024-09-01"])})
    out = referees.attach(con, games, seed={"c": "Old One"})
    assert out.referee.where(out.referee.notna(), None).tolist() == [None, "New One", "Old One"] and len(out) == 3


def test_seed_names_most_matches_since_2023():
    seed = referees.known_referees()
    assert len(seed) > 1100 and "Fabio Maresca" in seed.values()
