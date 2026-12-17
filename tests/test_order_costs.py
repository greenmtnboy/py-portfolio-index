"""Regression tests for buy orders that spent more than the plan asked for."""

import random
from decimal import Decimal
from types import SimpleNamespace

import pytest

from py_portfolio_index.common import round_down_to_place
from py_portfolio_index.enums import OrderType, PurchaseStrategy
from py_portfolio_index.exceptions import OrderError, PartialOrderError, PriceFetchError
from py_portfolio_index.models import (
    IdealPortfolio,
    IdealPortfolioElement,
    Money,
    OrderElement,
    OrderPlan,
    RealPortfolio,
    RealPortfolioElement,
)
from py_portfolio_index.operators import MIN_ORDER_MONEY, generate_order_plan
from py_portfolio_index.portfolio_providers.base_portfolio import BaseProvider
from py_portfolio_index.portfolio_providers.robinhood import RobinhoodProvider
from py_portfolio_index.portfolio_providers.webull import WebullProvider

STRATEGIES = [
    PurchaseStrategy.LARGEST_DIFF_FIRST,
    PurchaseStrategy.CHEAPEST_FIRST,
    PurchaseStrategy.PEANUT_BUTTER,
]


def fixed_prices(prices: dict[str, Decimal]):
    return lambda tickers: {t: prices[t] for t in tickers}


def scenario(seed: int, count: int = 200, size: int = 10_000, invested: float = 0.9):
    """A portfolio that roughly tracks an index, with some cash to spend."""
    rng = random.Random(seed)
    raw = [rng.random() ** 3 for _ in range(count)]
    ideal = IdealPortfolio(holdings=[IdealPortfolioElement(ticker=f"T{i}", weight=Decimal(w / sum(raw))) for i, w in enumerate(raw)])
    real = RealPortfolio(
        holdings=[
            RealPortfolioElement(
                ticker=h.ticker,
                units=1,
                value=Money(value=float(h.weight) * size * invested * rng.uniform(0.8, 1.2)),
            )
            for h in ideal.holdings
        ]
    )
    prices = {h.ticker: Decimal(str(round(rng.lognormvariate(4, 1.2), 2))) for h in ideal.holdings}
    gaps = {h.ticker: h.weight * size - real.get_holding(h.ticker).value.decimal for h in ideal.holdings}
    return real, ideal, prices, gaps


@pytest.mark.parametrize("strategy", STRATEGIES)
@pytest.mark.parametrize("fractional", [True, False])
@pytest.mark.parametrize("purchase_power", [50, 200, 1000, 5000])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_orders_stay_within_gap_and_purchase_power(strategy, fractional, purchase_power, seed):
    real, ideal, prices, gaps = scenario(seed)
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices(prices),
        buy_order=strategy,
        target_size=10_000,
        purchase_power=purchase_power,
        fractional_shares=fractional,
    )
    total = Decimal(0)
    for order in plan.to_buy:
        value = order.inferred_value.decimal
        # never buy past the target weight: the $2 minimum used to inflate small gaps
        assert value <= gaps[order.ticker] + Decimal("0.000001"), order
        assert value >= MIN_ORDER_MONEY.decimal, order
        total += value
    assert total <= Decimal(purchase_power) + Decimal("0.000001")


@pytest.mark.parametrize("strategy", STRATEGIES)
def test_gap_below_minimum_is_skipped(strategy):
    ideal = IdealPortfolio(holdings=[IdealPortfolioElement(ticker="AAA", weight=0.5), IdealPortfolioElement(ticker="BBB", weight=0.5)])
    # AAA is $0.50 short of target, BBB is $100 short
    real = RealPortfolio(
        holdings=[
            RealPortfolioElement(ticker="AAA", units=1, value=Money(value="499.50")),
            RealPortfolioElement(ticker="BBB", units=1, value=Money(value=400)),
        ]
    )
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices({"AAA": Decimal(10), "BBB": Decimal(10)}),
        buy_order=strategy,
        target_size=1000,
        purchase_power=1000,
    )
    assert {o.ticker: o.value for o in plan.to_buy} == {"BBB": Money(value=100)}


