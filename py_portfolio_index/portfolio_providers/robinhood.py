import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timezone
from decimal import Decimal
from os import environ
from time import sleep

from py_portfolio_index.common import divide_into_batches, round_down_to_place
from py_portfolio_index.constants import Logger
from py_portfolio_index.enums import OrderType, ProviderType
from py_portfolio_index.exceptions import ConfigurationError, OrderError, PriceFetchError
from py_portfolio_index.models import (
    DividendResult,
    Money,
    ProfitModel,
    RealPortfolio,
    RealPortfolioElement,
)
from py_portfolio_index.portfolio_providers.base_portfolio import (
    BaseProvider,
    ObjectKey,
)
from py_portfolio_index.portfolio_providers.helpers.robinhood import (
    ROBINHOOD_PASSWORD_ENV,
    ROBINHOOD_USERNAME_ENV,
    validate_login,
)

FRACTIONAL_SLEEP = 60
BATCH_SIZE = 50


def nearest_value(all_historicals, pivot) -> dict | None:
    filtered = [z for z in all_historicals if z]
    if not filtered:
        return None
    return min(
        filtered,
        key=lambda x: abs(datetime.strptime(x["begins_at"], "%Y-%m-%dT%H:%M:%S%z").date() - pivot),
    )


def nearest_multi_value(symbol: str, all_historicals, pivot: date | None = None) -> Decimal | None:
    filtered = [z for z in all_historicals if z and z["symbol"] == symbol]
    if not filtered:
        return None
    if pivot is not None:
        lpivot = pivot
        closest = min(
            filtered,
            key=lambda x: abs(datetime.strptime(x["begins_at"], "%Y-%m-%dT%H:%M:%S%z").date() - lpivot),
        )
    else:
        closest = filtered[0]
    if closest:
        value = closest.get("last_trade_price", closest.get("high_price", None))
        return Decimal(value)
    return None


class InstrumentDict(dict):
    def __init__(self, refresher, *args):
        super().__init__(*args)
        self.refresher = refresher

    def __missing__(self, key):
        mapping = self.refresher()
        self.update(mapping)
        if key in self:
            return self[key]
        raise ValueError(f"Could not find instrument {key} after refresh")


