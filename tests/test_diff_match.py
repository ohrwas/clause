from clause.diff import compare, version_diff
from clause.match import find_candidates, match_id, tokenize


def mk(ref, title, rules="", close="2026-12-31T23:59:00Z", outcome=None, event_title=None, sources=None):
    return {
        "ref": ref, "title": title, "outcome": outcome, "event_title": event_title,
        "rules": rules, "close_time": close, "sources": sources or [],
    }


def test_version_diff_is_sentence_level():
    old = "Resolves Yes if X happens. Source is AP."
    new = "Resolves Yes if X happens. Source is Reuters."
    d = version_diff(old, new)
    assert "-Source is AP." in d and "+Source is Reuters." in d
    assert not any(line.startswith(("-", "+")) and "X happens" in line for line in d if not line.startswith(("---", "+++")))


def test_compare_flags_threshold_and_close_time():
    a = mk("kalshi:A", "Bitcoin above $100,000 on Dec 31?", close="2026-12-31T23:00:00Z")
    b = mk("poly:b", "Bitcoin above $105,000 on Dec 31?", close="2027-01-15T23:00:00Z")
    codes = {d["code"] for d in compare(a, b)}
    assert {"THRESHOLD_DIFF", "CLOSE_TIME_DIFF"} <= codes


def test_compare_flags_comparator_and_year():
    a = mk("kalshi:U", "Will the unemployment rate be above 4.3% in November 2026?")
    b = mk("poly:u", "Will the November 2026 unemployment rate be 4.3%?")
    assert any(d["code"] == "COMPARATOR_DIFF" for d in compare(a, b))
    c = mk("kalshi:M", "Mamdani out as mayor before Jan 2030?")
    d = mk("poly:m", "Mamdani out as mayor before 2027?")
    assert any(x["code"] == "YEAR_DIFF" for x in compare(c, d))


def test_exact_scores_in_different_order_score_lower():
    from clause.match import _number_factor
    assert _number_factor(mk("k", "Arsenal wins 4-2?"), mk("p", "Arsenal 2 - 4 Man City?")) < 1.0
    assert _number_factor(mk("k", "Arsenal wins 4-2?"), mk("p", "Arsenal 4 - 2 Man City?")) == 1.0


def test_compare_identical_is_clean():
    rules = "Resolves Yes if the Fed cuts rates at its December 2026 meeting. Source: https://federalreserve.gov"
    a = mk("kalshi:A", "Fed cut in December?", rules)
    b = mk("poly:b", "Fed cut in December?", rules)
    assert compare(a, b) == []


def test_compare_source_mismatch():
    a = mk("kalshi:A", "X?", "Resolves per https://espn.com")
    b = mk("poly:b", "X?", "Resolves per https://nba.com")
    assert any(d["code"] == "SOURCE_DIFF" and d["severity"] == "medium" for d in compare(a, b))


def test_tokenize_normalizes():
    toks = tokenize("Will BTC hit $100k in 2026?")
    assert "bitcoin" in toks and "#100000" in toks and "will" not in toks


def test_find_candidates_pairs_same_event_and_respects_numbers():
    kalshi = [
        mk("kalshi:FED", "Will the Fed cut rates in December 2026?"),
        mk("kalshi:BTC100", "Bitcoin above $100,000 on December 31, 2026?"),
        mk("kalshi:BTC120", "Bitcoin above $120,000 on December 31, 2026?"),
        mk("kalshi:NBA", "Lakers win the 2027 NBA Finals?", close="2027-06-30T00:00:00Z"),
    ]
    poly = [
        mk("poly:fed", "Fed rate cut in December 2026?"),
        mk("poly:btc", "Will BTC be above $100k on Dec 31 2026?"),
    ]
    cands = find_candidates(kalshi, poly, min_score=0.3, top_k=1)
    pairs = {(c["poly"]["ref"], c["kalshi"]["ref"]) for c in cands}
    assert ("poly:fed", "kalshi:FED") in pairs
    assert ("poly:btc", "kalshi:BTC100") in pairs


def test_match_id_stable():
    assert match_id("kalshi:A", "poly:b") == match_id("kalshi:A", "poly:b")
    assert match_id("kalshi:A", "poly:b") != match_id("kalshi:A", "poly:c")


# ---- reviewer regressions + match-quality regressions ---------------------------------------------

def test_compare_naive_and_aware_close_times_do_not_crash():
    out = compare(mk("k", "X?", close="2026-12-31"), mk("p", "X?", close="2026-12-31T00:00:00Z"))
    assert not any(d["code"] == "CLOSE_TIME_DIFF" for d in out)