def test_last_order_does_not_overshoot_remaining_cash():
    ideal = IdealPortfolio(holdings=[IdealPortfolioElement(ticker="AAA", weight=0.5), IdealPortfolioElement(ticker="BBB", weight=0.5)])
    real = RealPortfolio(holdings=[])
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices({"AAA": Decimal(10), "BBB": Decimal(10)}),
        buy_order=PurchaseStrategy.LARGEST_DIFF_FIRST,
        target_size=1000,
        purchase_power=Decimal("501"),
    )
    # $1 left after the first order is under the minimum, so stop rather than buy $2
    assert [o.value for o in plan.to_buy] == [Money(value=500)]


def test_peanut_butter_spreads_cash_across_every_gap():
    ideal = IdealPortfolio(holdings=[IdealPortfolioElement(ticker=t, weight=0.25) for t in ["AAA", "BBB", "CCC", "DDD"]])
    real = RealPortfolio(
        holdings=[
            RealPortfolioElement(ticker="AAA", units=1, value=Money(value=150)),
            RealPortfolioElement(ticker="BBB", units=1, value=Money(value=200)),
            RealPortfolioElement(ticker="CCC", units=1, value=Money(value=250)),
            # overweight, so the gaps ($100 + $50 + $0) exceed target minus holdings
            RealPortfolioElement(ticker="DDD", units=1, value=Money(value=300)),
        ]
    )
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices(dict.fromkeys(["AAA", "BBB", "CCC", "DDD"], Decimal(10))),
        buy_order=PurchaseStrategy.PEANUT_BUTTER,
        target_size=1000,
        purchase_power=75,
    )
    # half of each gap; the strategy used to be dropped after the first ticker
    values = {o.ticker: round(o.value.decimal, 6) for o in plan.to_buy}
    assert values == {"AAA": Decimal(50), "BBB": Decimal(25)}


@pytest.mark.parametrize("purchase_power", [50, 200, 1000])
@pytest.mark.parametrize("seed", [1, 2, 3])
def test_peanut_butter_spends_cash_when_small_gaps_drop_out(purchase_power, seed):
    real, ideal, prices, gaps = scenario(seed)
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices(prices),
        buy_order=PurchaseStrategy.PEANUT_BUTTER,
        target_size=10_000,
        purchase_power=purchase_power,
    )
    spent = sum((o.value.decimal for o in plan.to_buy), Decimal(0))
    # gaps under the minimum can never be bought, so they cap what can be spent
    buyable = sum((g for g in gaps.values() if g >= MIN_ORDER_MONEY.decimal), Decimal(0))
    assert spent > min(Decimal(purchase_power), buyable) * Decimal("0.99")
    # still spread: every order is the same fraction of its gap
    fractions = {round(o.value.decimal / gaps[o.ticker], 6) for o in plan.to_buy if o.value.decimal < gaps[o.ticker]}
    assert len(fractions) <= 2


def test_peanut_butter_without_room_to_buy():
    ideal = IdealPortfolio(holdings=[IdealPortfolioElement(ticker="AAA", weight=0.5), IdealPortfolioElement(ticker="BBB", weight=0.5)])
    # held value equals the target, which used to divide by zero
    real = RealPortfolio(
        holdings=[
            RealPortfolioElement(ticker="AAA", units=1, value=Money(value=400)),
            RealPortfolioElement(ticker="BBB", units=1, value=Money(value=600)),
        ]
    )
    plan = generate_order_plan(
        real,
        ideal,
        fixed_prices({"AAA": Decimal(10), "BBB": Decimal(10)}),
        buy_order=PurchaseStrategy.PEANUT_BUTTER,
        target_size=1000,
        purchase_power=500,
    )
    assert [(o.ticker, o.value) for o in plan.to_buy] == [("AAA", Money(value=100))]


