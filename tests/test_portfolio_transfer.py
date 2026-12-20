"""Both hosts share this format. Exercise the real store without an HA installation."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def runtime(monkeypatch):
    namespace = "_investment_transfer"
    package = ModuleType(namespace)
    package.__path__ = [str(Path(__file__).resolve().parents[1] / "custom_components" / "investment")]
    monkeypatch.setitem(sys.modules, namespace, package)
    for name, attrs in (
        ("homeassistant", {}), ("homeassistant.helpers", {}),
        ("homeassistant.core", {"HomeAssistant": object}),
        ("homeassistant.helpers.storage", {"Store": object}),
    ):
        module = ModuleType(name)
        module.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
    transfer = importlib.import_module(namespace + ".portfolio_transfer")
    storage = importlib.import_module(namespace + ".storage")
    store = object.__new__(storage.InvestmentStore)
    store._data = {"users": {"other": {"private": "do not copy"}}}
    store._store = SimpleNamespace(async_save=AsyncMock())
    store._lock = asyncio.Lock()
    manager = SimpleNamespace(store=store, providers={"yahoo": True}, _cache=Mock(),
                              _validated_indication_preferences=deepcopy)
    host = SimpleNamespace(data={"investment": {"manager": manager}}, async_add_executor_job=asyncio.to_thread)
    yield transfer, store, host
    for name in list(sys.modules):
        if name.startswith(namespace + "."):
            sys.modules.pop(name)


NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def backup():
    return {"format": "investments.android.v1", "portfolio": {
        "base_currency": "EUR", "exposed_entities": ["portfolio_value"], "remote_privacy": False,
        "holding_providers": [{"id": "p1", "name": "Τράπεζα"}], "category_expenses": {"stock": 35},
        "holdings": [{"id": "h1", "category": "stock", "provider": "yahoo", "provider_id": "TEST",
                      "symbol": "TEST", "name": "Example", "currency": "EUR", "quantity": 999,
                      "transactions": [
                          {"id": "tx1", "type": "buy", "quantity": 5, "date": "2025-01-03",
                           "holding_provider_id": "p1", "costs": {"bank": 2}, "cost_total": 2,
                           "note": "Μία δοκιμή", "buy_price": 10, "created_at": 1750000000},
                          {"id": "tx2", "type": "sell", "quantity": 2, "date": "2025-02-01",
                           "sell_price": 15, "created_at": 1750000123},
                      ]}],
    }}


def test_transfer_is_private_additive_and_single_use(runtime):
    api, store, host = runtime

    async def run():
        user = store._ensure_user("owner")
        user.update(privacy_controls_enabled=True, remote_privacy=True, exposed_entities=["today_change"])
        text = json.dumps(backup())
        start = await api.upload(host, "owner", {"part": text[:70], "final": False}, NOW)
        with pytest.raises(api.TransferError, match="stale"):
            await api.upload(host, "other", {**start, "part": text[70:], "final": True}, NOW)
        msg = await api.upload(host, "owner", {**start, "part": text[70:], "final": True}, NOW)
        assert msg["added"] == 2 and msg["providers"] == msg["expenses"] == 1
        assert not user["holdings"]
        with pytest.raises(api.TransferError, match="stale"):
            await api.finish(host, "other", msg["token"], True)
        store._store.async_save.assert_not_awaited()
        assert await api.finish(host, "owner", msg["token"], True)
        with pytest.raises(api.TransferError, match="stale"):
            await api.finish(host, "owner", msg["token"], True)
        saved = await store.async_user("owner")
        assert saved["remote_privacy"] and saved["exposed_entities"] == ["today_change"]
        assert saved["holdings"][0]["quantity"] == 3
        assert saved["holdings"][0]["transactions"][0]["note"] == "Μία δοκιμή"
        assert store._data["users"]["other"] == {"private": "do not copy"}
        archive = api.export_text(saved)
        assert "do not copy" not in archive and "exposed_entities" not in archive and "remote_privacy" not in archive
        repeated = await api.preview(host, "owner", archive, NOW)
        assert not repeated["changed"] and repeated["skipped"] == 2
        conflict = json.loads(archive)
        conflict["portfolio"]["holdings"][0]["transactions"][0]["buy_price"] = 100
        with pytest.raises(api.TransferError, match="conflict"):
            await api.preview(host, "owner", json.dumps(conflict), NOW)
        assert await store.async_user("owner") == saved
        store._store.async_save.assert_awaited_once()

    asyncio.run(run())


def test_preview_cannot_overwrite_changes_or_partially_save(runtime):
    api, store, host = runtime

    async def run():
        text = json.dumps(backup())
        p = await api.preview(host, "owner", text, NOW)
        store._data["users"]["owner"]["language"] = "de"
        with pytest.raises(api.TransferError, match="stale"):
            await api.finish(host, "owner", p["token"], True)
        p = await api.preview(host, "owner", text, NOW)
        assert not await api.finish(host, "owner", p["token"], False)
        store._store.async_save.assert_not_awaited()
        before = deepcopy(store._data)
        store._store.async_save.side_effect = OSError("disk unavailable")
        p = await api.preview(host, "owner", text, NOW)
        with pytest.raises(OSError):
            await api.finish(host, "owner", p["token"], True)
        assert store._data == before

    asyncio.run(run())


@pytest.mark.parametrize("change", [
    {"type": "unknown"}, {"quantity": -1}, {"quantity": True}, {"cost_total": -2},
    {"costs": {"bank": 100}}, {"holding_provider_id": "missing"}, {"id": "tx2"},
    {"date": "2032-05-01"}, {"quantity": 1}, {"quantity": float("nan")},
    {"shared_allocations": [{"participant": "X", "quantity": 6}]},
])
def test_bad_row_cannot_leak_into_the_store(runtime, change):
    api, store, host = runtime

    async def run():
        record = backup()
        record["portfolio"]["holdings"][0]["transactions"][0].update(change)
        with pytest.raises(api.TransferError):
            await api.preview(host, "owner", json.dumps(record), NOW)
        assert not (await store.async_user("owner"))["holdings"]
        store._store.async_save.assert_not_awaited()

    asyncio.run(run())
