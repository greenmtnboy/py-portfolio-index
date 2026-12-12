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
    size_bands,
    us_components,
    us_slices,
)
from scripts.resolve_us_listings import find_aliases, match_receipts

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


@pytest.mark.parametrize("name", ["total_market", "eu_index", "world_ex_us", "us_europe", "world", "large_cap", "small_cap", "technology", "financials"])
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


def test_size_bands_cut_the_float_cap_where_crsp_did():
    # float caps of 60, 9, 8, 7, 6, 5, 3, 1.5 and 0.5, largest first
    components = [Component(t, t, cap) for t, cap in [("A", 60.0), ("B", 9.0), ("C", 8.0), ("D", 7.0), ("E", 6.0), ("F", 5.0), ("G", 3.0), ("H", 1.5), ("I", 0.5)]]
    # a company is in the band its middle falls in: C spans 69-77% of the cap, so it is a mid cap
    assert size_bands(components) == {"A": "mega", "B": "mega", "C": "mid", "D": "mid", "E": "small", "F": "small", "G": "small", "H": "micro", "I": "micro"}
    # float, not whole cap, decides the order
    components[0].float_factor = 0.01
    assert size_bands(components)["A"] == "micro"


def test_us_slices_reweight_each_part():
    us = [Component("A", "A", 70.0), Component("B", "B", 15.0, listings=["B.A"]), Component("C", "C", 10.0), Component("D", "D", 5.0)]
    documents = us_slices(us, {"A": "Information Technology", "B.A": "Real Estate", "C": "Real Estate"}, date(2026, 12, 11))
    assert [x["ticker"] for x in documents["mega_cap"]["components"]] == ["A"]
    assert [(x["ticker"], x["weight"]) for x in documents["total_market_ex-mega"]["components"]] == [("B", "0.500000000000"), ("C", "0.333333333333"), ("D", "0.166666666667")]
    assert [x["ticker"] for x in documents["small_cap"]["components"]] == ["C", "D"]
    assert [x["ticker"] for x in documents["small_cap_ex-real_estate"]["components"]] == ["D"]
    # a company's sector is found under any of its share classes
    assert [x["ticker"] for x in documents["real_estate_&_reits"]["components"]] == ["B", "C"]
    assert documents["technology"]["name"] == "Technology" and documents["energy"]["components"] == []


NOW = 1_800_000_000.0


def receipt(name, market_cap, traded=NOW - 3600, volume=1000, price=10.0):
    return {"longName": name, "marketCap": market_cap, "regularMarketTime": traded, "averageDailyVolume3Month": volume, "regularMarketPrice": price}


def test_match_receipts_needs_the_name_the_cap_and_a_recent_trade():
    unreachable = [
        Component("CDI.PA", "Dior", 80e9),
        Component("III.L", "3i", 40e9),
        Component("OLD.L", "Old", 5e9),
        Component("TWIN.DE", "Twin", 3e9),
        Component("TWIN.MI", "Twin", 2e9),
    ]
    home = {
        "CDI.PA": {"longName": "Christian Dior SE"},
        "III.L": {"longName": "3i Group plc"},
        "OLD.L": {"longName": "Old Company plc"},
        "TWIN.DE": {"longName": "Twin AG"},
        "TWIN.MI": {"longName": "Twin S.p.A."},
    }
    receipts = {
        "CHDRY": receipt("Christian Dior SE", 82e9, volume=10),
        "CHDRF": receipt("Christian Dior SE", 79e9, volume=5000),
        # a namesake a tenth the size
        "TGOPY": receipt("3i Group Limited", 4e9),
        "OLDCY": receipt("Old Company plc", 5e9, traded=NOW - 30 * 86400),
        "TWINY": receipt("Twin AG", 3e9),
    }
    rows, rejected = match_receipts(unreachable, home, receipts, exchange_listed={"CHDRY"}, now=NOW)
    # the exchange-listed receipt leads, though the other trades more
    assert rows == [{"ticker": "CDI.PA", "name": "Christian Dior SE", "listings": ["CHDRY", "CHDRF"]}]
    assert rejected == {"shared name": 2, "not traded this week": 1, "no market cap": 0, "market cap differs": 1}


def test_find_aliases_and_use_them():
    known = [{"ticker": "GALP.LS", "name": "Galp Energia, SGPS, S.A.", "listings": ["GLPEY"]}]
    unreachable = [Component("GZ5.F", "Galp Energia", 12e9)]
    assert find_aliases(unreachable, {"GZ5.F": {"longName": "Galp Energia, SGPS, S.A."}}, known) == {"GZ5.F": "GALP.LS"}
    # two listings claiming one company are both left alone
    twice = unreachable + [Component("GALP.XX", "Galp", 1e9)]
    assert find_aliases(twice, {"GZ5.F": {"longName": "Galp Energia, SGPS, S.A."}, "GALP.XX": {"longName": "Galp Energia SGPS SA"}}, known) == {}

    known[0]["aliases"] = ["GZ5.F"]
    reachable, _ = foreign_components([Company("GZ5.F", "Galp Energia", "Portugal", 12e9)], known, exchange_listed=set(), min_cap=0)
    assert [(x.ticker, x.listings) for x in reachable] == [("GALP.LS", ["GLPEY"])]
