from clause.rules import analyze, extract_numbers

MSTR_LIKE = (
    'This market will resolve to "Yes" if MicroStrategy announces that it has sold any Bitcoin '
    "between May 1, 2026, and May 31, 2026, 11:59 PM ET. Otherwise, this market will resolve to \"No\". "
    "The resolution source will be official information from MicroStrategy, including SEC filings."
)

CLEAR = (
    "If the highest temperature recorded in Central Park for November 28, 2026 as reported by the "
    "National Weather Service's Climatological Report (Daily) is above 50°F, then the market resolves to Yes."
)


def codes(text, sources=None):
    return analyze(text, sources).flag_codes


def test_announce_vs_occur_flagged_on_mstr_style_rules():
    assert "ANNOUNCE_VS_OCCUR" in codes(MSTR_LIKE)


def test_announce_vs_occur_not_flagged_when_timing_is_explicit():
    text = MSTR_LIKE + " The sale must be announced by May 31, 2026, regardless of when it occurred."
    assert "ANNOUNCE_VS_OCCUR" not in codes(text)


def test_no_announce_flag_without_deadline():
    assert "ANNOUNCE_VS_OCCUR" not in codes("Resolves Yes if the company announces a dividend. Source: https://sec.gov")


def test_announce_vs_occur_ignores_sports_and_source_boilerplate():
    sports = (
        "If the match is abandoned and the result as played at the time of abandonment is declared to stand "
        "by Thursday, December 3, 2026, 11:59 PM ET, this market resolves per that result."
    )
    fed = (
        "This market will remain open until December 31, 2026, 11:59 PM ET. The level of the target federal "
        "funds rate is also published at the official website of the Federal Reserve at https://federalreserve.gov."
    )
    assert "ANNOUNCE_VS_OCCUR" not in codes(sports)
    assert "ANNOUNCE_VS_OCCUR" not in codes(fed)


def test_announce_vs_occur_with_timeframe_reference():
    text = (
        "Resolves Yes if X is removed between July 3, 2025, and December 31, 2026. X will be considered removed "
        "if he announces that he has resigned within this market's timeframe."
    )
    assert "ANNOUNCE_VS_OCCUR" in codes(text)


def test_polymarket_boilerplate_terms_not_vague():
    text = "If the outcome is not clearly intended, the market resolves to the most reasonable interpretation. Source: https://ap.org"
    assert "VAGUE_TERMS" not in codes(text)


def test_clear_weather_rules_score_low():
    a = analyze(CLEAR, ["National Weather Service (https://weather.gov)"])
    assert a.score == 0
    assert a.flags == []


def test_credible_reporting_and_discretion():
    text = (
        "Resolves Yes if X happens by June 1, 2026. The primary resolution source will be a consensus of "
        "credible reporting. Disputes are settled at the sole discretion of the exchange."
    )
    c = codes(text)
    assert "CREDIBLE_REPORTING" in c and "DISCRETION" in c
    assert analyze(text).flags[0].severity == "high"  # sorted most severe first


def test_no_timezone():
    assert "NO_TIMEZONE" in codes("Resolves Yes if it happens before 11:59 PM on June 1, 2026. Source: https://x.com")
    assert "NO_TIMEZONE" not in codes("Resolves Yes if it happens before 11:59 PM ET on June 1, 2026. Source: https://x.com")


def test_no_source_unless_given_separately():
    text = "Resolves Yes if the team wins."
    assert "NO_SOURCE" in codes(text)
    assert "NO_SOURCE" not in codes(text, ["ESPN (https://espn.com)"])


def test_clarification_detected():
    assert "CLARIFICATION" in codes("Resolves Yes if X. Clarification: a temporary ceasefire does not count. Source: https://ap.org")


def test_range_inclusivity():
    assert "RANGE_INCLUSIVITY" in codes("Resolves Yes if CPI is between 2.5% and 3.0%. Source: https://bls.gov")
    assert "RANGE_INCLUSIVITY" not in codes("Resolves Yes if CPI is between 2.5% and 3.0% inclusive. Source: https://bls.gov")


def test_extract_numbers_skips_dates_times_and_years():
    nums = extract_numbers("Bitcoin above $100,000 by December 31, 2026 at 11:59 PM, or 4.5% in 2027")
    assert 100000.0 in nums and 4.5 in nums
    assert 2026.0 not in nums and 2027.0 not in nums and 31.0 not in nums


def test_score_is_capped():
    text = (
        "By June 1, 2026 the company announces that it has sold coins, at the sole discretion of Kalshi, "
        "clarification: significant substantial major widely, at 5 PM, between 1 and 2."
    )
    assert analyze(text).score == 100


# ---- reviewer regressions -------------------------------------------------------------------------

def test_announce_flag_survives_month_abbreviation_period():
    assert "ANNOUNCE_VS_OCCUR" in codes("The company must announce a Bitcoin purchase by Dec. 31, 2026.")


def test_split_sentences_keeps_abbreviations_together():
    from clause.rules import split_sentences
    assert split_sentences("Ends at 5 p.m. ET on Dec. 31. Resolves to No. Done.") == [
        "Ends at 5 p.m. ET on Dec. 31.", "Resolves to No.", "Done."]


def test_day_first_and_numeric_dates_are_dates_not_thresholds():
    a = analyze("Must be announced by 31 December 2026 or 12/31/2026.")
    assert any("31 December 2026" in d for d in a.dates) and "12/31/2026" in a.dates
    assert 31 not in extract_numbers("by 31 December 2026")


def test_announce_flag_with_day_first_deadline():
    assert "ANNOUNCE_VS_OCCUR" in codes("The company must announce a purchase by 31 December 2026.")


