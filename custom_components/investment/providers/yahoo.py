"""Yahoo Finance no-key market data provider.

Yahoo's endpoints are unofficial. They are deliberately isolated behind this provider
so another free source can replace them without changing the portfolio/UI layers.
"""
from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .base import MarketProvider, ProviderError, quote_currency_matches
from ..models import HistoryPoint, Quote, SearchResult
from ..instrument_identity import provider_exchanges_match
from ..search import crypto_name, crypto_symbol_from_query, target_crypto_symbol, yahoo_crypto_meta_matches

_USER_AGENT = "Mozilla/5.0 (Home Assistant; HA-Investment/0.4.0)"

_QUOTE_TYPE_CATEGORY = {
    "EQUITY": "stock",
    "ETF": "etf",
    "MUTUALFUND": "fund",
    "INDEX": "index",
    "FUTURE": "commodity",
    "CRYPTOCURRENCY": "crypto",
    "CURRENCY": "fx",
}

_DISCOVERY_SCREENERS = {
    # Yahoo's predefined screeners are used only to build a changing candidate
    # universe. The indication score itself is calculated locally from price
    # history and never trusts Yahoo's screener ranking as a buy signal.
    "stock": ("most_actives", "undervalued_large_caps", "undervalued_growth_stocks", "growth_technology_stocks"),
    "etf": ("top_etfs_us", "top_performing_etfs", "technology_etfs", "bond_etfs"),
    "fund": ("portfolio_anchors", "top_mutual_funds", "conservative_foreign_funds", "solid_large_growth_funds"),
}

_DISCOVERY_FALLBACK = {
    "stock": (
        ("MSFT", "Microsoft"), ("AAPL", "Apple"), ("NVDA", "NVIDIA"),
        ("GOOGL", "Alphabet"), ("AMZN", "Amazon"), ("META", "Meta Platforms"),
        ("BRK-B", "Berkshire Hathaway"), ("JPM", "JPMorgan Chase"),
        ("LLY", "Eli Lilly"), ("AVGO", "Broadcom"), ("SAP.DE", "SAP"),
        ("ASML.AS", "ASML"), ("SIE.DE", "Siemens"), ("MC.PA", "LVMH"),
    ),
    "etf": (
        ("SXR8.DE", "iShares Core S&P 500 UCITS ETF"), ("EUNL.DE", "iShares Core MSCI World UCITS ETF"),
        ("VWCE.DE", "Vanguard FTSE All-World UCITS ETF"),
        ("SPY", "SPDR S&P 500 ETF Trust"), ("IVV", "iShares Core S&P 500 ETF"),
        ("VOO", "Vanguard S&P 500 ETF"), ("QQQ", "Invesco QQQ Trust"),
        ("VT", "Vanguard Total World Stock ETF"), ("VTI", "Vanguard Total Stock Market ETF"),
        ("VEA", "Vanguard FTSE Developed Markets ETF"), ("VWO", "Vanguard FTSE Emerging Markets ETF"),
        ("BND", "Vanguard Total Bond Market ETF"), ("AGG", "iShares Core U.S. Aggregate Bond ETF"),
    ),
    "fund": (
        ("VFIAX", "Vanguard 500 Index Fund Admiral Shares"),
        ("VTSAX", "Vanguard Total Stock Market Index Fund Admiral Shares"),
        ("FXAIX", "Fidelity 500 Index Fund"), ("SWPPX", "Schwab S&P 500 Index Fund"),
        ("VBTLX", "Vanguard Total Bond Market Index Fund Admiral Shares"),
    ),
    "index": (
        ("^GSPC", "S&P 500"), ("^NDX", "NASDAQ 100"), ("^DJI", "Dow Jones Industrial Average"),
        ("^STOXX50E", "EURO STOXX 50"), ("^GDAXI", "DAX"), ("^FTSE", "FTSE 100"),
        ("^N225", "Nikkei 225"), ("^HSI", "Hang Seng Index"),
    ),
    "commodity": (
        ("GC=F", "Gold futures"), ("SI=F", "Silver futures"),
        ("CL=F", "WTI crude oil futures"), ("BZ=F", "Brent crude oil futures"),
        ("NG=F", "Natural gas futures"), ("HG=F", "Copper futures"),
        ("PL=F", "Platinum futures"), ("PA=F", "Palladium futures"),
    ),
}


