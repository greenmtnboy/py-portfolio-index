"""Build market-cap-weighted indexes from company market caps, without a published index.

The other index scripts copy the constituents and weights of an index someone else
publishes (CRSP, an iShares fund). This one starts from every listed company's
current market cap and weights each by its share of the total:

    total_market.json    companies domiciled in the US
    eu_index.json        companies domiciled in developed Europe that a US broker can reach
    world_ex_us.json     companies domiciled anywhere outside the US that a US broker can reach
    mega_cap.json ...    the US companies by size, cut where CRSP cut them: the largest
                         making up 70% of the float cap are mega caps, the next 15% mid,
                         the next 13% small and the last 2% micro
    technology.json ...  the US companies by sector

blend_indices.py then joins the first three into the blends, at fixed splits and at
their natural one.

Sources:
  - companiesmarketcap.com's CSV download: one row per company, with its country of
    domicile and its whole market cap in USD (all share classes, converted at the
    day's rate). It names a company by its US symbol where it has one, else by its
    home listing in Yahoo form (MC.PA).
  - Nasdaq's stock screener: every NYSE/Nasdaq/AMEX security. Used to find a US
    company's other share classes (GOOGL beside GOOG) and to tell exchange-listed
    symbols from over-the-counter ones.
  - scripts/data/us_listings.json: the US lines of foreign companies, which
    resolve_us_listings.py finds and checks. A foreign company with no entry
    there is reachable only if the ranking already names it by a US symbol.
  - stock_info.json: each US company's sector, which ingest_finance_db.py keeps.

  - Yahoo's quote API: each company's float, the shares the public can trade.

Weights are float-adjusted, as CRSP's, MSCI's and S&P's are: a company counts for
its market cap times the fraction of its shares in the float, so closely held
companies (Walmart, a company just listed) weigh less than their whole cap.
--no-float weights by whole cap instead. Each component keeps its market_cap and
float_factor, so either weighting can be read back from the file.

    python scripts/build_cap_indexes.py [--compare] [--force] [--no-float]
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import requests

try:
    from get_eu_index import normalize_name
except ImportError:  # imported as scripts.build_cap_indexes, as the tests do
    from scripts.get_eu_index import normalize_name

INDEX_DIR = Path(__file__).parent.parent / "py_portfolio_index" / "bin" / "indexes"
US_LISTINGS_PATH = Path(__file__).parent / "data" / "us_listings.json"
STOCK_INFO_PATH = Path(__file__).parent.parent / "py_portfolio_index" / "bin" / "stock_info.json"

MARKET_CAP_URL = "https://companiesmarketcap.com/?download=csv"
YAHOO_QUOTE_URL = "https://query1.finance.yahoo.com/v7/finance/quote"
YAHOO_CRUMB_URL = "https://query1.finance.yahoo.com/v1/test/getcrumb"
YAHOO_COOKIE_URL = "https://fc.yahoo.com"
NASDAQ_SCREENER_URL = "https://api.nasdaq.com/api/screener/stocks?tableonly=true&download=true"
REQUEST_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "application/json, text/csv, */*",
}

US_COUNTRIES = {"United States", "Puerto Rico"}
# MSCI Europe's fifteen markets, and the places their companies incorporate
EUROPE_COUNTRIES = {
    "Austria",
    "Belgium",
    "Denmark",
    "Finland",
    "France",
    "Germany",
    "Ireland",
    "Italy",
    "Netherlands",
    "Norway",
    "Portugal",
    "Spain",
    "Sweden",
    "Switzerland",
    "United Kingdom",
    "Luxembourg",
    "Jersey",
    "Guernsey",
    "Isle of Man",
}

# sanctioned, and untradable since 2022
EXCLUDED_COUNTRIES = {"Russia", "Russian Federation"}

# below these a company is left out; CRSP's total market stops near the first,
# and the second is roughly where large and mid caps end
US_MIN_CAP = 50e6
FOREIGN_MIN_CAP = 1e9

# where each size band ends, as a share of the US float cap counted from the largest company
SIZE_BANDS = (("mega", 0.70), ("mid", 0.85), ("small", 0.98), ("micro", 1.0))
# file -> (display name, bands)
SIZE_INDEXES: dict[str, tuple[str, set[str]]] = {
    "mega_cap": ("Mega Cap", {"mega"}),
    "mid_cap": ("Mid Cap", {"mid"}),
    "small_cap": ("Small Cap", {"small"}),
    "micro_cap": ("Micro Cap", {"micro"}),
    "large_cap": ("Large Cap", {"mega", "mid"}),
    "small_mid_cap": ("Small/Mid Cap", {"mid", "small"}),
    "small_micro_cap": ("Small/Micro Cap", {"small", "micro"}),
    "total_market_ex-mega": ("Total Market ex-Mega", {"mid", "small", "micro"}),
}
# stock_info sector -> (file, display name)
SECTOR_INDEXES = {
    "Consumer Discretionary": ("consumer_discretionary", "Consumer Discretionary"),
    "Consumer Staples": ("consumer_staples", "Consumer Staples"),
    "Energy": ("energy", "Energy"),
    "Financials": ("financials", "Financials"),
    "Health Care": ("healthcare", "Healthcare"),
    "Industrials": ("industrials", "Industrials"),
    "Materials": ("materials", "Materials"),
    "Communication Services": ("media_&_communications", "Media & Communications"),
    "Real Estate": ("real_estate_&_reits", "Real Estate & REITs"),
    "Information Technology": ("technology", "Technology"),
    "Utilities": ("utilities", "Utilities"),
}

# a rebuild that moves this far from the saved file is more likely a broken
# source than a market move
MAX_CAP_CHANGE = 0.3
MAX_COUNT_CHANGE = 0.2


@dataclass(frozen=True)
class Company:
    symbol: str
    name: str
    country: str
    market_cap: float


@dataclass
class Component:
    ticker: str
    name: str
    market_cap: float
    listings: list[str] = field(default_factory=list)
    otc: list[str] = field(default_factory=list)
    # the fraction of the company's shares the public can trade
    float_factor: float = 1.0

    @property
    def symbols(self) -> list[str]:
        return [self.ticker, *self.listings]

    @property
    def float_cap(self) -> float:
        return self.market_cap * self.float_factor


def is_home_listing(symbol: str) -> bool:
    """MC.PA is a home listing; BRK-B and GLCNF are US symbols."""
    return "." in symbol


def us_ticker(symbol: str) -> str:
    """Class shares in the dotted form the indexes use: BRK-B and BRK/B are BRK.B."""
    return symbol.strip().replace("-", ".").replace("/", ".")


def parse_market_caps(text: str) -> list[Company]:
    companies = []
    for row in csv.DictReader(io.StringIO(text)):
        symbol = (row.get("Symbol") or "").strip()
        try:
            market_cap = float(row.get("marketcap") or 0)
        except ValueError:
            continue
        if not symbol or market_cap <= 0:
            continue
        companies.append(Company(symbol=symbol, name=(row.get("Name") or "").strip(), country=(row.get("country") or "").strip(), market_cap=market_cap))
    return companies


def fetch_market_caps(request_get=requests.get) -> list[Company]:
    response = request_get(MARKET_CAP_URL, headers=REQUEST_HEADERS, timeout=60)
    response.raise_for_status()
    text = response.content.decode("utf-8-sig")
    if not text.lstrip().startswith('"Rank"'):
        raise ValueError("The market cap download is not the expected CSV; the site may have changed its format")
    return parse_market_caps(text)


def fetch_nasdaq_rows(request_get=requests.get) -> list[dict]:
    response = request_get(NASDAQ_SCREENER_URL, headers=REQUEST_HEADERS, timeout=60)
    response.raise_for_status()
    return response.json()["data"]["rows"]


# securities that share an issuer's name without being its common stock
NOT_COMMON = re.compile(r"warrant|\bunits?\b|\brights?\b|preferred|depositary|\bnotes\b|debenture|%|\bbonds?\b|zones", re.IGNORECASE)
# what follows the issuer in a security's name: "Alphabet Inc. Class C Capital Stock"
SECURITY_TAIL = re.compile(r",?\s+(class [a-z]\b.*|series [a-z]\b.*|(common|capital) stock.*|(ordinary|common) shares.*)$", re.IGNORECASE)


def _number(value: str | None) -> float:
    try:
        return float((value or "").replace("$", "").replace(",", ""))
    except ValueError:
        return 0.0


def share_classes(rows: list[dict]) -> dict[str, list[str]]:
    """Each multi-class company's common stock symbols, the most traded first, keyed by every one of them."""
    by_issuer: dict[str, list[tuple[float, str]]] = defaultdict(list)
    for row in rows:
        symbol, name = row["symbol"].strip(), row["name"].strip()
        # BRK/A is a class; BAC^B a preferred, OXY/WS a warrant
        if "^" in symbol or NOT_COMMON.search(name) or not re.fullmatch(r"[A-Z]+(/[A-C])?", symbol):
            continue
        issuer = SECURITY_TAIL.sub("", name).lower()
        by_issuer[issuer].append((_number(row.get("lastsale")) * _number(row.get("volume")), us_ticker(symbol)))
    out = {}
    for lines in by_issuer.values():
        if len(lines) > 1:
            group = [symbol for _, symbol in sorted(lines, reverse=True)]
            for symbol in group:
                out[symbol] = group
    return out


