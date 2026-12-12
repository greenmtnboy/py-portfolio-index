"""Compare the indexes in the working tree (B) with the same files at an earlier commit (A).

    US           total_market
    Europe       eu_index
    World ex-US  world_ex_us
    US + Europe  A's total_market and eu_index joined at B's split, against us_europe
    World        A's total_market and world_ex_us joined at B's split, against world

It was written to test the move from copied index lists (CRSP, iShares funds) to
weights built from market caps: --baseline names a commit from before the move,
88b62f6 being the last. Those files were months old, so most of their raw
difference from a fresh build is price drift. Each A is first drifted to today
(weight x price change since its as_of), which is what reweight_to_present does
before orders are planned; what is left is the difference in method.

The return figures apply today's weights to the last six months of daily prices.
They measure how closely the two portfolios move together, not how either index
would have performed, since neither held these weights back then.

    python scripts/ab_cap_indexes.py [--baseline COMMIT] [--cache FILE]

Prices come from Yahoo, 20 symbols a request, about four minutes uncached.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time
from datetime import date, datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

INDEX_DIR = Path(__file__).parent.parent / "py_portfolio_index" / "bin" / "indexes"
SPARK_URL = "https://query1.finance.yahoo.com/v8/finance/spark"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
WINDOW = 126  # trading days of returns


def load(name: str, commit: str | None = None) -> dict:
    """An index file from the working tree, or as it was at a commit."""
    if commit is None:
        return json.loads((INDEX_DIR / f"{name}.json").read_text(encoding="utf-8"))
    root = INDEX_DIR.parent.parent.parent
    shown = subprocess.run(["git", "show", f"{commit}:py_portfolio_index/bin/indexes/{name}.json"], cwd=root, capture_output=True, check=True)
    return json.loads(shown.stdout.decode("utf-8"))


def price_symbol(row: dict) -> str:
    """The symbol to price a component by: a US line where there is one, so returns are in dollars."""
    symbols = [row["ticker"], *row.get("listings", [])]
    us = next((s for s in symbols if "." not in s or s.rsplit(".", 1)[1] in ("A", "B", "C")), None)
    # Yahoo writes class shares with a dash
    return us.replace(".", "-") if us else row["ticker"]


def fetch_prices(symbols: list[str], cache: Path | None) -> pd.DataFrame:
    """Daily closes for the last year, one column a symbol."""
    saved: dict[str, dict[str, float]] = json.loads(cache.read_text(encoding="utf-8")) if cache and cache.exists() else {}
    todo = sorted(set(symbols) - set(saved))
    for i in range(0, len(todo), 20):
        batch = todo[i : i + 20]
        for attempt in range(4):
            response = requests.get(SPARK_URL, params={"symbols": ",".join(batch), "range": "1y", "interval": "1d"}, headers={"User-Agent": USER_AGENT}, timeout=30)
            if response.status_code != 429:
                break
            time.sleep(20 * (attempt + 1))
        found = response.json() if response.ok else {}
        for symbol in batch:
            series = found.get(symbol) or {}
            days = [datetime.fromtimestamp(t, tz=timezone.utc).date().isoformat() for t in series.get("timestamp") or []]
            saved[symbol] = {d: c for d, c in zip(days, series.get("close") or []) if c}
        if cache and (i // 20) % 10 == 0:
            cache.write_text(json.dumps(saved), encoding="utf-8")
        time.sleep(0.25)
    if cache:
        cache.write_text(json.dumps(saved), encoding="utf-8")
    frame = pd.DataFrame({s: pd.Series(saved[s], dtype=float) for s in symbols if saved.get(s)})
    frame.index = pd.to_datetime(frame.index)
    # exchanges keep different holidays; carry the last close over them
    return frame.sort_index().ffill()


def drifted(document: dict, prices: pd.DataFrame) -> tuple[pd.Series, float]:
    """A's weights carried from its as_of to the latest close, by price symbol, and the share of weight that had prices."""
    start = pd.Timestamp(date.fromisoformat(document["as_of"]))
    weights: dict[str, float] = {}
    priced = 0.0
    for row in document["components"]:
        symbol, weight = price_symbol(row), float(row["weight"])
        growth = 1.0
        if symbol in prices:
            series = prices[symbol].dropna()
            before = series[:start]
            if len(before) and len(series):
                growth = series.iloc[-1] / before.iloc[-1]
                priced += weight
        weights[symbol] = weights.get(symbol, 0.0) + weight * growth
    total_before = sum(float(r["weight"]) for r in document["components"])
    out = pd.Series(weights)
    return out / out.sum(), priced / total_before


def by_company(weights: pd.Series, b: dict) -> pd.Series:
    """Weights keyed the way B names companies, so GOOGL and GOOG in A meet B's single Alphabet line."""
    owner = {}
    for row in b["components"]:
        for symbol in [row["ticker"], *row.get("listings", [])]:
            owner[symbol.replace(".", "-") if "." not in symbol or symbol.rsplit(".", 1)[1] in ("A", "B", "C") else symbol] = price_symbol(row)
    return weights.groupby(lambda s: owner.get(s, s)).sum()


def raw_weights(document: dict) -> pd.Series:
    out: dict[str, float] = {}
    for row in document["components"]:
        out[price_symbol(row)] = out.get(price_symbol(row), 0.0) + float(row["weight"])
    series = pd.Series(out)
    return series / series.sum()