class RobinhoodProvider(BaseProvider):
    """Provider for interacting with stocks held in
    Robinhood.
    """

    PROVIDER: ProviderType = ProviderType.ROBINHOOD
    # 50 live quotes per request
    QUOTE_PRIORITY = 3
    SUPPORTS_BATCH_HISTORY: int = 70

    def __init__(
        self,
        username: str | None = None,
        password: str | None = None,
        skip_cache: bool = False,
        external_auth: bool = False,
    ):
        import robin_stocks.robinhood as r

        if not username:
            username = environ.get(ROBINHOOD_USERNAME_ENV, None)
        if not password:
            password = environ.get(ROBINHOOD_PASSWORD_ENV, None)
        if not (username and password) and not external_auth:
            raise ConfigurationError("Must provide username and password arguments or set environment variables ROBINHOOD_USERNAME and ROBINHOOD_PASSWORD ")
        self._provider = r
        BaseProvider.__init__(self)
        if not external_auth:
            self._provider.login(username=username, password=password)
        else:
            validate_login()
        self._local_instrument_cache: list[dict] = []
        if not skip_cache:
            self._load_local_instrument_cache()

    @property
    def valid_assets(self) -> set[str]:
        if not self._local_instrument_cache:
            self._load_local_instrument_cache()
        return self._get_cached_value(
            ObjectKey.MISC,
            value="valid_tickers",
            # closing-only and untradable symbols can't be bought
            callable=lambda: {symbol for symbol, row in self._instruments_by_symbol().items() if row.get("tradability", "tradable") == "tradable"},
        )

    def _instruments_by_symbol(self) -> dict[str, dict]:
        """Robinhood's instrument for each symbol.

        A symbol can have several, as old ones stay listed after a delisting or
        a move between exchanges, so the one that can be traded wins.
        """

        def build() -> dict[str, dict]:
            rank = {"tradable": 2, "position_closing_only": 1}
            found: dict[str, dict] = {}
            for row in self._local_instrument_cache:
                current = found.get(row["symbol"])
                if current is None or rank.get(row.get("tradability", ""), 0) >= rank.get(current.get("tradability", ""), 0):
                    found[row["symbol"]] = row
            return found

        return self._get_cached_value(ObjectKey.MISC, value="instruments_by_symbol", callable=build)

    def supports_fractional(self, ticker: str, order_type: OrderType = OrderType.BUY) -> bool:
        """Robinhood takes no fractional orders for OTC names, nor for some listed ones."""
        tradability = self._instruments_by_symbol().get(ticker, {}).get("fractional_tradability")
        if tradability is None:
            from py_portfolio_index.bin import otc_symbols

            return ticker not in otc_symbols()
        if order_type == OrderType.SELL:
            return tradability in ("tradable", "position_closing_only")
        return tradability == "tradable"

    def _load_local_instrument_cache(self):
        import json
        from pathlib import Path

        from platformdirs import user_cache_dir

        path = Path(user_cache_dir("py_portfolio_index", ensure_exists=True))
        file = path / "robinhood_instruments.json"
        if not file.exists():
            self._local_instrument_cache = {}
            return
        with open(file, "r") as f:
            self._local_instrument_cache = json.load(f)

    def _save_local_instrument_cache(self):
        import json
        from pathlib import Path

        from platformdirs import user_cache_dir

        path = Path(user_cache_dir("py_portfolio_index", ensure_exists=True))
        file = path / "robinhood_instruments.json"
        with open(file, "w") as f:
            json.dump(self._local_instrument_cache, f)

    def _get_instrument_price(self, ticker: str, at_day: date | None = None, fail_on_missing: bool = True) -> Decimal | None:
        if at_day:
            historicals = self._provider.get_stock_historicals([ticker], interval="day", span="year", bounds="regular")
            closest = nearest_value(historicals, at_day)
            if closest:
                return Decimal(closest["high_price"])
            raise PriceFetchError(
                [ticker],
                f"No historical data found for ticker {ticker} on date {at_day.isoformat()}",
            )
        else:
            quotes = self._provider.get_quotes([ticker])
            if not quotes[0]:
                return None
            rval = Decimal(quotes[0]["ask_price"])
            return rval

    def _buy_instrument(self, symbol: str, qty: float, value: Money | None = None) -> dict:
        """Custom function to enable evolution with the robinhood API"""
        from uuid import uuid4

        from robin_stocks.robinhood.orders import (
            get_latest_price,
            load_account_profile,
            round_price,
        )
        from robin_stocks.robinhood.stocks import (
            # request_post,
            SESSION,
            orders_url,
            update_session,
        )

        def request_post(url, payload=None, timeout=16, json=False, jsonify_data=True, retry: int = 1):
            """For a given url and payload, makes a post request and returns the response. Allows for responses other than 200.

            :param url: The url to send a post request to.
            :type url: str
            :param payload: Dictionary of parameters to pass to the url as url/?key1=value1&key2=value2.
            :type payload: Optional[dict]
            :param timeout: The time for the post to wait for a response. Should be slightly greater than multiples of 3.
            :type timeout: Optional[int]
            :param json: This will set the 'content-type' parameter of the session header to 'application/json'
            :type json: bool
            :param jsonify_data: If this is true, will return requests.post().json(), otherwise will return response from requests.post().
            :type jsonify_data: bool
            :returns: Returns the data from the post request.

            """
            data = None
            res = None
            if json:
                update_session("Content-Type", "application/json")
                res = SESSION.post(url, json=payload, timeout=timeout)
                update_session("Content-Type", "application/x-www-form-urlencoded; charset=utf-8")
            else:
                res = SESSION.post(url, data=payload, timeout=timeout)

            if res.status_code == 429:
                sleep(5 * retry)
                return request_post(url, payload, timeout, json, jsonify_data, retry + 1)
            if res.status_code not in [
                200,
                201,
                202,
                204,
                301,
                302,
                303,
                304,
                307,
                400,
                401,
                402,
                403,
            ]:
                res.raise_for_status()

            data = res.json()
            if jsonify_data:
                return data
            else:
                return res

        price = round_price(next(iter(get_latest_price(symbol, "ask_price", False)), 0.00))
        if not Decimal(str(price)) > 0:
            raise OrderError(f"Robinhood has no ask price for {symbol}")
        if not self.supports_fractional(symbol):
            # keep a planned whole-share count: resizing it at a moved quote would make it fractional
            if value and qty != int(qty):
                qty = float(value.decimal / Decimal(str(price)))
            qty = int(qty)
            if qty <= 0:
                raise OrderError(f"Robinhood only takes whole-share orders for {symbol}, and {value} is less than one share")
        elif value:
            # round down: rounding to nearest buys up to half a hundredth of a share more than asked
            qty = float(round_down_to_place(value.decimal / Decimal(str(price)), 2))
        if qty <= 0:
            raise OrderError(f"{value} of {symbol} is less than the smallest share increment")

        account = self._get_cached_value(
            ObjectKey.MISC,
            value="account_id",
            callable=lambda: load_account_profile(account_number=None, info="url"),
        )
        payload = {
            "account": account,
            "instrument": self._instruments_by_symbol()[symbol]["url"],
            "order_form_version": "4",
            "preset_percent_limit": "0.05",
            "symbol": symbol,
            "price": price,
            "quantity": qty,
            "ref_id": str(uuid4()),
            "type": "limit",
            "time_in_force": "gfd",
            "trigger": "immediate",
            "market_hours": "regular_hours",
            "side": "buy",
            "extended_hours": False,
            "bid_ask_timestamp": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S.%f"),
        }
        url = orders_url()
        data = request_post(url, payload, json=True, jsonify_data=True)

        return data or {}

    def _sell_instrument(self, symbol: str, qty: float) -> dict:
        from robin_stocks.robinhood.orders import (
            order_sell_fractional_by_quantity,
            order_sell_market,
        )

        if not self.supports_fractional(symbol, OrderType.SELL):
            if qty < 1:
                raise OrderError(f"Robinhood only takes whole-share orders for {symbol}")
            qty = int(qty)
        if qty == int(qty):
            data = order_sell_market(symbol, int(qty), timeInForce="gfd")
        else:
            data = order_sell_fractional_by_quantity(symbol, qty)
        return data or {}

    def buy_instrument(self, ticker: str, qty: Decimal, value: Money | None = None):
        float_qty = float(qty)
        return self._submit_with_retries(lambda: self._buy_instrument(ticker, float_qty, value))

    def sell_instrument(self, ticker: str, qty: Decimal, value: Money | None = None):
        if not qty:
            raise OrderError(f"Failed to sell {ticker}: no quantity given")
        float_qty = float(qty)
        return self._submit_with_retries(lambda: self._sell_instrument(ticker, float_qty))

    def _submit_with_retries(self, place: Callable[[], dict]) -> bool:
        output = place()
        msg = output.get("detail")
        if msg and "throttled" in msg:
            m = re.search("available in ([0-9]+) seconds", msg)
            if m:
                found = m.group(1)
                t = int(found)
            else:
                t = 30
            Logger.info(f"RH error: was throttled! Sleeping {t}")
            sleep(t)
            return self._submit_with_retries(place)
        elif msg and "Too many requests for fractional orders" in msg:
            Logger.info(f"RH error: was throttled on fractional orders! Sleeping {FRACTIONAL_SLEEP}")
            sleep(FRACTIONAL_SLEEP)
            return self._submit_with_retries(place)
        if not output.get("id"):
            if msg:
                Logger.error(msg)
                raise ValueError(msg)
            Logger.error(output)
            raise ValueError(output)
        return True

    def get_unsettled_instruments(self) -> set[str]:
        from robin_stocks.robinhood.orders import orders_url, request_get

        """We need to efficiently bypass
        paginating all orders if possible
        so just check the account info for if there
        is any cash held for orders first"""
        accounts_data = self._get_cached_value(ObjectKey.ACCOUNT, callable=self._provider.load_account_profile)
        if not accounts_data:
            raise ConfigurationError("Could not load account profile, check login")
        if float(accounts_data.get("cash_held_for_orders", 0)) == 0:
            return set()

        url = orders_url()
        from datetime import datetime, timedelta

        # naive local time on purpose: this goes out as an `updated_at` filter and
        # an offset-suffixed isoformat is a different string on the wire
        window = datetime.now() - timedelta(days=7)  # noqa: DTZ005
        data = request_get(url, "results", payload={"updated_at": window.isoformat()})
        orders = [item for item in data if item["cancel"] is not None]
        if len(orders) == len(data):
            # bit the bullet
            data = request_get(url, "paginate", payload={"updated_at": window.isoformat()})
        instrument_to_symbol_map = {row["url"]: row["symbol"] for row in self._local_instrument_cache}
        for item in orders:
            item["symbol"] = instrument_to_symbol_map[item["instrument"]]
        return {item["symbol"] for item in orders}

    def _refresh_local_instruments(self):
        from robin_stocks.robinhood.stocks import instruments_url, request_get

        instrument_url = instruments_url()
        instrument_info = request_get(instrument_url, dataType="pagination")
        self._local_instrument_cache = instrument_info
        self._save_local_instrument_cache()
        return self._local_instrument_cache

    def _process_cache_to_dict(self):
        return InstrumentDict(
            lambda: {row["url"]: row["symbol"] for row in self._refresh_local_instruments()},
            {row["url"]: row["symbol"] for row in self._local_instrument_cache},
        )

    def _get_local_instrument_symbol(self, instrument: str, refreshed: bool = False) -> str:
        instrument_to_symbol_map = self._get_cached_value(
            ObjectKey.MISC,
            value="instrument_to_symbol_map",
            callable=self._process_cache_to_dict,
        )
        try:
            out = instrument_to_symbol_map[instrument]
            return out
        except KeyError:
            if not refreshed:
                instrument_to_symbol_map = self._get_cached_value(
                    ObjectKey.MISC,
                    value="instrument_to_symbol_map",
                    callable=self._process_cache_to_dict,
                    # force refresh
                    max_age_seconds=1,
                )
                return self._get_local_instrument_symbol(instrument, True)
            raise

    def _get_stock_info(self, ticker: str) -> dict:
        matches = self._provider.find_instrument_data(ticker)
        for match in matches:
            if match["symbol"] == ticker:
                return {
                    "name": match["simple_name"],
                    "exchange": match["exchange"],
                    "market": match["market"],
                    "country": match["country"],
                    "tradable": bool(match["tradable"]),
                }
        return {}

    def get_holdings(self) -> RealPortfolio:
        accounts_data = self._get_cached_value(ObjectKey.ACCOUNT, callable=self._provider.load_account_profile)
        my_stocks = self._get_cached_value(ObjectKey.POSITIONS, callable=self._provider.get_open_stock_positions)
        unsettled = self._get_cached_value(ObjectKey.UNSETTLED, callable=self.get_unsettled_instruments)

        pre = {}
        symbols = []
        instrument_to_symbol_map = self._get_cached_value(
            ObjectKey.MISC,
            value="instrument_to_symbol_map",
            callable=self._process_cache_to_dict,
        )
        for row in my_stocks:
            local = {}
            local["units"] = row["quantity"]
            # instrument_data = self._provider.get_instrument_by_url(row["instrument"])
            ticker = instrument_to_symbol_map[row["instrument"]]
            local["ticker"] = ticker
            symbols.append(ticker)
            local["value"] = 0
            local["weight"] = 0
            pre[ticker] = local
        # grab this _after_, in case we had to refresh instruments
        inactive_stocks = {row["symbol"] for row in self._local_instrument_cache if row["state"] == "inactive"}
        symbols = [s for s in symbols if s not in inactive_stocks]
        prices = self.get_instrument_prices(symbols)
        total_value = Decimal("0.0")
        for s in symbols:
            price = prices[s]
            if not price:
                continue
            total_value += price * Decimal(pre[s]["units"])
        final = []
        pl = self.get_per_ticker_profit_or_loss()
        for s in symbols:
            local = pre[s]
            value = Decimal(prices[s] or 0) * Decimal(pre[s]["units"])
            local["value"] = Money(value=value)
            local["weight"] = value / total_value
            local["unsettled"] = s in unsettled
            if s in pl:
                local["appreciation"] = pl[s].appreciation
                local["dividends"] = pl[s].dividends
            final.append(local)
        out = [RealPortfolioElement(**row) for row in final]

        cash = Decimal(accounts_data["portfolio_cash"]) - Decimal(accounts_data["cash_held_for_orders"])
        return RealPortfolio(holdings=out, cash=Money(value=cash), provider=self)

    def _get_instrument_prices(
        self,
        tickers: list[str],
        at_day: date | None = None,
        fail_on_missing: bool = True,
    ) -> dict[str, Decimal | None]:
        ticker_list = tickers
        batches = []
        for batch in divide_into_batches(ticker_list, BATCH_SIZE):
            if at_day:
                historicals = self._provider.get_stock_historicals(batch, interval="day", span="year", bounds="regular")
                batches.append({s: nearest_multi_value(s, historicals, at_day) for s in batch})
            else:
                results = self._provider.get_quotes(batch)
                batches.append({s: nearest_multi_value(s, results) for s in batch})
        prices: dict[str, Decimal | None] = {}
        for fbatch in batches:
            prices = {**prices, **fbatch}
        return prices

    def get_per_ticker_profit_or_loss(self) -> dict[str, ProfitModel]:
        my_stocks = self._get_cached_value(ObjectKey.POSITIONS, callable=self._provider.get_open_stock_positions)
        instrument_to_symbol_map = self._get_cached_value(
            ObjectKey.MISC,
            callable=self._process_cache_to_dict,
        )
        divs: dict[str, Money] = self._get_cached_value(ObjectKey.DIVIDENDS, callable=self._get_dividends)
        output = {}
        prices = self.get_instrument_prices([x["symbol"] for x in my_stocks])
        for x in my_stocks:
            historical_value = Decimal(x["average_buy_price"]) * Decimal(x["quantity"])
            ticker = instrument_to_symbol_map[x["instrument"]]
            current_price = prices.get(ticker) or Decimal("0.0")
            current_value = current_price * Decimal(x["quantity"])
            pl = Money(value=current_value - historical_value)
            output[ticker] = ProfitModel(appreciation=pl, dividends=divs.get(ticker, Money(value=Decimal(0))))
        for k, v in divs.items():
            if k not in output:
                output[k] = ProfitModel(appreciation=Money(value=Decimal(0)), dividends=v)
        return output

    def _get_dividends(self) -> defaultdict[str, Money]:
        value = self._provider.get_dividends()
        output: defaultdict[str, Money] = defaultdict(lambda: Money(value=0))
        instrument_to_symbol_map = self._get_cached_value(
            ObjectKey.MISC,
            callable=self._process_cache_to_dict,
        )
        [item.update({"symbol": instrument_to_symbol_map[item["instrument"]]}) for item in value]
        for item in value:
            if item["state"] == "paid":
                output[item["symbol"]] += Money(value=float(item["amount"]))
        return output

    def get_dividend_details(self, start: datetime | None = None) -> list[DividendResult]:
        value = self._provider.get_dividends()
        instrument_to_symbol_map = self._get_cached_value(
            ObjectKey.MISC,
            callable=self._process_cache_to_dict,
        )
        [item.update({"symbol": instrument_to_symbol_map[item["instrument"]]}) for item in value]
        final = []
        for x in value:
            if x["state"] == "paid":
                paid_date = date.fromisoformat(x["payable_date"])
                if start and paid_date < start.date():
                    continue
                final.append(
                    DividendResult(
                        ticker=x["symbol"],
                        amount=Money(value=float(x["amount"])),
                        date=date.fromisoformat(x["payable_date"]),
                        provider=self.PROVIDER,
                        external_id=x["id"],
                    )
                )
        return final