def us_components(companies: list[Company], classes: dict[str, list[str]], min_cap: float = US_MIN_CAP) -> list[Component]:
    components = []
    for company in companies:
        if company.country not in US_COUNTRIES or company.market_cap < min_cap or is_home_listing(company.symbol):
            continue
        ticker = us_ticker(company.symbol)
        group = classes.get(ticker, [ticker])
        components.append(Component(ticker=group[0], name=company.name, market_cap=company.market_cap, listings=group[1:]))
    return merge(components)


def load_known_listings(path: Path = US_LISTINGS_PATH) -> list[dict]:
    """Foreign companies' home listings and their verified US lines."""
    return json.loads(path.read_text(encoding="utf-8"))


def foreign_components(
    companies: list[Company],
    known: list[dict],
    exchange_listed: set[str],
    countries: set[str] | None = None,
    min_cap: float = FOREIGN_MIN_CAP,
) -> tuple[list[Component], list[Component]]:
    """Companies outside the US, in countries if given, split into those with a US line and those without."""
    # aliases are other listings the cap ranking may name the company by; they aren't US lines
    by_symbol = {symbol: row for row in known for symbol in [row["ticker"], *row.get("listings", []), *row.get("aliases", [])]}
    by_name: dict[str, list[dict]] = defaultdict(list)
    for row in known:
        by_name[normalize_name(row.get("name", ""))].append(row)

    components = []
    for company in companies:
        if company.country in US_COUNTRIES or company.country in EXCLUDED_COUNTRIES or company.market_cap < min_cap:
            continue
        if countries is not None and company.country not in countries:
            continue
        symbol = company.symbol if is_home_listing(company.symbol) else us_ticker(company.symbol)
        row = by_symbol.get(symbol)
        if not row:
            # the ranking names Glencore by GLCNF where the index build chose GLNCY
            named = by_name.get(normalize_name(company.name), [])
            row = named[0] if len(named) == 1 else None
        if row:
            listings = list(row.get("listings", []))
            if symbol not in [row["ticker"], *listings, *row.get("aliases", [])]:
                listings.append(symbol)
            component = Component(ticker=row["ticker"], name=row.get("name") or company.name, market_cap=company.market_cap, listings=listings)
        else:
            component = Component(ticker=symbol, name=company.name, market_cap=company.market_cap)
        component.otc = [x for x in component.symbols if not is_home_listing(x) and x not in exchange_listed]
        components.append(component)

    components = merge(components)
    reachable = [x for x in components if any(not is_home_listing(s) for s in x.symbols)]
    unreachable = [x for x in components if not any(not is_home_listing(s) for s in x.symbols)]
    return reachable, unreachable


