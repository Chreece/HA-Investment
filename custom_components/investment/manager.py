"""Portfolio and market-data orchestration."""
from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import time
from datetime import UTC, date, datetime, timedelta
from collections import defaultdict
from copy import deepcopy
from typing import Any, Callable

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .accounting import derive_asset_quantities, derive_purchase_principal, derive_purchase_settlement
from .currency import (
    canonical_currency,
    default_settlement_currency,
    fixed_conversion_rate,
    frozen_transaction_rate,
    normalize_currency,
)
from .const import (
    CONF_ALPHA_VANTAGE_API_KEY,
    CONF_ALPHA_VANTAGE_ENTITLEMENT,
    CONF_TWELVE_DATA_API_KEY,
    DEFAULT_ALPHA_VANTAGE_ENTITLEMENT,
    DEFAULT_HISTORY_CACHE_SECONDS,
    DEFAULT_INDICATION_PREFERENCES,
    DEFAULT_INCOGNITO_REVEAL_SECONDS,
    DEFAULT_INDICATION_LEGAL_REGION,
    DEFAULT_QUOTE_CACHE_SECONDS,
    DEFAULT_SEARCH_CACHE_SECONDS,
    DEFAULT_UI_LANGUAGE,
    EXPOSABLE_ENTITY_METRICS,
    INDICATION_DISCLAIMER_VERSION,
    INDICATION_LEGAL_REGIONS,
    INDICATION_WHOLE_UNIT_CATEGORIES,
    MAX_INCOGNITO_REVEAL_SECONDS,
    SIGNAL_ENTITY_EXPOSURE_CHANGED,
    SUPPORTED_UI_LANGUAGES,
    TRANSACTION_COST_TYPES,
)
from .indication import (
    DIVERSIFICATION_DEFAULT_MAX_FRACTION,
    INDICATION_METHOD,
    analyze_prices,
    attach_relative_strength,
    balanced_discovery_sample,
    candidate_region_compatible,
)
from .data_quality import assess_history_freshness, assess_quote_freshness, convert_history_with_observed_fx
from .instrument_identity import IDENTITY_POLICY_VERSION, resolve_instrument_identity
from .execution_costs import validate_execution_costs
from .indication_positions import portfolio_ledger_fingerprint, position_quantity_evidence
from .portfolio_plan import finalize_purchase_plan
from .ledger import (
    fifo_summary,
    holding_provider_balances,
    normalize_shared_allocations,
    normalize_shared_ownership,
    personal_quantity,
    personal_ratio,
    quantity_at,
    shared_quantity,
    transaction_timestamp,
    validate_transaction_date,
)
from .models import HistoryPoint, Quote
from .historical import (BENCHMARKS, DAY, accounting_series, daily_change, day_start, effective_date,
                         earliest_purchase, history_start, observations, performance, reconstruct)
from .providers import (
    AlphaVantageProvider,
    FrankfurterProvider,
    KrakenProvider,
    ProviderError,
    StooqProvider,
    TwelveDataProvider,
    YahooProvider,
)
from .providers.base import quote_currency_matches
from .storage import InvestmentStore
from .validated_model import (
    ECONOMIC_SLEEVE_CAPS,
    PORTFOLIO_VOL_TARGET,
    PORTFOLIO_WEEKLY_ES95_TARGET,
    SIGNAL_SCAFFOLD_RISK,
    VALIDATED_SIGNAL_STRATEGY,
    apply_downward_weight_constraints,
    clamp_ai_ranking_to_deterministic,
    classify_economic_exposure,
    prepare_scored_candidate,
    production_projection,
    validated_exact_weights,
    weekly_return_map_from_points,
)

_LOGGER = logging.getLogger(__name__)

# A portfolio view must never be held hostage by one slow upstream market source.
# Provider requests already have their own HTTP timeouts; this is the outer bound
# for the complete first-pass enrichment so the UI can fall back to stored data.
_PORTFOLIO_ENRICH_DEADLINE_SECONDS = 30.0


class TTLCache:
    def __init__(self) -> None:
        self._data: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any, ttl: int):
        item = self._data.get(key)
        if not item:
            return None
        ts, value = item
        if time.monotonic() - ts > ttl:
            self._data.pop(key, None)
            return None
        return deepcopy(value)

    def set(self, key: Any, value: Any) -> None:
        self._data[key] = (time.monotonic(), deepcopy(value))

    def clear_prefix(self, prefix: tuple) -> None:
        for key in list(self._data):
            if isinstance(key, tuple) and key[: len(prefix)] == prefix:
                self._data.pop(key, None)