@pytest.mark.parametrize(
    "value, places, expected",
    [
        (Decimal("3.14159"), 2, Decimal("3.14")),
        (Decimal("2.71828"), 3, Decimal("2.718")),
        (Decimal("0.999"), 0, Decimal(0)),
        (Decimal("5"), 2, Decimal("5")),
    ],
)
def test_round_down_to_place(value, places, expected):
    assert round_down_to_place(value, places) == expected


class RecordingProvider(BaseProvider):
    def __init__(self, price: Decimal):
        super().__init__()
        self.price = price
        self.calls: list[tuple[str, Decimal, Money | None]] = []

    def _get_instrument_price(self, ticker, at_day=None, fail_on_missing=True):
        return self.price

    def buy_instrument(self, ticker, qty, value=None):
        self.calls.append((ticker, qty, value))
        return True


@pytest.mark.parametrize(
    "price, value, units",
    [
        # $2 of a $500 share used to round up to 0.01 shares: $5
        (Decimal(500), 2, Decimal(0)),
        (Decimal(3), 10, Decimal("3.33")),
        (Decimal(7), 70, Decimal(10)),
    ],
)
def test_value_orders_round_units_down(price, value, units):
    provider = RecordingProvider(price)
    provider.handle_order_element(OrderElement(ticker="AAA", order_type=OrderType.BUY, value=Money(value=value), qty=None))
    [(_, qty, sent_value)] = provider.calls
    assert qty == units
    assert qty * price <= Decimal(value)
    assert sent_value == Money(value=value)


def bare_webull() -> tuple[WebullProvider, list]:
    provider = WebullProvider.__new__(WebullProvider)
    placed: list = []
    provider._place_order = lambda ticker, qty, side, limit_price=None: placed.append((ticker, qty, side))  # type: ignore[method-assign]
    provider._get_instrument = lambda ticker: {"fractionable": True}  # type: ignore[method-assign]
    return provider, placed


def test_webull_skips_orders_below_one_increment():
    provider, placed = bare_webull()
    assert provider.buy_instrument("AAA", Decimal(0), Money(value=2)) is False
    assert placed == []


def test_webull_places_rounded_down_quantity():
    provider, placed = bare_webull()
    assert provider.buy_instrument("AAA", Decimal("3.33"), Money(value=100)) is True
    assert placed == [("AAA", Decimal(3), "BUY"), ("AAA", Decimal("0.33"), "BUY")]


def test_webull_leaves_out_a_fraction_under_its_minimum():
    provider, placed = bare_webull()
    assert provider.buy_instrument("AAA", Decimal("3.33"), Money(value=10)) is True
    assert placed == [("AAA", Decimal(3), "BUY")]


def bare_robinhood() -> RobinhoodProvider:
    provider = RobinhoodProvider.__new__(RobinhoodProvider)
    provider._local_instrument_cache = [{"symbol": "AAA", "url": "instrument/AAA"}]  # type: ignore[attr-defined]
    provider._get_cached_value = lambda key, value=None, callable=None, **kwargs: callable()  # type: ignore[method-assign]
    return provider


@pytest.fixture
def robinhood_api(monkeypatch):
    import robin_stocks.robinhood.orders as orders
    import robin_stocks.robinhood.stocks as stocks

    posted: list[dict] = []

    class Response:
        status_code = 201

        def json(self):
            return {"id": "order-1"}

    class Session:
        def post(self, url, json=None, data=None, timeout=None):
            posted.append(json or data)
            return Response()

    monkeypatch.setattr(orders, "get_latest_price", lambda symbol, price_type, include_extended_hours: ["33.33"])
    monkeypatch.setattr(orders, "load_account_profile", lambda account_number=None, info=None: "account/1")
    monkeypatch.setattr(stocks, "SESSION", Session())
    monkeypatch.setattr(stocks, "orders_url", lambda: "orders/")
    monkeypatch.setattr(stocks, "update_session", lambda key, value: None)
    return posted