def yahoo_quotes(symbols: list[str], fields: str, session: requests.Session | None = None) -> dict[str, dict]:
    """Yahoo's quote for each symbol it knows, 500 a request, keyed by the symbol as it was asked."""
    session = session or requests.Session()
    session.headers["User-Agent"] = REQUEST_HEADERS["User-Agent"]
    # the quote API wants a cookie and the crumb issued with it
    session.get(YAHOO_COOKIE_URL, timeout=30)
    crumb = session.get(YAHOO_CRUMB_URL, timeout=30).text
    asked = {yahoo_symbol(s): s for s in symbols}
    names = sorted(asked)
    quotes: dict[str, dict] = {}
    for i in range(0, len(names), 500):
        response = session.get(YAHOO_QUOTE_URL, params={"symbols": ",".join(names[i : i + 500]), "crumb": crumb, "fields": fields}, timeout=60)
        response.raise_for_status()
        for quote in response.json()["quoteResponse"]["result"]:
            if quote["symbol"] in asked:
                quotes[asked[quote["symbol"]]] = quote
    return quotes


def fetch_float_ratios(symbols: list[str], session: requests.Session | None = None) -> dict[str, float]:
    """For each symbol Yahoo has a float for, the value of that float over the company's market cap.

    Yahoo counts a float in the units of one of the company's lines, not always the
    one asked about: Berkshire's is in class A shares under BRK.B too, and TSMC's in
    Taiwan shares under its ADR. So this is only a float fraction for the line whose
    units match; float_factor picks that line out.
    """
    ratios: dict[str, float] = {}
    for symbol, quote in yahoo_quotes(symbols, "floatShares,marketCap,regularMarketPrice", session).items():
        shares, price, market_cap = quote.get("floatShares"), quote.get("regularMarketPrice"), quote.get("marketCap")
        if shares and price and market_cap:
            ratios[symbol] = shares * price / market_cap
    return ratios


