"""Private, additive portfolio transfers for Home Assistant and Android."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime
import json
import math
import re
from uuid import uuid4

from .const import CATEGORIES, DOMAIN, STORE_KEY, STORE_VERSION, TRANSACTION_COST_TYPES
from .ledger import normalize_shared_allocations, normalize_shared_ownership, validate_transaction_date
from .indication_positions import position_quantity_evidence

# Retain compatibility with the first Android preview, including its import path.
FORMAT = "investments.android.v1"
MAX_BYTES = 16 * 1024 * 1024
CHUNK = 128 * 1024
TTL = 300
PORTABLE = (
    "holdings", "holding_providers", "category_expenses", "base_currency",
    "language", "privacy_controls_enabled", "incognito", "incognito_reveal_seconds",
    "indication_preferences",
)
LOCAL_ANALYSIS = ("mode", "ai_task_entity_id", "ai_agent_id", "existing_cash")
MONEY = (
    "gross_trade_total", "investment_total", "cost_total", "all_in_total",
    "gross_sale_total", "proceeds_total", "buy_price", "sell_price",
    "asset_fee_quantity", "asset_fee_percent", "fx_rate", "quote_fx_rate", "trade_fx_rate",
)


class TransferError(ValueError):
    """Stable error code, safe for display without logging file contents."""


def _check(valid, code="invalid"):
    if not valid:
        raise TransferError(code)


def _identifier(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)


def _number(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def _encode(obj):
    text = json.dumps(obj, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
    _check(len(text.encode("utf-8")) <= MAX_BYTES, "size")
    return text


def export_text(user):
    """Only take the logged-in owner's stored records, never display quotes or HA settings."""
    data = {k: user[k] for k in PORTABLE if k in user}
    if "indication_preferences" in data:
        data["indication_preferences"] = {
            k: v for k, v in data["indication_preferences"].items() if k not in LOCAL_ANALYSIS
        }
    return _encode({"format": FORMAT, "portfolio": data})