@pytest.mark.parametrize(
    "value, quantity",
    [
        # 99.98 / 33.33 is 2.9997; rounding to nearest bought 3.00 shares, $0.01 over
        (Money(value="99.98"), 2.99),
        (Money(value=100), 3.0),
        (Money(value=10), 0.3),
    ],
)
def test_robinhood_value_orders_round_quantity_down(robinhood_api, value, quantity):
    bare_robinhood()._buy_instrument("AAA", 0, value)
    [payload] = robinhood_api
    assert payload["quantity"] == quantity
    assert Decimal(str(payload["quantity"])) * Decimal("33.33") <= value.decimal


def otc_robinhood(fractional: str = "untradable") -> RobinhoodProvider:
    provider = bare_robinhood()
    provider._local_instrument_cache = [{"symbol": "AAA", "url": "instrument/AAA", "tradability": "tradable", "fractional_tradability": fractional}]
    return provider


@pytest.mark.parametrize(
    "qty, value, quantity",
    [
        # planned at $33.00; resizing at the $33.33 ask would give 2.97 shares
        (Decimal(3), Money(value=99), 3),
        (Decimal("3.55"), Money(value="118.5"), 3),
        (Decimal("2.5"), None, 2),
    ],
)
def test_robinhood_buys_whole_shares_where_fractions_are_refused(robinhood_api, qty, value, quantity):
    assert otc_robinhood().buy_instrument("AAA", qty, value) is True
    assert [x["quantity"] for x in robinhood_api] == [quantity]


def test_robinhood_refuses_less_than_a_whole_otc_share(robinhood_api):
    with pytest.raises(OrderError, match="whole-share"):
        otc_robinhood().buy_instrument("AAA", Decimal("0.6"), Money(value=20))
    assert robinhood_api == []


def test_robinhood_needs_an_ask_price(robinhood_api, monkeypatch):
    import robin_stocks.robinhood.orders as orders

    monkeypatch.setattr(orders, "get_latest_price", lambda *args: ["0.00"])
    with pytest.raises(OrderError, match="no ask price"):
        otc_robinhood().buy_instrument("AAA", Decimal(3), Money(value=99))
    assert robinhood_api == []


def test_robinhood_fractional_support_follows_the_instrument():
    for flag, buy, sell in [("tradable", True, True), ("position_closing_only", False, True), ("untradable", False, False)]:
        provider = otc_robinhood(flag)
        assert (provider.supports_fractional("AAA"), provider.supports_fractional("AAA", OrderType.SELL)) == (buy, sell)
    # symbols the instrument list doesn't cover go by the known OTC names
    assert bare_robinhood().supports_fractional("TCEHY") is False
    assert bare_robinhood().supports_fractional("AAPL") is True


def test_robinhood_orders_the_tradable_instrument(robinhood_api):
    provider = bare_robinhood()
    provider._local_instrument_cache = [
        {"symbol": "AAA", "url": "live", "tradability": "tradable", "fractional_tradability": "tradable"},
        {"symbol": "AAA", "url": "delisted", "tradability": "untradable", "fractional_tradability": "untradable"},
        {"symbol": "BBB", "url": "closing", "tradability": "position_closing_only", "fractional_tradability": "untradable"},
    ]
    assert provider.valid_assets == {"AAA"}
    provider.buy_instrument("AAA", Decimal("1.5"), Money(value=50))
    assert robinhood_api[0]["instrument"] == "live"


def test_robinhood_sells_whole_shares_where_fractions_are_refused(monkeypatch):
    import robin_stocks.robinhood.orders as orders

    sold: list = []
    monkeypatch.setattr(orders, "order_sell_market", lambda symbol, quantity, timeInForce: sold.append(quantity) or {"id": "1"})
    assert otc_robinhood().sell_instrument("AAA", Decimal("2.7")) is True
    assert sold == [2]
    with pytest.raises(OrderError, match="whole-share"):
        otc_robinhood().sell_instrument("AAA", Decimal("0.7"))


def test_robinhood_refuses_orders_below_one_increment(robinhood_api):
    with pytest.raises(OrderError):
        bare_robinhood()._buy_instrument("AAA", 0, Money(value="0.30"))
    assert robinhood_api == []