class InvestmentManager:
    """Per-instance manager. User privacy is enforced at every public method."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry | None = None) -> None:
        self.hass = hass
        self.entry = entry
        self.store = InvestmentStore(hass)
        self.yahoo = YahooProvider(hass)
        self.kraken = KrakenProvider(hass)
        self.frankfurter = FrankfurterProvider(hass)
        self.stooq = StooqProvider(hass)

        options = dict(entry.options) if entry is not None else {}
        self.paid_providers: list[Any] = []
        twelve_key = str(options.get(CONF_TWELVE_DATA_API_KEY) or "").strip()
        if twelve_key:
            self.paid_providers.append(TwelveDataProvider(hass, twelve_key))
        alpha_key = str(options.get(CONF_ALPHA_VANTAGE_API_KEY) or "").strip()
        if alpha_key:
            self.paid_providers.append(
                AlphaVantageProvider(
                    hass,
                    alpha_key,
                    str(
                        options.get(
                            CONF_ALPHA_VANTAGE_ENTITLEMENT,
                            DEFAULT_ALPHA_VANTAGE_ENTITLEMENT,
                        )
                    ),
                )
            )

        self.providers = {
            self.yahoo.provider_id: self.yahoo,
            self.kraken.provider_id: self.kraken,
            self.frankfurter.provider_id: self.frankfurter,
            **{provider.provider_id: provider for provider in self.paid_providers},
        }
        # Commercial/API-key sources are intentionally first. The existing no-key
        # providers remain available so a subscription outage never makes Search
        # unusable and users are never forced to buy market data.
        self.search_providers = [
            *self.paid_providers,
            self.kraken,
            self.frankfurter,
            self.yahoo,
        ]
        self._search_rank = {
            provider.provider_id: index for index, provider in enumerate(self.search_providers)
        }
        self._cache = TTLCache()
        self._network_sem = asyncio.Semaphore(6)
        self._fx_history_locks: dict[tuple[str, str, str], asyncio.Lock] = {}

        self._archive_store = Store(hass, 1, "investment.market_history")
        self._archive: dict[str, Any] = {}
        self._archive_locks: dict[str, asyncio.Lock] = {}
        self._archive_save_lock = asyncio.Lock()
        self._archive_refresh_lock = asyncio.Lock()

    async def async_initialize(self) -> None:
        await self.store.async_load()
        self._archive = await self._archive_store.async_load() or {}
        if self.entry is not None:
            from homeassistant.helpers.event import async_track_time_interval
            self.entry.async_on_unload(async_track_time_interval(self.hass, self._refresh_archives, timedelta(days=1)))
            self.entry.async_create_background_task(self.hass, self._refresh_archives(), "investment-history-backfill")

    @staticmethod
    def _validated_transaction_date(raw: str | None) -> str | None:
        """Validate an optional historical transaction date in HA local time."""
        return validate_transaction_date(raw, today=dt_util.now().date())

    async def async_search(self, user_id: str, query: str, currency: str | None = None) -> list[dict[str, Any]]:
        query = query.strip()
        if len(query) < 1:
            return []
        user = await self.store.async_user(user_id)
        base = str(user.get("base_currency", "EUR")).upper()
        search_currency = str(currency or base).upper()
        if len(search_currency) != 3 or not search_currency.isalpha():
            raise ValueError("Trading currency must be a 3-letter code")
        cache_key = ("search", search_currency, query.casefold())
        cached = self._cache.get(cache_key, DEFAULT_SEARCH_CACHE_SECONDS)
        if cached is not None:
            return cached

        async def run(provider):
            try:
                async with self._network_sem:
                    return await provider.async_search(query, search_currency)
            except Exception as err:  # one source failing must not break discovery
                _LOGGER.debug("Search provider %s failed: %s", provider.provider_id, err)
                return []

        chunks = await asyncio.gather(*(run(provider) for provider in self.search_providers))
        raw_results: list[dict[str, Any]] = []
        for chunk in chunks:
            raw_results.extend(item.as_dict() for item in chunk)
        # API-key providers are preferred when configured; free providers remain
        # deterministic fallbacks and still participate in discovery.
        raw_results.sort(
            key=lambda x: (
                self._search_rank.get(str(x.get("provider") or ""), 99),
                x["symbol"],
            )
        )
        seen: set[tuple[str, str]] = set()
        results: list[dict[str, Any]] = []
        for item in raw_results:
            # Provider filtering is intentional but this is the final privacy-
            # neutral correctness gate: search results must be quoted in the
            # explicitly selected trading/search currency. Unknown or mismatched
            # currencies are excluded rather than silently mixed in Search.
            if not quote_currency_matches(item.get("currency"), search_currency):
                continue
            symbol = str(item["symbol"]).upper()
            category = item.get("category") or "other"
            if category == "crypto":
                symbol = symbol.replace("-", "/")
            elif category == "fx" and symbol.endswith("=X") and len(symbol) >= 8:
                compact = symbol[:-2]
                if len(compact) == 6:
                    symbol = f"{compact[:3]}/{compact[3:]}"
            canonical = (category, symbol)
            if canonical in seen:
                continue
            seen.add(canonical)
            results.append(item)
            if len(results) >= 30:
                break
        self._cache.set(cache_key, results)
        return results

    async def _fx_rate_on_date(
        self, from_currency: str, to_currency: str, on_date: str | None
    ) -> tuple[float, str | None]:
        """Return current/historical FX, preserving GBp/GBX scaling."""
        source, source_scale = self._normalize_currency(from_currency)
        target, target_scale = self._normalize_currency(to_currency)
        if source == target:
            return source_scale / target_scale, on_date
        key = ("fx_date", source, target, on_date or "latest")
        cached = self._cache.get(key, 86400 if on_date else 300)
        if cached is not None:
            rate, rate_date = cached
            return float(rate) * source_scale / target_scale, rate_date
        # Multiple holdings can need the same FX leg at once on first load. Limit
        # concurrency and re-check the cache after acquiring the shared network
        # semaphore so concurrent cache misses collapse into one HTTP request.
        async with self._network_sem:
            cached = self._cache.get(key, 86400 if on_date else 300)
            if cached is not None:
                rate, rate_date = cached
                return float(rate) * source_scale / target_scale, rate_date
            rate, rate_date = await self.frankfurter.async_rate(
                source, target, on_date=on_date
            )
            self._cache.set(key, (rate, rate_date))
        return float(rate) * source_scale / target_scale, rate_date

    async def _resolve_fx_leg(
        self, source_currency: str, target_currency: str, on_date: str,
        explicit_rate: float | None, *, label: str,
    ) -> tuple[float, str | None, str]:
        """Resolve one transaction FX leg with fixed conversions taking precedence."""
        fixed = fixed_conversion_rate(source_currency, target_currency)
        if fixed is not None:
            if explicit_rate is not None:
                supplied = float(explicit_rate)
                if not math.isfinite(supplied) or supplied <= 0:
                    raise ValueError(f"{label} must be greater than zero")
                if not math.isclose(supplied, fixed, rel_tol=1e-10, abs_tol=1e-12):
                    raise ValueError(f"{label} is fixed at {fixed:g} for {source_currency} to {target_currency}")
            return fixed, on_date, "identity" if math.isclose(fixed, 1.0) else "fixed"
        if explicit_rate is not None:
            supplied = float(explicit_rate)
            if not math.isfinite(supplied) or supplied <= 0:
                raise ValueError(f"{label} must be greater than zero")
            return supplied, on_date, "manual"
        rate, rate_date = await self._fx_rate_on_date(source_currency, target_currency, on_date)
        return rate, rate_date, "Frankfurter"

    async def async_fx_rate(
        self, user_id: str, from_currency: str, *, to_currency: str | None = None, on_date: str | None = None
    ) -> dict[str, Any]:
        """Expose free current/historical FX for the transaction editor."""
        user = await self.store.async_user(user_id)
        target = self._canonical_currency(to_currency or user.get("base_currency") or "EUR")
        source = self._canonical_currency(from_currency)
        if on_date:
            self._validated_transaction_date(on_date)
        fixed = fixed_conversion_rate(source, target)
        if fixed is not None:
            return {
                "from_currency": source, "to_currency": target, "rate": fixed,
                "date": on_date, "source": "identity" if math.isclose(fixed, 1.0) else "fixed",
            }
        rate, rate_date = await self._fx_rate_on_date(source, target, on_date)
        return {"from_currency": source, "to_currency": target, "rate": rate, "date": rate_date, "source": "Frankfurter"}

    async def _transaction_fx_rate(
        self, tx: dict[str, Any], source_currency: str, target_currency: str
    ) -> float:
        """Convert a transaction amount using frozen legs before historical FX."""
        source = self._canonical_currency(source_currency)
        target = self._canonical_currency(target_currency)
        trade_currency = self._canonical_currency(tx.get("transaction_currency") or source)
        settlement_currency = self._canonical_currency(
            tx.get("settlement_currency") or tx.get("fee_currency") or trade_currency
        )
        on_date = str(tx.get("fx_date") or tx.get("date") or "") or None

        frozen = frozen_transaction_rate(tx, source, target)
        if frozen is not None:
            return frozen

        # If a broker-specific trade->settlement rate was stored, keep that
        # first leg even when the user later changes the portfolio/reporting
        # currency. Only the settlement->new-target leg comes from market FX.
        if source == trade_currency and tx.get("trade_fx_rate") is not None:
            settlement_to_target, _ = await self._fx_rate_on_date(
                settlement_currency, target, on_date
            )
            return float(tx["trade_fx_rate"]) * settlement_to_target

        rate, _ = await self._fx_rate_on_date(source, target, on_date)
        return rate

    async def async_add(
        self,
        user_id: str,
        asset: dict[str, Any],
        quantity: float | None,
        *,
        gross_quantity: float | None = None,
        net_quantity: float | None = None,
        asset_fee_quantity: float | None = None,
        asset_fee_percent: float | None = None,
        principal_mode: str = "unit",
        average_buy_price: float | None = None,
        gross_trade_total: float | None = None,
        investment_total: float | None = None,
        transaction_costs: dict[str, Any] | None = None,
        transaction_cost_total: float | None = None,
        all_in_total: float | None = None,
        transaction_note: str | None = None,
        transaction_date: str | None = None,
        settlement_currency: str | None = None,
        fx_rate: float | None = None,
        trade_fx_rate: float | None = None,
        shared_allocations: list[dict[str, Any]] | None = None,
        shared_ownership: dict[str, Any] | None = None,
        holding_provider_id: str | None = None,
    ) -> dict[str, Any]:
        """Append a BUY while preserving native trade and settlement currencies."""
        if asset.get("provider") not in self.providers:
            raise ValueError("Unsupported provider")
        if not asset.get("provider_id") or not asset.get("symbol") or not asset.get("name"):
            raise ValueError("Incomplete asset")
        user = await self.store.async_user(user_id)
        base_currency = self._canonical_currency(user.get("base_currency") or "EUR")
        trade_currency = self._canonical_currency(asset.get("currency") or base_currency)
        default_settlement = default_settlement_currency(trade_currency)
        settlement_currency = self._canonical_currency(settlement_currency or default_settlement)
        if len(settlement_currency) != 3 or not settlement_currency.isalpha():
            raise ValueError("Settlement currency must be a 3-letter code")
        transaction_date = self._validated_transaction_date(transaction_date) or dt_util.now().date().isoformat()

        trade_to_settlement, trade_rate_date, trade_fx_source = await self._resolve_fx_leg(
            trade_currency, settlement_currency, transaction_date, trade_fx_rate, label="Trade FX rate"
        )
        settlement_to_base, settlement_rate_date, fx_source = await self._resolve_fx_leg(
            settlement_currency, base_currency, transaction_date, fx_rate, label="FX rate"
        )
        fx_date = settlement_rate_date or trade_rate_date or transaction_date

        asset_quantities = derive_asset_quantities(
            quantity=quantity, gross_quantity=gross_quantity, net_quantity=net_quantity,
            asset_fee_quantity=asset_fee_quantity, asset_fee_percent=asset_fee_percent,
        )
        quantity = asset_quantities.net
        gross_quantity = asset_quantities.gross
        shared_allocations = normalize_shared_allocations(shared_allocations, quantity)

        # Native unit/gross values remain in the instrument's trading currency.
        if gross_trade_total is not None:
            gross_trade_total = round(max(0.0, float(gross_trade_total)), 2)
        if average_buy_price is None and gross_trade_total is not None:
            average_buy_price = round(gross_trade_total / gross_quantity, 2)
        elif average_buy_price is not None:
            average_buy_price = round(max(0.0, float(average_buy_price)), 12)
        if gross_trade_total is None and average_buy_price is not None:
            gross_trade_total = round(average_buy_price * gross_quantity, 2)

        # Cash principal and cash fees are settlement-currency amounts.
        if investment_total is not None:
            investment_total = round(max(0.0, float(investment_total)), 2)
        if investment_total is None and gross_trade_total is not None:
            investment_total = round(gross_trade_total * trade_to_settlement, 2)
        if average_buy_price is None and investment_total is not None:
            native_principal = investment_total / trade_to_settlement
            average_buy_price = round(native_principal / gross_quantity, 2)
            gross_trade_total = round(average_buy_price * gross_quantity, 2)

        if principal_mode not in {"unit", "total", "independent"}:
            principal_mode = "unit"
        if average_buy_price is None and investment_total is None:
            raise ValueError("A buy price or investment total is required")

        clean_costs: dict[str, float] = {}
        for key in TRANSACTION_COST_TYPES:
            raw = (transaction_costs or {}).get(key)
            if raw in (None, ""):
                continue
            value = round(float(raw), 2)
            if value < 0:
                raise ValueError("Transaction costs cannot be negative")
            if value:
                clean_costs[key] = value
        detailed_cost_total = round(sum(clean_costs.values()), 2)
        if transaction_cost_total is not None:
            transaction_cost_total = round(float(transaction_cost_total), 2)
            if transaction_cost_total < 0:
                raise ValueError("Transaction cost total cannot be negative")
        if all_in_total is not None:
            all_in_total = round(float(all_in_total), 2)
            if all_in_total < 0:
                raise ValueError("All-in total cannot be negative")
            if investment_total is None:
                raise ValueError("An investment total is required to derive costs")
            inferred = round(all_in_total - investment_total, 2)
            if inferred < -0.000001:
                raise ValueError("All-in total cannot be below the investment total")
            inferred = max(0.0, inferred)
            if transaction_cost_total is not None and not math.isclose(transaction_cost_total, inferred, rel_tol=1e-7, abs_tol=0.01):
                raise ValueError("Transaction costs and all-in total do not match")
            transaction_cost_total = inferred
        if transaction_cost_total is None:
            transaction_cost_total = detailed_cost_total
        if transaction_cost_total + 0.000001 < detailed_cost_total:
            raise ValueError("Transaction cost total cannot be below the detailed costs")
        residual = round(max(0.0, transaction_cost_total - detailed_cost_total), 2)
        if residual:
            clean_costs["other"] = round(clean_costs.get("other", 0.0) + residual, 2)
        if all_in_total is None and investment_total is not None:
            all_in_total = round(investment_total + transaction_cost_total, 2)

        holding = await self.store.async_add_holding(
            user_id, asset, quantity, average_buy_price=average_buy_price,
            gross_trade_total=gross_trade_total, investment_total=investment_total,
            transaction_costs=clean_costs, transaction_cost_total=transaction_cost_total,
            all_in_total=all_in_total, transaction_note=transaction_note, transaction_date=transaction_date,
            fee_currency=settlement_currency, gross_quantity=gross_quantity,
            asset_fee_quantity=asset_quantities.fee, asset_fee_percent=asset_quantities.fee_percent,
            transaction_currency=trade_currency, settlement_currency=settlement_currency,
            portfolio_currency_at_transaction=base_currency, fx_rate=settlement_to_base,
            quote_fx_rate=(trade_to_settlement * settlement_to_base), trade_fx_rate=trade_to_settlement,
            fx_date=fx_date or transaction_date, fx_source=fx_source, trade_fx_source=trade_fx_source,
            shared_allocations=shared_allocations, shared_ownership=shared_ownership,
            holding_provider_id=holding_provider_id,
        )
        self._cache.clear_prefix(("portfolio", user_id))
        self._cache.clear_prefix(("scope_history", user_id))
        return holding


    async def async_sell(
        self, user_id: str, holding_id: str, quantity: float, *,
        sell_price: float | None = None, gross_sale_total: float | None = None,
        proceeds_total: float | None = None, transaction_costs: dict[str, Any] | None = None,
        transaction_cost_total: float | None = None, transaction_note: str | None = None,
        transaction_date: str | None = None, settlement_currency: str | None = None,
        fx_rate: float | None = None,
        trade_fx_rate: float | None = None,
    ) -> dict[str, Any]:
        """Append a SELL with native trade values and settlement-currency proceeds."""
        user = await self.store.async_user(user_id)
        holding = next((item for item in user.get("holdings", []) if item.get("id") == holding_id), None)
        if holding is None:
            raise ValueError("Holding not found")
        quantity = float(quantity)
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("Sell quantity must be greater than zero")
        tx_date = self._validated_transaction_date(transaction_date) or dt_util.now().date().isoformat()

        raw_records: list[dict[str, Any]] = []
        for tx in holding.get("transactions") or []:
            if tx.get("type", "buy") == "sell":
                raw_records.append({"id": tx.get("id"), "type": "sell", "sort_ts": transaction_timestamp(tx), "quantity": float(tx.get("quantity") or 0)})
            else:
                raw_records.append({"id": tx.get("id"), "type": "buy", "sort_ts": transaction_timestamp(tx), "quantity": personal_quantity(tx)})
        tmp_tx = {"id": "__new_sell__", "type": "sell", "date": tx_date, "created_at": int(time.time()), "quantity": quantity}
        raw_records.append({"id": "__new_sell__", "type": "sell", "sort_ts": transaction_timestamp(tmp_tx), "quantity": quantity})
        fifo_summary(raw_records)

        base = self._canonical_currency(user.get("base_currency") or "EUR")
        trade_currency = self._canonical_currency(holding.get("currency") or base)
        default_settlement = default_settlement_currency(trade_currency)
        settlement_currency = self._canonical_currency(settlement_currency or default_settlement)
        trade_to_settlement, trade_rate_date, trade_fx_source = await self._resolve_fx_leg(
            trade_currency, settlement_currency, tx_date, trade_fx_rate, label="Trade FX rate"
        )
        settlement_to_base, settlement_rate_date, fx_source = await self._resolve_fx_leg(
            settlement_currency, base, tx_date, fx_rate, label="FX rate"
        )
        fx_date = settlement_rate_date or trade_rate_date or tx_date

        unit = None if sell_price is None else round(max(0.0, float(sell_price)), 12)
        gross = None if gross_sale_total is None else round(max(0.0, float(gross_sale_total)), 2)
        if gross is None and unit is not None:
            gross = round(unit * quantity, 2)
        elif unit is None and gross is not None:
            unit = round(gross / quantity, 2)
        if gross is None:
            raise ValueError("A sell price or total sale value is required")
        gross_settlement = round(gross * trade_to_settlement, 2)

        clean_costs: dict[str, float] = {}
        for key in TRANSACTION_COST_TYPES:
            raw = (transaction_costs or {}).get(key)
            if raw in (None, ""):
                continue
            value = round(float(raw), 2)
            if value < 0:
                raise ValueError("Transaction costs cannot be negative")
            if value:
                clean_costs[key] = value
        detailed = round(sum(clean_costs.values()), 2)
        costs = None if transaction_cost_total is None else round(float(transaction_cost_total), 2)
        if costs is not None and costs < 0:
            raise ValueError("Transaction cost total cannot be negative")
        proceeds = None if proceeds_total is None else round(float(proceeds_total), 2)
        if proceeds is not None:
            if proceeds < 0 or proceeds > gross_settlement + 0.000001:
                raise ValueError("Net sale proceeds must be between zero and gross sale value")
            inferred = round(max(0.0, gross_settlement - proceeds), 2)
            if costs is not None and not math.isclose(costs, inferred, rel_tol=1e-7, abs_tol=0.01):
                raise ValueError("Sale costs and net proceeds do not match")
            costs = inferred
        if costs is None:
            costs = detailed
        if costs + 0.000001 < detailed:
            raise ValueError("Transaction cost total cannot be below the detailed costs")
        if costs > gross_settlement + 0.000001:
            raise ValueError("Transaction costs cannot exceed gross sale value")
        if proceeds is None:
            proceeds = round(max(0.0, gross_settlement - costs), 2)
        residual = round(max(0.0, costs - detailed), 2)
        if residual:
            clean_costs["other"] = round(clean_costs.get("other", 0.0) + residual, 2)

        updated = await self.store.async_add_sell_transaction(
            user_id, holding_id, quantity, sell_price=unit, gross_sale_total=gross,
            proceeds_total=proceeds, transaction_costs=clean_costs, transaction_cost_total=costs,
            transaction_note=transaction_note, transaction_date=tx_date, fee_currency=settlement_currency,
            transaction_currency=trade_currency, settlement_currency=settlement_currency,
            portfolio_currency_at_transaction=base, fx_rate=settlement_to_base, quote_fx_rate=(trade_to_settlement * settlement_to_base),
            trade_fx_rate=trade_to_settlement, fx_date=fx_date or tx_date, fx_source=fx_source, trade_fx_source=trade_fx_source,
        )
        if updated is None:
            raise ValueError("Holding not found")
        self._cache.clear_prefix(("portfolio", user_id)); self._cache.clear_prefix(("scope_history", user_id))
        return updated


    async def async_edit_transaction(
        self, user_id: str, holding_id: str, transaction_id: str, *,
        quantity: float | None = None, gross_quantity: float | None = None,
        net_quantity: float | None = None, asset_fee_quantity: float | None = None,
        asset_fee_percent: float | None = None, average_buy_price: float | None = None,
        gross_trade_total: float | None = None, investment_total: float | None = None,
        all_in_total: float | None = None, sell_price: float | None = None,
        gross_sale_total: float | None = None, proceeds_total: float | None = None,
        transaction_costs: dict[str, Any] | None = None, transaction_cost_total: float | None = None,
        transaction_note: str | None = None, transaction_date: str | None = None,
        settlement_currency: str | None = None, fx_rate: float | None = None,
        trade_fx_rate: float | None = None,
        shared_allocations: list[dict[str, Any]] | None = None,
        shared_ownership: dict[str, Any] | None = None,
        holding_provider_id: str | None = None,
    ) -> dict[str, Any]:
        """Edit one transaction, preserving native currency truth and rerunning FIFO."""
        user = await self.store.async_user(user_id)
        normalized_holding_provider_id = (
            None if holding_provider_id is None else str(holding_provider_id).strip()[:80]
        )
        if normalized_holding_provider_id:
            valid_provider_ids = {
                str(provider.get("id") or "")
                for provider in user.get("holding_providers", [])
                if isinstance(provider, dict)
            }
            if normalized_holding_provider_id not in valid_provider_ids:
                raise ValueError("Unknown holding provider")
        holding = next((item for item in user.get("holdings", []) if item.get("id") == holding_id), None)
        if holding is None:
            raise ValueError("Holding not found")
        original = next((tx for tx in holding.get("transactions") or [] if str(tx.get("id")) == str(transaction_id)), None)
        if original is None:
            raise ValueError("Transaction not found")
        tx_type = str(original.get("type") or "buy")
        if tx_type != "buy" and holding_provider_id is not None:
            raise ValueError("Holding provider can only be assigned to BUY transactions")
        tx_date = self._validated_transaction_date(transaction_date) or str(original.get("date") or dt_util.now().date().isoformat())
        base = self._canonical_currency(user.get("base_currency") or "EUR")
        trade_currency = self._canonical_currency(holding.get("currency") or original.get("transaction_currency") or base)
        default_settlement = default_settlement_currency(trade_currency)
        settlement_currency = self._canonical_currency(settlement_currency or original.get("settlement_currency") or original.get("fee_currency") or default_settlement)
        manual_trade_fx = trade_fx_rate is not None
        manual_settlement_fx = fx_rate is not None
        original_trade_currency = self._canonical_currency(original.get("transaction_currency") or holding.get("currency") or base)
        original_settlement_currency = self._canonical_currency(original.get("settlement_currency") or original.get("fee_currency") or default_settlement)
        same_fx_context = (
            tx_date == str(original.get("date") or "")
            and trade_currency == original_trade_currency
            and settlement_currency == original_settlement_currency
            and base == self._canonical_currency(original.get("portfolio_currency_at_transaction") or base)
        )

        fixed_trade = fixed_conversion_rate(trade_currency, settlement_currency)
        if fixed_trade is not None:
            if manual_trade_fx:
                supplied = float(trade_fx_rate)
                if not math.isfinite(supplied) or supplied <= 0:
                    raise ValueError("Trade FX rate must be greater than zero")
                if not math.isclose(supplied, fixed_trade, rel_tol=1e-10, abs_tol=1e-12):
                    raise ValueError(f"Trade FX rate is fixed at {fixed_trade:g} for {trade_currency} to {settlement_currency}")
            trade_to_settlement = fixed_trade
            trade_fx_source = "identity" if math.isclose(fixed_trade, 1.0) else "fixed"
            fx_date = tx_date
        elif manual_trade_fx:
            trade_to_settlement = float(trade_fx_rate)
            if not math.isfinite(trade_to_settlement) or trade_to_settlement <= 0:
                raise ValueError("Trade FX rate must be greater than zero")
            trade_fx_source = "manual"
            fx_date = tx_date
        elif same_fx_context and original.get("trade_fx_rate") is not None:
            trade_to_settlement = float(original["trade_fx_rate"])
            trade_fx_source = str(original.get("trade_fx_source") or "historical")
            fx_date = str(original.get("fx_date") or tx_date)
        else:
            trade_to_settlement, fx_date = await self._fx_rate_on_date(
                trade_currency, settlement_currency, tx_date
            )
            trade_fx_source = "Frankfurter"

        fixed_settlement = fixed_conversion_rate(settlement_currency, base)
        if fixed_settlement is not None:
            if manual_settlement_fx:
                supplied = float(fx_rate)
                if not math.isfinite(supplied) or supplied <= 0:
                    raise ValueError("FX rate must be greater than zero")
                if not math.isclose(supplied, fixed_settlement, rel_tol=1e-10, abs_tol=1e-12):
                    raise ValueError(f"FX rate is fixed at {fixed_settlement:g} for {settlement_currency} to {base}")
            settlement_to_base = fixed_settlement
            fx_source = "identity" if math.isclose(fixed_settlement, 1.0) else "fixed"
        elif manual_settlement_fx:
            settlement_to_base = float(fx_rate)
            if not math.isfinite(settlement_to_base) or settlement_to_base <= 0:
                raise ValueError("FX rate must be greater than zero")
            fx_source = "manual"
        elif same_fx_context and original.get("fx_rate") is not None:
            settlement_to_base = float(original["fx_rate"])
            fx_source = str(original.get("fx_source") or "historical")
        else:
            settlement_to_base, _ = await self._fx_rate_on_date(settlement_currency, base, tx_date)
            fx_source = "Frankfurter"

        clean_costs: dict[str, float] = {}
        for key in TRANSACTION_COST_TYPES:
            raw = (transaction_costs or {}).get(key)
            if raw in (None, ""):
                continue
            value = round(float(raw), 2)
            if not math.isfinite(value) or value < 0:
                raise ValueError("Transaction costs cannot be negative")
            if value:
                clean_costs[key] = value
        detailed = round(sum(clean_costs.values()), 2)
        costs = None if transaction_cost_total is None else round(float(transaction_cost_total), 2)
        if costs is not None and (not math.isfinite(costs) or costs < 0):
            raise ValueError("Transaction cost total cannot be negative")
        replacement = deepcopy(original)
        replacement.update({
            "date": tx_date, "note": (transaction_note or "").strip()[:500] or None,
            "transaction_currency": trade_currency, "settlement_currency": settlement_currency,
            "fee_currency": settlement_currency, "portfolio_currency_at_transaction": base,
            "fx_rate": settlement_to_base, "quote_fx_rate": trade_to_settlement * settlement_to_base,
            "trade_fx_rate": trade_to_settlement, "fx_date": fx_date or tx_date,
            "fx_source": fx_source, "trade_fx_source": trade_fx_source,
        })

        if tx_type == "sell":
            sell_quantity = float(quantity or 0)
            if not math.isfinite(sell_quantity) or sell_quantity <= 0:
                raise ValueError("Sell quantity must be greater than zero")
            unit = None if sell_price is None else round(max(0.0, float(sell_price)), 12)
            gross = None if gross_sale_total is None else round(max(0.0, float(gross_sale_total)), 2)
            if gross is None and unit is not None: gross = round(unit * sell_quantity, 2)
            elif unit is None and gross is not None: unit = round(gross / sell_quantity, 2)
            if gross is None: raise ValueError("A sell price or total sale value is required")
            gross_settlement = round(gross * trade_to_settlement, 2)
            proceeds = None if proceeds_total is None else round(float(proceeds_total), 2)
            if proceeds is not None:
                if not math.isfinite(proceeds) or proceeds < 0 or proceeds > gross_settlement + 0.000001:
                    raise ValueError("Net sale proceeds must be between zero and gross sale value")
                inferred = round(max(0.0, gross_settlement - proceeds), 2)
                if costs is not None and not math.isclose(costs, inferred, rel_tol=1e-7, abs_tol=0.01):
                    raise ValueError("Sale costs and net proceeds do not match")
                costs = inferred
            if costs is None: costs = detailed
            if costs + 0.000001 < detailed: raise ValueError("Transaction cost total cannot be below the detailed costs")
            if costs > gross_settlement + 0.000001: raise ValueError("Transaction costs cannot exceed gross sale value")
            if proceeds is None: proceeds = round(max(0.0, gross_settlement - costs), 2)
            residual = round(max(0.0, costs - detailed), 2)
            if residual: clean_costs["other"] = round(clean_costs.get("other", 0.0) + residual, 2)
            replacement.update({"quantity": sell_quantity, "sell_price": unit, "gross_sale_total": gross, "proceeds_total": proceeds, "costs": clean_costs, "cost_total": costs})
        else:
            if normalized_holding_provider_id is not None:
                replacement["holding_provider_id"] = normalized_holding_provider_id
            quantities = derive_asset_quantities(quantity=quantity, gross_quantity=gross_quantity, net_quantity=net_quantity, asset_fee_quantity=asset_fee_quantity, asset_fee_percent=asset_fee_percent)
            gross, net = quantities.gross, quantities.net
            trade_total = None if gross_trade_total is None else round(max(0.0, float(gross_trade_total)), 2)
            unit = None if average_buy_price is None else round(max(0.0, float(average_buy_price)), 12)
            if unit is None and trade_total is not None: unit = round(trade_total / gross, 2)
            elif trade_total is None and unit is not None: trade_total = round(unit * gross, 2)
            cash = None if investment_total is None else round(max(0.0, float(investment_total)), 2)
            if cash is None and trade_total is not None: cash = round(trade_total * trade_to_settlement, 2)
            if unit is None and cash is not None:
                unit = round((cash / trade_to_settlement) / gross, 2)
                trade_total = round(unit * gross, 2)
            if unit is None and cash is None: raise ValueError("A buy price or investment total is required")
            all_in = None if all_in_total is None else round(float(all_in_total), 2)
            if all_in is not None:
                if not math.isfinite(all_in) or all_in < 0: raise ValueError("All-in total cannot be negative")
                inferred = round(all_in - cash, 2)
                if inferred < -0.000001: raise ValueError("All-in total cannot be below the investment total")
                inferred = max(0.0, inferred)
                if costs is not None and not math.isclose(costs, inferred, rel_tol=1e-7, abs_tol=0.01): raise ValueError("Transaction costs and all-in total do not match")
                costs = inferred
            if costs is None: costs = detailed
            if costs + 0.000001 < detailed: raise ValueError("Transaction cost total cannot be below the detailed costs")
            residual = round(max(0.0, costs - detailed), 2)
            if residual: clean_costs["other"] = round(clean_costs.get("other", 0.0) + residual, 2)
            if all_in is None and cash is not None: all_in = round(cash + costs, 2)
            share_rows = normalize_shared_allocations(
                shared_allocations if shared_allocations is not None else original.get("shared_allocations"), net
            )
            share_meta = normalize_shared_ownership(
                shared_ownership if shared_ownership is not None else original.get("shared_ownership")
            )
            replacement.update({
                "quantity": net, "net_quantity": net, "gross_quantity": gross,
                "shared_allocations": share_rows,
                "shared_ownership": share_meta,
                "shared_quantity": round(sum(float(a["quantity"]) for a in share_rows), 12),
                "personal_quantity": round(max(0.0, net - sum(float(a["quantity"]) for a in share_rows)), 12),
                "asset_fee_quantity": quantities.fee, "asset_fee_percent": quantities.fee_percent,
                "buy_price": unit, "gross_trade_total": trade_total, "investment_total": cash,
                "costs": clean_costs, "cost_total": costs, "all_in_total": all_in,
            })

        updated = await self.store.async_replace_transaction(user_id, holding_id, transaction_id, replacement)
        if updated is None: raise ValueError("Transaction not found")
        self._cache.clear_prefix(("portfolio", user_id)); self._cache.clear_prefix(("scope_history", user_id))
        return updated

    async def _ledger_in_currency(
        self, holding: dict[str, Any], target_currency: str, *, current_price: float | None = None
    ):
        """Build FIFO using the FX rate frozen/historical on every transaction date."""
        records: list[dict[str, Any]] = []
        transactions = holding.get("transactions") or []
        if not transactions:
            return fifo_summary([], current_price=current_price)
        for tx in transactions:
            trade_currency = self._canonical_currency(tx.get("transaction_currency") or holding.get("currency") or target_currency)
            settlement_currency = self._canonical_currency(tx.get("settlement_currency") or tx.get("fee_currency") or trade_currency)
            trade_fx = await self._transaction_fx_rate(tx, trade_currency, target_currency)
            settlement_fx = await self._transaction_fx_rate(tx, settlement_currency, target_currency)
            costs = tx.get("costs") or {}
            explicit_costs_native = sum(max(0.0, float(costs.get(key) or 0)) for key in TRANSACTION_COST_TYPES)
            tx_type = str(tx.get("type") or "buy")
            owner_ratio_for_costs = personal_ratio(tx) if tx_type == "buy" else 1.0
            owner_explicit_costs_native = explicit_costs_native * owner_ratio_for_costs
            explicit_costs = owner_explicit_costs_native * settlement_fx
            if tx_type == "sell":
                qty = float(tx.get("quantity") or 0)
                native_unit = tx.get("sell_price")
                native_gross = tx.get("gross_sale_total")
                if native_gross is None and native_unit is not None:
                    native_gross = float(native_unit) * qty
                native_proceeds = tx.get("proceeds_total")
                if native_proceeds is None and native_gross is not None:
                    # Gross is trade currency, cash fees are settlement currency.
                    trade_to_settle = settlement_fx and (trade_fx / settlement_fx)
                    gross_settle = float(native_gross) * trade_to_settle if trade_to_settle else float(native_gross)
                    native_proceeds = max(0.0, gross_settle - explicit_costs_native)
                records.append({
                    **deepcopy(tx), "type": "sell", "sort_ts": transaction_timestamp(tx), "quantity": qty,
                    "native_unit_price": native_unit, "native_gross_value": native_gross,
                    "native_net_proceeds": native_proceeds,
                    "native_explicit_costs": owner_explicit_costs_native, "native_display_costs": owner_explicit_costs_native,
                    "unit_price": (float(native_unit) * trade_fx if native_unit is not None else None),
                    "gross_value": (float(native_gross) * trade_fx if native_gross is not None else None),
                    "net_proceeds": (float(native_proceeds) * settlement_fx if native_proceeds is not None else None),
                    "explicit_costs": explicit_costs, "display_costs": explicit_costs,
                })
                continue

            net = float(tx.get("net_quantity", tx.get("quantity", 0)) or 0)
            owner_net = personal_quantity(tx)
            owner_ratio = personal_ratio(tx)
            shared_net = shared_quantity(tx)
            gross = float(tx.get("gross_quantity", net) or 0)
            native_unit = tx.get("buy_price")
            native_principal = tx.get("investment_total")
            native_gross = tx.get("gross_trade_total")
            if native_principal is None and native_gross is not None:
                trade_to_settle = settlement_fx and (trade_fx / settlement_fx)
                native_principal = float(native_gross) * trade_to_settle if trade_to_settle else float(native_gross)
            # Embedded withheld-asset economics are derived in trade currency by
            # converting settlement cash back to the trade currency first.
            trade_to_settle = settlement_fx and (trade_fx / settlement_fx)
            principal_trade = (float(native_principal) / trade_to_settle if native_principal is not None and trade_to_settle else native_principal)
            settlement = derive_purchase_settlement(
                gross_quantity=gross, net_quantity=net, average_buy_price=native_unit,
                investment_total=principal_trade, gross_trade_total=native_gross,
            )
            records.append({
                **deepcopy(tx), "type": "buy", "sort_ts": transaction_timestamp(tx), "quantity": owner_net,
                "transaction_net_quantity": net, "personal_quantity": owner_net,
                "shared_quantity": shared_net, "personal_ratio": owner_ratio,
                "native_unit_price": native_unit,
                "native_cash_principal": (float(native_principal) * owner_ratio if native_principal is not None else None),
                "native_gross_value": (float(native_gross) * owner_ratio if native_gross is not None else None),
                "native_explicit_costs": owner_explicit_costs_native,
                "native_asset_fee_value": settlement.withheld_asset_value * trade_to_settle * owner_ratio,
                "native_embedded_asset_fee_cost": settlement.embedded_asset_fee_cost * trade_to_settle * owner_ratio,
                "native_display_costs": owner_explicit_costs_native + settlement.withheld_asset_value * trade_to_settle * owner_ratio,
                "unit_price": (float(native_unit) * trade_fx if native_unit is not None else None),
                "cash_principal": (float(native_principal) * settlement_fx * owner_ratio if native_principal is not None else None),
                "explicit_costs": explicit_costs,
                "asset_fee_value": settlement.withheld_asset_value * trade_fx * owner_ratio,
                "embedded_asset_fee_cost": settlement.embedded_asset_fee_cost * trade_fx * owner_ratio,
                "display_costs": explicit_costs + settlement.withheld_asset_value * trade_fx * owner_ratio,
            })
        return fifo_summary(records, current_price=current_price)


    async def async_update(self, user_id: str, holding_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        # In ledger mode quantity and historical prices are derived from immutable
        # BUY/SELL records. Reject legacy aggregate edits instead of silently
        # creating a portfolio state that cannot be reconciled to history.
        if changes.get("quantity") is not None or changes.get("average_buy_price") is not None:
            raise ValueError("Use Buy/Sell transactions to change quantity or cost basis")
        updated = await self.store.async_update_holding(user_id, holding_id, changes)
        if updated is None:
            raise ValueError("Holding not found")
        self._cache.clear_prefix(("portfolio", user_id))
        self._cache.clear_prefix(("scope_history", user_id))
        return updated

    async def async_remove(self, user_id: str, holding_id: str) -> bool:
        # v0.3+ treats BUY/SELL records as an audit ledger. A holding that has
        # transaction history must never be deleted, even by an older cached
        # frontend calling the legacy remove command. Fully sold assets remain
        # visible with quantity zero and their historical rows intact.
        user = await self.store.async_user(user_id)
        holding = next((item for item in user.get("holdings", []) if item.get("id") == holding_id), None)
        if holding is None:
            return False
        if holding.get("transactions"):
            raise ValueError("Transaction history cannot be deleted; use Buy/Sell records to preserve the ledger")
        removed = await self.store.async_remove_holding(user_id, holding_id)
        self._cache.clear_prefix(("portfolio", user_id))
        self._cache.clear_prefix(("scope_history", user_id))
        return removed

    @staticmethod
    def _validated_indication_preferences(raw: dict[str, Any] | None) -> dict[str, Any]:
        """Normalize persisted indication options using the same public constraints as the engine."""
        values = dict(DEFAULT_INDICATION_PREFERENCES)
        if isinstance(raw, dict):
            values.update({key: raw[key] for key in DEFAULT_INDICATION_PREFERENCES if key in raw})
        if values["scope"] not in {"discover", "portfolio", "search"}:
            raise ValueError("Unsupported indication candidate scope")
        if values["mode"] not in {"deterministic", "deterministic_ai", "full_ai"}:
            raise ValueError("Unsupported indication mode")
        if values["risk_tolerance"] not in {"very_low", "low", "medium", "high", "very_high"}:
            raise ValueError("Unsupported risk tolerance")
        if values["horizon"] not in {"very_short", "short", "medium", "long", "very_long"}:
            raise ValueError("Unsupported investment horizon")
        if values["strategy"] not in {"adaptive", "balanced", "momentum", "trend", "risk_adjusted", "pullback"}:
            raise ValueError("Unsupported indication strategy")
        if values["overlap_policy"] not in {"allow", "penalize", "exclude"}:
            raise ValueError("Unsupported portfolio overlap policy")
        if values["diversification"] not in {"low", "medium", "high"}:
            raise ValueError("Unsupported diversification preference")
        if values["portfolio_context"] not in {"use", "ignore"}:
            raise ValueError("Unsupported portfolio context mode")
        if values["existing_instruments"] not in {"allow", "exclude"}:
            raise ValueError("Unsupported existing-instrument policy")
        category = values.get("category")
        if category is None or category == "":
            values["category"] = None
        elif category not in {"crypto", "etf", "stock", "fund", "index", "commodity", "fx", "other"}:
            raise ValueError("Unsupported investment category")
        entity = str(values.get("ai_task_entity_id") or "").strip()
        if entity and not entity.startswith("ai_task."):
            raise ValueError("AI Task entity must use the ai_task domain")
        values["ai_task_entity_id"] = entity or None
        amount = values.get("amount")
        if amount is None or amount == "":
            values["amount"] = None
        else:
            amount = float(amount)
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("Investment amount must be zero or greater")
            values["amount"] = amount
        for key, label in (("overlap_threshold_pct", "Overlap threshold"), ("min_confidence_pct", "Minimum confidence"), ("min_cash_reserve_pct", "Minimum cash reserve")):
            value = float(values[key])
            if not math.isfinite(value) or value < 0 or value > 100:
                raise ValueError(f"{label} must be between 0 and 100")
            values[key] = value
        cap = values.get("max_candidate_pct")
        if cap is None or cap == "":
            values["max_candidate_pct"] = None
        else:
            cap = float(cap)
            if not math.isfinite(cap) or cap <= 0 or cap > 100:
                raise ValueError("Maximum candidate allocation must be greater than zero and at most 100")
            values["max_candidate_pct"] = cap
        values["whole_units_only"] = bool(values.get("whole_units_only", False))
        raw_whole_categories = values.get("whole_unit_categories") or []
        if isinstance(raw_whole_categories, str):
            raw_whole_categories = [raw_whole_categories]
        if not isinstance(raw_whole_categories, (list, tuple, set)):
            raise ValueError("Whole-unit categories must be a list")
        whole_categories: list[str] = []
        for raw_category in raw_whole_categories:
            whole_category = str(raw_category or "").strip().lower()
            if whole_category not in INDICATION_WHOLE_UNIT_CATEGORIES:
                raise ValueError("Unsupported whole-unit investment category")
            if whole_category not in whole_categories:
                whole_categories.append(whole_category)
        if values["whole_units_only"]:
            whole_categories = list(INDICATION_WHOLE_UNIT_CATEGORIES)
        values["whole_unit_categories"] = whole_categories
        costs = validate_execution_costs(values.get("execution_costs"))
        if costs["status"] == "invalid":
            raise ValueError("Invalid execution cost profile: " + ", ".join(costs["reasons"]))
        values["execution_costs"] = (
            {key: costs[key] for key in ("confirmed", "fixed_fee", "commission_pct", "spread_bps", "fx_bps")}
            if values.get("execution_costs") is not None else None
        )
        cash = values.get("existing_cash", 0.0)
        if isinstance(cash, bool) or not isinstance(cash, (int, float)) or not math.isfinite(cash) or not 0 <= cash <= 1e15:
            raise ValueError("Existing cash must be a finite nonnegative amount")
        values["existing_cash"] = float(cash)
        maximum_loss = values.get("max_drawdown_pct")
        if maximum_loss is not None and (isinstance(maximum_loss, bool) or not isinstance(maximum_loss, (int, float)) or not math.isfinite(maximum_loss) or not 0 < maximum_loss <= 100):
            raise ValueError("Maximum drawdown must be greater than zero and at most 100")
        values["max_drawdown_pct"] = maximum_loss
        weeks = values.get("analysis_horizon_weeks")
        if weeks is not None and (isinstance(weeks, bool) or not isinstance(weeks, int) or not 1 <= weeks <= 5200):
            raise ValueError("Analysis horizon must be an integer from 1 to 5200 weeks")
        values["analysis_horizon_weeks"] = weeks
        return values

    async def async_set_preferences(
        self,
        user_id: str,
        *,
        base_currency: str | None = None,
        language: str | None = None,
        privacy_controls_enabled: bool | None = None,
        incognito: bool | None = None,
        remote_privacy: bool | None = None,
        incognito_reveal_seconds: int | None = None,
        developer_indicator_unlocked: bool | None = None,
        indication_preferences: dict[str, Any] | None = None,
        exposed_entities: list[str] | None = None,
        holding_providers: list[dict[str, str]] | None = None,
        indication_disclaimer_version: int | None = None,
        indication_disclaimer_region: str | None = None,
        indication_disclaimer_language: str | None = None,
    ) -> dict[str, Any]:
        """Update private per-user display, indication, automation and legal preferences."""
        if base_currency is None and language is None and privacy_controls_enabled is None and incognito is None and remote_privacy is None and incognito_reveal_seconds is None and developer_indicator_unlocked is None and indication_preferences is None and exposed_entities is None and holding_providers is None and indication_disclaimer_version is None and indication_disclaimer_region is None and indication_disclaimer_language is None:
            raise ValueError("At least one preference is required")
        if base_currency is not None:
            if len(base_currency) != 3 or not base_currency.isalpha():
                raise ValueError("Currency must be a 3-letter code")
            base_currency = base_currency.upper()
        if language is not None:
            language = language.lower()
            if language != DEFAULT_UI_LANGUAGE and language not in SUPPORTED_UI_LANGUAGES:
                raise ValueError("Unsupported investment UI language")
        normalized_reveal_seconds = None
        if incognito_reveal_seconds is not None:
            try:
                normalized_reveal_seconds = int(incognito_reveal_seconds)
            except (TypeError, ValueError) as err:
                raise ValueError("Incognito reveal duration must be a whole number of seconds") from err
            if normalized_reveal_seconds < 0 or normalized_reveal_seconds > MAX_INCOGNITO_REVEAL_SECONDS:
                raise ValueError(f"Incognito reveal duration must be between 0 and {MAX_INCOGNITO_REVEAL_SECONDS} seconds")
        normalized_indication = None if indication_preferences is None else self._validated_indication_preferences(indication_preferences)
        normalized_disclaimer = None
        normalized_disclaimer_region = None
        normalized_disclaimer_language = None
        if indication_disclaimer_version is not None:
            try:
                normalized_disclaimer = int(indication_disclaimer_version)
            except (TypeError, ValueError) as err:
                raise ValueError("Invalid indication disclaimer version") from err
            if normalized_disclaimer != INDICATION_DISCLAIMER_VERSION:
                raise ValueError("The current investment indication legal terms must be acknowledged")
            normalized_disclaimer_region = str(indication_disclaimer_region or "").strip().lower()
            if normalized_disclaimer_region not in INDICATION_LEGAL_REGIONS:
                raise ValueError("A supported legal region must be selected before accepting the investment indication terms")
            normalized_disclaimer_language = str(indication_disclaimer_language or language or DEFAULT_UI_LANGUAGE).strip().lower()
            if normalized_disclaimer_language != DEFAULT_UI_LANGUAGE and normalized_disclaimer_language not in SUPPORTED_UI_LANGUAGES:
                raise ValueError("Unsupported legal-terms language")
        elif indication_disclaimer_region is not None or indication_disclaimer_language is not None:
            raise ValueError("Legal region/language can only be stored together with acceptance of the current terms")
        normalized_exposed = None
        previous_exposed: list[str] | None = None
        if exposed_entities is not None:
            if not isinstance(exposed_entities, list):
                raise ValueError("Exposed entities must be a list")
            requested = {str(metric) for metric in exposed_entities}
            unknown = requested - set(EXPOSABLE_ENTITY_METRICS)
            if unknown:
                raise ValueError(f"Unsupported automation entity metric: {sorted(unknown)[0]}")
            normalized_exposed = [metric for metric in EXPOSABLE_ENTITY_METRICS if metric in requested]
            previous_exposed = list((await self.store.async_user(user_id)).get("exposed_entities") or [])
        normalized_holding_providers = None
        if holding_providers is not None:
            if not isinstance(holding_providers, list):
                raise ValueError("Holding providers must be a list")
            if len(holding_providers) > 100:
                raise ValueError("A maximum of 100 holding providers is supported")
            normalized_holding_providers = []
            seen_ids: set[str] = set()
            seen_names: set[str] = set()
            for provider in holding_providers:
                if not isinstance(provider, dict):
                    raise ValueError("Each holding provider must contain an id and name")
                provider_id = str(provider.get("id") or "").strip()
                provider_name = str(provider.get("name") or "").strip()
                if not provider_id or len(provider_id) > 80:
                    raise ValueError("Holding provider id must be between 1 and 80 characters")
                if not provider_name or len(provider_name) > 80:
                    raise ValueError("Holding provider name must be between 1 and 80 characters")
                folded_name = provider_name.casefold()
                if provider_id in seen_ids:
                    raise ValueError("Holding provider ids must be unique")
                if folded_name in seen_names:
                    raise ValueError("Holding provider names must be unique")
                seen_ids.add(provider_id)
                seen_names.add(folded_name)
                normalized_holding_providers.append({"id": provider_id, "name": provider_name})
        user = await self.store.async_set_preferences(
            user_id,
            base_currency=base_currency,
            language=language,
            privacy_controls_enabled=privacy_controls_enabled,
            incognito=incognito,
            remote_privacy=remote_privacy,
            incognito_reveal_seconds=normalized_reveal_seconds,
            developer_indicator_unlocked=developer_indicator_unlocked,
            indication_preferences=normalized_indication,
            exposed_entities=normalized_exposed,
            holding_providers=normalized_holding_providers,
            indication_disclaimer_version=normalized_disclaimer,
            indication_disclaimer_region=normalized_disclaimer_region,
            indication_disclaimer_language=normalized_disclaimer_language,
        )
        self._cache.clear_prefix(("portfolio", user_id))
        self._cache.clear_prefix(("scope_history", user_id))
        if normalized_exposed is not None and previous_exposed != normalized_exposed:
            async_dispatcher_send(self.hass, SIGNAL_ENTITY_EXPOSURE_CHANGED, user_id, tuple(normalized_exposed))
        return user

    async def async_entity_exposure_snapshot(self) -> dict[str, list[str]]:
        """Return current opt-in automation entity selections."""
        return await self.store.async_entity_exposure_snapshot()

    async def async_portfolio_bootstrap(
        self, user_id: str, *, use_cache: bool = True
    ) -> dict[str, Any]:
        """Return a network-free portfolio shell for immediate first paint.

        The stored transaction ledger is authoritative for holdings, quantities and
        provider locations. Market price/value/P&L fields deliberately stay unknown
        until the normal portfolio refresh completes in the background.
        Ownership-only analysis bypasses the display cache so failed market
        enrichment or an older quantity cannot determine instrument membership.
        """
        key = ("portfolio", user_id)
        cached = self._cache.get(key, DEFAULT_QUOTE_CACHE_SECONDS) if use_cache else None
        if cached is not None:
            cached["bootstrap_local"] = False
            return cached

        user = await self.store.async_user(user_id)
        base = str(user.get("base_currency") or "EUR")
        provider_names = {
            str(provider.get("id") or ""): str(provider.get("name") or "")
            for provider in (user.get("holding_providers") or [])
            if isinstance(provider, dict)
        }
        holdings_out: list[dict[str, Any]] = []
        category_counts: dict[str, int] = defaultdict(int)

        for holding in user.get("holdings") or []:
            item = deepcopy(holding)
            records: list[dict[str, Any]] = []
            transactions = list(holding.get("transactions") or [])
            for tx in transactions:
                tx_type = str(tx.get("type") or "buy")
                record = deepcopy(tx)
                record["sort_ts"] = transaction_timestamp(tx)
                record["explicit_costs"] = 0.0
                if tx_type == "sell":
                    record["quantity"] = max(0.0, float(tx.get("quantity") or 0))
                    record["net_proceeds"] = None
                    record["native_unit_price"] = tx.get("sell_price")
                    record["native_net_proceeds"] = tx.get("proceeds_total")
                else:
                    record["quantity"] = personal_quantity(tx)
                    record["cash_principal"] = None
                    record["native_unit_price"] = tx.get("buy_price")
                    record["native_cash_principal"] = tx.get("investment_total")
                record["native_display_costs"] = tx.get("cost_total")
                records.append(record)

            try:
                ledger = fifo_summary(records, current_price=None)
                quantity = float(ledger.quantity)
                ledger_rows = ledger.rows
                provider_balances = holding_provider_balances(
                    ledger.rows, provider_names
                )
            except Exception as err:
                _LOGGER.debug(
                    "Could not build local bootstrap ledger for %s: %s",
                    holding.get("id"),
                    err,
                )
                quantity = max(0.0, float(holding.get("quantity") or 0))
                ledger_rows = []
                provider_balances = []

            shared = float(holding.get("shared_quantity") or 0)
            item.update(
                {
                    "status": "bootstrap",
                    "base_currency": base,
                    "quote_currency": holding.get("currency") or base,
                    "quantity": quantity,
                    "net_quantity": quantity,
                    "personal_quantity": quantity,
                    "shared_quantity": shared,
                    "custody_quantity": float(
                        holding.get("custody_quantity") or quantity + shared
                    ),
                    "price": None,
                    "value": None,
                    "previous_value": None,
                    "today_change": None,
                    "today_pct": None,
                    "unit_pnl": None,
                    "unit_pnl_pct": None,
                    "unit_all_in_cost": None,
                    "cost_basis": None,
                    "cost_basis_complete": False,
                    "asset_principal": None,
                    "other_cost_total": None,
                    "all_in_cost": None,
                    "lifetime_buy_cash": None,
                    "total_sell_proceeds": None,
                    "realized_pnl": None,
                    "unrealized_pnl": None,
                    "unrealized_pnl_pct": None,
                    "pnl": None,
                    "pnl_pct": None,
                    "transaction_count": len(transactions),
                    "ledger_rows": ledger_rows,
                    "holding_provider_balances": provider_balances,
                    "source": None,
                    "delayed": None,
                }
            )
            holdings_out.append(item)
            category_counts[str(item.get("category") or "other")] += 1

        categories = [
            {
                "category": category,
                "value": None,
                "today_change": None,
                "today_pct": None,
                "manual_expense": (
                    float((user.get("category_expenses") or {}).get(category))
                    if (user.get("category_expenses") or {}).get(category) is not None
                    else None
                ),
                "calculated_cost_basis": None,
                "cost_basis": None,
                "cost_basis_source": None,
                "transaction_cost_breakdown": {},
                "transaction_cost_total": None,
                "asset_fee_value": None,
                "embedded_asset_fee_cost": None,
                "settlement_deduction": None,
                "gross_trade_value": None,
                "asset_principal": None,
                "other_cost_total": None,
                "all_in_cost": None,
                "lifetime_buy_cash": None,
                "total_sell_proceeds": None,
                "realized_pnl": None,
                "unrealized_pnl": None,
                "pnl": None,
                "pnl_pct": None,
                "count": count,
            }
            for category, count in sorted(category_counts.items())
        ]

        return {
            "base_currency": base,
            "language": str(user.get("language") or DEFAULT_UI_LANGUAGE),
            "privacy_controls_enabled": bool(user.get("privacy_controls_enabled", False)),
            "incognito": bool(user.get("incognito", False)),
            "remote_privacy": bool(user.get("remote_privacy", False)),
            "incognito_reveal_seconds": int(
                user.get(
                    "incognito_reveal_seconds",
                    DEFAULT_INCOGNITO_REVEAL_SECONDS,
                )
            ),
            "developer_indicator_unlocked": bool(
                user.get("developer_indicator_unlocked", False)
            ),
            "indication_disclaimer_version": int(
                user.get("indication_disclaimer_version") or 0
            ),
            "indication_disclaimer_accepted_at": user.get(
                "indication_disclaimer_accepted_at"
            ),
            "indication_disclaimer_region": user.get(
                "indication_disclaimer_region"
            ),
            "indication_disclaimer_language": user.get(
                "indication_disclaimer_language"
            ),
            "required_indication_disclaimer_version": INDICATION_DISCLAIMER_VERSION,
            "supported_indication_legal_regions": list(INDICATION_LEGAL_REGIONS),
            "indication_preferences": deepcopy(
                user.get("indication_preferences")
                or DEFAULT_INDICATION_PREFERENCES
            ),
            "exposed_entities": list(user.get("exposed_entities") or []),
            "holding_providers": deepcopy(user.get("holding_providers") or []),
            "total": None,
            "today_change": None,
            "today_pct": None,
            "cost_basis": None,
            "transaction_cost_breakdown": {},
            "transaction_cost_total": None,
            "asset_fee_value": None,
            "embedded_asset_fee_cost": None,
            "settlement_deduction": None,
            "gross_trade_value": None,
            "asset_principal": None,
            "other_cost_total": None,
            "all_in_cost": None,
            "lifetime_buy_cash": None,
            "total_sell_proceeds": None,
            "realized_pnl": None,
            "unrealized_pnl": None,
            "pnl": None,
            "pnl_pct": None,
            "categories": categories,
            "holdings": holdings_out,
            "updated_at": int(time.time()),
            "market_refreshed": False,
            "bootstrap_local": True,
        }

    async def async_set_base_currency(self, user_id: str, currency: str) -> dict[str, Any]:
        """Backward-compatible currency preference helper."""
        return await self.async_set_preferences(user_id, base_currency=currency)

    async def async_set_category_expense(
        self, user_id: str, category: str, amount: float | None
    ) -> dict[str, Any]:
        user = await self.store.async_set_category_expense(user_id, category, amount)
        self._cache.clear_prefix(("portfolio", user_id))
        return user

    async def async_asset_quote(self, user_id: str, asset: dict[str, Any]) -> dict[str, Any]:
        """Return the latest verified quote for one search result/holding asset."""
        provider_id = str(asset.get("provider_id") or "").strip()
        provider_name = str(asset.get("provider") or "").strip()
        if provider_name not in self.providers or not provider_id:
            raise ValueError("Unsupported or incomplete asset")
        requested_currency = str(asset.get("currency") or "").strip()
        quote = await self._quote(asset)
        if requested_currency and not quote_currency_matches(quote.currency, requested_currency):
            raise ValueError(f"Quote currency {quote.currency} does not match selected asset currency {requested_currency}")
        return quote.as_dict()

    async def _quote(self, holding: dict[str, Any], *, force: bool = False) -> Quote:
        key = ("quote", holding["provider"], holding["provider_id"])
        if not force:
            cached = self._cache.get(key, DEFAULT_QUOTE_CACHE_SECONDS)
            if cached is not None:
                return Quote(**cached)
        provider_name = str(holding.get("provider") or "")
        provider = self.providers.get(provider_name)
        if provider is None:
            if provider_name not in {"twelve_data", "alpha_vantage"}:
                raise ProviderError(f"Unsupported provider {provider_name}")
            return await self._fallback_paid_quote(holding, ProviderError(f"{provider_name} is not configured"))
        try:
            async with self._network_sem:
                quote = await provider.async_quote(holding["provider_id"])
        except Exception as err:
            if provider_name == "yahoo":
                try:
                    async with self._network_sem:
                        quote = await self.stooq.async_quote(holding["provider_id"])
                except Exception:
                    raise ProviderError(str(err)) from err
            elif provider_name in {"twelve_data", "alpha_vantage"}:
                quote = await self._fallback_paid_quote(holding, err)
            else:
                raise
        self._cache.set(key, quote.as_dict())
        return quote

    async def _fallback_paid_quote(self, holding: dict[str, Any], first_err: Exception) -> Quote:
        """Keep API-key holdings readable if a paid feed/key becomes unavailable."""
        symbol = str(holding.get("symbol") or "").strip()
        if not symbol:
            raise ProviderError(str(first_err)) from first_err
        yahoo_symbol = symbol.replace("/", "-") if str(holding.get("category") or "") == "crypto" else symbol
        expected_currency = str(holding.get("currency") or "").strip()
        try:
            async with self._network_sem:
                quote = await self.yahoo.async_quote(yahoo_symbol)
            if expected_currency and not quote_currency_matches(
                quote.currency, expected_currency
            ):
                raise ProviderError(
                    f"Fallback quote currency {quote.currency} does not match "
                    f"holding currency {expected_currency}"
                )
            return quote
        except Exception:
            try:
                async with self._network_sem:
                    quote = await self.stooq.async_quote(symbol)
                if expected_currency and not quote_currency_matches(
                    quote.currency, expected_currency
                ):
                    raise ProviderError(
                        f"Fallback quote currency {quote.currency} does not match "
                        f"holding currency {expected_currency}"
                    )
                return quote
            except Exception:
                raise ProviderError(str(first_err)) from first_err

    async def _fx_rate(self, from_currency: str, to_currency: str, *, force: bool = False) -> float:
        from_currency, from_scale = self._normalize_currency(from_currency)
        to_currency, to_scale = self._normalize_currency(to_currency)
        if from_currency == to_currency:
            return from_scale / to_scale
        key = ("fx", from_currency, to_currency)
        if not force:
            cached = self._cache.get(key, 300)
            if cached is not None:
                return float(cached) * from_scale / to_scale
        # Only a single current conversion rate is needed here. Frankfurter's
        # async_quote() also downloads a 7-day history for previous-close data,
        # which made portfolio startup perform unnecessary extra requests.
        async with self._network_sem:
            if not force:
                cached = self._cache.get(key, 300)
                if cached is not None:
                    return float(cached) * from_scale / to_scale
            rate, _rate_date = await self.frankfurter.async_rate(
                from_currency, to_currency
            )
            self._cache.set(key, rate)
        return float(rate) * from_scale / to_scale

    async def _validated_indication_fx_rate(self, currency: str, base: str) -> tuple[float, dict[str, Any]]:
        """Keep the actual current FX observation date through caching."""
        norm_currency, scale = self._normalize_currency(currency)
        norm_base, base_scale = self._normalize_currency(base)
        if norm_currency == norm_base:
            return scale / base_scale, {
                "eligible": True, "reasons": [], "source": "same_currency_unit_conversion",
            }
        key = ("indication_fx_observed_date_v1", norm_currency, norm_base)
        cached = self._cache.get(key, 300)
        if cached is None:
            async with self._network_sem:
                cached = self._cache.get(key, 300)
                if cached is None:
                    rate, source_date = await self.frankfurter.async_rate(norm_currency, norm_base)
                    cached = {"rate": rate, "source_date": source_date}
                    self._cache.set(key, cached)
        rate = cached.get("rate")
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not math.isfinite(rate) or rate <= 0:
            raise ProviderError("current_fx_rate_invalid")
        try:
            observed_date = date.fromisoformat(cached["source_date"])
            source_ts = datetime.combine(observed_date, datetime.min.time(), UTC).timestamp()
        except (KeyError, TypeError, ValueError) as err:
            raise ProviderError("current_fx_observation_date_missing") from err
        evidence = assess_quote_freshness(source_ts, analysis_time=time.time(), category="fx")
        evidence.update(source="frankfurter", source_date=cached["source_date"], timestamp_precision="date")
        if not evidence["eligible"]:
            raise ProviderError("current_fx_" + ",".join(evidence["reasons"]))
        return rate * scale / base_scale, evidence

    @staticmethod
    def _canonical_currency(currency: str | None) -> str:
        return canonical_currency(currency, "USD")

    @staticmethod
    def _normalize_currency(currency: str | None) -> tuple[str, float]:
        return normalize_currency(currency, "USD")

    async def _transaction_costs_in_currency(
        self, holding: dict[str, Any], target_currency: str
    ) -> tuple[dict[str, float], float]:
        """Convert each fee using that transaction's frozen/historical settlement FX."""
        breakdown = {key: 0.0 for key in TRANSACTION_COST_TYPES}
        for tx in holding.get("transactions") or []:
            currency = self._canonical_currency(tx.get("settlement_currency") or tx.get("fee_currency") or holding.get("currency") or target_currency)
            fx = await self._transaction_fx_rate(tx, currency, target_currency)
            costs = tx.get("costs") or {}
            ratio = personal_ratio(tx) if tx.get("type", "buy") != "sell" else 1.0
            for key in TRANSACTION_COST_TYPES:
                raw = costs.get(key)
                if raw in (None, ""): continue
                value = float(raw)
                if math.isfinite(value) and value > 0: breakdown[key] += value * fx * ratio
        return breakdown, sum(breakdown.values())

    async def _transaction_principal_in_currency(
        self, holding: dict[str, Any], target_currency: str
    ) -> tuple[float | None, bool]:
        transactions = holding.get("transactions") or []
        if not transactions:
            avg = holding.get("average_buy_price")
            if avg is None: return None, False
            source = self._canonical_currency(holding.get("currency") or target_currency)
            fx = await self._fx_rate(source, target_currency)
            return float(avg) * float(holding.get("quantity") or 0) * fx, True
        total = 0.0; complete = True
        for tx in transactions:
            if tx.get("type", "buy") == "sell": continue
            raw_total = tx.get("investment_total")
            settlement_currency = self._canonical_currency(tx.get("settlement_currency") or tx.get("fee_currency") or holding.get("currency") or target_currency)
            if raw_total is None:
                price = tx.get("buy_price"); gross = tx.get("gross_quantity", tx.get("quantity"))
                if price is None or gross is None: complete = False; continue
                trade_currency = self._canonical_currency(tx.get("transaction_currency") or holding.get("currency") or target_currency)
                fx = await self._transaction_fx_rate(tx, trade_currency, target_currency)
                total += float(price) * float(gross) * fx * personal_ratio(tx)
            else:
                fx = await self._transaction_fx_rate(tx, settlement_currency, target_currency)
                total += float(raw_total) * fx * personal_ratio(tx)
        return (total if complete else None), complete

    async def _settlement_summary(
        self, holding: dict[str, Any], target_currency: str
    ) -> dict[str, float]:
        summary = {"gross_quantity":0.0,"asset_fee_quantity":0.0,"asset_fee_value":0.0,"gross_trade_value":0.0,"net_asset_value":0.0,"settlement_deduction":0.0,"embedded_asset_fee_cost":0.0,"asset_principal":0.0}
        transactions = holding.get("transactions") or []
        if not transactions:
            summary["gross_quantity"] = float(holding.get("quantity") or 0)
            avg=holding.get("average_buy_price")
            if avg is not None:
                fx=await self._fx_rate(str(holding.get("currency") or target_currency),target_currency)
                value=float(avg)*summary["gross_quantity"]*fx
                summary.update({"gross_trade_value":value,"net_asset_value":value,"asset_principal":value})
            return summary
        for tx in transactions:
            if tx.get("type", "buy") == "sell": continue
            net=float(tx.get("net_quantity",tx.get("quantity",0)) or 0); gross=float(tx.get("gross_quantity",net) or 0)
            ratio=personal_ratio(tx); owner_net=personal_quantity(tx)
            fee=float(tx.get("asset_fee_quantity",max(0.0,gross-net)) or 0); price=tx.get("buy_price")
            cash=tx.get("investment_total"); gross_trade=tx.get("gross_trade_total")
            trade_currency=self._canonical_currency(tx.get("transaction_currency") or holding.get("currency") or target_currency)
            settle_currency=self._canonical_currency(tx.get("settlement_currency") or tx.get("fee_currency") or trade_currency)
            trade_fx=await self._transaction_fx_rate(tx,trade_currency,target_currency)
            settle_fx=await self._transaction_fx_rate(tx,settle_currency,target_currency)
            trade_to_settle = trade_fx / settle_fx if settle_fx else 1.0
            cash_trade=(float(cash)/trade_to_settle if cash is not None and trade_to_settle else cash)
            settlement=derive_purchase_settlement(gross_quantity=gross,net_quantity=net,average_buy_price=price,investment_total=cash_trade,gross_trade_total=gross_trade)
            summary["gross_quantity"]+=gross*ratio; summary["asset_fee_quantity"]+=fee*ratio
            summary["asset_fee_value"] += settlement.withheld_asset_value*trade_fx*ratio
            if settlement.gross_trade_value is not None: summary["gross_trade_value"] += settlement.gross_trade_value*trade_fx*ratio
            if settlement.net_asset_value is not None: summary["net_asset_value"] += settlement.net_asset_value*trade_fx*ratio
            summary["settlement_deduction"] += settlement.settlement_deduction*trade_fx*ratio
            summary["embedded_asset_fee_cost"] += settlement.embedded_asset_fee_cost*trade_fx*ratio
            if settlement.asset_principal is not None: summary["asset_principal"] += settlement.asset_principal*trade_fx*ratio
        return summary

    async def _shared_participant_statistics(
        self,
        holding: dict[str, Any],
        target_currency: str,
        *,
        current_price: float | None,
        previous_price: float | None,
    ) -> list[dict[str, Any]]:
        """Return compact per-participant economics without affecting owner totals.

        Shared ownership is BUY-local.  Until explicit shared-person SELL records
        exist, participant rows are intentionally buy-only: the portfolio owner's
        SELL ledger must never consume another participant's units.
        """
        buckets: dict[str, dict[str, Any]] = {}
        for tx in holding.get("transactions") or []:
            if str(tx.get("type") or "buy") == "sell":
                continue
            net = max(0.0, float(tx.get("net_quantity", tx.get("quantity", 0)) or 0))
            if net <= 1e-12:
                continue
            allocations = tx.get("shared_allocations") or []
            if not allocations:
                continue

            trade_currency = self._canonical_currency(
                tx.get("transaction_currency") or holding.get("currency") or target_currency
            )
            settlement_currency = self._canonical_currency(
                tx.get("settlement_currency") or tx.get("fee_currency") or trade_currency
            )
            trade_fx = await self._transaction_fx_rate(tx, trade_currency, target_currency)
            settlement_fx = await self._transaction_fx_rate(tx, settlement_currency, target_currency)
            costs = tx.get("costs") or {}
            explicit_costs_native = sum(
                max(0.0, float(costs.get(key) or 0)) for key in TRANSACTION_COST_TYPES
            )
            gross = max(0.0, float(tx.get("gross_quantity", net) or 0))
            native_unit = tx.get("buy_price")
            native_principal = tx.get("investment_total")
            native_gross = tx.get("gross_trade_total")
            trade_to_settle = settlement_fx and (trade_fx / settlement_fx)
            if native_principal is None and native_gross is not None:
                native_principal = (
                    float(native_gross) * trade_to_settle if trade_to_settle else float(native_gross)
                )
            principal_trade = (
                float(native_principal) / trade_to_settle
                if native_principal is not None and trade_to_settle
                else native_principal
            )
            settlement = derive_purchase_settlement(
                gross_quantity=gross,
                net_quantity=net,
                average_buy_price=native_unit,
                investment_total=principal_trade,
                gross_trade_total=native_gross,
            )

            for allocation in allocations:
                try:
                    name = str(allocation.get("participant") or "").strip()
                    quantity = max(0.0, float(allocation.get("quantity") or 0))
                except (TypeError, ValueError, AttributeError):
                    continue
                if not name or quantity <= 1e-12:
                    continue
                ratio = min(1.0, quantity / net)
                key = name.casefold()
                bucket = buckets.setdefault(
                    key,
                    {
                        "participant": name,
                        "records": [],
                        "transaction_cost_total": 0.0,
                        "asset_fee_value": 0.0,
                    },
                )
                principal = (
                    float(native_principal) * settlement_fx * ratio
                    if native_principal is not None
                    else None
                )
                explicit_costs = explicit_costs_native * settlement_fx * ratio
                asset_fee_value = settlement.withheld_asset_value * trade_fx * ratio
                bucket["transaction_cost_total"] += explicit_costs
                bucket["asset_fee_value"] += asset_fee_value
                bucket["records"].append(
                    {
                        **deepcopy(tx),
                        "id": f"{tx.get('id') or ''}:shared:{key}",
                        "type": "buy",
                        "sort_ts": transaction_timestamp(tx),
                        "quantity": quantity,
                        "cash_principal": principal,
                        "explicit_costs": explicit_costs,
                    }
                )

        rows: list[dict[str, Any]] = []
        for bucket in buckets.values():
            ledger = fifo_summary(bucket["records"], current_price=current_price)
            quantity = float(ledger.quantity)
            value = current_price * quantity if current_price is not None else None
            previous_value = previous_price * quantity if previous_price is not None else None
            today_change = (value - previous_value) if value is not None and previous_value is not None else None
            today_pct = (
                (current_price / previous_price - 1.0) * 100.0
                if current_price is not None and previous_price not in (None, 0)
                else None
            )
            cost_basis = ledger.remaining_cost_basis
            unrealized = value - cost_basis if value is not None and cost_basis is not None else None
            realized = 0.0
            total_pnl = unrealized
            pnl_pct = (
                total_pnl / ledger.total_buy_cash * 100.0
                if total_pnl is not None and ledger.total_buy_cash > 0
                else None
            )
            rows.append(
                {
                    "participant": bucket["participant"],
                    "quantity": round(quantity, 12),
                    "value": value,
                    "previous_value": previous_value,
                    "today_change": today_change,
                    "today_pct": today_pct,
                    "cost_basis": cost_basis,
                    "cost_basis_complete": ledger.cost_basis_complete,
                    "transaction_cost_total": bucket["transaction_cost_total"],
                    "asset_fee_value": bucket["asset_fee_value"],
                    "other_cost_total": bucket["transaction_cost_total"] + bucket["asset_fee_value"],
                    "realized_pnl": realized,
                    "unrealized_pnl": unrealized,
                    "pnl": total_pnl,
                    "pnl_pct": pnl_pct,
                    "lifetime_buy_cash": ledger.total_buy_cash,
                    "shared_sell_tracking": False,
                }
            )
        rows.sort(key=lambda row: str(row.get("participant") or "").casefold())
        return rows


    async def async_portfolio(
        self, user_id: str, *, force: bool = False, refresh_market: bool = False
    ) -> dict[str, Any]:
        # An explicit market refresh must never be satisfied by the assembled
        # portfolio cache, even if a caller forgets to also set force=True.
        if refresh_market:
            force = True
        key = ("portfolio", user_id)
        if not force:
            cached = self._cache.get(key, DEFAULT_QUOTE_CACHE_SECONDS)
            if cached is not None:
                return cached
        user = await self.store.async_user(user_id)
        base = user.get("base_currency", "EUR")
        holdings = user.get("holdings", [])
        category_expenses = user.get("category_expenses", {}) or {}
        provider_names = {
            str(provider.get("id") or ""): str(provider.get("name") or "")
            for provider in (user.get("holding_providers") or [])
            if isinstance(provider, dict)
        }


        if refresh_market:
            # Refresh is user intent to discard stale market views. Do not fetch
            # chart history eagerly, but invalidate it so the next trend request
            # also reaches its provider instead of serving a 15-minute snapshot.
            self._cache.clear_prefix(("scope_history", user_id))
            for holding in holdings:
                provider = str(holding.get("provider") or "")
                provider_id = str(holding.get("provider_id") or "")
                if provider and provider_id:
                    self._cache.clear_prefix(("history", provider, provider_id))
                    self._cache.clear_prefix(("portfolio_market_history", provider, provider_id))

        async def enrich(holding: dict[str, Any]) -> dict[str, Any]:
            item = deepcopy(holding)
            try:
                # Manual refresh is intentionally stronger than an ordinary
                # portfolio recompute: bypass the live quote and current FX caches.
                # Post-edit reloads keep refresh_market=False so they stay fast and
                # do not generate unnecessary provider traffic.
                quote = await self._quote(holding, force=refresh_market)
                fx = await self._fx_rate(quote.currency, base, force=refresh_market)
                current_price_base = quote.price * fx
                ledger = await self._ledger_in_currency(
                    holding, base, current_price=current_price_base
                )
                ledger_quote = await self._ledger_in_currency(
                    holding, quote.currency, current_price=quote.price
                )
                quantity = float(ledger.quantity)
                shared_quantity_total = sum(shared_quantity(tx) for tx in (holding.get("transactions") or []))
                previous_price_base = None
                previous_ts = quote.previous_close_time
                previous_close = quote.previous_close
                if previous_ts is None and previous_close is not None:
                    # Other providers do not supply a previous-close date.
                    # Use a cached historical observation, never guess yesterday's date.
                    try:
                        samples = await self._portfolio_history(holding, "1m")
                        prior = [p for p in samples if day_start(p.ts)<day_start(quote.market_time or int(time.time()))]
                        if prior:
                            last = max(prior,key=lambda p:p.ts)
                            previous_ts,previous_close = last.ts,last.value
                    except Exception:
                        pass
                if previous_ts is not None and previous_close is not None:
                    try:
                        previous_day = datetime.fromtimestamp(previous_ts,UTC).date().isoformat()
                        previous_fx, _ = await self._fx_rate_on_date(quote.currency,base,previous_day)
                        previous_price_base = previous_close*previous_fx
                    except Exception:
                        pass
                shared_participants = await self._shared_participant_statistics(
                    holding, base, current_price=current_price_base, previous_price=previous_price_base
                )
                custody_quantity = quantity + shared_quantity_total
                # Keep persisted aggregate quantity self-healing for legacy data,
                # but the immutable transaction ledger is authoritative.
                item["quantity"] = quantity
                value = current_price_base * quantity
                previous_value = today_change = today_pct = today_denominator = None
                if previous_price_base is None and ledger.rows and all(
                    effective_date(r)>=day_start(int(time.time())) for r in ledger.rows
                ):
                    previous_price_base=0.0
                    previous_ts=day_start(int(time.time()))-1
                if previous_price_base is not None and previous_ts is not None:
                    previous_qty = sum((-1 if r.get("type")=="sell" else 1)*float(r.get("quantity") or 0)
                                       for r in ledger.rows if effective_date(r)<=day_start(previous_ts))
                    previous_value = max(0.0,previous_qty)*previous_price_base
                    today_change,today_denominator = daily_change(value,previous_value,ledger.rows,
                                                                 previous_ts,int(time.time()))
                    today_pct = today_change/today_denominator*100 if today_change is not None and today_denominator else None

                cost_basis = ledger.remaining_cost_basis
                cost_basis_complete = ledger.cost_basis_complete
                cost_basis_quote = ledger_quote.remaining_cost_basis
                transaction_cost_breakdown, transaction_cost_total = await self._transaction_costs_in_currency(
                    holding, base
                )
                settlement = await self._settlement_summary(holding, base)
                gross_quantity_total = settlement["gross_quantity"]
                asset_fee_quantity_total = settlement["asset_fee_quantity"]
                asset_fee_value = settlement["asset_fee_value"]
                embedded_asset_fee_cost = settlement["embedded_asset_fee_cost"]
                asset_principal = settlement["asset_principal"] if settlement["asset_principal"] else 0.0
                other_cost_total = transaction_cost_total + asset_fee_value
                unit_all_in_cost = (
                    cost_basis_quote / quantity
                    if cost_basis_quote is not None and quantity > 0
                    else None
                )
                unit_pnl = quote.price - unit_all_in_cost if unit_all_in_cost is not None else None
                unit_pnl_pct = (
                    (unit_pnl / unit_all_in_cost * 100)
                    if unit_pnl is not None and unit_all_in_cost not in (None, 0)
                    else None
                )
                unrealized_pnl = value - cost_basis if cost_basis is not None else None
                unrealized_pnl_pct = (
                    unrealized_pnl / cost_basis * 100
                    if unrealized_pnl is not None and cost_basis not in (None, 0)
                    else None
                )
                native_unrealized_pnl = (quote.price * quantity - cost_basis_quote) if cost_basis_quote is not None else None
                asset_return_pct = (native_unrealized_pnl / cost_basis_quote * 100) if native_unrealized_pnl is not None and cost_basis_quote not in (None, 0) else None
                price_effect_base = native_unrealized_pnl * fx if native_unrealized_pnl is not None else None
                currency_effect = (unrealized_pnl - price_effect_base) if unrealized_pnl is not None and price_effect_base is not None else None
                currency_effect_pct = (currency_effect / cost_basis * 100) if currency_effect is not None and cost_basis not in (None, 0) else None
                realized_pnl = ledger.realized_pnl
                total_pnl = (
                    realized_pnl + unrealized_pnl
                    if realized_pnl is not None and unrealized_pnl is not None
                    else (realized_pnl if quantity <= 1e-12 else None)
                )
                lifetime_buy_cash = ledger.total_buy_cash
                total_pnl_pct = (
                    total_pnl / lifetime_buy_cash * 100
                    if total_pnl is not None and lifetime_buy_cash > 0
                    else None
                )
                item.update(
                    {
                        "status": "ok",
                        "price": quote.price,
                        "quote_currency": quote.currency,
                        "base_currency": base,
                        "value": value,
                        "previous_value": previous_value,
                        "today_change": today_change,
                        "today_pct": today_pct,
                        "today_denominator": today_denominator,
                        "unit_pnl": unit_pnl,
                        "unit_pnl_pct": unit_pnl_pct,
                        "unit_all_in_cost": unit_all_in_cost,
                        "native_unrealized_pnl": native_unrealized_pnl,
                        "asset_return_pct": asset_return_pct,
                        "price_effect_base": price_effect_base,
                        "currency_effect": currency_effect,
                        "currency_effect_pct": currency_effect_pct,
                        "current_fx_rate": fx,
                        "cost_basis": cost_basis,
                        "cost_basis_complete": cost_basis_complete,
                        "gross_quantity": gross_quantity_total,
                        "net_quantity": quantity,
                        "personal_quantity": quantity,
                        "shared_quantity": shared_quantity_total,
                        "shared_participants": shared_participants,
                        "custody_quantity": custody_quantity,
                        "asset_fee_quantity": asset_fee_quantity_total,
                        "asset_fee_percent": (asset_fee_quantity_total / gross_quantity_total * 100.0) if gross_quantity_total else 0.0,
                        "asset_fee_value": asset_fee_value,
                        "gross_trade_value": settlement["gross_trade_value"],
                        "net_asset_value": settlement["net_asset_value"],
                        "settlement_deduction": settlement["settlement_deduction"],
                        "embedded_asset_fee_cost": embedded_asset_fee_cost,
                        "asset_principal": asset_principal,
                        "other_cost_total": other_cost_total,
                        "transaction_cost_breakdown": transaction_cost_breakdown,
                        "transaction_cost_total": transaction_cost_total,
                        "all_in_cost": cost_basis,
                        "lifetime_buy_cash": lifetime_buy_cash,
                        "total_sell_proceeds": ledger.total_sell_proceeds,
                        "realized_pnl": realized_pnl,
                        "unrealized_pnl": unrealized_pnl,
                        "unrealized_pnl_pct": unrealized_pnl_pct,
                        "transaction_count": len(holding.get("transactions") or []),
                        "ledger_rows": ledger.rows,
                        "holding_provider_balances": holding_provider_balances(ledger.rows, provider_names),
                        "pnl": total_pnl,
                        "pnl_pct": total_pnl_pct,
                        "market_time": quote.market_time,
                        "source": quote.source,
                        "delayed": quote.delayed,
                    }
                )
            except Exception as err:
                # Portfolio history is local user data and must remain usable even
                # when the market-data provider is offline. Rebuild the ledger
                # without a live price so dates, BUY/SELL rows, FIFO closures and
                # realized P/L remain visible; only live/unrealized values are unknown.
                try:
                    ledger = await self._ledger_in_currency(holding, base, current_price=None)
                    transaction_cost_breakdown, transaction_cost_total = await self._transaction_costs_in_currency(
                        holding, base
                    )
                    settlement = await self._settlement_summary(holding, base)
                    item.update(
                        {
                            "quantity": float(ledger.quantity),
                            "personal_quantity": float(ledger.quantity),
                            "shared_quantity": sum(shared_quantity(tx) for tx in (holding.get("transactions") or [])),
                            "shared_participants": await self._shared_participant_statistics(
                                holding, base, current_price=None, previous_price=None
                            ),
                            "custody_quantity": float(ledger.quantity) + sum(shared_quantity(tx) for tx in (holding.get("transactions") or [])),
                            "base_currency": base,
                            "cost_basis": ledger.remaining_cost_basis,
                            "cost_basis_complete": ledger.cost_basis_complete,
                            "transaction_cost_breakdown": transaction_cost_breakdown,
                            "transaction_cost_total": transaction_cost_total,
                            "asset_fee_value": settlement["asset_fee_value"],
                            "embedded_asset_fee_cost": settlement["embedded_asset_fee_cost"],
                            "settlement_deduction": settlement["settlement_deduction"],
                            "gross_trade_value": settlement["gross_trade_value"],
                            "asset_principal": settlement["asset_principal"],
                            "other_cost_total": transaction_cost_total + settlement["asset_fee_value"],
                            "lifetime_buy_cash": ledger.total_buy_cash,
                            "total_sell_proceeds": ledger.total_sell_proceeds,
                            "realized_pnl": ledger.realized_pnl,
                            "unrealized_pnl": None,
                            "transaction_count": len(holding.get("transactions") or []),
                            "ledger_rows": ledger.rows,
                            "holding_provider_balances": holding_provider_balances(ledger.rows, provider_names),
                        }
                    )
                except Exception as ledger_err:
                    _LOGGER.debug("Could not rebuild local ledger for %s after quote failure: %s", holding.get("id"), ledger_err)
                item.update({"status": "error", "error": str(err), "base_currency": base})
            return item

        def timed_out_holding(holding: dict[str, Any], error: str) -> dict[str, Any]:
            """Return a safe stored-data row when live enrichment misses its deadline."""
            item = deepcopy(holding)
            item.update(
                {
                    "status": "error",
                    "error": error,
                    "base_currency": base,
                    "transaction_count": len(holding.get("transactions") or []),
                    "ledger_rows": [],
                    "holding_provider_balances": [],
                }
            )
            return item

        if holdings:
            tasks = [asyncio.create_task(enrich(holding)) for holding in holdings]
            done, pending = await asyncio.wait(
                tasks, timeout=_PORTFOLIO_ENRICH_DEADLINE_SECONDS
            )
            if pending:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                _LOGGER.warning(
                    "Portfolio market enrichment timed out for %s of %s holdings after %.0fs",
                    len(pending),
                    len(tasks),
                    _PORTFOLIO_ENRICH_DEADLINE_SECONDS,
                )

            enriched = []
            for holding, task in zip(holdings, tasks, strict=True):
                if task in done and not task.cancelled():
                    try:
                        enriched.append(task.result())
                        continue
                    except Exception as err:
                        enriched.append(timed_out_holding(holding, str(err)))
                        continue
                enriched.append(
                    timed_out_holding(
                        holding,
                        "Market-data enrichment timed out; stored holding data is still available.",
                    )
                )
        else:
            enriched = []
        categories: dict[str, dict[str, Any]] = defaultdict(
            lambda: {
                "value": 0.0, "today_change": 0.0, "today_current": 0.0,
                "today_previous": 0.0, "count": 0, "has_today": False, "today_complete": True,
                "calculated_cost_basis": 0.0, "cost_basis_complete": True,
                "transaction_cost_breakdown": {key: 0.0 for key in TRANSACTION_COST_TYPES},
                "transaction_cost_total": 0.0,
                "asset_fee_value": 0.0,
                "embedded_asset_fee_cost": 0.0,
                "settlement_deduction": 0.0,
                "gross_trade_value": 0.0,
                "asset_principal": 0.0,
                "lifetime_buy_cash": 0.0,
                "total_sell_proceeds": 0.0,
                "realized_pnl": 0.0,
                "realized_complete": True,
                "unrealized_pnl": 0.0,
                "unrealized_complete": True,
            }
        )
        total = 0.0
        previous_total = 0.0
        comparable_current_total = 0.0
        has_previous = False
        today_complete = True
        total_today_gain = 0.0
        for item in enriched:
            cat_name = item.get("category") or "other"
            cat = categories[cat_name]
            cat["count"] += 1

            # Local ledger/cost information remains valid when a market-data
            # provider is temporarily unavailable. Keep those holdings visible
            # and keep their expenses/cost basis in category and portfolio
            # accounting; only live market-value/today calculations are skipped.
            if item.get("cost_basis") is None:
                cat["cost_basis_complete"] = False
            else:
                cat["calculated_cost_basis"] += float(item["cost_basis"])
            cat["transaction_cost_total"] += float(item.get("transaction_cost_total") or 0)
            cat["asset_fee_value"] += float(item.get("asset_fee_value") or 0)
            cat["embedded_asset_fee_cost"] += float(item.get("embedded_asset_fee_cost") or 0)
            cat["settlement_deduction"] += float(item.get("settlement_deduction") or 0)
            cat["gross_trade_value"] += float(item.get("gross_trade_value") or 0)
            cat["asset_principal"] += float(item.get("asset_principal") or 0)
            cat["lifetime_buy_cash"] += float(item.get("lifetime_buy_cash") or 0)
            cat["total_sell_proceeds"] += float(item.get("total_sell_proceeds") or 0)
            if item.get("realized_pnl") is None:
                cat["realized_complete"] = False
            else:
                cat["realized_pnl"] += float(item.get("realized_pnl") or 0)
            if item.get("unrealized_pnl") is None:
                cat["unrealized_complete"] = False
            else:
                cat["unrealized_pnl"] += float(item.get("unrealized_pnl") or 0)
            for cost_type in TRANSACTION_COST_TYPES:
                cat["transaction_cost_breakdown"][cost_type] += float(
                    (item.get("transaction_cost_breakdown") or {}).get(cost_type) or 0
                )

            if item.get("status") != "ok" or item.get("today_change") is None:
                # An unavailable active asset must not silently disappear from
                # portfolio daily performance. Closed positions without trades
                # in the period are structural zeros, not missing investments.
                if float(item.get("quantity") or 0)>1e-12 or any(
                    effective_date(r)>=day_start(int(time.time()))-7*DAY for r in item.get("transactions",[])
                ):
                    cat["today_complete"]=False
                    today_complete=False
            if item.get("status") != "ok":
                continue

            value = float(item.get("value") or 0)
            total += value
            cat["value"] += value
            if item.get("today_change") is not None:
                denominator=float(item.get("today_denominator") or 0)
                gain=float(item["today_change"])
                previous_total += denominator
                total_today_gain += gain
                has_previous = True
                cat["today_change"] += gain
                cat["today_previous"] += denominator
                cat["has_today"] = True

        # Preserve manually-entered category expenses even when a category currently has no holdings.
        for cat_name in category_expenses:
            categories[cat_name]

        total_today = total_today_gain if has_previous and today_complete else None
        total_today_pct = total_today/previous_total*100 if total_today is not None and previous_total else None
        cats_out = []
        grand_cost_basis = 0.0
        grand_transaction_cost_total = 0.0
        grand_asset_fee_value = 0.0
        grand_embedded_asset_fee_cost = 0.0
        grand_settlement_deduction = 0.0
        grand_gross_trade_value = 0.0
        grand_asset_principal = 0.0
        grand_lifetime_buy_cash = 0.0
        grand_total_sell_proceeds = 0.0
        grand_realized_pnl = 0.0
        grand_realized_complete = True
        grand_unrealized_pnl = 0.0
        grand_unrealized_complete = True
        grand_transaction_cost_breakdown = {key: 0.0 for key in TRANSACTION_COST_TYPES}
        grand_cost_basis_complete = True
        for name, cat in categories.items():
            cat_today_pct = None
            if cat["has_today"] and cat["today_complete"] and cat["today_previous"]:
                cat_today_pct = cat["today_change"]/cat["today_previous"]*100
            manual_expense = category_expenses.get(name)
            if manual_expense is not None:
                cost_basis = float(manual_expense)
                source = "manual"
            elif cat["cost_basis_complete"]:
                cost_basis = float(cat["calculated_cost_basis"])
                source = "holdings"
            else:
                cost_basis = None
                source = None
            transaction_cost_total = float(cat["transaction_cost_total"])
            embedded_asset_fee_cost = float(cat.get("embedded_asset_fee_cost") or 0)
            asset_principal = float(cat.get("asset_principal") or 0)
            other_cost_total = transaction_cost_total + float(cat.get("asset_fee_value") or 0)
            # FIFO cost basis already contains purchase-side cash fees allocated
            # to the units still owned; do not add them a second time here.
            all_in_cost = cost_basis
            realized_pnl = float(cat["realized_pnl"]) if cat["realized_complete"] else None
            if manual_expense is not None:
                unrealized_pnl = float(cat["value"]) - float(manual_expense)
            else:
                unrealized_pnl = float(cat["unrealized_pnl"]) if cat["unrealized_complete"] else None
            pnl = (
                realized_pnl + unrealized_pnl
                if realized_pnl is not None and unrealized_pnl is not None
                else None
            )
            lifetime_buy_cash = float(cat.get("lifetime_buy_cash") or 0)
            pnl_pct = (pnl / lifetime_buy_cash * 100) if pnl is not None and lifetime_buy_cash else None
            if all_in_cost is None:
                grand_cost_basis_complete = False
            else:
                grand_cost_basis += cost_basis or 0.0
            grand_transaction_cost_total += transaction_cost_total
            grand_asset_fee_value += float(cat.get("asset_fee_value") or 0)
            grand_embedded_asset_fee_cost += embedded_asset_fee_cost
            grand_settlement_deduction += float(cat.get("settlement_deduction") or 0)
            grand_gross_trade_value += float(cat.get("gross_trade_value") or 0)
            grand_asset_principal += asset_principal
            grand_lifetime_buy_cash += float(cat.get("lifetime_buy_cash") or 0)
            grand_total_sell_proceeds += float(cat.get("total_sell_proceeds") or 0)
            if realized_pnl is None:
                grand_realized_complete = False
            else:
                grand_realized_pnl += realized_pnl
            if unrealized_pnl is None:
                grand_unrealized_complete = False
            else:
                grand_unrealized_pnl += unrealized_pnl
            for cost_type in TRANSACTION_COST_TYPES:
                grand_transaction_cost_breakdown[cost_type] += float(
                    cat["transaction_cost_breakdown"].get(cost_type) or 0
                )
            cats_out.append(
                {
                    "category": name,
                    "value": cat["value"],
                    "today_change": cat["today_change"] if cat["has_today"] and cat["today_complete"] else None,
                    "today_pct": cat_today_pct,
                    "manual_expense": float(manual_expense) if manual_expense is not None else None,
                    "calculated_cost_basis": cat["calculated_cost_basis"] if cat["cost_basis_complete"] else None,
                    "cost_basis": cost_basis,
                    "cost_basis_source": source,
                    "transaction_cost_breakdown": cat["transaction_cost_breakdown"],
                    "transaction_cost_total": transaction_cost_total,
                    "asset_fee_value": float(cat.get("asset_fee_value") or 0),
                    "embedded_asset_fee_cost": embedded_asset_fee_cost,
                    "settlement_deduction": float(cat.get("settlement_deduction") or 0),
                    "gross_trade_value": float(cat.get("gross_trade_value") or 0),
                    "asset_principal": asset_principal,
                    "other_cost_total": other_cost_total,
                    "all_in_cost": all_in_cost,
                    "lifetime_buy_cash": lifetime_buy_cash,
                    "total_sell_proceeds": float(cat.get("total_sell_proceeds") or 0),
                    "realized_pnl": realized_pnl,
                    "unrealized_pnl": unrealized_pnl,
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                    "count": cat["count"],
                }
            )
        cats_out.sort(key=lambda x: x["value"], reverse=True)
        grand_all_in_cost = grand_cost_basis if grand_cost_basis_complete else None
        total_realized_pnl = grand_realized_pnl if grand_realized_complete else None
        total_unrealized_pnl = grand_unrealized_pnl if grand_unrealized_complete else None
        total_pnl = (
            total_realized_pnl + total_unrealized_pnl
            if total_realized_pnl is not None and total_unrealized_pnl is not None
            else None
        )
        total_pnl_pct = (
            total_pnl / grand_lifetime_buy_cash * 100
            if total_pnl is not None and grand_lifetime_buy_cash
            else None
        )
        result = {
            "base_currency": base,
            "language": str(user.get("language") or DEFAULT_UI_LANGUAGE),
            "privacy_controls_enabled": bool(user.get("privacy_controls_enabled", False)),
            "incognito": bool(user.get("incognito", False)),
            "remote_privacy": bool(user.get("remote_privacy", False)),
            "incognito_reveal_seconds": int(user.get("incognito_reveal_seconds", DEFAULT_INCOGNITO_REVEAL_SECONDS)),
            "developer_indicator_unlocked": bool(user.get("developer_indicator_unlocked", False)),
            "indication_disclaimer_version": int(user.get("indication_disclaimer_version") or 0),
            "indication_disclaimer_accepted_at": user.get("indication_disclaimer_accepted_at"),
            "indication_disclaimer_region": user.get("indication_disclaimer_region"),
            "indication_disclaimer_language": user.get("indication_disclaimer_language"),
            "required_indication_disclaimer_version": INDICATION_DISCLAIMER_VERSION,
            "supported_indication_legal_regions": list(INDICATION_LEGAL_REGIONS),
            "indication_preferences": deepcopy(user.get("indication_preferences") or DEFAULT_INDICATION_PREFERENCES),
            "exposed_entities": list(user.get("exposed_entities") or []),
            "holding_providers": deepcopy(user.get("holding_providers") or []),
            "total": total,
            "today_change": total_today,
            "today_pct": total_today_pct,
            "cost_basis": grand_cost_basis if grand_cost_basis_complete else None,
            "transaction_cost_breakdown": grand_transaction_cost_breakdown,
            "transaction_cost_total": grand_transaction_cost_total,
            "asset_fee_value": grand_asset_fee_value,
            "embedded_asset_fee_cost": grand_embedded_asset_fee_cost,
            "settlement_deduction": grand_settlement_deduction,
            "gross_trade_value": grand_gross_trade_value,
            "asset_principal": grand_asset_principal if grand_cost_basis_complete else None,
            "other_cost_total": grand_transaction_cost_total + grand_asset_fee_value,
            "all_in_cost": grand_all_in_cost,
            "lifetime_buy_cash": grand_lifetime_buy_cash,
            "total_sell_proceeds": grand_total_sell_proceeds,
            "realized_pnl": total_realized_pnl,
            "unrealized_pnl": total_unrealized_pnl,
            "pnl": total_pnl,
            "pnl_pct": total_pnl_pct,
            "categories": cats_out,
            "holdings": enriched,
            "updated_at": int(time.time()),
            "market_refreshed": bool(refresh_market),
        }
        self._cache.set(key, result)
        return result

    @staticmethod
    def _economic_classification_metadata(
        asset: dict[str, Any], classification: dict[str, Any]
    ) -> dict[str, Any]:
        """Describe a provisional taxonomy without inventing a probability.

        These fields do not alter the frozen V13/V12c scoring parameters.
        """
        category = str(asset.get("category") or "other").strip().lower()
        symbol = str(asset.get("symbol") or asset.get("provider_id") or "").strip().upper()
        name = str(asset.get("name") or "").strip().upper()
        sleeve = str(classification.get("economic_sleeve") or "unknown")
        if sleeve == "unknown":
            confidence, basis = None, "unknown_exposure"
        elif sleeve == "nontradable" or category in {"crypto", "stock", "commodity", "fx", "index"}:
            confidence, basis = None, "unverified_product_type"
        elif symbol in {"QQQ", "VFIAX", "FXAIX"}:
            confidence, basis = None, "unverified_wrapper_identity"
        else:
            confidence, basis = None, "unverified_product_name_taxonomy"
        flags: list[str] = []
        if "SWAP" in name:
            flags.append("swap_based_structure")
        if "HEDGED" in name:
            flags.append("currency_hedged_structure")
        padded = f" {name} "
        if any(term in padded for term in (" LEVERAGED ", " INVERSE ", " 2X ", " 3X ", " DAILY SHORT ")):
            flags.append("leveraged_or_inverse_structure")
        return {
            "economic_classification_confidence": confidence,
            "economic_classification_basis": basis,
            "product_structure_flags": flags,
        }

    @staticmethod
    def _candidate_key(asset: dict[str, Any]) -> tuple[str, str]:
        return str(asset.get("provider") or ""), str(asset.get("provider_id") or "")

    @staticmethod
    def _ai_speech(payload: dict[str, Any]) -> str:
        """Extract plain speech from a Home Assistant Conversation result."""
        response = payload.get("response") or {}
        speech = response.get("speech") or {}
        plain = speech.get("plain") or {}
        value = plain.get("speech")
        if isinstance(value, str):
            return value.strip()
        if isinstance(speech, str):
            return speech.strip()
        return ""

    @staticmethod
    def _json_from_ai_text(text: str) -> dict[str, Any] | None:
        """Best-effort parse of a JSON object from an AI response."""
        raw = str(text or "").strip()
        if not raw:
            return None
        fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", raw, re.I | re.S)
        candidates = [fenced.group(1)] if fenced else []
        candidates.append(raw)
        brace = re.search(r"(\{.*\})", raw, re.S)
        if brace:
            candidates.append(brace.group(1))
        for candidate in candidates:
            try:
                parsed = json.loads(candidate)
            except (TypeError, ValueError, json.JSONDecodeError):
                continue
            if isinstance(parsed, dict):
                return parsed
        return None

    @staticmethod
    def _ai_ranking_usable(
        ranking: Any, results: list[dict[str, Any]]
    ) -> bool:
        """Return whether an AI ranking contains at least one known candidate."""
        if not isinstance(ranking, list):
            return False
        known = {
            (str(item.get("provider") or ""), str(item.get("provider_id") or ""))
            for item in results
        }
        return any(
            isinstance(row, dict)
            and (str(row.get("provider") or ""), str(row.get("provider_id") or "")) in known
            for row in ranking
        )

    @staticmethod
    def _deterministic_ai_fallback(
        results: list[dict[str, Any]], allocation: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Mirror the validated deterministic allocation when AI output is unusable."""
        for item in results:
            amount = item.get("suggested_amount")
            units = item.get("suggested_units")
            item["ai_score"] = None
            item["ai_action"] = "consider" if float(amount or 0.0) > 0 else "watch"
            item["ai_reason"] = ""
            item["ai_suggested_amount"] = amount
            item["ai_suggested_units"] = units
        if allocation is None:
            return None
        mirrored = deepcopy(allocation)
        mirrored["fallback_to_deterministic"] = True
        mirrored["fallback_reason"] = "unusable_ai_ranking"
        return mirrored

    @staticmethod
    def _ai_language_name(language: str) -> str:
        code = str(language or "en").strip().lower().replace("_", "-").split("-", 1)[0]
        return {
            "en": "English", "de": "German", "el": "Greek", "fr": "French",
            "es": "Spanish", "it": "Italian", "pt": "Portuguese", "nl": "Dutch",
            "pl": "Polish", "tr": "Turkish", "ru": "Russian", "uk": "Ukrainian",
            "bg": "Bulgarian", "cs": "Czech", "sk": "Slovak", "hu": "Hungarian",
            "ro": "Romanian", "sv": "Swedish", "da": "Danish", "fi": "Finnish",
            "no": "Norwegian", "ar": "Arabic", "he": "Hebrew", "hi": "Hindi",
            "id": "Indonesian", "ja": "Japanese", "ko": "Korean", "zh": "Chinese",
        }.get(code, code or "English")

    @staticmethod
    def _ai_human_text(parsed: Any, raw_text: str) -> str:
        if not isinstance(parsed, dict):
            return str(raw_text or "")
        parts: list[str] = []
        def visit(value: Any, key: str = "") -> None:
            if isinstance(value, dict):
                for child_key, child in value.items():
                    visit(child, str(child_key))
            elif isinstance(value, list):
                for child in value:
                    visit(child, key)
            elif isinstance(value, str) and key not in {
                "provider", "provider_id", "symbol", "action", "verdict"
            }:
                parts.append(value)
        visit(parsed)
        return " ".join(parts) or str(raw_text or "")

    @classmethod
    def _ai_language_matches(cls, parsed: Any, raw_text: str, language: str) -> bool:
        """Best-effort guard so obviously English output is not shown in another UI language."""
        code = str(language or "en").strip().lower().replace("_", "-").split("-", 1)[0]
        if code in {"", "en"}:
            return True
        text = cls._ai_human_text(parsed, raw_text)
        if not text.strip():
            return True
        scripts = {
            "el": r"[\u0370-\u03ff]", "ru": r"[\u0400-\u04ff]", "uk": r"[\u0400-\u04ff]",
            "bg": r"[\u0400-\u04ff]", "ar": r"[\u0600-\u06ff]", "he": r"[\u0590-\u05ff]",
            "hi": r"[\u0900-\u097f]", "ja": r"[\u3040-\u30ff\u4e00-\u9fff]",
            "ko": r"[\uac00-\ud7af]", "zh": r"[\u4e00-\u9fff]",
        }
        if code in scripts:
            return bool(re.search(scripts[code], text))
        words = re.findall(r"[A-Za-zÀ-ž]+", text.lower())
        if len(words) < 8:
            return True
        english = {"the", "and", "with", "this", "that", "for", "from", "risk", "portfolio", "investment", "based", "recommend", "summary", "candidate", "current", "data"}
        target = {
            "de": {"und", "der", "die", "das", "mit", "für", "risiko", "portfolio", "anlage", "daten"},
            "fr": {"et", "le", "la", "les", "avec", "pour", "risque", "portefeuille", "investissement", "données"},
            "es": {"y", "el", "la", "los", "con", "para", "riesgo", "cartera", "inversión", "datos"},
            "it": {"e", "il", "la", "con", "per", "rischio", "portafoglio", "investimento", "dati"},
            "pt": {"e", "o", "a", "com", "para", "risco", "carteira", "investimento", "dados"},
            "nl": {"en", "de", "het", "met", "voor", "risico", "portefeuille", "belegging", "gegevens"},
            "pl": {"i", "z", "dla", "ryzyko", "portfel", "inwestycja", "dane", "jest"},
            "tr": {"ve", "ile", "için", "risk", "portföy", "yatırım", "veri", "öneri"},
            "ro": {"și", "cu", "pentru", "risc", "portofoliu", "investiție", "date"},
            "sv": {"och", "med", "för", "risk", "portfölj", "investering", "data"},
            "da": {"og", "med", "for", "risiko", "portefølje", "investering", "data"},
            "fi": {"ja", "kanssa", "riski", "salkku", "sijoitus", "tiedot"},
            "no": {"og", "med", "for", "risiko", "portefølje", "investering", "data"},
            "cs": {"a", "s", "pro", "riziko", "portfolio", "investice", "data"},
            "sk": {"a", "s", "pre", "riziko", "portfólio", "investícia", "údaje"},
            "hu": {"és", "a", "az", "kockázat", "portfólió", "befektetés", "adat"},
            "id": {"dan", "dengan", "untuk", "risiko", "portofolio", "investasi", "data"},
        }.get(code, set())
        english_hits = sum(word in english for word in words)
        target_hits = sum(word in target for word in words)
        return not (english_hits >= 5 and target_hits <= 1)

    async def _retry_ai_language(
        self,
        user_id: str,
        *,
        ai_task_entity_id: str | None,
        language: str,
        original_text: str,
    ) -> tuple[str, Any]:
        """Ask the same local AI Task for a faithful language-only rewrite once."""
        from homeassistant.core import Context

        code = str(language or "en").strip().lower().replace("_", "-").split("-", 1)[0]
        name = self._ai_language_name(code)
        prompt = (
            f"Translate or rewrite the following AI response into {name} ({code}). "
            "Preserve every symbol, number, currency, action and factual conclusion. "
            "Do not add analysis or new facts. If the input is JSON, keep exactly the same JSON keys "
            "and structure and translate only human-readable string values. Otherwise return readable Markdown. "
            f"OUTPUT MUST BE IN {name.upper()}.\nORIGINAL_RESPONSE={str(original_text or '')[:7000]}"
        )
        service_data: dict[str, Any] = {
            "task_name": "HA Investment response language normalization",
            "instructions": prompt,
        }
        selected = str(ai_task_entity_id or "").strip()
        if selected:
            service_data["entity_id"] = selected
        response = await self.hass.services.async_call(
            "ai_task", "generate_data", service_data, blocking=True, return_response=True,
            context=Context(user_id=user_id),
        )
        generated = (response or {}).get("data") if isinstance(response, dict) else None
        if isinstance(generated, dict):
            return json.dumps(generated, ensure_ascii=False), generated
        text = str(generated or "").strip()
        return text, self._json_from_ai_text(text)

    async def _ai_indication_review(
        self,
        user_id: str,
        *,
        mode: str,
        ai_task_entity_id: str | None,
        language: str,
        amount: float | None,
        category: str | None,
        risk_tolerance: str,
        horizon: str,
        strategy: str,
        overlap_policy: str,
        diversification: str,
        max_candidate_pct: float | None,
        min_confidence_pct: float,
        min_cash_reserve_pct: float,
        whole_units_only: bool,
        whole_unit_categories: list[str] | None,
        results: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Ask Home Assistant AI Task to review/rank supplied deterministic data.

        When ``ai_task_entity_id`` is omitted Home Assistant's preferred AI Task
        entity is intentionally used. The model sees only already-evaluated
        candidates and their metrics; execution/budget constraints remain local.
        """
        from homeassistant.core import Context

        if not self.hass.services.has_service("ai_task", "generate_data"):
            raise ValueError("Home Assistant AI Task generate_data is unavailable")

        compact = []
        for item in results[:20]:
            compact.append(
                {
                    "provider": item.get("provider"),
                    "provider_id": item.get("provider_id"),
                    "symbol": item.get("symbol"),
                    "name": item.get("name"),
                    "category": item.get("category"),
                    "price": item.get("price"),
                    "quote_currency": item.get("quote_currency"),
                    "portfolio_price": item.get("portfolio_price"),
                    "deterministic_score": item.get("score"),
                    "confidence": item.get("confidence"),
                    "economic_sleeve": item.get("economic_sleeve"),
                    "economic_sleeve_cap": item.get("economic_sleeve_cap"),
                    "activation": item.get("activation"),
                    "deterministic_suggested_amount": item.get("suggested_amount"),
                    "deterministic_suggested_units": item.get("suggested_units"),
                    "metrics": item.get("metrics"),
                    "portfolio_overlap": item.get("portfolio_overlap"),
                    "portfolio_overlap_known": item.get("portfolio_overlap_known"),
                    "portfolio_overlap_sources": item.get("portfolio_overlap_sources"),
                    "reasons": item.get("reasons"),
                    "warnings": item.get("warnings"),
                }
            )
        data_json = json.dumps(compact, separators=(",", ":"), ensure_ascii=False)
        max_candidate_text = f"{max_candidate_pct:.2f}%" if max_candidate_pct is not None else "automatic from diversification"
        preferences = (
            f"risk={risk_tolerance}; intended_holding_period={horizon}; strategy={strategy}; "
            f"overlap_policy={overlap_policy}; diversification={diversification}; "
            f"max_per_candidate={max_candidate_text}; minimum_confidence={min_confidence_pct:.2f}%; "
            f"minimum_cash_reserve={min_cash_reserve_pct:.2f}%; whole_units_only={bool(whole_units_only)}; "
            f"whole_unit_categories={list(whole_unit_categories or [])}"
        )
        if mode == "deterministic_ai":
            task = (
                "You are the second-pass reviewer of a deterministic investment indication. "
                "Do NOT change its deterministic ranking or scores. Check whether the supplied evidence is "
                "consistent with the user's risk tolerance and intended holding period, and flag overlap, "
                "concentration, volatility, drawdown, regime, or data-quality concerns. Use only supplied data; "
                "do not invent news, fundamentals or forecasts. Return JSON only with keys verdict "
                "(approve|caution|reject), summary, and notes (array of short strings)."
            )
        else:
            task = (
                "You are the full-AI ranking layer of an investment indication. Rank only the supplied candidates "
                "using their supplied market metrics, portfolio exposure and overlap evidence, while respecting the "
                "user preferences. Do not invent news, fundamentals, financial statements, forecasts or candidates. "
                "A suggested_amount may only reduce the supplied deterministic_suggested_amount for that same "
                "candidate; never exceed it, and never mark a zero-allocation candidate as consider. "
                "Return JSON only with keys summary and ranking. ranking is an array with provider, provider_id, "
                "score (0-100), action (consider|watch|avoid), suggested_amount (number or null), and reason."
            )
        response_language = str(language or "en").strip() or "en"
        response_language_name = self._ai_language_name(response_language)
        prompt = (
            f"{task}\nThe user interface language is {response_language_name} ({response_language}). "
            f"Respond in the user's UI language: {response_language_name}. "
            f"ALL natural-language output MUST be in {response_language_name}. "
            "Keep JSON keys exactly as requested, but write every human-readable string value in the user language. "
            "A response written mainly in another language is invalid.\n"
            f"USER_PREFERENCES={preferences}.\n"
            f"Portfolio budget: {amount if amount is not None else 'not supplied'}; "
            f"category filter: {category or 'any'}.\nCANDIDATES={data_json}"
        )
        service_data: dict[str, Any] = {
            "task_name": "HA Investment indication review" if mode == "deterministic_ai" else "HA Investment indication ranking",
            "instructions": prompt,
        }
        selected = str(ai_task_entity_id or "").strip()
        if selected:
            if not selected.startswith("ai_task."):
                raise ValueError("AI Task entity must use the ai_task domain")
            service_data["entity_id"] = selected
        response = await self.hass.services.async_call(
            "ai_task",
            "generate_data",
            service_data,
            blocking=True,
            return_response=True,
            context=Context(user_id=user_id),
        )
        generated = (response or {}).get("data") if isinstance(response, dict) else None
        if isinstance(generated, dict):
            parsed = generated
            text = json.dumps(generated, ensure_ascii=False)
        else:
            text = str(generated or "").strip()
            parsed = self._json_from_ai_text(text)

        language_retry_used = False
        language_mismatch = not self._ai_language_matches(parsed, text, response_language)
        if language_mismatch and str(response_language).lower().split("-", 1)[0] != "en":
            language_retry_used = True
            try:
                translated_text, translated_parsed = await self._retry_ai_language(
                    user_id,
                    ai_task_entity_id=selected or None,
                    language=response_language,
                    original_text=text,
                )
                if self._ai_language_matches(translated_parsed, translated_text, response_language):
                    text, parsed = translated_text, translated_parsed
                    language_mismatch = False
            except Exception as err:
                _LOGGER.debug("AI response language normalization failed: %s", err)

        if mode == "deterministic_ai" and not isinstance(parsed, dict):
            # Some HA AI Task providers return explanatory prose even when asked
            # for JSON-only output. Deterministic+AI remains allocation-neutral.
            parsed = {
                "verdict": "caution",
                "summary": "" if language_mismatch else text[:1200],
                "notes": [],
            }
        display_structured = None if language_mismatch else parsed
        display_text = "" if language_mismatch else text
        return {
            "text": text,
            "structured": parsed,
            "display_text": display_text,
            "display_structured": display_structured,
            "response_language": response_language,
            "language_retry_used": language_retry_used,
            "language_mismatch": language_mismatch,
            "entity_id": selected or None,
            "uses_preferred_entity": not bool(selected),
        }

    @staticmethod
    def _overlap_symbol(value: Any) -> str:
        return str(value or "").strip().upper()

    @classmethod
    def _overlap_aliases(cls, *values: Any) -> set[str]:
        """Return conservative ticker aliases for constituent matching.

        Yahoo search symbols can include an exchange suffix (for example
        ``SAP.DE``) while a fund constituent list can expose the same holding as
        ``SAP``. Exact symbols remain preferred; only a final dot suffix is
        stripped as a secondary alias to avoid broad name-based guessing.
        """
        aliases: set[str] = set()
        for value in values:
            raw = cls._overlap_symbol(value)
            if not raw:
                continue
            aliases.add(raw)
            if "." in raw:
                base, suffix = raw.rsplit(".", 1)
                if base and 1 <= len(suffix) <= 4 and suffix.isalnum():
                    aliases.add(base)
        return aliases

    async def _fund_top_holdings(self, asset: dict[str, Any]) -> list[dict[str, Any]]:
        if str(asset.get("category") or "") not in {"etf", "fund"}:
            return []
        provider = self.providers.get(str(asset.get("provider") or ""))
        getter = getattr(provider, "async_fund_top_holdings", None) if provider else None
        if not callable(getter):
            return []
        try:
            async with self._network_sem:
                rows = await getter(str(asset.get("provider_id") or ""))
            return [dict(row) for row in rows if isinstance(row, dict)]
        except Exception as err:
            _LOGGER.debug("Fund holdings unavailable for %s: %s", asset.get("provider_id"), err)
            return []

    async def _owned_fund_holdings(self, live_holdings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        funds = [h for h in live_holdings if str(h.get("category") or "") in {"etf", "fund"}]
        if not funds:
            return []
        fetched = await asyncio.gather(*(self._fund_top_holdings(fund) for fund in funds))
        return [
            {"asset": fund, "holdings": rows, "known": bool(rows)}
            for fund, rows in zip(funds, fetched, strict=True)
        ]

    async def _candidate_portfolio_overlap(
        self,
        asset: dict[str, Any],
        owned_funds: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Estimate known overlap with ETFs/funds already in the portfolio."""
        category = str(asset.get("category") or "other")
        if category not in {"stock", "etf", "fund"} or not owned_funds:
            return {"known": False, "matched": False, "overlap": 0.0, "sources": [], "kind": None, "method": None}

        if category == "stock":
            candidate_aliases = self._overlap_aliases(asset.get("provider_id"), asset.get("symbol"))
            sources: list[dict[str, Any]] = []
            any_known = False
            for record in owned_funds:
                rows = record.get("holdings") or []
                any_known = any_known or bool(rows)
                for row in rows:
                    if not (candidate_aliases & self._overlap_aliases(row.get("symbol"))):
                        continue
                    weight = max(0.0, min(1.0, float(row.get("weight") or 0.0)))
                    fund = record.get("asset") or {}
                    sources.append({"symbol": fund.get("symbol"), "name": fund.get("name"), "weight": weight})
                    break
            return {
                "known": any_known,
                "matched": bool(sources),
                "overlap": max((float(row.get("weight") or 0.0) for row in sources), default=0.0),
                "sources": sources,
                "kind": "stock_in_owned_fund" if sources else None,
                "method": "yahoo_top_holdings",
            }

        candidate_rows = await self._fund_top_holdings(asset)
        if not candidate_rows:
            return {"known": False, "matched": False, "overlap": 0.0, "sources": [], "kind": "fund_to_fund", "method": "yahoo_top_holdings"}
        candidate_map = {
            self._overlap_symbol(row.get("symbol")): max(0.0, min(1.0, float(row.get("weight") or 0.0)))
            for row in candidate_rows
            if self._overlap_symbol(row.get("symbol"))
        }
        candidate_symbols = set(candidate_map)
        best = 0.0
        sources: list[dict[str, Any]] = []
        candidate_key = self._candidate_key(asset)
        for record in owned_funds:
            fund = record.get("asset") or {}
            if self._candidate_key(fund) == candidate_key:
                continue
            rows = record.get("holdings") or []
            if not rows:
                continue
            owned_map = {
                self._overlap_symbol(row.get("symbol")): max(0.0, min(1.0, float(row.get("weight") or 0.0)))
                for row in rows
                if self._overlap_symbol(row.get("symbol"))
            }
            common = candidate_symbols & set(owned_map)
            if not common:
                continue
            weighted = sum(min(candidate_map[symbol], owned_map[symbol]) for symbol in common)
            # If a provider reports symbols but omits weights, retain a bounded
            # top-holdings set overlap rather than falsely reporting zero.
            if weighted <= 1e-12:
                weighted = len(common) / max(1, min(len(candidate_map), len(owned_map)))
            weighted = max(0.0, min(1.0, weighted))
            best = max(best, weighted)
            sources.append({"symbol": fund.get("symbol"), "name": fund.get("name"), "overlap": weighted})
        return {
            "known": True,
            "matched": bool(sources),
            "overlap": best,
            "sources": sources,
            "kind": "fund_to_fund",
            "method": "yahoo_top_holdings",
        }

    async def _discover_indication_candidates(
        self, base_currency: str, category: str | None, legal_region: str | None = None
    ) -> tuple[list[dict[str, Any]], int]:
        """Build a bounded, category-balanced discovery universe.

        Discovery is intentionally independent from the user's holdings. The
        portfolio is consulted later only for concentration/diversification
        penalties. For broad discovery, candidates are round-robin sampled from
        supported categories so one large equity feed cannot crowd out every
        ETF/crypto/FX candidate before deterministic scoring begins.
        """
        categories = (category,) if category else (
            "etf", "stock", "crypto", "fund", "commodity", "fx", "index"
        )
        per_category_limit = 20 if category else 8

        async def discover_one(provider, cat: str):
            try:
                async with self._network_sem:
                    return list(
                        await provider.async_discover(
                            base_currency, cat, limit=per_category_limit
                        )
                    )
            except Exception as err:
                _LOGGER.debug(
                    "Discovery provider %s/%s failed: %s",
                    provider.provider_id, cat, err,
                )
                return []

        tasks = [
            discover_one(provider, cat)
            for cat in categories
            for provider in self.providers.values()
        ]
        chunks = await asyncio.gather(*tasks)
        buckets: dict[str, list[dict[str, Any]]] = {cat: [] for cat in categories}
        seen: set[tuple[str, str]] = set()
        pool_size = 0
        for chunk in chunks:
            for raw in chunk:
                item = raw.as_dict() if hasattr(raw, "as_dict") else dict(raw)
                if not candidate_region_compatible(item, legal_region):
                    continue
                cat = str(item.get("category") or "other")
                if cat not in buckets:
                    continue
                key = self._candidate_key(item)
                if not all(key) or key in seen:
                    continue
                seen.add(key)
                buckets[cat].append(item)
                pool_size += 1

        if category:
            selected = buckets.get(category, [])[:20]
        else:
            selected = balanced_discovery_sample(buckets, categories, limit=20)
        return selected, pool_size

    async def _async_indication_final_account_snapshot(
        self, user_id: str
    ) -> dict[str, Any]:
        """Read account state after all request-specific asynchronous work.

        Runtime extensions may finish preference persistence before this read.
        Source evidence and the final purchase plan are then checked without
        yielding, so an outer wrapper must not reopen the validated snapshot.
        """
        return await self.store.async_user(user_id)

    async def async_indication(
        self,
        user_id: str,
        *,
        candidates: list[dict[str, Any]] | None = None,
        amount: float | None = None,
        category: str | None = None,
        scope: str | None = None,
        mode: str = "deterministic",
        ai_task_entity_id: str | None = None,
        risk_tolerance: str = "medium",
        horizon: str = "medium",
        strategy: str = "adaptive",
        overlap_policy: str = "penalize",
        overlap_threshold_pct: float = 20.0,
        diversification: str = "medium",
        max_candidate_pct: float | None = None,
        min_confidence_pct: float = 45.0,
        min_cash_reserve_pct: float = 0.0,
        whole_units_only: bool = False,
        whole_unit_categories: list[str] | None = None,
        portfolio_context: str = "use",
        existing_instruments: str = "allow",
        execution_costs: dict[str, Any] | None = None,
        existing_cash: float = 0.0,
        max_drawdown_pct: float | None = None,
        analysis_horizon_weeks: int | None = None,
        response_language: str | None = None,
        progress_callback: Callable[[int, str, dict[str, Any] | None], None] | None = None,
    ) -> dict[str, Any]:
        """Rank candidate buys using explicit horizon/risk/overlap preferences."""

        def emit_progress(percent: int, stage: str, **detail: Any) -> None:
            if progress_callback is None:
                return
            try:
                progress_callback(
                    max(0, min(99, int(percent))),
                    str(stage),
                    detail or None,
                )
            except Exception as err:  # Progress UI must never affect analysis.
                _LOGGER.debug("Investment indication progress callback failed: %s", err)

        emit_progress(5, "starting")
        if mode not in {"deterministic", "deterministic_ai", "full_ai"}:
            raise ValueError("Unsupported indication mode")
        if scope is None:
            scope = "search" if candidates else "discover"
        if scope not in {"discover", "portfolio", "search"}:
            raise ValueError("Unsupported indication candidate scope")
        if risk_tolerance not in {"very_low", "low", "medium", "high", "very_high"}:
            raise ValueError("Unsupported risk tolerance")
        if horizon not in {"very_short", "short", "medium", "long", "very_long"}:
            raise ValueError("Unsupported investment horizon")
        if strategy not in {"adaptive", "balanced", "momentum", "trend", "risk_adjusted", "pullback"}:
            raise ValueError("Unsupported indication strategy")
        if overlap_policy not in {"allow", "penalize", "exclude"}:
            raise ValueError("Unsupported portfolio overlap policy")
        if diversification not in {"low", "medium", "high"}:
            raise ValueError("Unsupported diversification preference")
        portfolio_context = str(portfolio_context or "use").strip().lower()
        existing_instruments = str(existing_instruments or "allow").strip().lower()
        if portfolio_context not in {"use", "ignore"}:
            raise ValueError("Unsupported portfolio context mode")
        if existing_instruments not in {"allow", "exclude"}:
            raise ValueError("Unsupported existing-instrument policy")
        normalized_whole_categories: list[str] = []
        for raw_whole_category in whole_unit_categories or []:
            whole_category = str(raw_whole_category or "").strip().lower()
            if whole_category not in INDICATION_WHOLE_UNIT_CATEGORIES:
                raise ValueError("Unsupported whole-unit investment category")
            if whole_category not in normalized_whole_categories:
                normalized_whole_categories.append(whole_category)
        if whole_units_only:
            normalized_whole_categories = list(INDICATION_WHOLE_UNIT_CATEGORIES)
        whole_unit_categories = normalized_whole_categories
        if amount is not None:
            amount = float(amount)
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("Investment amount must be zero or greater")
        if category is not None and category not in {"crypto", "etf", "stock", "fund", "index", "commodity", "fx", "other"}:
            raise ValueError("Unsupported investment category")
        overlap_threshold_pct = float(overlap_threshold_pct)
        max_candidate_pct = None if max_candidate_pct is None else float(max_candidate_pct)
        min_confidence_pct = float(min_confidence_pct)
        min_cash_reserve_pct = float(min_cash_reserve_pct)
        for value, name in (
            (overlap_threshold_pct, "Overlap threshold"),
            (min_confidence_pct, "Minimum confidence"),
            (min_cash_reserve_pct, "Minimum cash reserve"),
        ):
            if not math.isfinite(value) or value < 0 or value > 100:
                raise ValueError(f"{name} must be between 0 and 100")
        if max_candidate_pct is not None:
            if not math.isfinite(max_candidate_pct) or max_candidate_pct <= 0 or max_candidate_pct > 100:
                raise ValueError("Maximum candidate allocation must be greater than zero and at most 100")
        effective_max_candidate_fraction = (
            DIVERSIFICATION_DEFAULT_MAX_FRACTION[diversification]
            if max_candidate_pct is None
            else max_candidate_pct / 100.0
        )

        user = await self.store.async_user(user_id)
        if not bool(user.get("developer_indicator_unlocked", False)):
            raise ValueError("This function is not enabled for this user")
        if int(user.get("indication_disclaimer_version") or 0) < INDICATION_DISCLAIMER_VERSION:
            raise ValueError("The investment indication legal terms must be acknowledged before analysis")
        accepted_region = str(user.get("indication_disclaimer_region") or "").strip().lower()
        if accepted_region not in INDICATION_LEGAL_REGIONS:
            raise ValueError("A legal region must be selected and accepted before investment indication analysis")

        remembered = self._validated_indication_preferences({
            "scope": scope, "mode": mode, "amount": amount, "category": category,
            "ai_task_entity_id": ai_task_entity_id, "risk_tolerance": risk_tolerance,
            "horizon": horizon, "strategy": strategy, "overlap_policy": overlap_policy,
            "overlap_threshold_pct": overlap_threshold_pct, "diversification": diversification,
            "max_candidate_pct": max_candidate_pct, "min_confidence_pct": min_confidence_pct,
            "min_cash_reserve_pct": min_cash_reserve_pct, "whole_units_only": bool(whole_units_only),
            "whole_unit_categories": list(whole_unit_categories),
            "portfolio_context": portfolio_context, "existing_instruments": existing_instruments,
            "execution_costs": execution_costs, "existing_cash": existing_cash,
            "max_drawdown_pct": max_drawdown_pct, "analysis_horizon_weeks": analysis_horizon_weeks,
        })
        execution_costs = remembered["execution_costs"]
        existing_cash = remembered["existing_cash"]
        max_drawdown_pct = remembered["max_drawdown_pct"]
        analysis_horizon_weeks = remembered["analysis_horizon_weeks"]
        await self.store.async_set_preferences(user_id, indication_preferences=remembered)
        self._cache.clear_prefix(("portfolio", user_id))

        base = self._canonical_currency(user.get("base_currency") or "EUR")
        emit_progress(10, "portfolio_context")
        portfolio = await self.async_portfolio(user_id)
        raw_holdings_snapshot = deepcopy(portfolio.get("holdings"))
        recorded_ledger_fingerprint = portfolio_ledger_fingerprint(raw_holdings_snapshot)
        live_holdings = raw_holdings_snapshot if isinstance(raw_holdings_snapshot, list) else []
        emit_progress(18, "portfolio_context", holdings=len(live_holdings))
        holding_by_key = {self._candidate_key(h): h for h in live_holdings}
        portfolio_total = float(portfolio.get("total") or 0)
        # Context diversification follows economic exposure, not ETF/fund wrapper.
        # It is only a downward user-context constraint; the validated model
        # weights and risk envelope remain the hard upper bounds.
        economic_sleeve_values: dict[str, float] = defaultdict(float)
        for holding in live_holdings:
            classification = classify_economic_exposure(holding)
            if classification["allocatable"]:
                economic_sleeve_values[classification["economic_sleeve"]] += float(
                    holding.get("value") or 0.0
                )
        owned_funds = await self._owned_fund_holdings(live_holdings) if overlap_policy != "allow" else []

        candidate_pool_size = 0
        emit_progress(22, "candidate_search")
        if scope == "discover":
            requested, candidate_pool_size = await self._discover_indication_candidates(base, category, accepted_region)
            source = "discovery_category" if category else "discovery_all"
        elif scope == "portfolio":
            source = "portfolio"
            requested = [
                {
                    "provider": h.get("provider"), "provider_id": h.get("provider_id"),
                    "symbol": h.get("symbol"), "name": h.get("name"),
                    "category": h.get("category"), "currency": h.get("currency") or h.get("quote_currency"),
                    "exchange": h.get("exchange"),
                }
                for h in live_holdings
            ]
            candidate_pool_size = len(requested)
        else:
            source = "search"
            requested = list(candidates or [])
            candidate_pool_size = len(requested)
            if not requested:
                raise ValueError("Current search has no indication candidates")

        emit_progress(28, "candidate_search", candidates=len(requested), pool_size=candidate_pool_size)
        clean: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        for raw in requested:
            if not isinstance(raw, dict):
                continue
            provider = str(raw.get("provider") or "")
            provider_id = str(raw.get("provider_id") or "")
            if provider not in self.providers or not provider_id:
                continue
            key = (provider, provider_id)
            if key in seen:
                continue
            seen.add(key)
            candidate = {
                "provider": provider,
                "provider_id": provider_id,
                "symbol": str(raw.get("symbol") or provider_id),
                "name": str(raw.get("name") or raw.get("symbol") or provider_id),
                "category": str(raw.get("category") or "other"),
                "currency": raw.get("currency"),
                "exchange": raw.get("exchange"),
            }
            # These are user assertions to cross-check, never certification.
            # In particular no nested identity/evidence or 'verified' flag is
            # copied from a websocket/discovery/portfolio candidate.
            for field in ("isin", "share_class", "share_class_currency", "income_treatment", "leverage_factor", "leveraged", "inverse", "high_yield", "replication", "currency_hedged"):
                if field in raw:
                    candidate[field] = raw[field]
            if "distribution_policy" in raw and "income_treatment" not in candidate:
                candidate["income_treatment"] = raw["distribution_policy"]
            if "leverage" in raw and "leverage_factor" not in candidate:
                candidate["leverage_factor"] = raw["leverage"]
            if category and candidate["category"] != category:
                continue
            clean.append(candidate)
            if len(clean) >= 20:
                break
        if not clean:
            raise ValueError("No candidates are available for this indication")

        emit_progress(31, "candidate_checks", candidates=len(clean))
        # V10+ validates economic exposure, not the product wrapper.  Reference
        # series and unknown wrappers stay visible as exclusions but can never
        # reach scoring/allocation.
        excluded_candidates: list[dict[str, Any]] = []
        economically_allocatable: list[dict[str, Any]] = []
        for asset in clean:
            classification = classify_economic_exposure(asset)
            asset.update(classification)
            asset.update(self._economic_classification_metadata(asset, classification))
            if classification["economic_sleeve"] == "nontradable":
                excluded_candidates.append(
                    {
                        "provider": asset["provider"],
                        "provider_id": asset["provider_id"],
                        "symbol": asset["symbol"],
                        "name": asset["name"],
                        "category": asset["category"],
                        "economic_subtype": classification["economic_subtype"],
                        "economic_sleeve": classification["economic_sleeve"],
                        "reason": (
                            "nontradable_reference"
                            if classification["economic_sleeve"] == "nontradable"
                            else "unknown_economic_subtype"
                        ),
                    }
                )
                continue
            economically_allocatable.append(asset)
        clean = economically_allocatable
        if not clean:
            raise ValueError("No economically allocatable candidates are available")

        overlap_rows = await asyncio.gather(*(self._candidate_portfolio_overlap(asset, owned_funds) for asset in clean))
        eligible_assets: list[tuple[dict[str, Any], dict[str, Any]]] = []
        overlap_threshold = overlap_threshold_pct / 100.0
        for asset, overlap in zip(clean, overlap_rows, strict=True):
            should_exclude = False
            if overlap_policy == "exclude" and overlap.get("matched"):
                if overlap.get("kind") == "stock_in_owned_fund":
                    should_exclude = True
                elif float(overlap.get("overlap") or 0.0) >= overlap_threshold:
                    should_exclude = True
            if should_exclude:
                excluded_candidates.append(
                    {
                        "provider": asset["provider"], "provider_id": asset["provider_id"],
                        "symbol": asset["symbol"], "name": asset["name"], "category": asset["category"],
                        "reason": "portfolio_fund_overlap", "overlap": overlap.get("overlap"),
                        "overlap_kind": overlap.get("kind"), "overlap_sources": overlap.get("sources") or [],
                    }
                )
                continue
            eligible_assets.append((asset, overlap))
        if not eligible_assets:
            raise ValueError("All indication candidates were excluded by the portfolio overlap policy")

        history_period = "5y" if horizon in {"long", "very_long"} else "1y"
        # Risk uses daily observations so a provider's weekly opening label
        # cannot shift an exchange's closing return into a different ISO week.
        risk_history_period = "5y_risk"
        risk_fx_history_period = "5y_risk"
        evidence_sources: dict[tuple[str, str], tuple[Quote, list[HistoryPoint], list[HistoryPoint]]] = {}
        emit_progress(35, "market_history", completed=0, total=len(eligible_assets))

        def refresh_evidence(asset: dict[str, Any], at_time: float) -> list[str]:
            source_rows = evidence_sources.get(self._candidate_key(asset))
            if source_rows is None:
                return list(asset.get("input_evidence_blockers") or [])
            source_quote, signal_points, source_risk = source_rows
            checks = dict(asset.get("data_quality") or {})
            checks["quote"] = {
                **(checks.get("quote") or {}),
                **assess_quote_freshness(
                    source_quote.market_time, analysis_time=at_time, category=asset["category"],
                ),
            }
            for role, observations, cadence in (
                ("signal", signal_points, "weekly" if history_period == "5y" else "daily"),
                ("risk", source_risk, "daily"),
            ):
                checks[role] = {
                    **(checks.get(role) or {}),
                    **assess_history_freshness(
                        observations, analysis_time=at_time, category=asset["category"],
                        cadence=cadence, role=role,
                    ),
                }
            for fx_key in ("current_fx", "historical_fx"):
                old_fx = checks.get(fx_key) or {}
                if old_fx.get("source") == "frankfurter":
                    latest = assess_quote_freshness(old_fx.get("source_as_of_ts"), analysis_time=at_time, category="fx")
                    checks[fx_key] = {**old_fx, **latest}
            asset["evidence_as_of_date"] = datetime.fromtimestamp(at_time, UTC).date().isoformat()
            identity = resolve_instrument_identity(
                asset, provider_metadata=asset.get("instrument_metadata"),
                as_of=asset["evidence_as_of_date"],
            )
            asset.update(identity)
            asset["instrument_identity"] = identity
            asset["data_quality"] = checks
            return list(dict.fromkeys([
                *identity["instrument_identity_blockers"],
                *(reason for check in checks.values() for reason in check.get("reasons", [])),
            ]))

        async def evaluate(asset: dict[str, Any], overlap: dict[str, Any]) -> dict[str, Any]:
            asset = dict(asset)
            asset["input_evidence_contract"] = "source-time-and-exact-identity-v1"
            asset["data_quality_eligible"] = False
            asset["instrument_identity_eligible"] = False

            def rejected(
                reasons: list[str], *, quality: dict[str, Any] | None = None,
                detail: str | None = None,
            ) -> dict[str, Any]:
                blockers = list(dict.fromkeys(reasons))
                return {
                    **asset,
                    "score": None, "market_score": None, "confidence": 0.0,
                    "activation": 0.0, "allocation_context_scale": 0.0,
                    "allocation_eligible": False, "label": "caution",
                    "risk_weekly_returns": {}, "risk_history_eligible": False,
                    "risk_history_weeks": 0, "data_quality_eligible": False,
                    "data_quality": quality or {}, "input_evidence_blockers": blockers,
                    "warnings": blockers, "reasons": [],
                    "metrics": {"input_evidence_blockers": blockers, "input_evidence_error": detail},
                    "price": None, "portfolio_price": None,
                    "quote_currency": asset.get("currency"), "portfolio_currency": base,
                }

            try:
                quote = await self._quote(asset)
            except Exception as err:
                return rejected(["quote_unavailable"], detail=str(err)[:300])
            asset["instrument_metadata"] = quote.instrument_metadata
            asset["evidence_as_of_date"] = datetime.fromtimestamp(time.time(), UTC).date().isoformat()
            identity = resolve_instrument_identity(
                asset, provider_metadata=quote.instrument_metadata,
                as_of=asset["evidence_as_of_date"],
            )
            asset.update(identity)
            asset["instrument_identity"] = identity
            quote_quality = assess_quote_freshness(
                quote.market_time, analysis_time=time.time(), category=asset["category"],
            )
            quote_reasons = list(quote_quality["reasons"])
            if (
                isinstance(quote.price, bool) or not isinstance(quote.price, (int, float))
                or not math.isfinite(quote.price) or quote.price <= 0
            ):
                quote_reasons.append("quote_price_invalid")
            if not identity["instrument_identity_eligible"] or quote_reasons:
                return rejected(
                    [*identity["instrument_identity_blockers"], *quote_reasons],
                    quality={"quote": quote_quality},
                )
            # Keep the requested assertions separate from observed metadata;
            # subsequent model passes resolve the same exact identity again.
            asset["instrument_identity_eligible"] = True
            asset["_observed_exchange"] = (quote.instrument_metadata or {}).get("exchange")
            try:
                (
                    (points, model_history_source),
                    (risk_points, risk_history_source),
                ) = await asyncio.gather(
                    self._validated_indication_history(
                        asset, history_period, quote.currency
                    ),
                    self._validated_indication_history(
                        asset, risk_history_period, quote.currency
                    ),
                )
            except Exception as err:
                return rejected(["validated_history_unavailable"], detail=str(err)[:300])
            analysis_time = time.time()
            quality = {
                "quote": assess_quote_freshness(
                    quote.market_time, analysis_time=analysis_time, category=asset["category"],
                ),
                "signal": assess_history_freshness(
                    points, analysis_time=analysis_time, category=asset["category"],
                    cadence="weekly" if history_period == "5y" else "daily", role="signal",
                ),
                "risk": assess_history_freshness(
                    risk_points, analysis_time=analysis_time, category=asset["category"],
                    cadence="daily", role="risk",
                ),
            }
            evidence_blockers = [reason for check in quality.values() for reason in check["reasons"]]
            inception = identity.get("listing_inception") or identity.get("share_class_inception")
            if inception:
                inception_ts = datetime.combine(date.fromisoformat(inception), datetime.min.time(), UTC).timestamp()
                # Exclude every pre-inception observation, including a partial
                # first week labelled by its Monday. The unchanged 52-week gate
                # runs on the remaining exact-share-class data only.
                retained_points = [point for point in points if point.ts >= inception_ts]
                retained_risk = [point for point in risk_points if point.session_date and point.session_date >= inception]
                quality["signal"]["pre_inception_observations_excluded"] = len(points) - len(retained_points)
                quality["risk"]["pre_inception_observations_excluded"] = len(risk_points) - len(retained_risk)
                points, risk_points = retained_points, retained_risk
                if len(points) < 2 or len(risk_points) < 2:
                    evidence_blockers.append("exact_share_class_history_insufficient")
            if evidence_blockers:
                return rejected(evidence_blockers, quality=quality)
            historical_fx_quality: dict[str, Any] = {}
            quality["historical_fx"] = historical_fx_quality
            try:
                risk_points_for_contract = await self._convert_history(
                    list(risk_points),
                    quote.currency,
                    base,
                    risk_fx_history_period,
                    require_fresh=True,
                    evidence=historical_fx_quality,
                )
                risk_weekly_returns = weekly_return_map_from_points(
                    risk_points_for_contract, require_session_dates=True,
                )
            except Exception as err:
                return rejected(["validated_risk_fx_unavailable"], quality=quality, detail=str(err)[:300])
            try:
                fx, fx_quality = await self._validated_indication_fx_rate(quote.currency, base)
            except Exception as err:
                return rejected(["current_fx_unavailable"], quality=quality, detail=str(err)[:300])
            quality["current_fx"] = fx_quality
            # The cutoff is after every awaited source fetch, including FX.
            # A slow second feed must not leave a formerly fresh quote eligible.
            evidence_sources[self._candidate_key(asset)] = (quote, list(points), list(risk_points))
            asset["data_quality"] = quality
            final_blockers = refresh_evidence(asset, time.time())
            if final_blockers:
                return rejected(final_blockers, quality=asset["data_quality"])
            quality = asset["data_quality"]
            asset["data_quality_eligible"] = True
            key = self._candidate_key(asset)
            existing = holding_by_key.get(key) or {}
            holding_value = float(existing.get("value") or 0)
            holding_weight = holding_value / portfolio_total if portfolio_total > 0 else 0.0
            sleeve_value = economic_sleeve_values.get(
                str(asset.get("economic_sleeve") or "unknown"), 0.0
            )
            category_weight = (
                sleeve_value / portfolio_total if portfolio_total > 0 else 0.0
            )
            overlap_score = float(overlap.get("overlap") or 0.0)
            if overlap.get("matched") and overlap_score <= 0:
                overlap_score = 0.15
            # V10/V11/V12c/V13 use one horizon-specific market view for every
            # risk tolerance.  The production scorer therefore runs on the
            # frozen very-high scaffold and the selected user risk enters only
            # in portfolio construction below.
            scaffold = analyze_prices(
                [point.value for point in points], current_price=quote.price,
                category=str(asset.get("category") or "other"),
                holding_weight=holding_weight, category_weight=category_weight,
                risk_tolerance=SIGNAL_SCAFFOLD_RISK,
                horizon=horizon,
                strategy=strategy,
                portfolio_overlap=overlap_score, overlap_policy=overlap_policy,
            ).as_dict()
            deterministic = prepare_scored_candidate(
                scaffold,
                asset,
                risk_weekly_returns,
            )
            deterministic.update(
                {
                    **asset["instrument_identity"],
                    "instrument_identity": asset["instrument_identity"],
                    "instrument_metadata": quote.instrument_metadata,
                    "evidence_as_of_date": asset["evidence_as_of_date"],
                    "input_evidence_contract": asset["input_evidence_contract"],
                    "data_quality_eligible": True,
                    "data_quality": quality,
                    "input_evidence_blockers": [],
                    "provider": asset["provider"], "provider_id": asset["provider_id"],
                    "symbol": asset["symbol"], "name": asset["name"],
                    "category": asset.get("category") or "other", "exchange": asset.get("exchange"),
                    "quote_currency": quote.currency, "portfolio_currency": base,
                    "price": quote.price, "portfolio_price": quote.price * fx,
                    "source": quote.source, "delayed": quote.delayed,
                    "market_time": quote.market_time,
                    "portfolio_overlap": overlap_score,
                    "portfolio_overlap_known": bool(overlap.get("known")),
                    "portfolio_overlap_matched": bool(overlap.get("matched")),
                    "portfolio_overlap_kind": overlap.get("kind"),
                    "portfolio_overlap_method": overlap.get("method"),
                    "portfolio_overlap_sources": overlap.get("sources") or [],
                    "signal_validation": (
                        "v13_validated"
                        if strategy == VALIDATED_SIGNAL_STRATEGY
                        else "strategy_override_not_v13_signal_validated"
                    ),
                    "economic_classification_confidence": asset.get("economic_classification_confidence"),
                    "economic_classification_basis": asset.get("economic_classification_basis"),
                    "product_structure_flags": list(asset.get("product_structure_flags") or []),
                }
            )
            structure_flags = list(asset.get("product_structure_flags") or [])
            if structure_flags:
                deterministic["warnings"] = list(
                    dict.fromkeys([*(deterministic.get("warnings") or []), *structure_flags])
                )
            metrics = dict(deterministic.get("metrics") or {})
            metrics["selected_risk_tolerance"] = risk_tolerance
            metrics["portfolio_economic_sleeve_weight"] = category_weight
            metrics["risk_history_source_period"] = risk_history_period
            metrics["risk_history_source_cadence"] = "daily"
            metrics["risk_week_calendar"] = "provider_trading_session_date"
            metrics["risk_history_observations"] = len(risk_points_for_contract)
            metrics["risk_fx_history_period"] = risk_fx_history_period
            metrics["risk_history_currency"] = base
            metrics["validated_model_history_source"] = model_history_source
            metrics["validated_risk_history_source"] = risk_history_source
            metrics["validated_history_contract"] = "corporate_action_aware"
            deterministic["metrics"] = metrics
            return deterministic

        completed_evaluations = 0

        async def evaluate_with_progress(asset: dict[str, Any], overlap: dict[str, Any]) -> dict[str, Any]:
            nonlocal completed_evaluations
            try:
                return await evaluate(asset, overlap)
            finally:
                completed_evaluations += 1
                total = max(1, len(eligible_assets))
                percent = 35 + round(38 * completed_evaluations / total)
                emit_progress(
                    min(73, percent),
                    "market_history",
                    completed=completed_evaluations,
                    total=len(eligible_assets),
                )

        evaluated = await asyncio.gather(*(evaluate_with_progress(asset, overlap) for asset, overlap in eligible_assets), return_exceptions=True)
        results: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for (asset, _overlap), value in zip(eligible_assets, evaluated, strict=True):
            if isinstance(value, Exception):
                errors.append({"symbol": str(asset.get("symbol") or ""), "error": str(value)})
            else:
                results.append(value)
        if not results:
            raise ValueError("Market history is unavailable for all indication candidates")

        # Independently validate every existing positive position, including
        # holdings excluded from this purchase candidate set. Generic portfolio
        # prices/FX and display-name classifications cannot certify this gate.
        # Display aggregates may survive a market/FX timeout. Independently
        # reconstruct personal units from the immutable local ledger.
        existing_positions: list[dict[str, Any]] = []
        evaluated_by_key = {self._candidate_key(item): item for item in results}
        position_requests: list[tuple[dict[str, Any], float, dict[str, Any]]] = []

        def position_from_evaluated(
            asset: dict[str, Any], quantity: float,
            quantity_evidence: dict[str, Any], evaluated: dict[str, Any],
        ) -> dict[str, Any]:
            # A shared provider ID permits source reuse, not reuse of another
            # record's identity assertions. Validate every held record against
            # the actual observed metadata, including same-key duplicates.
            identity = resolve_instrument_identity(
                asset, provider_metadata=evaluated.get("instrument_metadata"),
                as_of=evaluated.get("evidence_as_of_date"),
            )
            blockers = list(dict.fromkeys([
                *(evaluated.get("input_evidence_blockers") or []),
                *identity["instrument_identity_blockers"],
            ]))
            position = {
                **evaluated, **asset, **identity,
                "instrument_identity": identity,
                "quantity": quantity,
                "position_quantity_evidence": quantity_evidence,
                "input_evidence_contract": "source-time-and-exact-identity-v1",
                "input_evidence_blockers": blockers,
                "data_quality_eligible": (
                    evaluated.get("data_quality_eligible") is True
                    and identity["instrument_identity_eligible"] is True
                ),
            }
            if not identity["instrument_identity_eligible"]:
                position.update(allocation_eligible=False, activation=0.0, label="caution")
                position["warnings"] = list(dict.fromkeys([
                    *(evaluated.get("warnings") or []), *blockers,
                ]))
            return position

        if portfolio_context == "use":
            quantity_as_of = datetime.fromtimestamp(time.time(), dt_util.now().tzinfo or UTC)
            for holding in live_holdings:
                quantity_evidence = position_quantity_evidence(holding, as_of=quantity_as_of)
                quantity = quantity_evidence["quantity"]
                if quantity_evidence["status"] == "verified" and quantity == 0:
                    continue
                position_asset = {
                    key: holding.get(key)
                    for key in ("provider", "provider_id", "symbol", "name", "category", "exchange", "isin", "share_class", "share_class_currency", "income_treatment", "leverage_factor", "leveraged", "inverse", "high_yield", "replication", "currency_hedged")
                    if holding.get(key) is not None
                }
                position_asset["currency"] = holding.get("quote_currency") or holding.get("currency")
                if quantity_evidence["status"] != "verified":
                    existing_positions.append({
                        **position_asset, "quantity": None,
                        "position_quantity_evidence": quantity_evidence,
                        "data_quality_eligible": False, "instrument_identity_eligible": False,
                        "input_evidence_contract": "source-time-and-exact-identity-v1",
                        "input_evidence_blockers": quantity_evidence["reasons"],
                    })
                    continue
                key = self._candidate_key(position_asset)
                if key in evaluated_by_key:
                    existing_positions.append(position_from_evaluated(
                        position_asset, quantity, quantity_evidence, evaluated_by_key[key],
                    ))
                else:
                    position_requests.append((position_asset, quantity, quantity_evidence))
            if position_requests:
                emit_progress(74, "portfolio_context", holdings=len(position_requests))
                unique_requests = {self._candidate_key(asset): asset for asset, _, _ in position_requests}
                position_results = await asyncio.gather(
                    *(evaluate(asset, {}) for asset in unique_requests.values()), return_exceptions=True,
                )
                for key, position_result in zip(unique_requests, position_results, strict=True):
                    if isinstance(position_result, Exception):
                        evaluated_by_key[key] = {
                            **unique_requests[key], "data_quality_eligible": False,
                            "instrument_identity_eligible": False,
                            "input_evidence_contract": "source-time-and-exact-identity-v1",
                            "input_evidence_blockers": ["existing_position_evidence_unavailable"],
                        }
                    else:
                        evaluated_by_key[key] = position_result
                existing_positions.extend(
                    position_from_evaluated(
                        asset, quantity, quantity_evidence,
                        evaluated_by_key[self._candidate_key(asset)],
                    )
                    for asset, quantity, quantity_evidence in position_requests
                )
        evidence_as_of = time.time()
        for item in [*results, *existing_positions]:
            if not item.get("data_quality_eligible"):
                continue
            blockers = refresh_evidence(item, evidence_as_of)
            if blockers:
                item.update(data_quality_eligible=False, allocation_eligible=False,
                            activation=0.0, label="caution", input_evidence_blockers=blockers)
                item["warnings"] = list(dict.fromkeys([*(item.get("warnings") or []), *blockers]))
        emit_progress(76, "scoring", evaluated=len(results), errors=len(errors))
        attach_relative_strength(results)
        results.sort(
            key=lambda item: (
                float(item.get("score") or 0),
                float(item.get("relative_strength") if item.get("relative_strength") is not None else -1),
                float(item.get("confidence") or 0),
            ),
            reverse=True,
        )
        emit_progress(82, "risk_allocation", candidates=len(results))
        exact_weighted, risk_meta = validated_exact_weights(results, risk_tolerance)
        constrained_weighted, constraint_meta = apply_downward_weight_constraints(
            exact_weighted,
            risk=risk_tolerance,
            min_confidence=min_confidence_pct / 100.0,
            max_candidate_fraction=effective_max_candidate_fraction,
            minimum_cash_reserve_fraction=min_cash_reserve_pct / 100.0,
        )

        exact_by_key = {
            self._candidate_key(item): float(weight)
            for item, weight in exact_weighted
        }
        constrained_by_key = {
            self._candidate_key(item): float(weight)
            for item, weight in constrained_weighted
        }
        prepared_by_key = {
            self._candidate_key(item): item
            for item in (risk_meta.get("candidates") or [])
        }
        for item in results:
            key = self._candidate_key(item)
            prepared = prepared_by_key.get(key) or {}
            for field in (
                "economic_subtype",
                "economic_sleeve",
                "activation",
                "risk_history_weeks",
                "risk_history_eligible",
            ):
                if field in prepared:
                    item[field] = prepared[field]
            item["allocation_weight_exact_validated"] = exact_by_key.get(key, 0.0)
            item["allocation_weight_after_constraints"] = constrained_by_key.get(key, 0.0)
            sleeve = str(item.get("economic_sleeve") or "unknown")
            sleeve_cap = float(
                ECONOMIC_SLEEVE_CAPS[risk_tolerance].get(sleeve, 0.0)
            )
            item["economic_sleeve_cap"] = sleeve_cap
            item["allocation_eligible"] = constrained_by_key.get(key, 0.0) > 0.0
            metrics = dict(item.get("metrics") or {})
            metrics["signal_scaffold_suitability_eligible"] = metrics.get(
                "suitability_eligible"
            )
            metrics["signal_scaffold_suitability_blockers"] = list(
                metrics.get("suitability_blockers") or []
            )
            metrics["risk_tolerance"] = risk_tolerance
            metrics["selected_risk_tolerance"] = risk_tolerance
            metrics["economic_sleeve_cap"] = sleeve_cap
            metrics["portfolio_volatility_target"] = PORTFOLIO_VOL_TARGET[
                risk_tolerance
            ]
            metrics["portfolio_weekly_es95_target"] = (
                PORTFOLIO_WEEKLY_ES95_TARGET[risk_tolerance]
            )
            suitability_blockers: list[str] = list(item.get("input_evidence_blockers") or [])
            if sleeve_cap <= 0.0:
                suitability_blockers.append(
                    "economic_sleeve_not_allowed_for_selected_risk"
                )
            if not bool(item.get("risk_history_eligible")):
                suitability_blockers.append("validated_risk_history_insufficient")
            metrics["suitability_eligible"] = not suitability_blockers
            metrics["suitability_blockers"] = suitability_blockers
            item["market_label"] = item.get("label")
            if suitability_blockers:
                item["label"] = "caution"
            # Legacy consumers may still read this field.  It now deliberately
            # reflects the validated economic sleeve instead of wrapper type.
            metrics["category_cap_fraction"] = sleeve_cap
            item["metrics"] = metrics
            warnings = [
                str(value)
                for value in (item.get("warnings") or [])
                if str(value) != "validated_risk_history_insufficient"
            ]
            warnings.extend(suitability_blockers)
            item["warnings"] = list(dict.fromkeys(warnings))

        if amount is None:
            for item in results:
                item["suggested_amount"] = None
                item["suggested_units"] = None
                item["whole_units_only"] = bool(whole_units_only or str(item.get("category") or "other") in whole_unit_categories)
            allocation = {
                "budget": None,
                "deployed": None,
                "cash_reserve": None,
                "deployment_fraction": None,
            }
        elif amount <= 0:
            for item in results:
                item["suggested_amount"] = 0.0
                item["suggested_units"] = 0.0
                item["whole_units_only"] = bool(whole_units_only or str(item.get("category") or "other") in whole_unit_categories)
            allocation = {
                "budget": round(amount, 2),
                "deployed": 0.0,
                "cash_reserve": round(amount, 2),
                "deployment_fraction": 0.0,
            }
        else:
            results, projection_meta = production_projection(
                results,
                constrained_weighted,
                risk_tolerance,
                amount,
                max_candidate_fraction=effective_max_candidate_fraction,
                max_candidate_fraction_is_hard=max_candidate_pct is not None,
                whole_units_only=whole_units_only,
                whole_unit_categories=whole_unit_categories,
            )
            allocation = {
                "budget": round(amount, 2),
                "deployed": projection_meta["deployed"],
                "cash_reserve": projection_meta["cash_reserve"],
                "deployment_fraction": projection_meta["deployment_fraction"],
                "projection": projection_meta,
            }

        allocation.update(
            {
                "construction": "v13_validated_global_discrete_lot_projection",
                "signal_scaffold_risk": SIGNAL_SCAFFOLD_RISK,
                "signal_strategy_validation": (
                    "v13_validated"
                    if strategy == VALIDATED_SIGNAL_STRATEGY
                    else "strategy_override_not_v13_signal_validated"
                ),
                "risk_tolerance": risk_tolerance,
                "economic_sleeve_caps": dict(ECONOMIC_SLEEVE_CAPS[risk_tolerance]),
                "portfolio_volatility_target": PORTFOLIO_VOL_TARGET[risk_tolerance],
                "portfolio_weekly_es95_target": PORTFOLIO_WEEKLY_ES95_TARGET[risk_tolerance],
                "risk_scale": risk_meta.get("risk_scale"),
                "pre_risk": risk_meta.get("pre"),
                "post_risk": risk_meta.get("post"),
                "constraints": constraint_meta,
                "max_candidate_fraction": effective_max_candidate_fraction,
                "candidate_cap_is_explicit": max_candidate_pct is not None,
                "minimum_cash_reserve_fraction": min_cash_reserve_pct / 100.0,
                "minimum_confidence": min_confidence_pct / 100.0,
                "input_evidence_contract": "source-time-and-exact-identity-v1",
                "instrument_identity_policy": IDENTITY_POLICY_VERSION,
                "diversification": diversification,
                "whole_units_only": bool(whole_units_only),
                "whole_unit_categories": list(whole_unit_categories),
                "risk_after_constraints": constraint_meta.get(
                    "post_constraint_risk"
                ),
                "risk_after_projection": (
                    allocation.get("projection", {}).get("post_discrete_risk")
                    if isinstance(allocation.get("projection"), dict)
                    else None
                ),
            }
        )

        ledger_changed_during_analysis = False
        portfolio_snapshot_issue = None
        purchase_search_selections: dict[bool, tuple[tuple[Any, ...], dict[str, Any]]] = {}
        purchase_plan_explanations: dict[bool, dict[str, Any]] = {}

        async def finalize_portfolio_plan(*, ai: bool = False, diagnostics: bool = False) -> None:
            nonlocal results, allocation, ai_allocation
            def calculate_plan():
                return finalize_purchase_plan(
                    results, amount, risk_tolerance,
                    existing_positions=existing_positions,
                    existing_cash=existing_cash if portfolio_context == "use" else 0.0,
                    execution_costs=execution_costs,
                    max_drawdown_loss=max_drawdown_pct / 100.0 if max_drawdown_pct is not None else None,
                    minimum_cash_reserve_fraction=min_cash_reserve_pct / 100.0,
                    max_candidate_fraction=effective_max_candidate_fraction,
                    # A failed account snapshot must also block purchase-only scope.
                    # Its sentinel is the only position when holdings were ignored.
                    portfolio_context="use" if portfolio_snapshot_issue else portfolio_context,
                    as_of=datetime.fromtimestamp(evidence_as_of, UTC).date(),
                    horizon_weeks=analysis_horizon_weeks,
                    amount_key="ai_suggested_amount" if ai else "suggested_amount",
                    units_key="ai_suggested_units" if ai else "suggested_units",
                    bootstrap_repetitions=128 if diagnostics else 0,
                )
            if diagnostics:
                # Keep the final verification after the last source/ledger read
                # synchronous: adding an await there would reopen that snapshot.
                rows, final_meta = calculate_plan()
            else:
                # Searching combinations is pure work and can take about a
                # second on large inputs. Home Assistant stays responsive; the
                # existing final source/ledger checks follow this awaited job.
                rows, final_meta = await self.hass.async_add_executor_job(calculate_plan)
            final_meta["portfolio_risk"]["scope"] = "complete_portfolio" if portfolio_context == "use" else "new_contribution_only"
            final_meta["portfolio_risk"]["existing_position_issues"] = [
                {"symbol": position.get("symbol"), "provider": position.get("provider"),
                 "provider_id": position.get("provider_id"),
                 "reasons": list(dict.fromkeys([
                     *(position.get("position_quantity_evidence", {}).get("reasons") or []),
                     *(position.get("input_evidence_blockers") or []),
                 ])) or ["existing_position_evidence_unavailable"]}
                for position in existing_positions
                if position.get("position_quantity_evidence", {}).get("status") != "verified"
                or position.get("data_quality_eligible") is not True
                or position.get("instrument_identity_eligible") is not True
            ]
            final_meta["portfolio_risk"]["ledger_changed_during_analysis"] = ledger_changed_during_analysis
            final_meta["portfolio_risk"]["portfolio_snapshot_issue"] = portfolio_snapshot_issue
            search = final_meta.get("purchase_search")
            if isinstance(search, dict):
                # Rechecking a selected plan sees narrower ceilings. Preserve
                # the original search's scope/completeness only while the
                # selected purchases and source evidence remain unchanged.
                # Otherwise a bounded all-zero result could appear exhaustive
                # merely because the second pass has no positive inputs left.
                prefix = "ai_" if ai else ""
                selection = tuple(sorted(
                    (str(row.get("provider") or ""), str(row.get("provider_id") or ""),
                     str(row.get("symbol") or ""), row.get(f"{prefix}suggested_amount"),
                     row.get(f"{prefix}suggested_units"))
                    for row in rows
                ))
                previous_key = ai
                previous = purchase_search_selections.get(ai)
                if ai and previous is None:
                    deterministic = purchase_search_selections.get(False)
                    if deterministic is not None and deterministic[0] == selection:
                        # AI that leaves every deterministic amount/unit intact
                        # also leaves that search's scope and evidence intact.
                        previous_key, previous = False, deterministic
                final_meta["purchase_search_verification"] = dict(search)
                if (
                    previous is not None and previous[0] == selection
                    and not portfolio_snapshot_issue and not final_evidence_changed
                    and final_meta["portfolio_risk"]["status"] in {
                        "within_limits", "existing_breach_not_worsened",
                    }
                ):
                    final_meta["purchase_search"] = dict(previous[1])
                    explanation = purchase_plan_explanations[previous_key]
                    for target, key, recorded in (
                        (final_meta["execution_costs"], "reasons", explanation["cost_reasons"]),
                        (final_meta["portfolio_risk"], "blockers", explanation["risk_blockers"]),
                    ):
                        target[key] = list(dict.fromkeys([*(target.get(key) or []), *recorded]))
                    for row in rows:
                        identity = (str(row.get("provider") or ""), str(row.get("provider_id") or ""),
                                    str(row.get("symbol") or ""))
                        if row.get(f"{prefix}suggested_amount") == 0:
                            for suffix, recorded in explanation["rows"].get(identity, {}).items():
                                key = f"{prefix}{suffix}"
                                row[key] = list(dict.fromkeys([*(row.get(key) or []), *recorded]))
                else:
                    purchase_search_selections[ai] = (selection, dict(search))
                    purchase_plan_explanations[ai] = {
                        "cost_reasons": list(final_meta["execution_costs"].get("reasons") or []),
                        "risk_blockers": list(final_meta["portfolio_risk"].get("blockers") or []),
                        "rows": {
                            (str(row.get("provider") or ""), str(row.get("provider_id") or ""),
                             str(row.get("symbol") or "")): {
                                suffix: list(row.get(f"{prefix}{suffix}") or [])
                                for suffix in ("execution_cost_blockers", "portfolio_risk_blockers")
                            } for row in rows
                        },
                    }
            results = rows
            if ai:
                ai_allocation = {**(ai_allocation or {}), **final_meta}
            else:
                allocation.update(final_meta)

        # AI sees the affordable, full-portfolio constrained purchase ceilings.
        ai_allocation = None
        final_evidence_changed = False
        await finalize_portfolio_plan()

        emit_progress(89, "risk_allocation", candidates=len(results))
        ai_review = None
        ai_allocation = None
        if mode != "deterministic":
            emit_progress(92, "ai_review")
            ai_review = await self._ai_indication_review(
                user_id,
                mode=mode,
                ai_task_entity_id=ai_task_entity_id,
                language=str(response_language or user.get("language") or DEFAULT_UI_LANGUAGE),
                amount=amount,
                category=category,
                risk_tolerance=risk_tolerance,
                horizon=horizon,
                strategy=strategy,
                overlap_policy=overlap_policy,
                diversification=diversification,
                max_candidate_pct=max_candidate_pct,
                min_confidence_pct=min_confidence_pct,
                min_cash_reserve_pct=min_cash_reserve_pct,
                whole_units_only=whole_units_only,
                whole_unit_categories=whole_unit_categories,
                results=results,
            )
            structured = (ai_review or {}).get("structured") or {}
            if mode == "deterministic_ai" and isinstance(structured, dict):
                verdict = str(structured.get("verdict") or "caution").strip().lower()
                structured["verdict"] = verdict if verdict in {"approve", "caution", "reject"} else "caution"
                notes = structured.get("notes")
                structured["notes"] = [str(note)[:300] for note in notes[:12]] if isinstance(notes, list) else []
                structured["summary"] = str(structured.get("summary") or "")[:1200]
            if mode == "full_ai":
                if isinstance(structured, dict):
                    structured["summary"] = str(structured.get("summary") or "")[:1200]
                ranking = structured.get("ranking") if isinstance(structured, dict) else None
                if self._ai_ranking_usable(ranking, results):
                    ai_allocation = clamp_ai_ranking_to_deterministic(
                        results,
                        ranking,
                        amount,
                        risk=risk_tolerance,
                        whole_units_only=whole_units_only,
                        whole_unit_categories=whole_unit_categories,
                    )
                    if bool((ai_review or {}).get("language_mismatch")):
                        for item in results:
                            item["ai_reason"] = ""
                    results.sort(
                        key=lambda item: (
                            item.get("ai_score") is not None,
                            float(item.get("ai_score") if item.get("ai_score") is not None else item.get("score") or 0),
                        ),
                        reverse=True,
                    )
                else:
                    ai_allocation = self._deterministic_ai_fallback(results, allocation)
                    if ai_review is not None:
                        ai_review["fallback_to_deterministic"] = True
                        ai_review["fallback_reason"] = "unusable_ai_ranking"
            emit_progress(96, "ai_review")

        emit_progress(98, "finalizing")
        try:
            current_user = await self._async_indication_final_account_snapshot(user_id)
            if self._canonical_currency(current_user.get("base_currency") or "EUR") != base:
                ledger_changed_during_analysis = True
                portfolio_snapshot_issue = "portfolio_currency_changed_during_analysis"
            elif portfolio_context == "use":
                current_fingerprint = portfolio_ledger_fingerprint(current_user.get("holdings"))
                if recorded_ledger_fingerprint is None or current_fingerprint is None:
                    portfolio_snapshot_issue = "portfolio_ledger_snapshot_unavailable"
                elif current_fingerprint != recorded_ledger_fingerprint:
                    ledger_changed_during_analysis = True
                    portfolio_snapshot_issue = "portfolio_ledger_changed_during_analysis"
        except Exception:
            portfolio_snapshot_issue = "portfolio_ledger_snapshot_unavailable"
        if portfolio_snapshot_issue:
            # An unknown sentinel prevents the pure gate from certifying an
            # obsolete ownership snapshot, including initially empty books.
            existing_positions.append({
                "symbol": "Portfolio", "provider": "internal", "provider_id": "portfolio_snapshot",
                "quantity": None, "data_quality_eligible": False,
                "instrument_identity_eligible": False,
                "input_evidence_contract": "source-time-and-exact-identity-v1",
                "input_evidence_blockers": [portfolio_snapshot_issue],
                "position_quantity_evidence": {"status": "unknown", "reasons": [portfolio_snapshot_issue]},
            })
        # AI latency and selective purchase reductions cannot invalidate source
        # evidence or remove a hedge without another complete portfolio check.
        evidence_as_of = time.time()
        final_evidence_changed = False
        for item in [*results, *existing_positions]:
            if item.get("data_quality_eligible") is True:
                blockers = refresh_evidence(item, evidence_as_of)
                if blockers:
                    final_evidence_changed = True
                    item.update(data_quality_eligible=False, allocation_eligible=False,
                                activation=0.0, label="caution", input_evidence_blockers=blockers)
                    item["warnings"] = list(dict.fromkeys([*(item.get("warnings") or []), *blockers]))
        if portfolio_snapshot_issue or final_evidence_changed:
            ai_review = None
            for item in results:
                if mode == "full_ai":
                    item.update(ai_score=None, ai_reason="", ai_action="watch")
        await finalize_portfolio_plan(diagnostics=True)
        if mode == "full_ai":
            if amount is not None:
                for item in results:
                    for key in ("suggested_amount", "suggested_units"):
                        item[f"ai_{key}"] = min(
                            float(item.get(f"ai_{key}") or 0.0),
                            float(item.get(key) or 0.0),
                        )
            await finalize_portfolio_plan(ai=True, diagnostics=True)
        if (whole_units_only or whole_unit_categories) and amount is not None:
            unit_key = "ai_suggested_units" if mode == "full_ai" else "suggested_units"
            for item in results:
                if bool(item.get("whole_units_only")):
                    item["whole_unit_selected"] = float(item.get(unit_key) or 0.0) >= 1.0

        return {
            "mode": mode,
            "scope": scope,
            "source": source,
            "candidate_pool_size": candidate_pool_size,
            "selected_candidate_count": len(clean),
            "overlap_eligible_candidate_count": len(eligible_assets),
            "excluded_candidate_count": len(excluded_candidates),
            "evaluated_candidate_count": len(results),
            "amount": amount,
            "category": category,
            "portfolio_currency": base,
            "method": INDICATION_METHOD,
            "preferences": {
                "risk_tolerance": risk_tolerance,
                "horizon": horizon,
                "history_period": history_period,
                "risk_history_period": risk_history_period,
                "risk_history_cadence": "daily",
                "validated_history_contract": "corporate_action_aware",
                "strategy": strategy,
                "overlap_policy": overlap_policy,
                "overlap_threshold_pct": overlap_threshold_pct,
                "diversification": diversification,
                "max_candidate_pct": max_candidate_pct,
                "effective_max_candidate_pct": round(effective_max_candidate_fraction * 100.0, 2),
                "candidate_cap_is_explicit": max_candidate_pct is not None,
                "min_confidence_pct": min_confidence_pct,
                "min_cash_reserve_pct": min_cash_reserve_pct,
                "whole_units_only": bool(whole_units_only),
                "whole_unit_categories": list(whole_unit_categories),
                "ai_task_entity_id": ai_task_entity_id,
                "ai_uses_home_assistant_preferred": not bool(str(ai_task_entity_id or "").strip()),
                "portfolio_context": portfolio_context,
                "existing_instruments": existing_instruments,
                "execution_costs": execution_costs,
                "existing_cash": existing_cash,
                "max_drawdown_pct": max_drawdown_pct,
                "analysis_horizon_weeks": analysis_horizon_weeks,
            },
            "results": results,
            "excluded_candidates": excluded_candidates,
            "errors": errors,
            "allocation": allocation,
            "ai_allocation": ai_allocation,
            "ai_review": ai_review,
            "generated_at": int(time.time()),
            "evidence_as_of": int(evidence_as_of),
        }

    async def _history(self, holding: dict[str, Any], period: str) -> list[HistoryPoint]:
        strict_identity = bool(holding.get("input_evidence_contract"))
        key = ("history", holding["provider"], holding["provider_id"], period)
        if strict_identity:
            key = ("history_source_identity_v1", holding["provider"], holding["provider_id"], period,
                   holding.get("currency"), holding.get("_observed_exchange"), holding.get("category"))
        cached = self._cache.get(key, DEFAULT_HISTORY_CACHE_SECONDS)
        if cached is not None:
            return [HistoryPoint(**x) for x in cached]
        provider_name = str(holding.get("provider") or "")
        provider = self.providers.get(provider_name)
        if provider is None:
            if strict_identity:
                raise ProviderError("Indication history provider unavailable")
            if provider_name not in {"twelve_data", "alpha_vantage"}:
                raise ProviderError(f"Unsupported provider {provider_name}")
            points = await self._fallback_paid_history(holding, period, ProviderError(f"{provider_name} is not configured"))
        else:
            try:
                async with self._network_sem:
                    if strict_identity and provider_name == "yahoo":
                        points = list(await provider.async_history(
                            holding["provider_id"], period, require_exact_symbol=True,
                            expected_currency=(holding.get("instrument_metadata") or {}).get("currency"),
                            expected_exchange=holding.get("_observed_exchange"),
                            expected_category=holding.get("category"),
                        ))
                    elif strict_identity and provider_name == "twelve_data":
                        points = list(await provider.async_history(
                            holding["provider_id"], period,
                            expected_metadata=holding.get("instrument_metadata"),
                        ))
                    else:
                        points = list(await provider.async_history(holding["provider_id"], period))
            except Exception as first_err:
                if strict_identity:
                    # A generic availability fallback is not evidence of the
                    # same instrument/venue. The indicated candidate abstains.
                    raise
                if provider_name == "yahoo":
                    async with self._network_sem:
                        points = list(await self.stooq.async_history(holding["provider_id"], period))
                elif provider_name == "kraken":
                    # Kraken's OHLC endpoint is intentionally bounded. Use Yahoo's no-key
                    # chart history for long crypto ranges when a conventional pair exists.
                    symbol = holding.get("symbol", "")
                    if "/" not in symbol:
                        raise first_err
                    base, quote = symbol.split("/", 1)
                    async with self._network_sem:
                        points = list(await self.yahoo.async_history(f"{base}-{quote}", period))
                elif provider_name in {"twelve_data", "alpha_vantage"}:
                    points = await self._fallback_paid_history(holding, period, first_err)
                else:
                    raise first_err
        self._cache.set(key, [x.as_dict() for x in points])
        return points

    async def _validated_indication_history(
        self,
        holding: dict[str, Any],
        period: str,
        expected_currency: str,
    ) -> tuple[list[HistoryPoint], str]:
        """Return only history compatible with the V13 validated input contract."""
        provider_name = str(holding.get("provider") or "")
        provider_id = str(holding.get("provider_id") or "")
        category = str(holding.get("category") or "other").lower()
        cache_key = (
            "validated_indication_history_source_identity_v3",
            provider_name,
            provider_id,
            period,
            str(expected_currency or "").strip(),
            str(holding.get("_observed_exchange") or ""),
            category,
        )
        cached = self._cache.get(cache_key, DEFAULT_HISTORY_CACHE_SECONDS)
        if cached is not None:
            return (
                [HistoryPoint(**row) for row in cached["points"]],
                str(cached["source"]),
            )

        if category == "crypto":
            points = await self._history(holding, period)
            source = f"{provider_name}:corporate_action_neutral_crypto"
            if period == "5y_risk":
                source += ":daily_sessions"
            self._cache.set(
                cache_key,
                {"source": source, "points": [point.as_dict() for point in points]},
            )
            return points, source

        if category not in {"stock", "etf", "fund"}:
            raise ProviderError(
                "Validated adjusted history is unavailable for this "
                f"investment category: {category}"
            )

        provider = self.providers.get(provider_name)
        first_err: Exception | None = None
        if provider is not None:
            try:
                async with self._network_sem:
                    if provider_name == "yahoo":
                        points = list(
                            await self.yahoo.async_adjusted_history(
                                provider_id,
                                period,
                                expected_currency=expected_currency,
                                require_exact_symbol=True,
                                expected_exchange=holding.get("_observed_exchange"),
                                expected_category=category,
                            )
                        )
                    else:
                        points = list(
                            await provider.async_adjusted_history(provider_id, period)
                        )
                source = f"{provider_name}:split_dividend_adjusted"
                if period == "5y_risk":
                    source += ":daily_sessions"
                self._cache.set(
                    cache_key,
                    {"source": source, "points": [point.as_dict() for point in points]},
                )
                return points, source
            except Exception as err:
                first_err = err

        # No exchange suffix/listing is guessed. The fallback is accepted only
        # when Yahoo resolves the exact same symbol and quote currency.
        if provider_name != "yahoo":
            symbol = str(holding.get("symbol") or "").strip()
            if symbol:
                try:
                    expected_exchange = holding.get("_observed_exchange")
                    if not expected_exchange:
                        raise ProviderError("Adjusted-history fallback exchange identity unavailable")
                    async with self._network_sem:
                        points = list(
                            await self.yahoo.async_adjusted_history(
                                symbol,
                                period,
                                expected_currency=expected_currency,
                                require_exact_symbol=True,
                                expected_exchange=expected_exchange,
                                expected_category=category,
                            )
                        )
                    source = "yahoo:split_dividend_adjusted_exact_symbol_fallback"
                    if period == "5y_risk":
                        source += ":daily_sessions"
                    self._cache.set(
                        cache_key,
                        {"source": source, "points": [point.as_dict() for point in points]},
                    )
                    return points, source
                except Exception as fallback_err:
                    if first_err is None:
                        first_err = fallback_err

        detail = str(first_err or "no compatible adjusted source")
        raise ProviderError(
            "V13-compatible split/dividend-adjusted history is unavailable "
            f"for {holding.get('symbol') or provider_id}: {detail}"
        )

    async def _fallback_paid_history(
        self, holding: dict[str, Any], period: str, first_err: Exception
    ) -> list[HistoryPoint]:
        """Use existing no-key history as a continuity fallback for paid holdings."""
        symbol = str(holding.get("symbol") or "").strip()
        if not symbol:
            raise ProviderError(str(first_err)) from first_err
        yahoo_symbol = symbol.replace("/", "-") if str(holding.get("category") or "") == "crypto" else symbol
        try:
            async with self._network_sem:
                return list(await self.yahoo.async_history(yahoo_symbol, period))
        except Exception:
            try:
                async with self._network_sem:
                    return list(await self.stooq.async_history(symbol, period))
            except Exception:
                raise ProviderError(str(first_err)) from first_err

    async def _convert_history(
        self, points: list[HistoryPoint], currency: str, base: str, period: str,
        *, require_fresh: bool = False, evidence: dict[str, Any] | None = None,
    ) -> list[HistoryPoint]:
        norm_currency, scale = self._normalize_currency(currency)
        norm_base, _ = self._normalize_currency(base)
        if norm_currency == norm_base:
            if evidence is not None:
                evidence.update(eligible=True, reasons=[], source="same_currency_unit_conversion")
            return [HistoryPoint(p.ts, p.value * scale, session_date=getattr(p, "session_date", None)) for p in points]
        fx_key = ("fx_history", norm_currency, norm_base, period)
        if require_fresh:
            # Grouped rates can label aggregate weeks by their start. A
            # separate raw daily cache prevents their use as observed dates.
            fx_key = ("fx_history_observed_daily_v1", norm_currency, norm_base, period)
        cached_fx = self._cache.get(fx_key, DEFAULT_HISTORY_CACHE_SECONDS)
        if cached_fx is not None:
            fx_points = [HistoryPoint(**row) for row in cached_fx]
        else:
            lock_key = (norm_currency, norm_base, period, require_fresh)
            lock = self._fx_history_locks.setdefault(lock_key, asyncio.Lock())
            async with lock:
                cached_fx = self._cache.get(
                    fx_key, DEFAULT_HISTORY_CACHE_SECONDS
                )
                if cached_fx is not None:
                    fx_points = [HistoryPoint(**row) for row in cached_fx]
                else:
                    try:
                        async with self._network_sem:
                            fx_points = list(
                                await self.frankfurter.async_history(
                                    f"{norm_currency}/{norm_base}", period,
                                    **({"raw_daily": True} if require_fresh else {}),
                                )
                            )
                    except Exception as err:
                        # Never paint foreign-currency history using today's FX.
                        # The validated allocator fails closed when this risk feed
                        # is unavailable instead of inventing a conversion.
                        raise ProviderError(
                            f"Historical FX unavailable for "
                            f"{norm_currency}/{norm_base}: {err}"
                        ) from err
                    self._cache.set(
                        fx_key, [point.as_dict() for point in fx_points]
                    )
        if require_fresh:
            converted, fx_evidence = convert_history_with_observed_fx(
                points, fx_points, analysis_time=time.time(), cadence="daily", scale=scale,
            )
            fx_evidence.update(source="frankfurter", timestamp_precision="date")
            if evidence is not None:
                evidence.update(fx_evidence)
            if not fx_evidence["eligible"]:
                raise ProviderError(",".join(fx_evidence["reasons"]))
            session_dates = {point.ts: getattr(point, "session_date", None) for point in points}
            return [HistoryPoint(ts, value, session_date=session_dates.get(ts)) for ts, value in converted]
        fx_points.sort(key=lambda x: x.ts)
        out: list[HistoryPoint] = []
        idx = 0
        last_rate = fx_points[0].value if fx_points else 1.0
        for point in sorted(points, key=lambda x: x.ts):
            while idx < len(fx_points) and fx_points[idx].ts <= point.ts:
                last_rate = fx_points[idx].value
                idx += 1
            out.append(HistoryPoint(point.ts, point.value * last_rate * scale))
        return out

    async def _fetch_portfolio_history(self, holding: dict[str, Any], period: str) -> list[HistoryPoint]:
        key = ("portfolio_market_history", holding["provider"], holding["provider_id"], period)
        cached = self._cache.get(key, DEFAULT_HISTORY_CACHE_SECONDS)
        if cached is not None:
            return [HistoryPoint(**x) for x in cached]
        provider_name = str(holding.get("provider") or "")
        adapter_period = "5y_portfolio" if period == "5y" else period
        provider = self.providers.get(provider_name)
        if provider is None:
            if provider_name not in {"twelve_data", "alpha_vantage"}:
                raise ProviderError(f"Unsupported provider {provider_name}")
            points = await self._fallback_portfolio_history(holding, period, ProviderError(f"{provider_name} is not configured"))
        else:
            try:
                async with self._network_sem:
                    points = list(await provider.async_history(holding["provider_id"], adapter_period,
                        **({"raw_daily": True} if provider_name == "frankfurter" else {})))
                if provider_name == "kraken" and period == "all":
                    symbol = str(holding.get("symbol") or "")
                    if "/" in symbol:
                        a, b = symbol.split("/", 1)
                        a = {"XBT": "BTC", "XDG": "DOGE"}.get(a, a)
                        try:
                            async with self._network_sem:
                                candidate = list(await self.yahoo.async_history(f"{a}-{b}", "all"))
                            if candidate:
                                first_daily = min(p.ts for p in candidate)
                                points = [p for p in points if p.ts<first_daily] + candidate
                        except Exception:
                            # Retain earlier weekly observations, but obtain daily
                            # closes for the recent available range as well.
                            try:
                                async with self._network_sem:
                                    recent = list(await self.kraken.async_history(holding["provider_id"], "1y"))
                                if recent:
                                    first_daily = min(p.ts for p in recent)
                                    points = [p for p in points if p.ts<first_daily]+recent
                            except Exception:
                                pass
            except Exception as first_err:
                if provider_name == "yahoo":
                    async with self._network_sem:
                        points = list(await self.stooq.async_history(holding["provider_id"], period))
                elif provider_name == "kraken":
                    # Kraken's OHLC endpoint is intentionally bounded. Use Yahoo's no-key
                    # chart history for long crypto ranges when a conventional pair exists.
                    symbol = holding.get("symbol", "")
                    if "/" not in symbol:
                        raise first_err
                    base, quote = symbol.split("/", 1)
                    async with self._network_sem:
                        points = list(await self.yahoo.async_history(f"{base}-{quote}", adapter_period))
                elif provider_name in {"twelve_data", "alpha_vantage"}:
                    points = await self._fallback_portfolio_history(holding, period, first_err)
                else:
                    raise first_err
        self._cache.set(key, [x.as_dict() for x in points])
        return points

    async def _fallback_portfolio_history(
        self, holding: dict[str, Any], period: str, first_err: Exception
    ) -> list[HistoryPoint]:
        """Use existing no-key history as a continuity fallback for paid holdings."""
        symbol = str(holding.get("symbol") or "").strip()
        if not symbol:
            raise ProviderError(str(first_err)) from first_err
        yahoo_symbol = symbol.replace("/", "-") if str(holding.get("category") or "") == "crypto" else symbol
        expected = str(holding.get("currency") or "")
        for adapter, candidate in ((self.yahoo,yahoo_symbol),(self.stooq,symbol)):
            try:
                async with self._network_sem:
                    quote = await adapter.async_quote(candidate)
                    # Currency scale matters as well as currency identity. A
                    # USD or pence listing must never masquerade as EUR/GBP.
                    if expected and self._normalize_currency(quote.currency)!=self._normalize_currency(expected):
                        raise ProviderError("Historical fallback currency mismatch")
                    return list(await adapter.async_history(candidate,"5y_portfolio" if period == "5y" and adapter is self.yahoo else period))
            except Exception:
                continue
        raise ProviderError(str(first_err)) from first_err

    async def _portfolio_history(self, holding: dict[str, Any], period: str) -> list[HistoryPoint]:
        if period in {"1d", "7d"}:
            return await self._fetch_portfolio_history(holding, period)
        if period not in {"all", "5y"}:
            key = json.dumps([holding["provider"], holding["provider_id"]])
            saved = self._archive.get(key, {}).get("points", [])
            now = int(time.time())
            horizon = {"1m": 38, "3m": 100, "1y": 375}.get(period, 38)*DAY
            archive = [HistoryPoint(**p) for p in saved if p["ts"]>=now-horizon]
            if archive and archive[0].ts<=now-horizon+7*DAY and now-archive[-1].ts<4*DAY:
                return archive
            try:
                # Fetch a preceding observation as well as the selected window.
                fetch_period = {"1m":"3m","3m":"1y","1y":"5y"}.get(period,period)
                fresh = await self._fetch_portfolio_history(holding, fetch_period)
                merged = {day_start(p.ts):p for p in archive}
                merged.update({day_start(p.ts):p for p in fresh})
                return sorted((p for p in merged.values() if p.ts>=now-horizon),key=lambda p:p.ts)
            except Exception:
                if archive:
                    return archive
                raise
        key = json.dumps([holding["provider"], holding["provider_id"]])
        lock = self._archive_locks.setdefault(key, asyncio.Lock())
        async with lock:
            entry = self._archive.get(key, {})
            old = [HistoryPoint(**p) for p in entry.get("points", [])]
            now = int(time.time())
            # Full backfill initially and periodically in case a provider extends
            # its coverage; incremental refresh keeps existing history forever.
            full = not old or now - int(entry.get("full_at", 0)) > 30*DAY
            if old and now - int(entry.get("updated_at", 0)) < DAY:
                return old
            try:
                fresh = await self._fetch_portfolio_history(holding, "all" if full else "1m")
                if not fresh:
                    raise ProviderError("No market history")
            except Exception:
                if old:
                    return old
                raise
            # Deduplicate daily observations by trading date. Do not mix weekly
            # aggregates and daily bars at identical timestamps.
            merged = {day_start(p.ts): p for p in old}
            merged.update({day_start(p.ts): p for p in fresh if math.isfinite(p.value) and p.value > 0})
            points = sorted(merged.values(), key=lambda p:p.ts)
            self._archive[key] = {"points":[p.as_dict() for p in points],
                                  "updated_at":now, "full_at":now if full else entry.get("full_at",0)}
            async with self._archive_save_lock:
                await self._archive_store.async_save(deepcopy(self._archive))
            return points

    async def _refresh_archives(self, _now=None) -> None:
        """Daily background archive refresh, independent of dashboard access."""
        if self._archive_refresh_lock.locked():
            return
        async with self._archive_refresh_lock:
            assets = await self.store.async_history_assets()
            unique = {(h["provider"], h["provider_id"]): (h, base) for h, base in assets}
            # Refresh sequentially to avoid provider bursts and HA load spikes.
            for holding, base in unique.values():
                try:
                    await self._portfolio_history(holding, "all")
                    quote = await self._quote(holding)
                    for target in {b for h,b in assets if h["provider"] == holding["provider"] and h["provider_id"] == holding["provider_id"]}:
                        source, _ = self._normalize_currency(quote.currency)
                        dest, _ = self._normalize_currency(target)
                        if source != dest:
                            await self._portfolio_history({"provider":"frankfurter","provider_id":f"{source}/{dest}"}, "all")
                except Exception as err:
                    _LOGGER.debug("History archive refresh incomplete for %s: %s", holding.get("symbol"), err)
            self._cache.clear_prefix(("scope_history",))

    async def _portfolio_convert_history(
        self, points: list[HistoryPoint], currency: str, base: str, period: str
    ) -> list[HistoryPoint]:
        norm_currency, scale = self._normalize_currency(currency)
        norm_base, _ = self._normalize_currency(base)
        if norm_currency == norm_base:
            return [HistoryPoint(p.ts, p.value * scale) for p in points]
        try:
            fx_points = await self._portfolio_history({"provider": "frankfurter", "provider_id": f"{norm_currency}/{norm_base}"}, period)
        except Exception as err:
            # Never paint a historical foreign-currency chart using today's FX.
            # If the historical series is unavailable, let this holding's trend
            # fail cleanly while the local transaction ledger remains visible.
            raise ProviderError(f"Historical FX unavailable for {norm_currency}/{norm_base}: {err}") from err
        fx_points.sort(key=lambda x: x.ts)
        out: list[HistoryPoint] = []
        idx = 0
        last_rate = None
        last_ts = None
        for point in sorted(points, key=lambda x: x.ts):
            while idx < len(fx_points) and fx_points[idx].ts <= point.ts:
                last_rate = fx_points[idx].value
                last_ts = fx_points[idx].ts
                idx += 1
            if last_rate is not None and last_ts is not None and point.ts-last_ts <= 10*DAY:
                out.append(HistoryPoint(point.ts, point.value * last_rate * scale))
        return out

    async def async_scope_history(
        self, user_id: str, scope: str, scope_id: str | None, period: str,
        benchmark: str | None = None,
    ) -> dict[str, Any]:
        if benchmark and benchmark not in BENCHMARKS:
            raise ValueError("Unsupported benchmark")
        key = ("scope_history", user_id, scope, scope_id or "", period, benchmark or "")
        cached = self._cache.get(key, DEFAULT_HISTORY_CACHE_SECONDS)
        if cached is not None:
            return cached
        user = await self.store.async_user(user_id)
        base = user.get("base_currency", "EUR")
        holdings = user.get("holdings", [])
        if scope == "holding":
            holdings = [h for h in holdings if h["id"] == scope_id]
        elif scope == "category":
            holdings = [h for h in holdings if h.get("category") == scope_id]
        elif scope != "portfolio":
            raise ValueError("Invalid scope")
        now = int(time.time())
        start = history_start(holdings, period, now)
        daily = period not in {"1d", "7d"}
        if not holdings:
            return {"period":period,"scope":scope,"scope_id":scope_id,"currency":base,"points":[]}
        async def series_for(holding):
            raw = holding.get("transactions") or []
            rows = [{**t, "quantity":personal_quantity(t)} for t in raw]
            ledger_ok = True
            try:
                rows = (await self._ledger_in_currency(holding, base)).rows
            except Exception:
                ledger_ok = False
            prices = []
            daily_prices = []
            error = None
            try:
                quote = await self._quote(holding)
            except Exception:
                quote = None
            currency = quote.currency if quote else holding.get("currency")
            try:
                if not currency:
                    raise ProviderError("Historical quote currency unknown")
                native = await self._portfolio_history(holding, period)
                converted = await self._portfolio_convert_history(native, currency, base, period)
                prices = observations(converted, daily=daily, now=now)
            except Exception as err:
                error = str(err)
            if daily:
                daily_prices = prices
            else:
                try:
                    native = await self._portfolio_history(holding,"1m")
                    daily_prices = observations(await self._portfolio_convert_history(native,currency,base,"1m"),daily=True,now=now)
                except Exception:
                    daily_prices = []
            # An offline market source must not hide previously archived data.
            # Live quotes only update the endpoint if they are available.
            if quote is not None:
                try:
                    fx = await self._fx_rate(quote.currency, base)
                    current = quote.price*fx
                    if current>0 and math.isfinite(current) and (not quote.market_time or now-quote.market_time<=10*DAY):
                        prices = [p for p in prices if p.ts<now]+[HistoryPoint(now,current)]
                        daily_prices = [p for p in daily_prices if p.ts<now]+[HistoryPoint(now,current)]
                except Exception:
                    pass
            return rows, prices, ledger_ok, error, daily_prices
        data = await asyncio.gather(*(series_for(h) for h in holdings))
        # Include one preceding day for cash-flow-adjusted return calculation.
        reconstructed, gaps = reconstruct([(r,p) for r,p,_,_,_ in data],start-DAY,now,daily=daily)
        points = [p for p in reconstructed if p.ts >= start]
        rows = [r for rs,_,_,_,_ in data for r in rs]
        coverage = []
        for h,(rs,ps,ok,error,dp) in zip(holdings,data):
            first = earliest_purchase([h])
            first_price = min((p.ts for p in ps),default=None)
            _,asset_gaps = reconstruct([(rs,ps)],start-DAY,now,daily=daily)
            active_from=max(first if first is not None else start,start)
            relevant=sorted(p.ts for p in dp if p.ts>=active_from-DAY)
            # Weekly-only fallback histories can be shown at their resolution,
            # but are not sufficiently precise for daily TWR.
            coarse=any(b-a>5*DAY and b-a<=10*DAY for a,b in zip(relevant,relevant[1:]))
            coverage.append({"holding_id":h["id"],"first_purchase":first,"first_price":first_price,
                             "last_price":max((p.ts for p in ps),default=None),
                             "complete":not asset_gaps and (not error or not any(float(r.get("quantity") or 0)>0 for r in rs)),
                             "coarse":coarse,"ledger_complete":ok})
        ledger_ok=all(ok for _,_,ok,_,_ in data)
        complete=not gaps and all(c["complete"] for c in coverage)
        daily_values,daily_gaps=reconstruct([(r,dp) for r,_,_,_,dp in data],start-DAY,now,daily=True)
        stats=performance(daily_values,rows,start,complete=not daily_gaps and ledger_ok)
        coarse=any(c["coarse"] for c in coverage)
        if coarse:
            stats["twr"]=[]
            stats["twr_pct"]=None
        metrics=accounting_series(points,rows) if ledger_ok else {"costBasis":[],"pnl":[],"unrealized":[],"realized":[]}
        metrics["price"]=[p.as_dict() for p in data[0][1] if p.ts>=start] if scope=="holding" else []
        metrics["twr"]=stats["twr"]
        benchmark_points=[]
        if benchmark and stats["twr"]:
            try:
                b={"provider":"yahoo","provider_id":benchmark,"symbol":benchmark}
                quote=await self._quote(b)
                benchmark_period="1m" if period in {"1d","7d"} else period
                bp=await self._portfolio_history(b,benchmark_period)
                bp=observations(await self._portfolio_convert_history(bp,quote.currency,base,benchmark_period),daily=True,now=now)
                first=stats["twr"][0]["ts"]
                initial=[p for p in bp if day_start(p.ts)<day_start(first)]
                if initial and first-initial[-1].ts<=10*DAY:
                    initial_price=initial[-1].value
                    benchmark_points=[{"ts":p.ts,"value":(p.value/initial_price-1)*100} for p in bp if p.ts>=first]
            except Exception:
                pass
        result={"period":period,"scope":scope,"scope_id":scope_id,"currency":base,
                "points":[p.as_dict() for p in points],"metrics":metrics,"start_ts":start,
                "first_purchase":earliest_purchase(holdings),"coverage":coverage,"complete":complete,
                "missing_points":gaps,"coarse_history":coarse,"return_complete":not daily_gaps and ledger_ok and not coarse,"twr_pct":stats["twr_pct"],"xirr_pct":stats["xirr_pct"],
                "manual_cost_override":scope!="holding" and any(k in (user.get("category_expenses") or {}) for k in {h.get("category") for h in holdings}),
                "benchmark":benchmark,"benchmark_points":benchmark_points,
                "transaction_markers":[{"ts":effective_date(r),"type":r.get("type","buy")} for r in rows if effective_date(r)>=start]}
        self._cache.set(key,result)
        return result

    @staticmethod
    def _aggregate_series(series: list[list[HistoryPoint]], period: str) -> list[HistoryPoint]:
        bucket_seconds = {
            "1d": 15 * 60,
            "7d": 6 * 3600,
            "1m": 24 * 3600,
            "3m": 24 * 3600,
            "1y": 7 * 24 * 3600,
            "5y": 30 * 24 * 3600,
        }.get(period, 24 * 3600)
        bucketed: list[dict[int, float]] = []
        all_buckets: set[int] = set()
        for points in series:
            mapping: dict[int, float] = {}
            for point in points:
                bucket = point.ts - (point.ts % bucket_seconds)
                mapping[bucket] = point.value
                all_buckets.add(bucket)
            bucketed.append(mapping)
        latest: list[float | None] = [None] * len(bucketed)
        out: list[HistoryPoint] = []
        for bucket in sorted(all_buckets):
            for idx, mapping in enumerate(bucketed):
                if bucket in mapping:
                    latest[idx] = mapping[bucket]
            values = [x for x in latest if x is not None and math.isfinite(x)]
            if values:
                out.append(HistoryPoint(bucket, sum(values)))
        return out
