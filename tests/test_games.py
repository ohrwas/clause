"""Structured same-game matching between Kalshi and Polymarket US (games.py)."""

from clause import games as G
from clause.match import find_candidates


def k(ticker, event_title, outcome):
    event_id = ticker.rsplit("-", 1)[0]
    return {"ref": f"kalshi:{ticker}", "venue": "kalshi", "event_id": event_id, "event_title": event_title,
            "title": f"{outcome} wins", "outcome": outcome, "rules": "r", "close_time": "2026-12-01T00:00:00Z"}


def p(slug, side, names=None, own=None):
    return {"ref": f"polyus:{slug}.{side}", "venue": "polyus", "event_id": slug, "event_title": names,
            "title": "Who will win?", "outcome": own, "rules": "r", "close_time": "2026-12-12T00:00:00Z"}


NHL_K = "Toronto vs Pittsburgh TOR vs PIT (Nov 28)"


def test_same_game_same_side_by_code():
    g = G.same_game(k("KXNHLGAME-26NOV28TORPIT-PIT", NHL_K, "Pittsburgh"), p("aec-nhl-tor-pit-2026-11-28", "pit"))
    assert g == {"same_side": True}


def test_same_game_opposite_side():
    g = G.same_game(k("KXNHLGAME-26NOV28TORPIT-PIT", NHL_K, "Pittsburgh"), p("aec-nhl-tor-pit-2026-11-28", "tor"))
    assert g == {"same_side": False}


def test_order_of_arguments_does_not_matter():
    a, b = k("KXNHLGAME-26NOV28TORPIT-TOR", NHL_K, "Toronto"), p("aec-nhl-tor-pit-2026-11-28", "tor")
    assert G.same_game(a, b) == G.same_game(b, a) == {"same_side": True}


def test_different_date_or_league_is_not_the_same_game():
    kk = k("KXNHLGAME-26NOV28TORPIT-PIT", NHL_K, "Pittsburgh")
    assert G.same_game(kk, p("aec-nhl-tor-pit-2026-11-29", "pit")) is None  # next day: a different game
    assert G.same_game(kk, p("aec-ahl-tor-pit-2026-11-28", "pit")) is None  # same codes, other league


def test_codes_differ_but_full_names_match():
    kk = k("KXNCAAMBGAME-26NOV28SDSUSDST-SDSU", "San Diego St. vs South Dakota St. SDSU vs SDST (Nov 28)", "San Diego St.")
    pp = p("aec-cbb-sdgst-sdkst-2026-11-28", "sdgst", "San Diego State Aztecs vs South Dakota State Jackrabbits",
           "San Diego State Aztecs")
    assert G.same_game(kk, pp) == {"same_side": True}


def test_school_modifiers_block_false_name_matches():
    assert G.names_match("Oregon", "Oregon Ducks")
    assert not G.names_match("Oregon", "Oregon State Beavers")
    assert not G.names_match("Texas", "Texas Tech Red Raiders")
    assert G.names_match("Oregon St.", "Oregon State Beavers")
    assert G.names_match("Los Angeles C", "Los Angeles Chargers")
    assert not G.names_match("Los Angeles C", "Los Angeles Rams")


def test_wrong_opponent_is_not_the_same_game():
    kk = k("KXNCAAMBGAME-26NOV28OREUCLA-ORE", "Oregon vs UCLA ORE vs UCLA (Nov 28)", "Oregon")
    pp = p("aec-cbb-orst-ucla-2026-11-28", "orst", "Oregon State Beavers vs UCLA Bruins", "Oregon State Beavers")
    assert G.same_game(kk, pp) is None


def test_esports_titles_without_codes():
    kk = k("KXCS2GAME-26NOV290630RYVGLT-GLT", "Ryvex vs. GLITCH Ryvex vs. GLITCH (Nov 29)", "GLITCH")
    pp = p("aec-cs2-glt-ryvex-2026-11-29", "glt", "GLITCH vs Ryvex", "GLITCH")
    assert G.same_game(kk, pp) == {"same_side": True}


def test_tie_market_is_not_a_team_side():
    kk = k("KXNFLGAME-26NOV29NELAC-TIE", "New England vs Los Angeles C NE vs LAC (Nov 29)", "Tie")
    assert G.same_game(kk, p("aec-nfl-ne-lac-2026-11-29", "lac")) is None


def test_find_candidates_pairs_each_team_with_its_own_side():
    ks = [k("KXNHLGAME-26NOV28TORPIT-PIT", NHL_K, "Pittsburgh"), k("KXNHLGAME-26NOV28TORPIT-TOR", NHL_K, "Toronto")]
    ps = [p("aec-nhl-tor-pit-2026-11-28", "tor", "Maple Leafs vs Penguins", "Maple Leafs"),
          p("aec-nhl-tor-pit-2026-11-28", "pit", "Maple Leafs vs Penguins", "Penguins")]
    pairs = {(c["kalshi"]["ref"][-3:], c["poly"]["ref"][-3:]) for c in find_candidates(ks, ps) if c["score"] >= 0.75}
    assert pairs == {("PIT", "pit"), ("TOR", "tor")}


def test_same_game_suppresses_utc_date_and_team_wording_conflicts():
    from clause.diff import compare
    kk = k("KXNHLGAME-26NOV28TORPIT-PIT", NHL_K, "Pittsburgh")
    pp = p("aec-nhl-tor-pit-2026-11-28", "pit", "Maple Leafs vs Penguins", "Penguins")
    pp["title"] = "Who will win in the upcoming hockey event TOR Maple Leafs vs PIT Penguins scheduled for November 29, 2026 at 12:00 AM UTC?"
    assert not [d for d in compare(kk, pp) if d["severity"] in ("high", "medium")]
    pp_wrong = dict(pp, ref="polyus:aec-nhl-tor-pit-2026-11-28.tor", outcome="Maple Leafs")
    assert any(d["code"] == "SIDE_DIFF" for d in compare(kk, pp_wrong))