# Primary Yahoo equity/fund listing suffixes keyed by quote currency.
# The suffixes come from Yahoo's published market-coverage table. Search first
# asks Yahoo for the ticker root; this registry is only a bounded recovery path
# when fuzzy search does not surface a matching listing. Every candidate is
# still chart-verified for exact symbol, currency and instrument type.
_YAHOO_PRIMARY_LISTING_SUFFIXES_BY_CURRENCY = {
    "AED": (".AE",),
    "ARS": (".BA",),
    "AUD": (".AX", ".XA"),
    "BRL": (".SA",),
    "CAD": (".TO", ".V", ".CN", ".NE"),
    "CHF": (".SW",),
    "CLP": (".SN",),
    "CNY": (".SS", ".SZ"),
    "COP": (".CL",),
    "CZK": (".PR",),
    "DKK": (".CO",),
    "EGP": (".CA",),
    "EUR": (
        ".DE", ".AS", ".PA", ".MI", ".MC", ".BR", ".VI", ".HE",
        ".AT", ".IR", ".LS", ".F", ".TI", ".TL", ".RG", ".VS",
    ),
    "GBP": (".L", ".IL", ".AQ", ".XC"),
    "HKD": (".HK",),
    "HUF": (".BD",),
    "IDR": (".JK",),
    "ILS": (".TA",),
    "INR": (".NS", ".BO"),
    "ISK": (".IC",),
    "JPY": (".T",),
    "KRW": (".KS", ".KQ"),
    "KWD": (".KW",),
    "MXN": (".MX",),
    "MYR": (".KL",),
    "NOK": (".OL",),
    "NZD": (".NZ",),
    "PHP": (".PS",),
    "PLN": (".WA",),
    "QAR": (".QA",),
    "RON": (".RO",),
    "SAR": (".SAU",),
    "SEK": (".ST",),
    "SGD": (".SI",),
    "THB": (".BK",),
    "TRY": (".IS",),
    "TWD": (".TW", ".TWO"),
    "USD": ("",),
    "VND": (".VN",),
    "ZAR": (".JO",),
}

_SUPPORTED_DIRECT_LISTING_CATEGORIES = {"stock", "etf", "fund"}
_DIRECT_LISTING_RECOVERY_TIMEOUT_SECONDS = 6.0


def _ticker_query_parts(query: str) -> tuple[str, str] | None:
    """Return normalized token/root for a ticker-like search query."""
    token = str(query or "").strip().upper()
    if not token or token.count(".") > 1:
        return None
    if "." in token:
        root, suffix = token.rsplit(".", 1)
        if not suffix or len(suffix) > 5 or not suffix.isalnum():
            return None
    else:
        root = token
    if not 1 <= len(root) <= 15:
        return None
    compact = root.replace("-", "")
    if not compact or not compact.isalnum():
        return None
    return token, root


def _symbol_matches_ticker_root(symbol: str, root: str) -> bool:
    upper = str(symbol or "").strip().upper()
    wanted = str(root or "").strip().upper()
    return bool(wanted) and (upper == wanted or upper.startswith(f"{wanted}."))


_PERIOD = {
    "1d": ("1d", "5m", 24 * 3600),
    "7d": ("1mo", "30m", 7 * 24 * 3600),
    "1m": ("1mo", "1d", 31 * 24 * 3600),
    "3m": ("3mo", "1d", 93 * 24 * 3600),
    "1y": ("1y", "1d", 370 * 24 * 3600),
    "5y": ("5y", "1wk", 5 * 370 * 24 * 3600),
    "5y_portfolio": ("5y", "1d", 5 * 370 * 24 * 3600),
    "all": ("max", "1d", 0),
    # Risk returns are aggregated from daily session closes after observed FX
    # conversion. Keep the existing weekly five-year signal feed separate.
    "5y_risk": ("5y", "1d", 5 * 370 * 24 * 3600),
}


