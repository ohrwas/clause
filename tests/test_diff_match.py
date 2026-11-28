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