def test_timezone_aliases_are_one_zone():
    a = mk("k", "X?", "Resolves at 5:00 PM ET. Source: https://a.gov")
    for tz in ("EST", "Eastern Time", "EDT"):
        b = mk("p", "X?", f"Resolves at 5:00 PM {tz}. Source: https://a.gov")
        assert not any(d["code"] == "TIMEZONE_DIFF" for d in compare(a, b)), tz
    c = mk("p", "X?", "Resolves at 5:00 PM PT. Source: https://a.gov")
    assert any(d["code"] == "TIMEZONE_DIFF" for d in compare(a, c))


def test_split_units_does_not_break_on_dec_period():
    from clause.diff import split_units
    assert split_units("Announce by Dec. 31, 2026. Second sentence.") == ["Announce by Dec. 31, 2026.", "Second sentence."]


def test_match_id_is_16_hex_with_prefix():
    mid = match_id("kalshi:A", "poly:b")
    assert mid.startswith("m_") and len(mid) == 2 + 16


def test_ordinary_over_under_are_not_comparators():
    from clause.diff import comparators
    assert comparators(mk("k", "Will Musk take over Twitter?")) == set()
    assert comparators(mk("k", "Will X be under investigation?")) == set()
    assert comparators(mk("k", "Bitcoin over $100k?")) == {"above"}


def test_above_vs_or_higher_is_inclusivity_not_comparator_diff():
    a = mk("k", "Core CPI above 0.7%?", outcome="Above 0.7%")
    b = mk("p", "Will Core CPI be 0.7% or higher?", outcome="0.7%+")
    codes = {d["code"] for d in compare(a, b)}
    assert "COMPARATOR_DIFF" not in codes and "INCLUSIVITY_DIFF" in codes


def test_range_bin_is_not_exact_or_year_range():
    from clause.diff import comparators
    assert comparators(mk("k", "Will the temperature be 56-57°F?")) == {"range"}
    assert comparators(mk("k", "Will Mike win the 2026-27 Hart Trophy?")) == set()


def test_source_named_in_other_rules_is_not_a_source_diff():
    a = mk("k", "X?", "Resolves Yes if X.", sources=["France Football (https://www.francefootball.fr/)", "ESPN (https://espn.com)"])
    b = mk("p", "X?", "Resolves per official information from France Football and UEFA; credible reporting may also be used.")
    assert not any(d["code"] == "SOURCE_DIFF" and d["severity"] == "medium" for d in compare(a, b))


def test_different_day_or_city_is_scope_diff():
    a = mk("k", "Will the maximum temperature be 56-57° on Nov 28, 2026?", event_title="Highest temperature in Philadelphia on Nov 28, 2026?")
    b = mk("p", "Will the highest temperature in NYC be between 56-57°F on November 28?", event_title="Highest temperature in NYC on November 28?")
    assert any(d["code"] == "SCOPE_DIFF" for d in compare(a, b))
    c = mk("p", "Will the highest temperature in Philadelphia be between 56-57°F on November 29?", event_title="Highest temperature in Philadelphia on November 29?")
    assert any(d["code"] == "SCOPE_DIFF" for d in compare(a, c))


def test_deadline_one_day_apart_is_same_but_four_days_is_not():
    from clause.diff import facet_conflicts
    a = mk("k", "Overton confirmed before Dec 1, 2026?")
    assert not facet_conflicts(a, mk("p", "Overton confirmed by November 30?"))
    assert facet_conflicts(a, mk("p", "Overton confirmed by November 26?"))


def test_spread_on_opposite_team_and_reversed_score_are_side_diffs():
    from clause.match import pair_score
    k = mk("k", "Virginia Tech wins by over 3.5 points", event_title="Virginia vs Virginia Tech: Spread UVA vs VT (Nov 28)")
    p_bad = mk("p", "Spread: Virginia (-3.5)", event_title="Virginia vs. Virginia Tech")
    p_ok = mk("p", "Spread: Virginia Tech (-3.5)", event_title="Virginia vs. Virginia Tech")
    assert any(d["code"] == "SIDE_DIFF" for d in compare(k, p_bad))
    assert not any(d["code"] == "SIDE_DIFF" for d in compare(k, p_ok))
    assert pair_score(k, p_bad, 0.8) < 0.5 < pair_score(k, p_ok, 0.8)
    ks = mk("k", "Final score Strasbourg wins 5-0?", event_title="Le Havre vs Strasbourg: Correct Score HAC vs RCS (Nov 28)")
    assert any(d["code"] == "SIDE_DIFF" for d in compare(ks, mk("p", "Exact Score: Le Havre 5 - 0 Strasbourg?", event_title="Le Havre vs. Strasbourg - Exact Score")))
    assert not any(d["code"] == "SIDE_DIFF" for d in compare(ks, mk("p", "Exact Score: Le Havre 0 - 5 Strasbourg?", event_title="Le Havre vs. Strasbourg - Exact Score")))