@pytest.mark.parametrize("message", ["Request was throttled. available in 0 seconds", "Too many requests for fractional orders"])
def test_robinhood_throttle_retry_keeps_value(monkeypatch, message):
    import py_portfolio_index.portfolio_providers.robinhood as robinhood

    monkeypatch.setattr(robinhood, "sleep", lambda seconds: None)
    provider = bare_robinhood()
    calls = []
    responses = [{"detail": message}, {"id": "order-1"}]

    def fake_buy(symbol, qty, value=None):
        calls.append((symbol, qty, value))
        return responses.pop(0)

    provider._buy_instrument = fake_buy  # type: ignore[method-assign]
    assert provider.buy_instrument("AAA", Decimal("0.01"), Money(value=2)) is True
    # the retry used to drop the value and buy the rounded-up quantity instead
    assert calls == [("AAA", 0.01, Money(value=2)), ("AAA", 0.01, Money(value=2))]


def webull_ordering(exchange: str, price: Decimal | None = Decimal("10.01")) -> tuple[WebullProvider, list]:
    provider = WebullProvider.__new__(WebullProvider)
    orders: list = []

    class Order:
        def place_order(self, account_id, new_orders):
            orders.extend(new_orders)
            return SimpleNamespace(status_code=200)

    provider._api = SimpleNamespace(order_v3=Order())  # type: ignore[attr-defined]
    provider._account_id = "account"  # type: ignore[attr-defined]
    provider._server_exception = RuntimeError  # type: ignore[attr-defined]
    provider._get_instrument = lambda ticker: {"instrument_id": "1", "category": "US_STOCK", "exchange": exchange}  # type: ignore[method-assign]
    provider._get_instrument_price = lambda ticker, *args, **kwargs: price  # type: ignore[method-assign]
    return provider, orders


def test_webull_listed_order_stays_market():
    provider, orders = webull_ordering("NYSE")
    provider.buy_instrument("AAA", Decimal("3.5"), Money(value=35))
    assert [(x["order_type"], x["quantity"]) for x in orders] == [("MARKET", "3"), ("MARKET", "0.5")]
    assert all("limit_price" not in x for x in orders)


def test_webull_otc_buy_is_whole_share_limit_above_quote():
    provider, orders = webull_ordering("OTC Pink")
    provider.buy_instrument("AAAAY", Decimal("3.5"), Money(value=35))
    assert [(x["order_type"], x["quantity"], x["limit_price"]) for x in orders] == [("LIMIT", "3", "10.12")]


def test_webull_otc_sell_limits_below_quote():
    provider, orders = webull_ordering("OTC")
    provider.sell_instrument("AAAAY", Decimal(2))
    assert orders[0]["limit_price"] == "9.90"


def test_webull_otc_keeps_ticks_under_a_dollar():
    provider, orders = webull_ordering("OTC", Decimal("0.5"))
    provider.buy_instrument("AAAAY", Decimal(2), Money(value=1))
    assert orders[0]["limit_price"] == "0.5050"


def test_webull_otc_without_quote_fails_the_order():
    provider, orders = webull_ordering("OTC", None)
    with pytest.raises(OrderError):
        provider.buy_instrument("AAAAY", Decimal(2), Money(value=20))
    assert orders == []


@pytest.mark.parametrize(
    "qty, called",
    [(Decimal(5), ("market", 5)), (Decimal("404.39"), ("fractional", 404.39))],
)
def test_robinhood_sell_routes_by_share_type(monkeypatch, qty, called):
    import robin_stocks.robinhood.orders as orders

    calls: list = []
    monkeypatch.setattr(orders, "order_sell_market", lambda symbol, quantity, timeInForce: calls.append(("market", quantity)) or {"id": "1"})
    monkeypatch.setattr(orders, "order_sell_fractional_by_quantity", lambda symbol, quantity: calls.append(("fractional", quantity)) or {"id": "1"})

    assert bare_robinhood().sell_instrument("AAA", qty, Money(value=100)) is True
    assert calls == [called]