def portfolio_returns(weights: pd.Series, returns: pd.DataFrame) -> pd.Series:
    held = weights[weights.index.intersection(returns.columns)]
    return returns[held.index].fillna(0.0) @ (held / held.sum())


def report(label: str, a_name: str, a_raw: pd.Series, a_now: pd.Series, b: dict, prices: pd.DataFrame, priced: float) -> dict:
    b_weights = raw_weights(b)
    a_raw, a_now = by_company(a_raw, b), by_company(a_now, b)
    names = a_now.index.union(b_weights.index)
    a, bw, stale = a_now.reindex(names, fill_value=0.0), b_weights.reindex(names, fill_value=0.0), a_raw.reindex(names, fill_value=0.0)
    only_a, only_b, both = (a > 0) & (bw == 0), (a == 0) & (bw > 0), (a > 0) & (bw > 0)
    diff = bw - a

    returns = prices.pct_change(fill_method=None).iloc[-WINDOW:]
    # a bad print or an unadjusted split would swamp everything else
    returns = returns.where(returns.abs() < 0.6)
    ra, rb = portfolio_returns(a, returns), portfolio_returns(bw, returns)
    active = rb - ra

    print(f"\n=== {label}: A = {a_name}, B = {b['name']} ({b['as_of']}) ===")
    print(f"  holdings              A {int((a > 0).sum()):>5}   B {int((bw > 0).sum()):>5}   in both {int(both.sum())}")
    print(f"  top 10 weight         A {a.nlargest(10).sum():>6.1%}  B {bw.nlargest(10).sum():>6.1%}")
    print(f"  effective holdings    A {1 / (a**2).sum():>6.0f}  B {1 / (bw**2).sum():>6.0f}")
    print(f"  active share, A as published   {(bw - stale).abs().sum() / 2:.1%}")
    print(f"  active share, A drifted today  {diff.abs().sum() / 2:.1%}   ({priced:.1%} of A's weight had prices to drift by)")
    print(f"    only in A  {int(only_a.sum()):>5} names, {a[only_a].sum():.1%} of A")
    print(f"    only in B  {int(only_b.sum()):>5} names, {bw[only_b].sum():.1%} of B")
    print(f"    in both, weighted differently   {diff[both].abs().sum() / 2:.1%}")
    print(f"  last {len(active)} trading days at today's weights:")
    print(f"    return                A {(1 + ra).prod() - 1:+.2%}  B {(1 + rb).prod() - 1:+.2%}")
    print(f"    tracking error (annualised)  {active.std() * np.sqrt(252):.2%}")
    print(f"    correlation {ra.corr(rb):.4f}   beta of B to A {rb.cov(ra) / ra.var():.3f}")
    print("  B overweights:  " + ", ".join(f"{s} {d:+.2%}" for s, d in diff.nlargest(10).items()))
    print("  B underweights: " + ", ".join(f"{s} {d:+.2%}" for s, d in diff.nsmallest(10).items()))
    return {"active_share": diff.abs().sum() / 2, "tracking_error": active.std() * np.sqrt(252)}


def main(baseline: str = "88b62f6", cache: Path | None = None) -> None:
    total_market, eu_index, world_ex_us = load("total_market", baseline), load("eu_index", baseline), load("world_ex_us", baseline)
    cap_us, cap_europe, cap_world_ex_us = load("total_market"), load("eu_index"), load("world_ex_us")

    symbols = sorted({price_symbol(row) for doc in (total_market, eu_index, world_ex_us, cap_us, cap_europe, cap_world_ex_us) for row in doc["components"]})
    prices = fetch_prices(symbols, cache)
    print(f"Prices for {prices.shape[1]} of {len(symbols)} symbols, to {prices.index[-1].date()}")

    us_now, us_priced = drifted(total_market, prices)
    eu_now, eu_priced = drifted(eu_index, prices)
    world_now, world_priced = drifted(world_ex_us, prices)
    report("US", f"Total Market ({total_market['as_of']})", raw_weights(total_market), us_now, cap_us, prices, us_priced)
    report("Europe", f"EU Index ({eu_index['as_of']})", raw_weights(eu_index), eu_now, cap_europe, prices, eu_priced)
    report("World ex-US", f"World ex-US Index ({world_ex_us['as_of']})", raw_weights(world_ex_us), world_now, cap_world_ex_us, prices, world_priced)

    us_tickers = list({price_symbol(row) for row in cap_us["components"]})
    for label, combined, foreign, foreign_now, foreign_priced, foreign_name in (
        ("US + Europe", load("us_europe"), eu_index, eu_now, eu_priced, "EU Index"),
        ("World", load("world"), world_ex_us, world_now, world_priced, "World ex-US Index"),
    ):
        us_share = raw_weights(combined).reindex(us_tickers).sum()
        report(
            label,
            f"Total Market + {foreign_name} at {us_share:.0%}/{1 - us_share:.0%}",
            pd.concat([raw_weights(total_market) * us_share, raw_weights(foreign) * (1 - us_share)]).groupby(level=0).sum(),
            pd.concat([us_now * us_share, foreign_now * (1 - us_share)]).groupby(level=0).sum(),
            combined,
            prices,
            us_priced * us_share + foreign_priced * (1 - us_share),
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", default="88b62f6", help="commit to read A from (default: the last before the indexes were built from market caps)")
    parser.add_argument("--cache", type=Path, help="file to keep fetched prices in between runs")
    args = parser.parse_args()
    main(args.baseline, args.cache)