def test_range_regex_is_not_quadratic_on_padding():
    import time
    t0 = time.perf_counter()
    analyze("between 1" + " " * 100_000 + "x")
    analyze("between 1" + " " * 50_000 + "and")
    assert time.perf_counter() - t0 < 0.5


# ---- flag precision audit regressions (each text is a real false positive found in the sample) ----------------

def test_announce_needs_an_active_announce_step():
    for text in (
        "For the 99th Academy Awards, nominations are scheduled to be announced on January 21, 2027.",
        "The listed actress who is officially announced as the next Bond girl by December 31, 2027, 11:59 PM ET.",
        "If the trailer has been publicly released worldwide before Dec 1, 2027, then the market resolves to Yes.",
        "Kalshi has filed an amendment so that it can settle before February 1, 2027.",
        "If the Senate confirmed a nominee in the 120th Congress after Issuance and before Mar 1, 2027.",
    ):
        assert "ANNOUNCE_VS_OCCUR" not in codes(text), text
    for text in (
        "The European Commission announces a decision by its AI Office before Dec 1, 2027.",
        "If neither source reports any figure by December 29, 2026, 11:59 PM ET, this market resolves to the lowest bracket.",
        "If AAA reports that the maximum price is greater than $6.00 at any time by Dec 31, 2026.",
        "If the listed individual officially announces that they are running for President by December 31, 2027.",
    ):
        assert "ANNOUNCE_VS_OCCUR" not in codes(text), text
    assert "ANNOUNCE_VS_OCCUR" in codes("If any company officially announces that it has achieved AGI before Dec 31, 2027.")
    assert "ANNOUNCE_VS_OCCUR" in codes("If Forbes reports that Page has become a trillionaire before Jan 1, 2028.")
    assert "ANNOUNCE_VS_OCCUR" not in codes("If the listed player announces his retirement on or before June 30, 2027.")


def test_announce_explicitly_counted_is_not_ambiguous():
    assert "ANNOUNCE_VS_OCCUR" not in codes(
        "If the head coach leaves, or announces they will leave, before Jan 1, 2028, then the market resolves to Yes.")
    assert "ANNOUNCE_VS_OCCUR" not in codes("If Pete Hegseth leaves (or announces he will leave) as Secretary before Oct 1, 2026.")


def test_discretion_over_edge_cases_is_low_but_outcome_discretion_is_high():
    edge = analyze("The market may resolve to the last fair price as determined in the sole discretion of the Exchange.")
    assert [f.severity for f in edge.flags if f.code == "DISCRETION"] == ["low"]
    weather = analyze("If it is determined in the sole discretion of the Exchange that there is a material error in the reading, the Exchange may correct it.")
    assert [f.severity for f in weather.flags if f.code == "DISCRETION"] == ["low"]
    fair_value = analyze("In which case the Exchange may determine a fair value in its sole discretion.")
    assert [f.severity for f in fair_value.flags if f.code == "DISCRETION"] == ["low"]
    real = analyze("Whether the candidate has endorsed the party is decided at the sole discretion of the Exchange.")
    assert [f.severity for f in real.flags if f.code == "DISCRETION"] == ["high"]


def test_credible_reporting_fallback_is_not_flagged():
    assert "CREDIBLE_REPORTING" not in codes("Results come from Sofascore; if neither is available, a consensus of credible reporting may be used.")
    assert "CREDIBLE_REPORTING" not in codes("Per the official feed, however a consensus of credible reporting will also be used.")
    assert "CREDIBLE_REPORTING" in codes("The winner is the party that wins, as indicated by a consensus of credible reporting.")


def test_clarification_means_a_dated_note_not_a_future_possibility():
    assert "CLARIFICATION" not in codes("Polymarket will issue a Clarification to determine whether the value may be used.")
    assert "CLARIFICATION" in codes("Resolves Yes if X. Clarification (9/25/25): surrendering counts as an arrest.")


def test_time_regex_ignores_stats_clocks_and_known_zones():
    assert "NO_TIMEZONE" not in codes("The leader in three-pointers made per game (3PM) wins. Source: https://nba.com")
    assert "NO_TIMEZONE" not in codes("The first 10 minutes (from 0:00 elapsed up to, but not including, 10:00 elapsed). Source: https://nhl.com")
    assert "NO_TIMEZONE" not in codes("Open until 11:59 PM GST. Source: https://x.org")
    assert "NO_TIMEZONE" not in codes("Before 11:59 PM Moscow Time (MSK). Source: https://x.org")
    assert "NO_TIMEZONE" in codes("Resolves at 10:00AM on release. Source: https://x.org")


def test_range_inclusivity_only_for_prose_ranges():
    assert "RANGE_INCLUSIVITY" not in codes("If the high is between 56-57° fahrenheit then Yes. Source: https://x.org")
    assert "RANGE_INCLUSIVITY" in codes("If the average is between 35.4% and 35.6% then Yes. Source: https://x.org")


def test_vague_terms_are_not_boilerplate_words():
    for text in (
        "A substantially equivalent replacement feed may be used.",
        "If Miles Russell wins 1+ golf major championships before 2036.",
        "The leader is removed from power for any length of time.",
        "Spirit Airlines stake, in Spirit of the deal, or otherwise, and/or similar.",
    ):
        assert "VAGUE_TERMS" not in codes(text), text
    for text in ("Delcy Rodriguez is the de facto leader of Venezuela.", "Agencies generally report the balance as a negative number."):
        assert "VAGUE_TERMS" not in codes(text), text
    assert "VAGUE_TERMS" in codes("A notable change, in its judgment essentially the same, counts.")
    assert "VAGUE_TERMS" not in codes("A significant earthquake is substantially likely.")
