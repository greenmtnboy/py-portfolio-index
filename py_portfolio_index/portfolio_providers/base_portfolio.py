from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from math import ceil, floor
from typing import Any

from py_portfolio_index.common import (
    get_basic_stock_info,
    print_money,
    print_per,
    round_down_to_place,
)
from py_portfolio_index.constants import Logger
from py_portfolio_index.enums import ObjectKey, OrderType, ProviderType, RoundingStrategy
from py_portfolio_index.exceptions import OrderError, PartialOrderError, PriceFetchError
from py_portfolio_index.models import (
    DividendResult,
    Money,
    OrderElement,
    OrderPlan,
    ProfitModel,
    RealPortfolio,
    StockInfo,
    Transaction,
)
from py_portfolio_index.portfolio_providers.common import PriceCache


@dataclass
class CachedValue:
    value: Any
    fetcher: Callable
    set: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


class BaseProvider:
    PROVIDER: ProviderType = ProviderType.DUMMY
    # composite plans leave out smaller orders
    MIN_ORDER_VALUE = Money(value=1)
    MAX_ORDER_DECIMALS = 2
    SUPPORTS_BATCH_HISTORY = 0
    SUPPORTS_FRACTIONAL_SHARES = True
    # buy_instrument and sell_instrument take a limit_price
    SUPPORTS_LIMIT_ORDERS = False
    # takes orders for over-the-counter listings; planning buys an element's
    # OTC-only names elsewhere when this is off
    SUPPORTS_OTC = True
    # commission on each OTC order, where the broker charges one
    OTC_ORDER_FEE = Decimal(0)
    # how well this provider prices many symbols at once; a composite plan
    # prices everything through the highest one signed in. 0 is one symbol per
    # request, which is never used to price for others
    QUOTE_PRIORITY = 0

    def supports_fractional(self, ticker: str, order_type: OrderType = OrderType.BUY) -> bool:
        """Whether an order for ticker can include part of a share here.

        Brokers that limit fractional trading to some symbols override this.
        """
        return self.SUPPORTS_FRACTIONAL_SHARES

    def buyable_symbols(self, symbols: list[str]) -> set[str]:
        """Which of symbols this broker takes buy orders for.

        Planning asks once for everything it might buy, so a broker that looks
        symbols up can do it in bulk.
        """
        return set(symbols)

    def estimated_order_fee(self, ticker: str) -> Money:
        """The commission an order for ticker is expected to cost here.

        Only per-order OTC commissions are known; regulatory fees on sells and
        ADR custody fees are small and charged later, so they aren't counted.
        """
        from py_portfolio_index.bin import otc_symbols

        return Money(value=self.OTC_ORDER_FEE if ticker in otc_symbols() else 0)

    def __init__(self, quote_provider: BaseProvider | None = None) -> None:
        self.stock_info_cache: dict[str, StockInfo] = {}
        self._price_cache: PriceCache = PriceCache(
            fetcher=self._get_instrument_prices,
            single_fetcher=self._get_instrument_price,
        )
        self.CACHE: dict[str, CachedValue] = {}
        self._quote_provider = quote_provider

    def clear_cache(self, skip_clearing: list[str]):
        # entries are keyed "{ObjectKey}" or "{ObjectKey}_{value}"; callers name either form
        for key, value in self.CACHE.items():
            if any(key == skip or key.endswith(f"_{skip}") for skip in skip_clearing):
                continue
            value.value = None
        if self._quote_provider:
            self._quote_provider.clear_cache(skip_clearing)

    def _get_cached_value(
        self,
        key: ObjectKey,
        value: Any | None = None,
        max_age_seconds: int = 60 * 60,
        callable: Callable | None = None,
    ) -> Any:
        if value:
            skey = f"{key}_{value}"
        else:
            skey = f"{key}"
        if skey in self.CACHE:
            cached = self.CACHE[skey]
        elif callable:
            cached = CachedValue(value=None, fetcher=callable)
            self.CACHE[skey] = cached
        else:
            raise ValueError(f"No cached value or fetcher for {skey}")
        if cached.value:
            # total_seconds, not .seconds: the latter drops whole days, so a
            # day-old value would read as fresh
            age = datetime.now(timezone.utc) - cached.set
            if age.total_seconds() < max_age_seconds:
                return cached.value
        cached.value = cached.fetcher()
        cached.set = datetime.now(timezone.utc)

        return cached.value

    @property
    def valid_assets(self) -> set[str]:
        return set()

    @property
    def cash(self) -> Money:
        return self.get_holdings().cash or Money(value=0)

    def _get_instrument_price(self, ticker: str, at_day: date | None = None, fail_on_missing: bool = True):
        raise NotImplementedError

    def _get_instrument_prices(
        self,
        ticker: list[str],
        at_day: date | None = None,
        fail_on_missing: bool = True,
    ):
        raise NotImplementedError

    def get_holdings(self) -> RealPortfolio:
        raise NotImplementedError

    def get_per_ticker_profit_or_loss(self) -> dict[str, ProfitModel]:
        raise NotImplementedError

    def get_transactions(self) -> list[Transaction]:
        raise NotImplementedError

    def get_profit_or_loss(self) -> ProfitModel:
        raw = self.get_per_ticker_profit_or_loss().values()
        appreciation = sum([x.appreciation for x in raw], Money(value=0.0))
        dividends = sum([x.dividends for x in raw], Money(value=0.0))
        return ProfitModel(appreciation=appreciation, dividends=dividends)

    def get_instrument_prices(self, tickers: list[str], at_day: date | None = None) -> dict[str, Decimal | None]:
        if self._quote_provider:
            return self._quote_provider.get_instrument_prices(tickers, at_day)
        return self._price_cache.get_prices(tickers=tickers, date=at_day)

    def get_instrument_price(self, ticker: str, at_day: date | None = None) -> Decimal | None:
        if self._quote_provider:
            return self._quote_provider.get_instrument_price(ticker, at_day)
        return self._price_cache.get_price(ticker=ticker, date=at_day)

    def buy_instrument(self, ticker: str, qty: Decimal, value: Money | None = None) -> bool:
        raise NotImplementedError

    def sell_instrument(self, ticker: str, qty: Decimal, value: Money | None = None) -> bool:
        raise NotImplementedError

    def get_unsettled_instruments(self) -> set[str]:
        raise NotImplementedError

    def purchase_ticker_value_dict(
        self,
        to_buy: dict[str, Money],
        purchasing_power: Money | Decimal | float,
        plan_only: bool = False,
        fractional_shares: bool = True,
        skip_errored_stocks=False,
        rounding_strategy=RoundingStrategy.CLOSEST,
        ignore_unsettled: bool = True,
    ):
        purchased = Money(value=0)
        purchasing_power_resolved = Money(value=purchasing_power)
        target_value: Money = Money(value=sum([v for k, v in to_buy.items()]))
        diff = Money(value=0)
        if ignore_unsettled:
            unsettled = self.get_unsettled_instruments()
        else:
            unsettled = set()
        break_flag = False
        for key, value in to_buy.items():
            if key in unsettled:
                Logger.info(f"Skipping {key} with unsettled orders.")
                continue
            try:
                raw_price = self.get_instrument_price(key)
                if not raw_price:
                    raise ValueError(f"No price found for this instrument: {key}")
                price: Money = Money(value=raw_price)
                Logger.info(f"got price of {price} for {key}")
            except Exception:
                if not skip_errored_stocks:
                    raise
                else:
                    continue
            if price == Money(value=0):
                to_buy_currency = Money(value=0)
            else:
                to_buy_currency = value / price

            to_buy_units = self._calculate_buy_units(to_buy_currency, fractional_shares and self.supports_fractional(key), rounding_strategy)

            if not to_buy_units:
                Logger.info(f"skipping {key} because no units to buy")
                continue
            purchasing = price * to_buy_units

            Logger.info(f"Need to buy {to_buy_units} units of {key}.")
            if (purchasing_power_resolved - purchasing) < Money(value=0):
                Logger.info("Out of money, buying what is possible and exiting")
                break_flag = True
                purchasing = purchasing_power_resolved
                to_buy_units = Decimal(round(purchasing / price, 4).value)
            if to_buy_units > Decimal(0):
                Logger.info(f"going to buy {to_buy_units} of {key}")
                try:
                    successfully_purchased = True if plan_only else self.buy_instrument(key, to_buy_units)
                    if successfully_purchased:
                        purchasing_power_resolved = purchasing_power_resolved - purchasing
                        purchased += purchasing
                        diff += abs(value - purchasing)
                        Logger.info(f"bought {to_buy_units} of {key}, {purchasing_power_resolved} left")
                except Exception as e:
                    Logger.error(f"Failed to purchase {key}: {e!s}")
                    if not skip_errored_stocks:
                        raise
            if break_flag:
                Logger.info(f"No purchasing power left, purchased {print_money(purchased)} of {print_money(target_value)}.")
                break
        if not target_value.is_zero:
            Logger.info(f"$ diff from ideal for purchased stocks was {print_money(diff)}. {print_per(diff / target_value)} of total purchase goal.")

    def _calculate_buy_units(
        self,
        to_buy_currency: Money,
        fractional_shares: bool,
        rounding_strategy: RoundingStrategy,
    ) -> Decimal:
        if fractional_shares:
            return round(to_buy_currency, 4).decimal
        else:
            if rounding_strategy == RoundingStrategy.CLOSEST:
                return Decimal(int(round(to_buy_currency, 0)))
            elif rounding_strategy == RoundingStrategy.FLOOR:
                return Decimal(floor(to_buy_currency))
            elif rounding_strategy == RoundingStrategy.CEILING:
                return Decimal(ceil(to_buy_currency))
            else:
                raise ValueError("Invalid rounding strategy provided with non-fractional shares.")

    @staticmethod
    def _planned_price(element: OrderElement) -> Decimal | None:
        if element.price:
            return element.price.decimal
        if element.qty and element.value:
            return element.value.decimal / Decimal(str(element.qty))
        return None

    def handle_order_element(self, element: OrderElement, dry_run: bool = False):
        limit_price = element.limit_price.decimal if element.limit_price else None
        if limit_price and not self.SUPPORTS_LIMIT_ORDERS:
            raise OrderError(f"{self.PROVIDER} can't place limit orders for {element.ticker}")
        raw_price = limit_price
        if not raw_price:
            try:
                raw_price = self.get_instrument_price(element.ticker)
            except PriceFetchError:
                raw_price = None
        if not raw_price:
            # a planned order was priced when it was planned, possibly by another
            # broker; one this broker can't quote (Moomoo has no OTC quotes) can still be placed
            raw_price = self._planned_price(element)

        if not raw_price:
            raise OrderError(f"No price found for this instrument: {element.ticker}")
        price: Money = Money(value=raw_price)
        if element.qty:
            units = Decimal(element.qty)
            value = Money(value=units * price.decimal)

        elif element.value:
            Logger.info(f"got price of {price} for {element.ticker}")
            # round down: rounding up overspends, by 2.5x on a $2 order for a $500 share
            units = round_down_to_place((element.value / price).decimal, self.MAX_ORDER_DECIMALS)
            value = element.value
        else:
            raise OrderError("Order element must have qty or value")
        if not dry_run:
            limit: dict[str, Decimal] = {"limit_price": limit_price} if limit_price else {}
            if element.order_type == OrderType.BUY:
                self.buy_instrument(element.ticker, units, value, **limit)
                Logger.info(f"Bought {units} of {element.ticker}")
            elif element.order_type == OrderType.SELL:
                self.sell_instrument(element.ticker, units, value, **limit)
                Logger.info(f"Sold {units} of {element.ticker}")
            else:
                raise OrderError("Invalid order type")

        else:
            Logger.info(f"Would have {'bought' if element.order_type == OrderType.BUY else 'sold'} {units} of {element.ticker}")

    def _get_stock_info(self, ticker: str) -> dict:
        raise NotImplementedError

    def get_stock_info(self, ticker: str) -> StockInfo:
        cached = self.stock_info_cache.get(ticker, None)
        if not cached:
            dynamic = self._get_stock_info(ticker)
            basic = get_basic_stock_info(ticker, fail_on_missing=False)
            if basic:
                raw_data = basic.dict()
            else:
                raw_data = {}
            final = StockInfo(**{**raw_data, **dynamic})
            self.stock_info_cache[ticker] = final
            return final
        return cached

    def purchase_order_plan(
        self,
        plan: OrderPlan,
        skip_errored_stocks: bool = False,
        ignore_unsettled: bool = True,
        plan_only: bool = False,
        include_sell_orders: bool = False,
    ):
        if ignore_unsettled:
            unsettled = self.get_unsettled_instruments()
        else:
            unsettled = set()
        # sells go first so their proceeds are pending before the buys go in
        items = (plan.to_sell if include_sell_orders else []) + plan.to_buy
        for item in items:
            if item.order_type == OrderType.SELL and not include_sell_orders:
                continue
            if item.ticker in unsettled:
                Logger.info(f"Skipping {item.ticker} with unsettled orders.")
                continue
            try:
                self.handle_order_element(item, dry_run=plan_only)
            except PartialOrderError as e:
                # most of it went through, so carry on with the rest of the plan
                Logger.warning(str(e))
            except Exception as e:
                Logger.error(f"Failed to {item.order_type.value.lower()} {item.ticker}:{e!s}.")
                if not skip_errored_stocks:
                    raise

    def refresh(self):
        pass

    def _get_dividends(self):
        raise NotImplementedError

    def get_dividend_details(self, start: datetime | None = None) -> list[DividendResult]:
        raise NotImplementedError

    def get_dividend_history(self) -> dict[str, Money]:
        return self._get_cached_value(ObjectKey.DIVIDENDS, callable=self._get_dividends)

    def _shutdown(self):
        pass

    def shutdown(self):
        return self._shutdown()