def yahoo_symbol(symbol: str) -> str:
    """Yahoo writes US class shares with a dash: BRK.B is BRK-B, while MC.PA stays."""
    root, _, tail = symbol.rpartition(".")
    return f"{root}-{tail}" if root and tail in ("A", "B", "C") else symbol


def float_factor(component: Component, ratios: dict[str, float]) -> float | None:
    """The component's float fraction, from whichever of its lines gives a possible one.

    A line in the wrong units is off by the share ratio: over 1 for an ADR worth
    several home shares, near 0 for Berkshire's B shares. The largest ratio that is
    still a fraction is the line in the right units.
    """
    possible = [ratios[s] for s in component.symbols if s in ratios and 0 < ratios[s] <= 1.05]
    return min(max(possible), 1.0) if possible else None


def apply_float(components: list[Component], ratios: dict[str, float]) -> float:
    """Set each component's float factor; returns the share of cap left unadjusted for want of one."""
    missing = 0.0
    for component in components:
        factor = float_factor(component, ratios)
        if factor is None:
            missing += component.market_cap
        component.float_factor = factor if factor is not None else 1.0
    return missing / sum(x.market_cap for x in components)


def merge(components: list[Component]) -> list[Component]:
    """One component per company, however many rows or sleeves named it, largest first."""
    owner: dict[str, Component] = {}
    merged: list[Component] = []
    for component in components:
        found = next((owner[s] for s in component.symbols if s in owner), None)
        if found is None:
            found = Component(ticker=component.ticker, name=component.name, market_cap=0.0)
            merged.append(found)
        float_cap = found.float_cap + component.float_cap
        found.market_cap += component.market_cap
        found.float_factor = float_cap / found.market_cap
        for symbol in component.symbols:
            if symbol != found.ticker and symbol not in found.listings:
                found.listings.append(symbol)
            owner.setdefault(symbol, found)
        found.otc += [x for x in component.otc if x not in found.otc]
    return sorted(merged, key=lambda x: -x.float_cap)


def size_bands(components: list[Component]) -> dict[str, str]:
    """Each company's size band, by where it falls in the float cap counted from the largest."""
    ranked = sorted(components, key=lambda x: -x.float_cap)
    total = sum(x.float_cap for x in ranked)
    bands: dict[str, str] = {}
    counted = 0.0
    for component in ranked:
        # a company belongs to the band its middle falls in
        position = (counted + component.float_cap / 2) / total
        bands[component.ticker] = next(name for name, end in SIZE_BANDS if position <= end)
        counted += component.float_cap
    return bands


def load_sectors(path: Path = STOCK_INFO_PATH) -> dict[str, str]:
    return {row["ticker"]: row["sector"] for row in json.loads(path.read_text(encoding="utf-8")) if row.get("sector")}


