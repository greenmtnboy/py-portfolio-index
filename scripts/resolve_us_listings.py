"""Find US lines for foreign companies that have none in scripts/data/us_listings.json.

build_cap_indexes.py can only include a foreign company that a US broker can buy,
which it learns from us_listings.json. This looks at the companies it had to leave
out and adds what it can verify:

  - a US depositary receipt of the company. OpenFIGI lists every US receipt; one is
    taken as the company's when Yahoo gives it the same issuer name as the home
    listing, values the company within 30% of its market cap, and has seen it trade
    in the last week. The name alone would let a lookalike in; the market cap alone
    would too.
  - an alias, where the cap ranking names a company the registry already has by a
    listing the registry doesn't know (Galp as GZ5.F in Frankfurt, not GALP.LS).
    Yahoo's issuer name for that listing has to equal the registry's.

    python scripts/resolve_us_listings.py [--cache FILE] [--dry-run]

--cache keeps OpenFIGI's receipt list between runs; fetching it takes about ten
minutes at the anonymous rate limit.
"""

from __future__ import annotations

import argparse
import json
import re
import time
from collections import defaultdict
from pathlib import Path

try:
    import build_cap_indexes as caps
    import get_eu_index as figi
except ImportError:  # imported as scripts.resolve_us_listings, as the tests do
    from scripts import build_cap_indexes as caps
    from scripts import get_eu_index as figi

# how far a receipt's market cap on Yahoo may sit from the company's in the ranking
CAP_TOLERANCE = 0.3
RECEIPT_FIELDS = "longName,shortName,exchange,marketCap,regularMarketTime,regularMarketPrice,averageDailyVolume3Month"


def issuer(quote: dict) -> str:
    return figi.normalize_name(quote.get("longName") or quote.get("shortName") or "")


def find_aliases(unreachable: list[caps.Component], home_quotes: dict[str, dict], known: list[dict]) -> dict[str, str]:
    """Unreachable listing -> the registry ticker of the same company, by issuer name."""
    by_name: dict[str, list[dict]] = defaultdict(list)
    for row in known:
        by_name[figi.normalize_name(row.get("name", ""))].append(row)
    wanted: dict[str, list[str]] = defaultdict(list)
    for component in unreachable:
        name = issuer(home_quotes.get(component.ticker, {}))
        if name and len(by_name.get(name, [])) == 1:
            wanted[by_name[name][0]["ticker"]].append(component.ticker)
    # two unreachable companies claiming one registry row can't both be it
    return {symbols[0]: ticker for ticker, symbols in wanted.items() if len(symbols) == 1}


def match_receipts(
    unreachable: list[caps.Component],
    home_quotes: dict[str, dict],
    receipt_quotes: dict[str, dict],
    exchange_listed: set[str],
    now: float,
) -> tuple[list[dict], dict[str, int]]:
    """New registry rows for the companies with a verified receipt, and why the rest of the name matches fell out."""
    by_name: dict[str, list[tuple[str, dict]]] = defaultdict(list)
    for symbol, quote in receipt_quotes.items():
        if issuer(quote):
            by_name[issuer(quote)].append((symbol, quote))
    shared = defaultdict(int)
    for component in unreachable:
        shared[issuer(home_quotes.get(component.ticker, {}))] += 1

    rows: list[dict] = []
    rejected = {"shared name": 0, "not traded this week": 0, "no market cap": 0, "market cap differs": 0}
    for component in unreachable:
        quote = home_quotes.get(component.ticker, {})
        name = issuer(quote)
        if not name or name not in by_name:
            continue
        if shared[name] > 1:
            rejected["shared name"] += 1
            continue
        kept = []
        for symbol, receipt in by_name[name]:
            if now - (receipt.get("regularMarketTime") or 0) > 7 * 86400:
                rejected["not traded this week"] += 1
            elif not receipt.get("marketCap"):
                rejected["no market cap"] += 1
            elif abs(receipt["marketCap"] / component.market_cap - 1) > CAP_TOLERANCE:
                rejected["market cap differs"] += 1
            else:
                dollar_volume = (receipt.get("averageDailyVolume3Month") or 0) * (receipt.get("regularMarketPrice") or 0)
                kept.append((symbol not in exchange_listed, -dollar_volume, symbol))
        if kept:
            rows.append({"ticker": component.ticker, "name": quote.get("longName") or quote.get("shortName") or component.name, "listings": [symbol for _, _, symbol in sorted(kept)]})
    return rows, rejected


def resolve(dry_run: bool = False) -> None:
    companies = caps.fetch_market_caps()
    exchange_listed = {caps.us_ticker(row["symbol"]) for row in caps.fetch_nasdaq_rows()}
    known = caps.load_known_listings()
    _, unreachable = caps.foreign_components(companies, known, exchange_listed)
    total = sum(x.market_cap for x in unreachable)
    print(f"{len(unreachable)} foreign companies over ${caps.FOREIGN_MIN_CAP / 1e9:.0f}B have no US line, ${total / 1e12:.1f}T")

    home_quotes = caps.yahoo_quotes([x.ticker for x in unreachable], "longName,shortName")
    aliases = find_aliases(unreachable, home_quotes, known)
    remaining = [x for x in unreachable if x.ticker not in aliases]

    taken = {symbol for row in known for symbol in row.get("listings", [])}
    receipts = sorted({x["ticker"] for x in figi.openfigi_depositary_receipts() if re.fullmatch(r"[A-Z]{1,5}", x.get("ticker") or "")} - taken)
    receipt_quotes = caps.yahoo_quotes(receipts, RECEIPT_FIELDS)
    rows, rejected = match_receipts(remaining, home_quotes, receipt_quotes, exchange_listed, time.time())

    caps_by_ticker = {x.ticker: x.market_cap for x in unreachable}
    print(f"Aliases for {len(aliases)} companies already in the registry, ${sum(caps_by_ticker[s] for s in aliases) / 1e12:.2f}T")
    print(f"Receipts for {len(rows)} more, ${sum(caps_by_ticker[r['ticker']] for r in rows) / 1e12:.2f}T, from {len(receipt_quotes)} quoted receipts")
    print("  largest: " + ", ".join(f"{r['name']} ({r['ticker']} -> {', '.join(r['listings'])})" for r in sorted(rows, key=lambda r: -caps_by_ticker[r["ticker"]])[:15]))
    print("  receipts with a matching name that were turned down: " + ", ".join(f"{count} {reason}" for reason, count in rejected.items()))
    if dry_run:
        return

    by_ticker = {row["ticker"]: row for row in known}
    for symbol, ticker in aliases.items():
        by_ticker[ticker].setdefault("aliases", []).append(symbol)
    path = caps.US_LISTINGS_PATH
    path.write_text(json.dumps(known + rows, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(f"Saved {path.name}: {len(known) + len(rows)} companies")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cache", type=Path, help="file to keep OpenFIGI's receipt list in between runs")
    parser.add_argument("--dry-run", action="store_true", help="report what would be added without saving it")
    args = parser.parse_args()
    figi.CACHE = args.cache
    figi.load_cache()
    try:
        resolve(args.dry_run)
    finally:
        figi.save_cache()
