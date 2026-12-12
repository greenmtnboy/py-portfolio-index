from datetime import date
from decimal import Decimal

import pytest

from py_portfolio_index.bin import INDEXES
from scripts.build_cap_indexes import (
    Company,
    Component,
    apply_float,
    float_factor,
    check_against_saved,
    EUROPE_COUNTRIES,
    foreign_components,
    index_document,
    merge,
    parse_market_caps,
    share_classes,
    us_components,
)

CSV = """"Rank","Name","Symbol","marketcap","price (USD)","country"
"1","Alphabet (Google)","GOOG","3000","264.8","United States"
"2","Berkshire Hathaway","BRK-B","1000","560.72","United States"
"3","LVMH","MC.PA","200","440","France"
"4","Tiny","TINY","0","1","United States"
"5","Broken","BRKN","","1","United States"
"""

NASDAQ = [
    {"symbol": "GOOGL", "name": "Alphabet Inc. Class A Common Stock", "lastsale": "$270", "volume": "30"},
    {"symbol": "GOOG", "name": "Alphabet Inc. Class C Capital Stock", "lastsale": "$268", "volume": "20"},
    {"symbol": "GOOGM", "name": "Alphabet Inc. Depositary Shares representing preferred", "lastsale": "$25", "volume": "900"},
    {"symbol": "BRK/A", "name": "Berkshire Hathaway Inc.", "lastsale": "$845154.08", "volume": "1"},
    {"symbol": "BRK/B", "name": "Berkshire Hathaway Inc.", "lastsale": "$563.59", "volume": "4000000"},
    {"symbol": "OXY/WS", "name": "Occidental Petroleum Corporation Warrant", "lastsale": "$30", "volume": "100"},
    {"symbol": "AAPL", "name": "Apple Inc. Common Stock", "lastsale": "$341", "volume": "100"},
]


def test_parse_market_caps_skips_rows_without_a_cap():
    companies = parse_market_caps(CSV)
    assert [x.symbol for x in companies] == ["GOOG", "BRK-B", "MC.PA"]
    assert companies[0] == Company(symbol="GOOG", name="Alphabet (Google)", country="United States", market_cap=3000.0)


def test_share_classes_group_common_stock_most_traded_first():
    classes = share_classes(NASDAQ)
    assert classes["GOOG"] == ["GOOGL", "GOOG"]
    assert classes["BRK.A"] == ["BRK.B", "BRK.A"]
    assert "AAPL" not in classes and "GOOGM" not in classes and "OXY.WS" not in classes


def test_us_components_carry_a_company_once_with_its_classes():
    components = us_components(parse_market_caps(CSV), share_classes(NASDAQ), min_cap=0)
    assert [(x.ticker, x.listings, x.market_cap) for x in components] == [("GOOGL", ["GOOG"], 3000.0), ("BRK.B", ["BRK.A"], 1000.0)]


def test_europe_components_take_known_us_lines():
    companies = [
        Company("MC.PA", "LVMH", "France", 200.0),
        # named by a US symbol the index build didn't choose
        Company("GLCNF", "Glencore", "Switzerland", 70.0),
        Company("ACN", "Accenture", "Ireland", 140.0),
        Company("CDI.PA", "Dior", "France", 80.0),
        Company("AAPL", "Apple", "United States", 5000.0),
    ]
    known = [
        {"ticker": "MC.PA", "name": "LVMH Moët Hennessy", "listings": ["LVMUY"]},
        {"ticker": "GLEN.L", "name": "Glencore plc", "listings": ["GLNCY"]},
    ]
    companies.append(Company("TSM", "TSMC", "Taiwan", 900.0))
    reachable, unreachable = foreign_components(companies, known, exchange_listed={"ACN", "TSM"}, countries=EUROPE_COUNTRIES, min_cap=0)
    assert [(x.ticker, x.listings, x.otc) for x in reachable] == [
        ("MC.PA", ["LVMUY"], ["LVMUY"]),
        ("ACN", [], []),
        ("GLEN.L", ["GLNCY", "GLCNF"], ["GLNCY", "GLCNF"]),
    ]
    assert [x.ticker for x in unreachable] == ["CDI.PA"]
    # with no countries named, everything outside the US
    world, _ = foreign_components(companies, known, exchange_listed={"ACN", "TSM"}, min_cap=0)
    assert [x.ticker for x in world] == ["TSM", "MC.PA", "ACN", "GLEN.L"]