def test_robinhood_sell_retries_when_throttled(monkeypatch):
    import py_portfolio_index.portfolio_providers.robinhood as module

    monkeypatch.setattr(module, "sleep", lambda seconds: None)
    provider = bare_robinhood()
    replies = [{"detail": "Request was throttled. Expected available in 1 seconds."}, {"id": "1"}]
    provider._sell_instrument = lambda symbol, qty: replies.pop(0)  # type: ignore[method-assign]

    assert provider.sell_instrument("AAA", Decimal(2)) is True
    assert replies == []


def test_robinhood_sell_needs_a_quantity():
    with pytest.raises(OrderError):
        bare_robinhood().sell_instrument("AAA", Decimal(0), Money(value=10))


def test_webull_otc_limit_uses_the_given_price_without_a_quote():
    provider, orders = webull_ordering("OTC", None)
    order = OrderElement(ticker="AAAAY", order_type=OrderType.BUY, value=None, qty=3, limit_price=Money(value="54.64"))

    provider.handle_order_element(order)

    assert [(x["order_type"], x["quantity"], x["limit_price"]) for x in orders] == [("LIMIT", "3", "54.64")]


def test_webull_listed_order_can_take_a_limit_too():
    provider, orders = webull_ordering("NYSE", None)
    order = OrderElement(ticker="AAA", order_type=OrderType.SELL, value=None, qty=3, limit_price=Money(value=10))

    provider.handle_order_element(order)

    assert [(x["order_type"], x["limit_price"]) for x in orders] == [("LIMIT", "10")]


def test_webull_orders_go_by_symbol_with_class_shares_spaced():
    provider, orders = webull_ordering("NYSE")
    provider.sell_instrument("BRK.B", Decimal(2))
    assert orders[0]["symbol"] == "BRK B"
    assert orders[0]["side"] == "SELL"
    assert orders[0]["support_trading_session"] == "CORE"
    assert "instrument_id" not in orders[0]


def test_webull_pink_sheet_listing_counts_as_otc():
    provider, orders = webull_ordering("PINL")
    provider.buy_instrument("SIEGY", Decimal("2.5"), Money(value=25))
    assert [(x["order_type"], x["quantity"]) for x in orders] == [("LIMIT", "2")]


def webull_quoting(handler) -> WebullProvider:
    provider = WebullProvider.__new__(WebullProvider)
    provider._api = SimpleNamespace(order_v3=SimpleNamespace(preview_order=handler))  # type: ignore[attr-defined]
    provider._account_id = "account"  # type: ignore[attr-defined]
    provider._server_exception = RuntimeError  # type: ignore[attr-defined]
    return provider


def test_webull_price_comes_from_a_one_share_market_preview():
    previewed = []

    def preview(account_id, orders):
        previewed.extend(orders)
        return SimpleNamespace(json=lambda: {"estimated_cost": "145.94", "estimated_transaction_fee": "0"})

    prices = webull_quoting(preview)._get_instrument_prices(["SIEGY"])

    assert prices == {"SIEGY": Decimal("145.94")}
    assert (previewed[0]["order_type"], previewed[0]["quantity"]) == ("MARKET", "1")


def test_webull_symbol_it_rejects_has_no_price():
    def preview(account_id, orders):
        raise RuntimeError("invalid market,symbol")

    provider = webull_quoting(preview)

    assert provider._get_instrument_prices(["ZZZZY"], fail_on_missing=False) == {"ZZZZY": None}
    with pytest.raises(PriceFetchError):
        provider._get_instrument_prices(["ZZZZY"])


def webull_listing(rows: dict[str, dict]) -> tuple[WebullProvider, list]:
    """A provider whose instrument list holds rows, recording each request's symbols."""
    provider, orders = webull_ordering("")
    del provider._get_instrument
    asked: list = []

    def list_instruments(symbols, category):
        asked.append(symbols)
        data = [{"symbol": x, "instrument_id": 7, "exchange_code": "NSQ", "status": "OC", **rows[x]} for x in symbols if x in rows]
        return SimpleNamespace(json=lambda: {"data": data})

    provider._api.instrument = SimpleNamespace(list_instruments=list_instruments)  # type: ignore[attr-defined]
    provider._local_instrument_cache = {}  # type: ignore[attr-defined]
    provider._unknown_symbols = set()  # type: ignore[attr-defined]
    provider._save_local_instrument_cache = lambda: None  # type: ignore[method-assign]
    return provider, asked


