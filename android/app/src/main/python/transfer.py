"""One-way copy into an empty device. Never mix accounts or import consent."""
import json
import re
from copy import deepcopy

from investment.const import CATEGORIES, STORE_KEY
from investment.indication_positions import position_quantity_evidence
from mobile_host import OWNER, encode, now

FORMAT = "investments.android.v1"


async def export(host):
    if host.write_failed:
        raise OSError("Local storage unavailable")
    manager = host.data["investment"]["manager"]
    user = await manager.store.async_user(OWNER)
    return encode({"format": FORMAT, "portfolio": user})


def _decode(text, manager):
    record = json.loads(text)
    if record.get("format") == FORMAT:
        raw = record["portfolio"]
    elif record.get("key") == STORE_KEY and record.get("version") == 1:
        users = record["data"]["users"]
        if not isinstance(users, dict) or len(users) != 1:
            raise ValueError("Select a single portfolio before import.")
        raw = next(iter(users.values()))
    else:
        raise ValueError("Expected an Investments backup or HA portfolio file.")
    # Drop any unrelated HA settings or metadata.
    user = {k: raw[k] for k in (
        "base_currency", "holdings", "category_expenses", "holding_providers", "language",
        "privacy_controls_enabled", "incognito", "incognito_reveal_seconds",
        "indication_preferences"
    ) if k in raw}
    if not re.fullmatch(r"[A-Z]{3}", user["base_currency"]) or not isinstance(user["holdings"], list):
        raise ValueError("Invalid portfolio.")
    seen = set()
    for holding in user["holdings"]:
        if holding["id"] in seen or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", holding["id"]):
            raise ValueError("Duplicate or invalid holding.")
        seen.add(holding["id"])
        if holding["provider"] not in manager.providers or holding["category"] not in CATEGORIES:
            raise ValueError("This holding uses an unavailable data provider or category.")
        if any(not isinstance(holding.get(k), str) or not holding[k].strip()
               for k in ("symbol", "provider_id", "name", "currency")):
            raise ValueError("Incomplete instrument.")
        evidence = position_quantity_evidence(holding, as_of=now())
        if evidence["status"] != "verified":
            raise ValueError("Cannot verify ledger quantities. Check dates, sales and shared lots.")
        manager.store._recompute_holding_aggregate(holding)
    for category, amount in user.get("category_expenses", {}).items():
        if category not in CATEGORIES or type(amount) not in (int, float) or amount < 0:
            raise ValueError("Invalid category expense.")
    user.update(developer_indicator_unlocked=True, remote_privacy=False, exposed_entities=[])
    manager.store._normalize_user(user)
    prefs = user["indication_preferences"]
    prefs.update(mode="deterministic", ai_task_entity_id=None, existing_cash=0)
    user["indication_preferences"] = manager._validated_indication_preferences(prefs)
    encode(user)  # Reject non-finite numbers before replacing the local file.
    return user


async def load(host, text):
    async with host.write_lock:
        state = host.data["investment"]
        manager = state["manager"]
        store = manager.store
        current = await store.async_user(OWNER)
        if current["holdings"] or current["category_expenses"] or current["holding_providers"]:
            return encode({"error": "Import requires an empty portfolio, including providers and expenses."})
        if host.tasks or host.write_failed:
            return encode({"error": "Portfolio unavailable or analysis in progress."})
        try:
            user = _decode(text, manager)
            async with store._lock:
                updated = deepcopy(store._data)
                updated["users"][OWNER] = user
                await store._store.async_save(updated)
                store._data = updated
            manager._cache.clear_prefix(("portfolio", OWNER))
            manager._cache.clear_prefix(("scope_history", OWNER))
            return encode({"result": True})
        except (TypeError, KeyError, ValueError, AttributeError, ArithmeticError, RecursionError):
            return encode({"error": "Invalid backup. Choose a single supported portfolio with a complete ledger."})