class YahooProvider(MarketProvider):
    provider_id = "yahoo"
    title = "Yahoo Finance"

    def __init__(self, hass):
        super().__init__(hass)
        self._currency_cache: dict[str, str | None] = {}
        self._fund_holdings_cache: dict[str, tuple[float, list[dict[str, float | str]]]] = {}

    async def _get_json(self, url: str, **params):
        try:
            async with self.session.get(
                url,
                params=params or None,
                headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
                timeout=12,
            ) as response:
                if response.status != 200:
                    raise ProviderError(f"Yahoo HTTP {response.status}")
                return await response.json(content_type=None)
        except ProviderError:
            raise
        except Exception as err:
            raise ProviderError(f"Yahoo request failed: {err}") from err

    @staticmethod
    def _currency_from_symbol(symbol: str, qtype: str) -> str | None:
        """Infer quote currency where Yahoo's search payload makes it explicit."""
        upper = symbol.upper()
        if qtype == "CRYPTOCURRENCY" and "-" in upper:
            quote = upper.rsplit("-", 1)[-1]
            return quote if len(quote) == 3 else None
        if qtype == "CURRENCY" and upper.endswith("=X"):
            compact = upper[:-2].replace("=", "")
            return compact[-3:] if len(compact) == 6 else None
        return None

    async def _search_result_currency(self, symbol: str, qtype: str, reported: str | None) -> str | None:
        """Resolve the trading currency without guessing from an exchange name."""
        if reported:
            return str(reported)
        inferred = self._currency_from_symbol(symbol, qtype)
        if inferred:
            return inferred
        if symbol in self._currency_cache:
            return self._currency_cache[symbol]
        try:
            # Yahoo's search response frequently omits currency. The chart meta
            # is authoritative enough for filtering and avoids mixing USD/GBP/etc
            # listings into a portfolio explicitly configured for EUR. Cache the
            # resolved currency because adjacent keystroke searches repeat symbols.
            result = await self._chart(symbol, "1d", "1d")
            currency = (result.get("meta") or {}).get("currency")
            resolved = str(currency) if currency else None
            self._currency_cache[symbol] = resolved
            return resolved
        except ProviderError:
            return None

    async def _search_quotes(self, query: str) -> list[dict]:
        data = await self._get_json(
            "https://query1.finance.yahoo.com/v1/finance/search",
            q=query,
            quotesCount=40,
            newsCount=0,
            listsCount=0,
            enableFuzzyQuery="true",
        )
        return list(data.get("quotes", []))

    async def _verified_listing(
        self,
        symbol: str,
        base_currency: str,
        *,
        search_alias: str | None = None,
    ) -> SearchResult | None:
        """Return a listing only after Yahoo chart metadata proves its identity."""
        try:
            result = await self._chart(symbol, "1d", "1d")
        except ProviderError:
            return None
        meta = result.get("meta") or {}
        resolved = str(meta.get("symbol") or "").strip().upper()
        currency = str(meta.get("currency") or "").strip()
        qtype = str(meta.get("instrumentType") or "").upper().strip()
        category = _QUOTE_TYPE_CATEGORY.get(qtype, "other")
        if resolved != str(symbol or "").strip().upper():
            return None
        if not quote_currency_matches(currency, base_currency):
            return None
        if category not in _SUPPORTED_DIRECT_LISTING_CATEGORIES:
            return None
        name = meta.get("longName") or meta.get("shortName") or symbol
        exchange = meta.get("fullExchangeName") or meta.get("exchangeName")
        self._currency_cache[symbol] = currency
        return SearchResult(
            provider=self.provider_id,
            provider_id=symbol,
            symbol=symbol,
            name=str(name),
            category=category,
            currency=currency,
            exchange=exchange,
            search_alias=search_alias,
        )

    async def _recover_ticker_listings(
        self,
        query: str,
        base_currency: str,
        initial_quotes: Sequence[dict] = (),
    ) -> list[SearchResult]:
        """Recover a quoteable listing without assuming the user's market suffix."""
        parts = _ticker_query_parts(query)
        if parts is None:
            return []
        token, root = parts

        # A real Yahoo ticker always wins. This keeps explicit symbols such as
        # VOD.L or SHOP.TO canonical instead of treating their suffix as an alias.
        direct = await self._verified_listing(token, base_currency)
        if direct is not None:
            return [direct]

        alias = token if token != root else None
        candidate_symbols: list[str] = []

        def collect(rows: Sequence[dict]) -> None:
            for item in rows:
                symbol = str(item.get("symbol") or "").strip().upper()
                qtype = str(item.get("quoteType") or "").upper().strip()
                category = _QUOTE_TYPE_CATEGORY.get(qtype, "other")
                if (
                    symbol
                    and category in _SUPPORTED_DIRECT_LISTING_CATEGORIES
                    and _symbol_matches_ticker_root(symbol, root)
                    and symbol not in candidate_symbols
                ):
                    candidate_symbols.append(symbol)

        collect(initial_quotes)
        if token != root:
            try:
                collect(await self._search_quotes(root))
            except ProviderError:
                pass

        verified: list[SearchResult] = []
        for symbol in candidate_symbols:
            item = await self._verified_listing(symbol, base_currency, search_alias=alias)
            if item is not None:
                verified.append(item)
        if verified:
            return verified

        suffixes = _YAHOO_PRIMARY_LISTING_SUFFIXES_BY_CURRENCY.get(
            str(base_currency or "").upper().strip(), ()
        )
        symbols = []
        for suffix in suffixes:
            symbol = f"{root}{suffix}"
            if symbol not in symbols and symbol != token:
                symbols.append(symbol)
        if not symbols:
            return []

        sem = asyncio.Semaphore(6)

        async def verify(symbol: str) -> SearchResult | None:
            async with sem:
                return await self._verified_listing(
                    symbol, base_currency, search_alias=alias
                )

        tasks = [asyncio.create_task(verify(symbol)) for symbol in symbols]
        done, pending = await asyncio.wait(
            tasks, timeout=_DIRECT_LISTING_RECOVERY_TIMEOUT_SECONDS
        )
        for task in pending:
            task.cancel()
        recovered: list[SearchResult] = []
        for task in done:
            if task.cancelled():
                continue
            try:
                item = task.result()
            except Exception:
                continue
            if item is not None:
                recovered.append(item)
        order = {symbol: index for index, symbol in enumerate(symbols)}
        recovered.sort(key=lambda item: order.get(item.provider_id, len(order)))
        return recovered

    async def async_search(self, query: str, base_currency: str) -> Sequence[SearchResult]:
        direct_crypto: SearchResult | None = None
        crypto_base = crypto_symbol_from_query(query)
        if crypto_base:
            target_symbol = f"{crypto_base}-{base_currency.upper()}"
            try:
                target = await self._chart(target_symbol, "1d", "1d")
                meta = target.get("meta") or {}
                target_currency = meta.get("currency")
                # A hyphenated URL is not proof of crypto. Yahoo also has many
                # ambiguous ticker/name matches, so require authoritative chart
                # metadata before exposing the direct currency-pure pair.
                if yahoo_crypto_meta_matches(meta, target_symbol, base_currency):
                    self._currency_cache[target_symbol] = str(target_currency)
                    direct_crypto = SearchResult(
                        provider=self.provider_id,
                        provider_id=target_symbol,
                        symbol=f"{crypto_base}/{base_currency.upper()}",
                        name=f"{crypto_name(crypto_base)} / {base_currency.upper()}",
                        category="crypto",
                        currency=str(target_currency),
                        exchange="CCC",
                    )
            except ProviderError:
                pass

        try:
            quotes = await self._search_quotes(query)
            data = {"quotes": quotes}
        except ProviderError:
            # Verified direct candidates are sufficient on their own. Generic
            # Yahoo discovery is useful for breadth, but a transient/rate-limited
            # search endpoint must not hide an independently verified listing.
            if direct_crypto is not None:
                return [direct_crypto]
            recovered = await self._recover_ticker_listings(query, base_currency)
            if recovered:
                return recovered
            raise
        candidates: list[tuple[dict, str, str, str, str]] = []
        for item in data.get("quotes", []):
            symbol = item.get("symbol")
            if not symbol:
                continue
            qtype = str(item.get("quoteType") or "").upper()
            category = _QUOTE_TYPE_CATEGORY.get(qtype, "other")
            name = item.get("longname") or item.get("shortname") or item.get("name") or symbol
            candidates.append((item, str(symbol), qtype, category, str(name)))

        # Resolve unknown currencies concurrently, but keep the fan-out small so
        # free Yahoo endpoints are not hammered by a single keystroke/search.
        sem = asyncio.Semaphore(4)

        async def build(candidate):
            item, symbol, qtype, category, name = candidate
            async with sem:
                currency = await self._search_result_currency(symbol, qtype, item.get("currency"))

                # Yahoo name searches frequently return only BTC-USD/BCH-USD in
                # the first result set. Do not discard the asset just because
                # that discovery row is USD: resolve the same crypto base in the
                # user's selected portfolio currency and verify it with chart
                # metadata before returning it. This keeps Search currency-pure
                # without making searches such as "Bitcoin Cash" return empty.
                if qtype == "CRYPTOCURRENCY" and not quote_currency_matches(currency, base_currency):
                    upper = symbol.upper()
                    target_symbol = target_crypto_symbol(upper, base_currency)
                    if target_symbol:
                        crypto_base = target_symbol.rsplit("-", 1)[0]
                        try:
                            target = await self._chart(target_symbol, "1d", "1d")
                            target_meta = target.get("meta") or {}
                            target_currency = target_meta.get("currency")
                            if yahoo_crypto_meta_matches(target_meta, target_symbol, base_currency):
                                self._currency_cache[target_symbol] = str(target_currency)
                                return SearchResult(
                                    provider=self.provider_id,
                                    provider_id=target_symbol,
                                    symbol=f"{crypto_base}/{base_currency.upper()}",
                                    name=f"{crypto_name(crypto_base)} / {base_currency.upper()}",
                                    category=category,
                                    currency=str(target_currency),
                                    exchange=item.get("exchDisp") or item.get("exchange"),
                                )
                        except ProviderError:
                            pass

            if not quote_currency_matches(currency, base_currency):
                return None
            return SearchResult(
                provider=self.provider_id,
                provider_id=symbol,
                symbol=symbol,
                name=name,
                category=category,
                currency=currency,
                exchange=item.get("exchDisp") or item.get("exchange"),
            )

        built = await asyncio.gather(*(build(candidate) for candidate in candidates))
        results = [item for item in built if item is not None]
        if direct_crypto is not None:
            results = [
                direct_crypto,
                *[
                    item for item in results
                    if not (
                        item.category == "crypto"
                        and item.symbol.upper() == direct_crypto.symbol.upper()
                    )
                ],
            ]
        else:
            parts = _ticker_query_parts(query)
            if parts is not None:
                token, root = parts
                exact_query_found = any(
                    str(item.provider_id or "").upper() == token for item in results
                )
                related_root_found = any(
                    _symbol_matches_ticker_root(item.provider_id, root)
                    for item in results
                )
                if (token != root and not exact_query_found) or (
                    token == root and not related_root_found
                ):
                    recovered = await self._recover_ticker_listings(
                        query, base_currency, data.get("quotes", [])
                    )
                    if recovered:
                        recovered_ids = {
                            item.provider_id.upper() for item in recovered
                        }
                        results = [
                            *recovered,
                            *[
                                item for item in results
                                if str(item.provider_id or "").upper()
                                not in recovered_ids
                            ],
                        ]
        return results

    async def _predefined_screener(self, screener_id: str, *, count: int = 12) -> Sequence[SearchResult]:
        """Return one dynamic Yahoo predefined screener without treating it as a signal."""
        data = await self._get_json(
            "https://query1.finance.yahoo.com/v1/finance/screener/predefined/saved",
            scrIds=screener_id,
            count=max(1, min(25, int(count))),
            offset=0,
            userId="",
            userIdType="guid",
            formatted="false",
            lang="en-US",
            region="US",
            corsDomain="finance.yahoo.com",
        )
        finance = data.get("finance") or {}
        result = (finance.get("result") or [None])[0] or {}
        rows: list[SearchResult] = []
        for item in result.get("quotes") or []:
            symbol = str(item.get("symbol") or "").strip()
            if not symbol:
                continue
            qtype = str(item.get("quoteType") or item.get("typeDisp") or "").upper().replace(" ", "")
            category = _QUOTE_TYPE_CATEGORY.get(qtype)
            if not category:
                # Some screener payloads use human display strings instead of
                # quoteType. The screener family is authoritative enough for
                # candidate classification, but unknown rows are skipped.
                type_disp = str(item.get("typeDisp") or "").lower()
                if "etf" in type_disp:
                    category = "etf"
                elif "mutual" in type_disp or "fund" in type_disp:
                    category = "fund"
                elif "equity" in type_disp or "stock" in type_disp:
                    category = "stock"
                else:
                    continue
            name = item.get("longName") or item.get("shortName") or item.get("longname") or item.get("shortname") or symbol
            rows.append(
                SearchResult(
                    provider=self.provider_id,
                    provider_id=symbol,
                    symbol=symbol,
                    name=str(name),
                    category=category,
                    currency=str(item.get("currency")) if item.get("currency") else None,
                    exchange=item.get("fullExchangeName") or item.get("exchange") or item.get("exchDisp"),
                )
            )
        return rows

    async def async_fund_top_holdings(self, provider_id: str) -> list[dict[str, float | str]]:
        """Return best-effort top constituents for one Yahoo ETF/mutual fund.

        Yahoo exposes this through its unofficial quoteSummary ``topHoldings``
        module. Availability varies by symbol/region and can be rate-limited, so
        callers must treat an empty list as unknown rather than proof of zero
        overlap. Results are cached for six hours to avoid repeatedly querying
        the same funds during indication runs.
        """
        symbol = str(provider_id or "").strip()
        if not symbol:
            return []
        cached = self._fund_holdings_cache.get(symbol)
        if cached and time.monotonic() - cached[0] < 6 * 3600:
            return [dict(item) for item in cached[1]]
        safe_symbol = quote(symbol, safe="")
        payload = None
        params = {
            "modules": "quoteType,topHoldings,fundProfile",
            "corsDomain": "finance.yahoo.com",
            "formatted": "false",
            "lang": "en-US",
            "region": "US",
        }
        # Yahoo has moved this unofficial endpoint between query hosts over
        # time. Try both; failure is deliberately non-fatal for the scorer.
        for host in ("query1.finance.yahoo.com", "query2.finance.yahoo.com"):
            try:
                payload = await self._get_json(
                    f"https://{host}/v10/finance/quoteSummary/{safe_symbol}",
                    **params,
                )
                if payload:
                    break
            except ProviderError:
                continue
        result = (((payload or {}).get("quoteSummary") or {}).get("result") or [None])[0] or {}
        top = result.get("topHoldings") or {}
        rows: list[dict[str, float | str]] = []
        for raw in top.get("holdings") or []:
            constituent = str(raw.get("symbol") or "").strip()
            if not constituent:
                continue
            percent = raw.get("holdingPercent")
            if isinstance(percent, dict):
                percent = percent.get("raw")
            try:
                weight = float(percent) if percent is not None else 0.0
            except (TypeError, ValueError):
                weight = 0.0
            rows.append(
                {
                    "symbol": constituent,
                    "name": str(raw.get("holdingName") or constituent),
                    "weight": max(0.0, min(1.0, weight)),
                }
            )
        self._fund_holdings_cache[symbol] = (time.monotonic(), rows)
        return [dict(item) for item in rows]

    async def async_discover(
        self, base_currency: str, category: str | None = None, *, limit: int = 20
    ) -> Sequence[SearchResult]:
        """Build a bounded discovery universe independent of current holdings."""
        if category in {"crypto", "fx", "other"}:
            return []
        wanted = [category] if category else ["stock", "etf", "fund", "index", "commodity"]
        max_rows = max(1, int(limit))
        rows: list[SearchResult] = []
        seen: set[str] = set()

        async def append_dynamic(cat: str) -> None:
            fallback = _DISCOVERY_FALLBACK.get(cat, ())
            reserve = min(3, len(fallback)) if cat == "etf" else 0
            dynamic_limit = max(0, max_rows - reserve)
            for screener_id in _DISCOVERY_SCREENERS.get(cat, ()):
                if sum(1 for row in rows if row.category == cat) >= dynamic_limit:
                    break
                try:
                    found = await self._predefined_screener(screener_id, count=min(12, max_rows))
                except Exception:
                    continue
                for item in found:
                    if sum(1 for row in rows if row.category == cat) >= dynamic_limit:
                        break
                    if item.category != cat or item.provider_id in seen:
                        continue
                    seen.add(item.provider_id)
                    rows.append(item)

        for cat in wanted:
            await append_dynamic(cat)
            existing = sum(1 for row in rows if row.category == cat)
            for symbol, name in _DISCOVERY_FALLBACK.get(cat, ()):
                if existing >= max_rows:
                    break
                if symbol in seen:
                    continue
                seen.add(symbol)
                rows.append(
                    SearchResult(
                        provider=self.provider_id, provider_id=symbol, symbol=symbol,
                        name=name, category=cat, currency=None, exchange="Yahoo Finance",
                    )
                )
                existing += 1
        return rows

    async def _chart(
        self,
        symbol: str,
        range_: str,
        interval: str,
        *,
        include_adjusted_close: bool = False,
    ):
        safe_symbol = quote(symbol, safe="")
        params = {
            "range": range_,
            "interval": interval,
            "includePrePost": "false",
            "events": "div,splits",
        }
        if include_adjusted_close:
            params["includeAdjustedClose"] = "true"
        data = await self._get_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{safe_symbol}",
            **params,
        )
        chart = data.get("chart", {})
        if chart.get("error"):
            raise ProviderError(str(chart["error"]))
        result = (chart.get("result") or [None])[0]
        if not result:
            raise ProviderError(f"No Yahoo chart data for {symbol}")
        return result

    @staticmethod
    def _market_day(ts: int, meta: dict) -> int:
        try:
            timezone = ZoneInfo(str(meta.get("exchangeTimezoneName") or "UTC"))
        except (ValueError, ZoneInfoNotFoundError):
            timezone = UTC
        day = datetime.fromtimestamp(ts, timezone).date()
        return int(datetime(day.year,day.month,day.day,tzinfo=UTC).timestamp())

    async def async_quote(self, provider_id: str) -> Quote:
        result = await self._chart(provider_id, "5d", "1d")
        meta = result.get("meta", {})
        closes = (((result.get("indicators") or {}).get("quote") or [{}])[0].get("close") or [])
        timestamps = result.get("timestamp") or []
        usable = [(index, value) for index, value in enumerate(closes) if value is not None]
        price = meta.get("regularMarketPrice")
        market_time = meta.get("regularMarketTime")
        if price is None and usable:
            index, price = usable[-1]
            # A fallback close must retain its own observation time, including
            # when later candles have null closes. Fetch time proves nothing.
            market_time = timestamps[index] if index < len(timestamps) else None
        if price is None:
            raise ProviderError(f"No latest price for {provider_id}")
        if isinstance(price, bool) or not math.isfinite(float(price)) or float(price) <= 0:
            raise ProviderError(f"Invalid Yahoo quote price for {provider_id}")
        currency = str(meta.get("currency") or "").strip()
        if not currency:
            raise ProviderError(f"Yahoo quote currency missing for {provider_id}")
        prior = [(self._market_day(int(ts),meta), float(v)) for ts,v in zip(timestamps,closes)
                 if v is not None and not isinstance(v,bool) and isinstance(ts,(int,float))
                 and isinstance(market_time,(int,float)) and self._market_day(int(ts),meta) < self._market_day(int(market_time),meta)]
        prev_ts, prev = prior[-1] if prior else (None, None)
        return Quote(
            price=float(price),
            currency=currency,
            previous_close=float(prev) if prev is not None else None,
            market_time=market_time,
            previous_close_time=prev_ts,
            source=self.title,
            delayed=None,
            instrument_metadata={
                "provider": self.provider_id,
                "provider_id": meta.get("symbol"),
                "symbol": meta.get("symbol"),
                "category": _QUOTE_TYPE_CATEGORY.get(str(meta.get("instrumentType") or "").upper()),
                "currency": meta.get("currency"),
                "exchange": meta.get("exchangeName") or meta.get("fullExchangeName"),
                "full_exchange_name": meta.get("fullExchangeName"),
                "name": meta.get("longName") or meta.get("shortName"),
                "isin": meta.get("isin"),
            },
        )

    async def _history_points(
        self,
        provider_id: str,
        period: str,
        *,
        adjusted: bool,
        expected_currency: str | None = None,
        require_exact_symbol: bool = False,
        expected_exchange: str | None = None,
        expected_category: str | None = None,
    ) -> list[HistoryPoint]:
        range_, interval, horizon = _PERIOD.get(period, _PERIOD["1m"])
        result = await self._chart(
            provider_id,
            range_,
            interval,
            include_adjusted_close=adjusted,
        )
        meta = result.get("meta") or {}
        daily_risk = period == "5y_risk"
        session_timezone = None
        if daily_risk:
            if meta.get("dataGranularity") != "1d":
                raise ProviderError(f"Yahoo daily risk history interval missing or mismatched for {provider_id}")
            timezone_name = meta.get("exchangeTimezoneName")
            if not isinstance(timezone_name, str) or not timezone_name:
                raise ProviderError(f"Yahoo daily risk history session timezone missing for {provider_id}")
            try:
                session_timezone = ZoneInfo(timezone_name)
            except (ValueError, ZoneInfoNotFoundError) as err:
                raise ProviderError(f"Yahoo daily risk history session timezone invalid for {provider_id}") from err

        def native_currency(value):
            raw = str(value or "").strip()
            return "GBX" if raw == "GBp" or raw.upper() == "GBX" else raw.upper()

        if expected_currency is not None and native_currency(meta.get("currency")) != native_currency(expected_currency):
            raise ProviderError(
                f"Yahoo adjusted-history currency mismatch for {provider_id}"
            )
        if require_exact_symbol:
            resolved = str(meta.get("symbol") or "").strip().upper()
            if not resolved or resolved != str(provider_id).strip().upper():
                raise ProviderError(
                    f"Yahoo adjusted-history symbol mismatch for {provider_id}"
                )
        if expected_exchange and not provider_exchanges_match(meta.get("exchangeName") or meta.get("fullExchangeName"), expected_exchange):
            raise ProviderError(f"Yahoo adjusted-history exchange mismatch for {provider_id}")
        if expected_category and _QUOTE_TYPE_CATEGORY.get(str(meta.get("instrumentType") or "").upper()) != expected_category:
            raise ProviderError(f"Yahoo adjusted-history category mismatch for {provider_id}")

        timestamps = result.get("timestamp") or []
        indicators = result.get("indicators") or {}
        if adjusted:
            values = (
                (indicators.get("adjclose") or [{}])[0].get("adjclose") or []
            )
            if not values:
                raise ProviderError(f"No Yahoo adjusted history for {provider_id}")
        else:
            values = (
                (indicators.get("quote") or [{}])[0].get("close") or []
            )

        cutoff = int(time.time()) - horizon if horizon else float("-inf")
        strict_observations = adjusted or require_exact_symbol or daily_risk
        if strict_observations and len(timestamps) != len(values):
            raise ProviderError(f"Yahoo adjusted-history timestamp/value mismatch for {provider_id}")
        points = []
        for ts, value in zip(timestamps, values, strict=False):
            if strict_observations and (
                isinstance(ts, bool) or not isinstance(ts, (int, float))
                or not math.isfinite(ts) or ts <= 0
                or (value is not None and (
                    isinstance(value, bool) or not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0
                ))
            ):
                raise ProviderError(f"Invalid Yahoo adjusted-history observation for {provider_id}")
            if value is not None and int(ts) >= cutoff:
                session_date = None
                if daily_risk:
                    # A timestamp can be Sunday UTC and Monday at the venue.
                    # Preserve the observed instant and its actual session date.
                    try:
                        session_date = datetime.fromtimestamp(ts, session_timezone).date().isoformat()
                    except (OverflowError, OSError, ValueError) as err:
                        raise ProviderError(f"Invalid Yahoo daily risk history timestamp for {provider_id}") from err
                points.append(HistoryPoint(
                    self._market_day(int(ts),meta) if period in {"all","5y_portfolio"} and not daily_risk else (ts if strict_observations else int(ts)),
                    float(value), session_date=session_date,
                ))
        if not points:
            kind = "adjusted history" if adjusted else "history"
            raise ProviderError(f"No {kind} for {provider_id}")
        return points

    async def async_history(
        self, provider_id: str, period: str, *, require_exact_symbol: bool = False,
        expected_currency: str | None = None, expected_exchange: str | None = None,
        expected_category: str | None = None,
    ) -> Sequence[HistoryPoint]:
        return await self._history_points(provider_id, period, adjusted=False,
            require_exact_symbol=require_exact_symbol, expected_currency=expected_currency,
            expected_exchange=expected_exchange, expected_category=expected_category)

    async def async_adjusted_history(
        self,
        provider_id: str,
        period: str,
        *,
        expected_currency: str | None = None,
        require_exact_symbol: bool = False,
        expected_exchange: str | None = None,
        expected_category: str | None = None,
    ) -> Sequence[HistoryPoint]:
        return await self._history_points(
            provider_id,
            period,
            adjusted=True,
            expected_currency=expected_currency,
            require_exact_symbol=require_exact_symbol,
            expected_exchange=expected_exchange,
            expected_category=expected_category,
        )