def test_webull_instruments_are_looked_up_in_bulk_once_a_day():
    provider, asked = webull_listing({"AAPL": {"fractionable": True}, "BRK B": {"fractionable": True}, "RHHBY": {"fractionable": False, "status": "CO"}})

    # liquidate only and unknown symbols can't be bought
    assert provider.buyable_symbols(["AAPL", "BRK.B", "RHHBY", "ROG.SW"]) == {"AAPL", "BRK.B"}
    assert provider.buyable_symbols(["AAPL", "ROG.SW"]) == {"AAPL"}
    assert asked == [["AAPL", "BRK B", "RHHBY", "ROG SW"]]

    provider._local_instrument_cache["AAPL"]["checked"] -= 25 * 60 * 60
    assert provider.supports_fractional("AAPL") is True
    assert asked[1:] == [["AAPL"]]


def test_webull_keeps_going_when_instruments_cannot_be_looked_up():
    provider, _ = webull_listing({})

    def fail(symbols, category):
        raise RuntimeError("down")

    provider._api.instrument.list_instruments = fail  # type: ignore[attr-defined]
    assert provider.buyable_symbols(["AAPL"]) == {"AAPL"}
    assert provider.supports_fractional("AAPL") is True


def test_webull_orders_whole_shares_of_symbols_without_fractions():
    provider, _ = webull_listing({"QWLD": {"fractionable": False}})
    placed: list = []
    provider._place_order = lambda ticker, qty, side, limit_price=None: placed.append((qty, side))  # type: ignore[method-assign]

    provider.buy_instrument("QWLD", Decimal("2.5"), Money(value=250))
    provider.sell_instrument("QWLD", Decimal("1.5"))
    assert placed == [(2, "BUY"), (1, "SELL")]
    with pytest.raises(OrderError, match="whole-share"):
        provider.buy_instrument("QWLD", Decimal("0.5"), Money(value=50))


def test_webull_refuses_a_fractional_buy_under_its_minimum():
    provider, placed = bare_webull()
    with pytest.raises(OrderError, match="minimum"):
        provider.buy_instrument("AAA", Decimal("0.4"), Money(value=4))
    provider.buy_instrument("AAA", Decimal("0.5"), Money(value=5))
    assert placed == [("AAA", Decimal("0.5"), "BUY")]


@pytest.mark.parametrize("error", [OrderError("refused"), ConnectionError("lost")])
def test_webull_says_when_only_the_whole_shares_were_placed(error):
    provider, placed = bare_webull()

    def place(ticker, qty, side, limit_price=None):
        if qty < 1:
            raise error
        placed.append((ticker, qty, side))

    provider._place_order = place  # type: ignore[method-assign]
    with pytest.raises(PartialOrderError, match="Placed a buy of 3 AAA"):
        provider.buy_instrument("AAA", Decimal("3.5"), Money(value=350))
    # nothing placed is an ordinary failure
    with pytest.raises(type(error)) as failure:
        provider.buy_instrument("AAA", Decimal("0.5"), Money(value=50))
    assert not isinstance(failure.value, PartialOrderError)


def test_partly_placed_order_does_not_stop_the_plan():
    provider, _ = bare_webull()
    handled: list = []

    def handle(item, dry_run=False):
        handled.append(item.ticker)
        raise PartialOrderError("some of it")

    provider.handle_order_element = handle  # type: ignore[method-assign]
    orders = [OrderElement(ticker=x, order_type=OrderType.BUY, value=Money(value=50), qty=None) for x in ("AAA", "BBB")]
    provider.purchase_order_plan(OrderPlan(to_buy=orders, to_sell=[]), ignore_unsettled=False)
    assert handled == ["AAA", "BBB"]