def us_slices(us: list[Component], sectors: dict[str, str], as_of: date) -> dict[str, dict]:
    """The size and sector indexes, each a part of the US companies reweighted to sum to 1."""
    bands = size_bands(us)
    sector_of = {x.ticker: next((sectors[s] for s in x.symbols if s in sectors), None) for x in us}
    documents = {stem: index_document(name, [x for x in us if bands[x.ticker] in wanted], as_of) for stem, (name, wanted) in SIZE_INDEXES.items()}
    documents["small_cap_ex-real_estate"] = index_document("Small Cap ex-Real Estate", [x for x in us if bands[x.ticker] == "small" and sector_of[x.ticker] != "Real Estate"], as_of)
    for sector, (stem, name) in SECTOR_INDEXES.items():
        documents[stem] = index_document(name, [x for x in us if sector_of[x.ticker] == sector], as_of)
    return documents


def index_document(name: str, components: list[Component], as_of: date) -> dict:
    """Components weighted by float cap, which is whole cap where no float factor has been applied."""
    total = sum(x.float_cap for x in components)
    adjusted = any(x.float_factor != 1.0 for x in components)
    return {
        "name": name,
        "source": "company market caps from companiesmarketcap.com" + (", floats from Yahoo" if adjusted else ""),
        "weighting": "float-adjusted market cap" if adjusted else "market cap",
        "as_of": as_of.isoformat(),
        "total_market_cap": round(sum(x.market_cap for x in components)),
        "components": [
            {
                "ticker": x.ticker,
                "name": x.name,
                "weight": f"{x.float_cap / total:.12f}",
                "market_cap": round(x.market_cap),
                **({"float_factor": round(x.float_factor, 4)} if adjusted else {}),
                **({"listings": x.listings} if x.listings else {}),
                **({"otc": x.otc} if x.otc else {}),
            }
            for x in sorted(components, key=lambda x: -x.float_cap)
        ],
    }


def check_against_saved(document: dict, path: Path) -> None:
    """Refuse a rebuild that has lost a large part of the last one."""
    if not path.exists():
        return
    saved = json.loads(path.read_text(encoding="utf-8"))
    if "total_market_cap" not in saved:
        # the file was last copied from a published index
        return
    cap_change = abs(document["total_market_cap"] / saved["total_market_cap"] - 1)
    count_change = abs(len(document["components"]) / len(saved["components"]) - 1)
    if cap_change > MAX_CAP_CHANGE or count_change > MAX_COUNT_CHANGE:
        raise ValueError(
            f"{path.name}: total cap moved {cap_change:.0%} and the company count {count_change:.0%} since {saved['as_of']}; "
            "check the sources, then rerun with --force if the move is real"
        )


def compare(document: dict, reference_path: Path, top: int = 12) -> None:
    """Print how the built index differs from a published one."""
    reference = json.loads(reference_path.read_text(encoding="utf-8"))
    ours: dict[str, float] = {}
    for row in document["components"]:
        for symbol in [row["ticker"], *row.get("listings", [])]:
            ours[symbol] = float(row["weight"])
    ours_by_ticker = {row["ticker"]: row for row in document["components"]}
    reference_total = sum(float(row["weight"]) for row in reference["components"])

    matched: set[str] = set()
    missing: list[tuple[float, str]] = []
    diffs: list[tuple[float, str, float, float]] = []
    seen_ours: dict[str, float] = defaultdict(float)
    for row in reference["components"]:
        weight = float(row["weight"]) / reference_total
        symbol = next((s for s in [row["ticker"], *row.get("listings", [])] if s in ours), None)
        if symbol is None:
            missing.append((weight, row["ticker"]))
            continue
        owner = next(t for t, r in ours_by_ticker.items() if symbol == t or symbol in r.get("listings", []))
        matched.add(owner)
        # the reference lists GOOGL and GOOG apart; here they are one company
        seen_ours[owner] += weight
    for owner, weight in seen_ours.items():
        diffs.append((float(ours_by_ticker[owner]["weight"]) - weight, owner, float(ours_by_ticker[owner]["weight"]), weight))
    extra = sorted(((float(r["weight"]), t) for t, r in ours_by_ticker.items() if t not in matched), reverse=True)

    print(f"\n{document['name']} ({document['as_of']}, {len(document['components'])} companies) against {reference['name']} ({reference['as_of']}, {len(reference['components'])} lines)")
    print(f"  in the reference but not here: {len(missing)} lines, {sum(w for w, _ in missing):.2%} of its weight")
    print("    " + ", ".join(f"{t} {w:.2%}" for w, t in sorted(missing, reverse=True)[:top]))
    print(f"  here but not in the reference: {len(extra)} companies, {sum(w for w, _ in extra):.2%} of the weight")
    print("    " + ", ".join(f"{t} {w:.2%}" for w, t in extra[:top]))
    print(f"  largest weight differences (here, reference); half the summed difference is {sum(abs(d[0]) for d in diffs) / 2:.2%}")
    for diff, ticker, here, there in sorted(diffs, key=lambda x: -abs(x[0]))[:top]:
        print(f"    {ticker:10} {here:7.2%} {there:7.2%} {diff:+.2%}")