def test_contract_type_conflicts_lower_the_score():
    from clause.match import pair_score
    k = mk("k", "Cincinnati over 23.5 points scored", event_title="Cincinnati vs BYU: Team Total CIN vs BYU (Nov 28)")
    p = mk("p", "Spread: BYU (-23.5)", event_title="Cincinnati vs. BYU")
    assert pair_score(k, p, 0.9) < 0.5
    nom = mk("k", "Will Andrew Yang be the nominee for the Presidency for the Democratic party?", event_title="2028 Democratic presidential nominee")
    vp = mk("p", "Will Andrew Yang be the 2028 Democratic Vice-Presidential nominee?", event_title="Democratic VP Nominee 2028")
    assert pair_score(nom, vp, 0.9) < 0.5
    fin = mk("k", "Will Zack Baun be selected as a finalist for Defensive Player of the Year?")
    win = mk("p", "Will Zack Baun win the Defensive Player of the Year award?")
    assert pair_score(fin, win, 0.9) < 0.5


# ---------------------------------------------------------------- precision regressions (real pairs from the fresh holdouts)
def _score(a, b, sim=0.9):
    from clause.match import pair_score
    return pair_score(a, b, sim)


def test_win_vs_draw_halftime_and_first_scorer_sides_are_different_contracts():
    ev = "Den Haag vs Utrecht ADO vs FCU (Nov 29)"
    win = mk("k", "Den Haag wins", event_title=ev, outcome="Den Haag")
    assert _score(win, mk("p", "Will ADO Den Haag vs. FC Utrecht end in a draw?", event_title="ADO Den Haag vs. FC Utrecht", outcome="Draw (ADO Den Haag vs. FC Utrecht)")) < 0.75
    assert _score(win, mk("p", "Den Haag leading at halftime?", event_title="ADO Den Haag vs. FC Utrecht - Halftime Result", outcome="Den Haag")) < 0.75
    first = mk("k", "Will Valencia CF record the first goal of the game?", event_title="Valencia CF vs CA Osasuna: First Team to Score", outcome="Valencia CF")
    other = mk("p", "CA Osasuna to score first vs. Valencia CF?", event_title="Valencia CF vs. CA Osasuna - First Team to Score", outcome="CA Osasuna")
    assert any(d["code"] == "SIDE_DIFF" for d in compare(first, other))


def test_suffix_rank_scope_and_qualifier_facets():
    assert _score(mk("k", "Will Donald J. Trump Jr. be the Republican nominee?", outcome="Donald J. Trump Jr."),
                  mk("p", "Will Donald Trump win the 2028 Republican nomination?", outcome="Donald Trump")) < 0.75
    assert _score(mk("k", "Will Ellis Robinson IV be picked 2nd in the 2027 Draft?"), mk("p", "Will Ellis Robinson IV be the first overall pick in the 2027 Draft?")) < 0.75
    assert _score(mk("k", "Malachi Hosley records the most rushing yards in the ACC", event_title="ACC: Rushing Yards Leader"),
                  mk("p", "Will Malachi Hosley be the 2026 D1 Rushing Yards Leader?")) < 0.75
    assert _score(mk("k", "Will Nico Collins record 1500+ receiving yards?"), mk("p", "Will Nico Collins have 1,500+ scrimmage yards?")) < 0.75
    assert _score(mk("k", "Will Pat be the next head of state of Venezuela?"), mk("p", "Will Pat be the de facto leader of Venezuela?")) < 0.75
    assert _score(mk("k", "When will Deel IPO?", event_title="When will Deel officially announce an IPO?"), mk("p", "Deel IPO before 2027?")) < 0.75
    assert _score(mk("k", "Will Black Doves be #2 Global Netflix Show?"), mk("p", "Will Black Doves be the top global Netflix show this week?")) < 0.75
    assert _score(mk("k", "Will Yale win Titled Tuesday?"), mk("p", "Will Yale win Titled Tuesday?")) >= 0.75