def test_merge_and_weights():
    us = us_components(parse_market_caps(CSV), {}, min_cap=0)
    europe, _ = foreign_components(parse_market_caps(CSV), [{"ticker": "MC.PA", "name": "LVMH", "listings": ["LVMUY"]}], set(), min_cap=0)
    document = index_document("Test", merge(us + europe), date(2026, 12, 11))
    assert document["total_market_cap"] == 4200
    assert [(x["ticker"], x["weight"]) for x in document["components"]] == [("GOOG", "0.714285714286"), ("BRK.B", "0.238095238095"), ("MC.PA", "0.047619047619")]


def test_float_factor_reads_the_line_in_the_right_units():
    # Yahoo's Berkshire float is in A shares, and TSMC's in Taiwan shares
    ratios = {"BRK.B": 0.0007, "BRK.A": 0.9964, "TSM": 7.0, "2330.TW": 0.91, "WMT": 0.61}
    assert float_factor(Component("BRK.B", "Berkshire", 1000.0, listings=["BRK.A"]), ratios) == 0.9964
    assert float_factor(Component("2330.TW", "TSMC", 1000.0, listings=["TSM"]), ratios) == 0.91
    assert float_factor(Component("TSM", "TSMC", 1000.0), ratios) is None
    assert float_factor(Component("NEW", "No data", 1000.0), ratios) is None


def test_float_adjusted_weights():
    components = [Component("WMT", "Walmart", 1000.0), Component("AAPL", "Apple", 500.0), Component("NEW", "No data", 110.0)]
    missing = apply_float(components, {"WMT": 0.61, "AAPL": 1.01})
    assert missing == pytest.approx(110 / 1610)
    document = index_document("Test", components, date(2026, 12, 11))
    assert document["weighting"] == "float-adjusted market cap" and document["total_market_cap"] == 1610
    assert [(x["ticker"], x["weight"], x["float_factor"]) for x in document["components"]] == [("WMT", "0.500000000000", 0.61), ("AAPL", "0.409836065574", 1.0), ("NEW", "0.090163934426", 1.0)]
    # merging keeps each company's float
    merged = merge(components + [Component("WMT", "Walmart again", 1000.0)])
    assert merged[0].ticker == "WMT" and merged[0].float_cap == pytest.approx(1610.0)


def test_check_against_saved_rejects_a_collapsed_rebuild(tmp_path):
    import json

    companies = us_components(parse_market_caps(CSV), {}, min_cap=0)
    path = tmp_path / "cap_us.json"
    path.write_text(json.dumps(index_document("Test", companies, date(2026, 12, 4))), encoding="utf-8")
    check_against_saved(index_document("Test", companies, date(2026, 12, 11)), path)
    with pytest.raises(ValueError, match="total cap moved"):
        check_against_saved(index_document("Test", companies[:1], date(2026, 12, 11)), path)


@pytest.mark.parametrize("name", ["total_market", "eu_index", "world_ex_us", "us_europe", "world"])
def test_cap_indexes_name_each_symbol_once(name):
    holdings = INDEXES[name].holdings
    # the weekly cleaner drops the odd untradable ticker from the three it builds
    assert Decimal("0.98") < sum(x.weight for x in holdings) < Decimal("1.000001")
    symbols = [s for x in holdings for s in x.symbols]
    assert len(symbols) == len(set(symbols))


@pytest.mark.parametrize("name,low,high", [("us_europe", "0.7", "0.9"), ("world", "0.5", "0.8")])
def test_natural_blends_hold_both_sides(name, low, high):
    holdings = INDEXES[name].holdings
    assert abs(sum(x.weight for x in holdings) - 1) < Decimal("1e-6")
    by_symbol = {s: x for x in holdings for s in x.symbols}
    assert by_symbol["GOOGL"] is by_symbol["GOOG"]
    assert by_symbol["MC.PA"] is by_symbol["LVMUY"]
    us_tickers = {h.ticker for h in INDEXES["total_market"].holdings}
    assert Decimal(low) < sum(x.weight for x in holdings if x.ticker in us_tickers) < Decimal(high)


def test_europe_is_all_reachable():
    # every European company can be bought through a US symbol
    assert all(any("." not in s for s in x.symbols) for x in INDEXES["eu_index"].holdings)
