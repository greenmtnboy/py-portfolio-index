from decimal import Decimal

from py_portfolio_index import INDEXES, STOCK_LISTS
from py_portfolio_index.models import IdealPortfolio, IdealPortfolioElement


def test_indexes():
    for key in INDEXES.keys:
        x = INDEXES[key]

        print(x.json())
    print(INDEXES.json())


def test_lists():
    for key in STOCK_LISTS.keys:
        STOCK_LISTS[key]

    print(STOCK_LISTS.json())


def test_funds_list():
    funds = set(STOCK_LISTS["funds"])
    for fund in ["SPY", "VTI", "QQQ", "DIA", "GLD", "IBIT"]:
        assert fund in funds
    # SPCX was a SPAC ETF ticker before SpaceX listed under it
    for stock in ["AAPL", "NVDA", "SPCX", "BLK", "FBRT"]:
        assert stock not in funds


def test_exclude_funds():
    ideal = IdealPortfolio(
        holdings=[
            IdealPortfolioElement(ticker="AAPL", weight=Decimal("0.5")),
            IdealPortfolioElement(ticker="SPY", weight=Decimal("0.3")),
            IdealPortfolioElement(ticker="MSFT", weight=Decimal("0.2")),
        ]
    )
    ideal.exclude(STOCK_LISTS["funds"])
    weights = {h.ticker: h.weight for h in ideal.holdings}
    assert weights.keys() == {"AAPL", "MSFT"}
    assert abs(weights["AAPL"] - Decimal(5) / Decimal(7)) < Decimal("0.000001")


def test_blended_index_has_no_eu_ticker_collisions():
    """European home-exchange symbols must not land on unrelated US tickers."""
    us = {h.ticker: h.weight for h in INDEXES["total_market"].holdings}
    holdings = INDEXES["blended_world_60_40"].holdings
    blended = {h.ticker: h.weight for h in holdings}
    us_share = blended["AAPL"] / us["AAPL"]
    world = {h.ticker: h.weight for h in INDEXES["world_ex_us"].holdings}
    world_share = blended["MC.PA"] / world["MC.PA"]
    # MC is LVMH in Paris and Moelis in New York; ROG Roche and Rogers; AIR Airbus and AAR.
    # OR and TEN are foreign companies' own New York tickers (OR Royalties, Tsakos),
    # not L'Oréal's and Tenaris's, which are OR.PA and TEN.MI
    for ticker in ["MC", "ROG", "OR", "DTE", "AIR", "AI", "EL", "CFR", "PRU", "TEN"]:
        expected = us.get(ticker, Decimal(0)) * us_share + world.get(ticker, Decimal(0)) * world_share
        assert abs(blended.get(ticker, Decimal(0)) - expected) < Decimal("0.0000001"), ticker
        assert not any(ticker in h.listings for h in holdings), ticker
    assert "DIA" not in blended
    by_symbol = {symbol: h for h in holdings for symbol in h.symbols}
    for symbol in ["ASML", "SAP", "NVO", "NVS", "SNY", "SAN", "MC.PA", "LVMUY", "AIR.PA", "EADSY", "RHHBY"]:
        # the international sleeve now spans the world, so a European name holds less
        assert by_symbol[symbol].weight > Decimal("0.001"), symbol