def test_above_vs_at_least_and_above_vs_exactly_lower_the_score():
    assert _score(mk("k", "Rotten Tomatoes score?", outcome="Above 70"), mk("p", "Will it score at least 70?", outcome="70+")) < 0.75
    assert _score(mk("k", "Will Canada's annual inflation be above 3.1%?"), mk("p", "Will Canada's annual inflation increase by 3.1%?")) < 0.75
    assert _score(mk("k", "Will the max temperature be >70° on Nov 29?"), mk("p", "Will the highest temperature be between 70-71°F on November 29?")) < 0.75


def test_deadline_year_and_season_year():
    assert _score(mk("k", "Will X announce a run before Jan 1, 2027?"), mk("p", "Will X announce a run before 2028?")) < 0.75
    assert _score(mk("k", "Will Tyran Stokes win the 2026-27 Naismith award?"), mk("p", "Will Tyran Stokes win the 2027 Naismith award?")) >= 0.75


def test_close_time_gap_is_low_up_to_a_month_and_high_beyond():
    a = mk("k", "X?", close="2026-11-30T00:00:00Z")
    sev = lambda b: [d["severity"] for d in compare(a, mk("p", "X?", close=b)) if d["code"] == "CLOSE_TIME_DIFF"]
    assert sev("2026-12-12T00:00:00Z") == ["low"]
    assert sev("2027-02-12T00:00:00Z") == ["high"]


def test_polymarket_us_same_game_moneyline_is_safe_and_other_side_is_not():
    k = mk("kalshi:KXNBAGAME-26NOV28ORLWAS-ORL", "Orlando wins", outcome="Orlando", close="2026-11-30T22:00:00Z",
           event_title="Orlando vs Washington ORL vs WAS (Nov 28)", rules="If Orlando wins the game, the market resolves to Yes.", sources=["ESPN (https://www.espn.com)"])
    title = "Who will win in the upcoming basketball event ORL Magic vs WAS Wizards scheduled for November 28, 2026 at 10:00 PM UTC?"
    magic = mk("polyus:aec-nba-orl-was-2026-11-28.orl", title, outcome="Magic", close="2026-12-12T22:00:00Z", rules="This market will settle to the winner of the game.")
    wiz = dict(magic, ref="polyus:aec-nba-orl-was-2026-11-28.was", outcome="Wizards")
    assert not [d for d in compare(k, magic) if d["severity"] in ("high", "medium")]
    assert any(d["code"] == "SIDE_DIFF" for d in compare(k, wiz))
    assert _score(k, magic, 0.9) > _score(k, wiz, 0.9)


def test_polymarket_us_spreads_totals_and_periods():
    k = mk("kalshi:KXNCAAFSPREAD-26NOV28PURIND-IND22", "Indiana wins by over 21.5 points", outcome="Indiana wins by over 21.5 points",
           event_title="Purdue vs Indiana: Spread PUR vs IND (Nov 28)")
    t = "Will the Purdue cover 21.5 vs the Indiana in Purdue vs. Indiana?"
    ind = mk("polyus:asc-cfb-pur-ind-2026-11-28-pos-21pt5.ind", t, outcome="-21.50")
    pur = mk("polyus:asc-cfb-pur-ind-2026-11-28-pos-21pt5.pur", t, outcome="+21.50")
    q3 = mk("polyus:asc-cfb-pur-ind-2026-11-28-3q-pos-21pt5.ind", t, outcome="-21.50")
    assert _score(k, ind) >= 0.75
    assert _score(k, pur) < 0.75  # the complement (Purdue +21.5), not the same contract
    assert _score(k, q3) < 0.75  # same title, but a third-quarter spread
    over = mk("k", "Will over 2.5 maps be played?", outcome="Over 2.5 maps", event_title="G2 vs THE ONE")
    po = mk("polyus:tsc-cs2-g2-one-2026-11-29-tot-2pt5.over", "Will the total in G2 vs. THE ONE be more than 2.5?", outcome="Over")
    from clause.diff import comparators
    assert "below" in comparators(dict(po, outcome="Under")) and "above" in comparators(po)


def test_map_winner_is_not_the_series_winner_and_props_must_match_stat():
    from clause.diff import facet_conflicts
    assert any(f == "segment" for f, *_ in facet_conflicts(mk("k", "Team Yandex wins map 1", outcome="Team Yandex"), mk("p", "Who will win Team Yandex vs 1win", outcome="Team Yandex")))
    k = mk("k", "Brayden Burries: 2+ rebounds", outcome="Brayden Burries: 2+")
    assert _score(k, mk("p", "Will Brayden Burries record at least 2 steals in OKC vs MIL?", outcome="Brayden Burries")) < 0.75
    assert _score(mk("k", "Fernando Mendoza: 22+ passing yards"), mk("p", "Will Fernando Mendoza record 22+ passing completions?")) < 0.75