def _object(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _decode(text, allow_store):
    _check(len(text.encode("utf-8")) <= MAX_BYTES, "size")
    record = json.loads(text.removeprefix("\ufeff"), object_pairs_hook=_object)
    _check(isinstance(record, dict))
    if record.get("format") == FORMAT:
        raw = record["portfolio"]
    elif allow_store and record.get("key") == STORE_KEY and record.get("version") == STORE_VERSION:
        users = record["data"]["users"]
        _check(isinstance(users, dict) and len(users) == 1, "account")
        raw = next(iter(users.values()))
    else:
        raise TransferError("invalid")
    _check(isinstance(raw, dict))
    for key in ("privacy_controls_enabled", "incognito"):
        _check(key not in raw or isinstance(raw[key], bool))
    _check("incognito_reveal_seconds" not in raw or type(raw["incognito_reveal_seconds"]) is int)
    _check("language" not in raw or isinstance(raw["language"], str))
    return {key: raw[key] for key in PORTABLE if key in raw}


def _validate_transaction(tx, providers, as_of):
    _check(isinstance(tx, dict) and _identifier(tx["id"]))
    _check(tx["type"] in ("buy", "sell"))
    _check(isinstance(tx.get("date"), str) and tx["date"] and
           validate_transaction_date(tx["date"], today=as_of.date()) == tx["date"])
    if tx.get("created_at") is not None:
        _check(_number(tx["created_at"]) and 0 < tx["created_at"] <= as_of.timestamp()
               and int(tx["created_at"]) == tx["created_at"])
    _check(_number(tx["quantity"]) and tx["quantity"] > 0)
    for key in MONEY:
        if tx.get(key) is not None:
            _check(_number(tx[key]))
            if key.endswith("fx_rate"):
                _check(tx[key] > 0)
    for key in ("settlement_currency", "fee_currency", "transaction_currency", "portfolio_currency_at_transaction"):
        if tx.get(key) is not None:
            _check(re.fullmatch(r"[A-Za-z0-9]{2,12}", tx[key]))
    costs = tx.get("costs", {})
    _check(isinstance(costs, dict))
    _check(all(k in TRANSACTION_COST_TYPES and _number(v) for k, v in costs.items()))
    if tx.get("cost_total") is not None:
        _check(sum(costs.values()) <= tx["cost_total"] + 0.000001)
    for key in ("fx_date", "fx_source", "trade_fx_source", "note"):
        _check(tx.get(key) is None or isinstance(tx[key], str))
    if tx.get("fx_date"):
        _check(validate_transaction_date(tx["fx_date"], today=as_of.date()) == tx["fx_date"])
    if tx.get("holding_provider_id"):
        _check(tx["holding_provider_id"] in providers, "custody")
    if tx["type"] == "buy":
        net = tx.get("net_quantity", tx["quantity"])
        gross = tx.get("gross_quantity", net)
        _check(_number(net) and net == tx["quantity"] and _number(gross) and gross >= net)
        rows = tx.get("shared_allocations", [])
        _check(isinstance(rows, list) and len(rows) <= 256)
        _check(all(isinstance(row, dict) and _number(row["quantity"]) for row in rows))
        normalize_shared_allocations(rows, net)
        if tx.get("shared_ownership") is not None:
            _check(isinstance(tx["shared_ownership"], dict))
            tx["shared_ownership"] = normalize_shared_ownership(tx["shared_ownership"])
    else:
        _check(not tx.get("shared_allocations"))


def _validate(user, manager, as_of):
    _check(re.fullmatch(r"[A-Z]{3}", user["base_currency"]))
    _check(isinstance(user["holdings"], list))
    providers = user.setdefault("holding_providers", [])
    _check(isinstance(providers, list) and len(providers) <= 100, "custody")
    ids, names = set(), set()
    for row in providers:
        pid, name = row["id"], row["name"]
        _check(_identifier(pid) and len(pid) <= 80 and isinstance(name, str)
               and name == name.strip() and 0 < len(name) <= 80, "custody")
        _check(pid not in ids and name.casefold() not in names, "custody")
        ids.add(pid)
        names.add(name.casefold())
    expenses = user.setdefault("category_expenses", {})
    _check(isinstance(expenses, dict) and all(k in CATEGORIES and _number(v) for k, v in expenses.items()))
    holding_ids, assets, tx_ids = set(), set(), set()
    for holding in user["holdings"]:
        _check(isinstance(holding, dict) and _identifier(holding["id"]))
        # The manager supports these two provider IDs without a local paid
        # key via its existing public quote fallback. No key is transferred.
        _check(holding["provider"] in manager.providers or
               holding["provider"] in {"twelve_data", "alpha_vantage"}, "provider")
        _check(holding["category"] in CATEGORIES)
        for key in ("name", "symbol", "provider_id", "currency"):
            _check(isinstance(holding[key], str) and 0 < len(holding[key].strip()) <= 1024)
        _check(re.fullmatch(r"[A-Za-z0-9]{2,12}", holding["currency"]))
        _check(holding.get("exchange") is None or isinstance(holding["exchange"], str))
        asset = holding["provider"], holding["provider_id"]
        _check(holding["id"] not in holding_ids and asset not in assets, "conflict")
        assets.add(asset)
        holding_ids.add(holding["id"])
        rows = holding["transactions"]
        _check(isinstance(rows, list) and 0 < len(rows) <= 20000)
        for tx in rows:
            _validate_transaction(tx, ids, as_of)
            _check(tx["id"] not in tx_ids, "conflict")
            tx_ids.add(tx["id"])
        _check(position_quantity_evidence(holding, as_of=as_of)["status"] == "verified")
        manager.store._recompute_holding_aggregate(holding)
    manager.store._normalize_user(user)


def _plan(manager, before, text, as_of, allow_store):
    incoming = _decode(text, allow_store)
    has_settings = set(incoming)
    _validate(incoming, manager, as_of)
    after = deepcopy(before)
    fresh = not any(before[k] for k in ("holdings", "holding_providers", "category_expenses"))
    if fresh:
        after["base_currency"] = incoming["base_currency"]
        if "language" in has_settings:
            after["language"] = incoming["language"]
        if not before.get("privacy_controls_enabled"):
            for key in ("privacy_controls_enabled", "incognito", "incognito_reveal_seconds"):
                if key in has_settings:
                    after[key] = incoming[key]
        if "indication_preferences" in before and "indication_preferences" in has_settings:
            prefs = dict(incoming["indication_preferences"])
            for key in LOCAL_ANALYSIS:
                prefs[key] = before["indication_preferences"].get(key)
            after["indication_preferences"] = manager._validated_indication_preferences(prefs)
    else:
        _check(before["base_currency"] == incoming["base_currency"], "currency")
    for row in incoming["holding_providers"]:
        if row not in after["holding_providers"]:
            after["holding_providers"].append(row)
    for key, value in incoming["category_expenses"].items():
        _check(after["category_expenses"].get(key, value) == value, "conflict")
        after["category_expenses"][key] = value

    # A provider symbol alone cannot prove that two independently entered lots
    # are distinct. Refuse ambiguous copies instead of doubling a position.
    holdings = {h["id"]: h for h in after["holdings"]}
    by_asset = {(h["provider"], h["provider_id"]): h["id"] for h in holdings.values()}
    added = skipped = 0
    for new in incoming["holdings"]:
        asset = new["provider"], new["provider_id"]
        _check(by_asset.get(asset, new["id"]) == new["id"], "conflict")
        target = holdings.get(new["id"])
        if target is None:
            after["holdings"].append(new)
            added += len(new["transactions"])
            continue
        _check(all(target.get(k) == new.get(k) for k in
                   ("provider", "provider_id", "currency", "category", "symbol")), "conflict")
        existing = {tx["id"]: tx for tx in target["transactions"]}
        for tx in new["transactions"]:
            if tx["id"] in existing:
                _check(tx == existing[tx["id"]], "conflict")
                skipped += 1
            else:
                target["transactions"].append(tx)
                added += 1

    # Revalidate the combined chronology, custody references and FIFO before
    # publishing anything. The merged portfolio must remain exportable.
    if added or len(after["holding_providers"]) != len(before["holding_providers"]):
        _validate(after, manager, as_of)
    export_text(after)
    summary = {
        "currency": after["base_currency"], "fresh": fresh, "added": added, "skipped": skipped,
        "holdings": len(after["holdings"]) - len(before["holdings"]),
        "providers": len(after["holding_providers"]) - len(before["holding_providers"]),
        "expenses": len(after["category_expenses"]) - len(before["category_expenses"]),
        "changed": after != before,
    }
    return after, summary


def _stage(hass, owner, **values):
    pending = hass.data[DOMAIN].setdefault("portfolio_transfers", {})
    token = uuid4().hex
    entry = {"token": token, **values}

    def expire():
        if pending.get(owner) is entry:
            pending.pop(owner)

    old = pending.get(owner)
    if old:
        old["timer"].cancel()
    pending[owner] = entry
    entry["timer"] = asyncio.get_running_loop().call_later(TTL, expire)
    return entry


def _pending(hass, owner, token, field):
    pending = hass.data[DOMAIN].get("portfolio_transfers", {})
    entry = pending.get(owner)
    _check(entry and entry["token"] == token and field in entry, "stale")
    return entry


def _take(hass, owner, entry):
    entry["timer"].cancel()
    hass.data[DOMAIN]["portfolio_transfers"].pop(owner)


async def preview(hass, owner, text, as_of: datetime, *, allow_store=False):
    manager = hass.data[DOMAIN]["manager"]
    before = await manager.store.async_user(owner)
    try:
        after, summary = await hass.async_add_executor_job(
            _plan, manager, before, text, as_of, allow_store
        )
    except TransferError:
        raise
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError, RecursionError, OSError):
        raise TransferError("invalid") from None
    if summary["changed"]:
        entry = _stage(hass, owner, before=before, after=after)
        summary["token"] = entry["token"]
    return summary


async def upload(hass, owner, msg, as_of):
    """Keep only one bounded upload or preview per authenticated user, in RAM."""
    part = msg["part"]
    _check(isinstance(part, str) and 0 < len(part) <= CHUNK, "size")
    token = msg.get("token")
    entry = _pending(hass, owner, token, "parts") if token else _stage(hass, owner, parts=[], size=0)
    entry["size"] += len(part.encode("utf-8"))
    if entry["size"] > MAX_BYTES or len(entry["parts"]) >= 256:
        _take(hass, owner, entry)
        raise TransferError("size")
    entry["parts"].append(part)
    if not msg["final"]:
        return {"token": entry["token"]}
    _take(hass, owner, entry)
    return await preview(hass, owner, "".join(entry["parts"]), as_of)


async def finish(hass, owner, token, confirm):
    entry = _pending(hass, owner, token, "after")
    _take(hass, owner, entry)
    if not confirm:
        return False
    manager = hass.data[DOMAIN]["manager"]
    if not await manager.store.async_commit_transfer(owner, entry["before"], entry["after"]):
        raise TransferError("stale")
    for prefix in ("portfolio", "scope_history"):
        manager._cache.clear_prefix((prefix, owner))
    return True
