import asyncio
import json
import runpy
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs

import pytest

from mobile_host import Host, Session, encode
import transfer

FIX = runpy.run_path(str(Path(__file__).resolve().parents[2] / "tests/test_indication_evidence_integration.py"))
ASSET = {"provider": "yahoo", "provider_id": "SAP.DE", "symbol": "SAP.DE",
         "name": "Synthetic equity", "category": "stock", "currency": "EUR", "exchange": "Xetra"}


def feed(url, headers, timeout):
    parsed = urlsplit(url)
    params = parse_qs(parsed.query)
    if parsed.path == "/v1/finance/search":
        return 200, encode({"quotes": [{**ASSET, "quoteType": "EQUITY"}]})
    if "/v8/finance/chart/" not in parsed.path:
        return 503, ""
    payload = FIX["_quote_payload"]()
    period = params["range"][0]
    if period != "5d":
        interval = params["interval"][0]
        stamps = FIX["_weekly_timestamps"]() if interval == "1wk" else FIX["_daily_timestamps"](1000 if period == "5y" else 260)
        prices = FIX["_prices"](stamps)
        payload["meta"]["dataGranularity"] = interval
        payload.update(timestamp=stamps, indicators={"quote": [{"close": prices}], "adjclose": [{"adjclose": prices}]})
    return 200, encode({"chart": {"result": [payload]}})


def freeze(monkeypatch):
    from investment import manager, storage
    from investment.providers import yahoo
    for module in (manager, storage, yahoo):
        monkeypatch.setattr(module, "time", SimpleNamespace(time=lambda: FIX["NOW"], monotonic=time.monotonic))


def request(host, cmd, **fields):
    return host.request({"type": "investment/" + cmd, **fields})


async def device(path):
    host = Host(path, Session(feed))
    await host.initialize()
    return host


async def call(host, cmd, **fields):
    result = await request(host, cmd, **fields)
    assert "result" in result, result
    return json.loads(encode(result["result"]))


def test_portfolio_ledger_and_restore(tmp_path):
    async def workflow():
        host = await device(tmp_path / "source")
        assert len(host.commands) == 15
        initial = await call(host, "get_portfolio", bootstrap=True)
        assert not initial["holdings"] and initial["developer_indicator_unlocked"]
        assert not initial["indication_disclaimer_version"]
        await call(host, "set_preferences", language="el", incognito=True, privacy_controls_enabled=True)
        purchase = await call(host, "add", asset=ASSET, quantity=3, average_buy_price=100,
                              transaction_costs={"bank": 2}, transaction_date="2025-01-03")
        holding = purchase["holding"]
        assert holding["transactions"][0]["all_in_total"] == 302
        await call(host, "sell", holding_id=holding["id"], quantity=1, sell_price=125,
                   transaction_date="2025-01-04")
        host = await device(tmp_path / "source")
        p = await call(host, "get_portfolio", bootstrap=True)
        assert p["language"] == "el" and p["incognito"]
        assert p["holdings"][0]["quantity"] == 2
        archive = await transfer.export(host)
        assert "error" in json.loads(await transfer.load(host, archive))
        fresh = await device(tmp_path / "fresh")
        assert json.loads(await transfer.load(fresh, archive)) == {"result": True}
        restored = await call(await device(tmp_path / "fresh"), "get_portfolio", bootstrap=True)
        assert restored["holdings"] == p["holdings"]
        ha = {"key": "investment.portfolios", "version": 1,
              "data": {"users": {"one": json.loads(archive)["portfolio"]}}}
        another = await device(tmp_path / "ha")
        ha["data"]["users"]["two"] = {}
        assert "error" in json.loads(await transfer.load(another, encode(ha)))
        del ha["data"]["users"]["two"]
        assert "result" in json.loads(await transfer.load(another, encode(ha)))
        assert "cannot be deleted" in (await request(another, "remove", holding_id=holding["id"]))["error"]
        assert (await call(another, "get_portfolio", bootstrap=True))["holdings"] == p["holdings"]
    asyncio.run(workflow())


def test_indications(monkeypatch, tmp_path):
    freeze(monkeypatch)
    async def workflow():
        host = await device(tmp_path)
        args = dict(candidates=[ASSET], scope="search", amount=1000, risk_tolerance="very_high",
                    execution_costs={"confirmed": True, "fixed_fee": 0, "commission_pct": 0,
                                     "spread_bps": 0, "fx_bps": 0})
        response = await request(host, "indication", **args)
        assert "acknowledged" in response["error"]
        await call(host, "set_preferences", indication_disclaimer_version=2,
                   indication_disclaimer_region="germany", indication_disclaimer_language="en")
        host = await device(tmp_path)
        start = await call(host, "indication_start", **args)
        for _ in range(500):
            status = await call(host, "indication_status", job_id=start["job_id"])
            if status["done"]:
                break
            await asyncio.sleep(.01)
        assert status["done"] and not status["error"], status.get("error")
        assert status["percent"] == 100
        assert status["result"]["allocation"]["deployed"] > 0
        assert status["result"]["results"][0]["allocation_eligible"]
        assert "error" in await request(host, "indication_status", job_id=start["job_id"])
        del args["execution_costs"]
        result = await call(host, "indication", **args)
        assert result["allocation"]["deployed"] == 0
        assert (await call(host, "get_portfolio", bootstrap=True))["holdings"] == []
    asyncio.run(workflow())


def test_boundary(tmp_path):
    async def workflow():
        host = await device(tmp_path)
        for cmd, fields in [
            ("set_preferences", {"developer_indicator_unlocked": False}),
            ("set_preferences", {"exposed_entities": ["portfolio_value"]}),
            ("get_portfolio", {"user_id": "somebody"}),
            ("indication", {"mode": "full_ai"}),
            ("indication_start", {"mode": "deterministic_ai"}),
            ("nonexistent", {})
        ]:
            assert "error" in await request(host, cmd, **fields)
        for url in ["http://api.kraken.com", "https://api.kraken.com.evil.example", "file:///data"]:
            with pytest.raises(ValueError):
                host.session.get(url)
        assert "error" in json.loads(await transfer.load(host, "{}"))
    asyncio.run(workflow())


def test_offline_preserves_ledger_without_reporting_zero(tmp_path):
    async def workflow():
        host = Host(tmp_path, Session(lambda *_: (503, "")))
        await host.initialize()
        await call(host, "add", asset=ASSET, quantity=3, average_buy_price=100, transaction_date="2025-02-02")
        portfolio = await call(host, "get_portfolio")
        assert portfolio["total"] is None and portfolio["incomplete_valuation"]
        assert portfolio["categories"][0]["value"] is None
        assert portfolio["holdings"][0]["quantity"] == 3
        assert portfolio["holdings"][0]["ledger_rows"]
    asyncio.run(workflow())


def test_multi_user_extraction_excludes_other_people_and_consent():
    helper = runpy.run_path(str(Path(__file__).resolve().parents[1] / "export_portfolio.py"))
    original = {"key": "investment.portfolios", "version": 1, "data": {"users": {
        "one": {"holdings": [], "language": "de", "indication_disclaimer_version": 2},
        "two": {"holdings": [{"name": "Other account"}]}
    }}}
    exported = helper["select_portfolio"](original, "one")
    assert exported["portfolio"] == {"holdings": [], "language": "de"}
    with pytest.raises(ValueError):
        helper["select_portfolio"](original, "unknown")