def build(force: bool = False, show_comparison: bool = False, float_adjust: bool = True, index_dir: Path = INDEX_DIR, as_of: date | None = None) -> dict[str, dict]:
    companies = fetch_market_caps()
    nasdaq = fetch_nasdaq_rows()
    exchange_listed = {us_ticker(row["symbol"]) for row in nasdaq}
    as_of = as_of or date.today()

    us = us_components(companies, share_classes(nasdaq))
    known = load_known_listings()
    sleeves = {}
    for label, countries in (("Europe", EUROPE_COUNTRIES), ("World ex-US", None)):
        reachable, unreachable = foreign_components(companies, known, exchange_listed, countries)
        lost = sum(x.market_cap for x in unreachable)
        print(f"{label}: {len(reachable)} companies with a US line; {len(unreachable)} without, {lost / (lost + sum(x.market_cap for x in reachable)):.1%} of the cap")
        print("  largest without: " + ", ".join(f"{x.name} ({x.ticker})" for x in unreachable[:15]))
        sleeves[label] = reachable
    europe, world_ex_us = sleeves["Europe"], sleeves["World ex-US"]

    if float_adjust:
        ratios = fetch_float_ratios(sorted({s for sleeve in (us, europe, world_ex_us) for x in sleeve for s in x.symbols}))
        for label, sleeve in (("US", us), ("Europe", europe), ("World ex-US", world_ex_us)):
            missing = apply_float(sleeve, ratios)
            whole, floated = sum(x.market_cap for x in sleeve), sum(x.float_cap for x in sleeve)
            print(f"{label}: {floated / whole:.1%} of the cap is in the float; {missing:.1%} of the cap had no float and counts whole")

    documents = {
        "total_market": index_document("Total Market", us, as_of),
        "eu_index": index_document("EU Index", europe, as_of),
        "world_ex_us": index_document("World ex-US Index", world_ex_us, as_of),
    }
    sectors = load_sectors()
    unclassified = sum(x.float_cap for x in us if not any(s in sectors for s in x.symbols)) / sum(x.float_cap for x in us)
    print(f"US: {unclassified:.2%} of the float cap has no sector and is in no sector index")
    documents.update(us_slices(us, sectors, as_of))
    if show_comparison:
        # against what is on disk, before it is replaced
        for stem, document in documents.items():
            if (index_dir / f"{stem}.json").exists():
                compare(document, index_dir / f"{stem}.json")
    for stem, document in documents.items():
        path = index_dir / f"{stem}.json"
        if not force:
            check_against_saved(document, path)
    for stem, document in documents.items():
        path = index_dir / f"{stem}.json"
        with open(path, "w", encoding="utf-8") as f:
            json.dump(document, f, indent=2, ensure_ascii=False)
            f.write("\n")
        print(f"Saved {path.name}: {len(document['components'])} companies, ${document['total_market_cap'] / 1e12:.1f}T")

    return documents


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--compare", action="store_true", help="print how each result differs from the file it replaces")
    parser.add_argument("--force", action="store_true", help="write even when the result is far from the saved files")
    parser.add_argument("--no-float", action="store_true", help="weight by whole market cap rather than float-adjusted cap")
    args = parser.parse_args()
    build(force=args.force, show_comparison=args.compare, float_adjust=not args.no_float)
