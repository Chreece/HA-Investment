"""Behavioral tests for date-based historical valuation and returns."""
from pathlib import Path
import sys
import types
from datetime import UTC, datetime
import pytest

ROOT=Path(__file__).resolve().parents[1]
# Import pure integration modules without importing Home Assistant.
package="ha_investment_history_test"
module=types.ModuleType(package)
module.__path__=[str(ROOT/"custom_components"/"investment")]
sys.modules[package]=module
from ha_investment_history_test.historical import (
    DAY, effective_date, history_start, observations, reconstruct, performance,
    accounting_series, xirr,
)
from ha_investment_history_test.models import HistoryPoint

def ts(day):
    return int(datetime.fromisoformat(day).replace(tzinfo=UTC).timestamp())

def buy(day,qty,cost,created=0):
    return {"type":"buy","date":day,"created_at":created,"quantity":qty,"all_in_cost":cost}

def test_backdated_purchase_uses_date_and_unlimited_start():
    row=buy("2010-01-03",10,100,ts("2026-12-09"))
    assert effective_date(row)==ts("2010-01-03")
    assert history_start([{"transactions":[row]}],"all",ts("2026-12-09"))==ts("2010-01-03")-30*DAY

def test_missing_active_asset_is_not_silently_removed():
    start=ts("2025-01-01")
    a=buy("2025-01-01",2,20)
    b=buy("2025-01-02",1,10)
    points,gaps=reconstruct([([a],[HistoryPoint(start,10)]),([b],[])],start,start+3*DAY,daily=True)
    assert gaps>0
    assert points and all(p.ts<start+DAY for p in points)

def test_buy_addition_not_reported_as_profit_or_return():
    start=ts("2025-01-01")
    rows=[buy("2025-01-01",10,100),buy("2025-02-01",10,100)]
    prices=[HistoryPoint(start,10),HistoryPoint(ts("2025-02-01"),10)]
    # Use contiguous prices to meet the coverage requirement.
    prices=[HistoryPoint(t,10) for t in range(start,ts("2025-03-01")+1,DAY)]
    points,gaps=reconstruct([(rows,prices)],start,ts("2025-03-01"),daily=True)
    assert gaps==0
    result=performance(points,rows,start,complete=True)
    assert result["twr_pct"]==pytest.approx(0)
    assert result["xirr_pct"]==pytest.approx(0)
    assert accounting_series(points,rows)["pnl"][-1]["value"]==pytest.approx(0)

def test_return_and_realized_sale_cashflows():
    start=ts("2024-01-01")
    rows=[buy("2024-01-01",10,100),{"type":"sell","date":"2024-12-31","quantity":10,"net_proceeds":120,"allocated_cost_basis":100,"realized_pnl":20}]
    points=[HistoryPoint(start,100),HistoryPoint(ts("2024-12-31"),0)]
    r=performance(points,rows,start,complete=True)
    assert r["twr_pct"]==pytest.approx(20)
    assert r["xirr_pct"]==pytest.approx(20)
    assert accounting_series(points,rows)["pnl"][-1]["value"]==pytest.approx(20)

def test_unknown_cost_or_proceeds_not_zero():
    start=ts("2024-01-01")
    rows=[buy("2024-01-01",1,None)]
    points=[HistoryPoint(start,100)]
    assert performance(points,rows,start,complete=True)["twr_pct"] is None
    assert not accounting_series(points,rows)["pnl"]

def test_day_close_not_before_trade_and_no_future_point():
    t=ts("2025-01-01")
    assert observations([HistoryPoint(t,10)],daily=True,now=t+DAY//2)[0].ts==t+DAY//2

def test_xirr_annualization_and_ambiguous():
    t=ts("2024-01-01")
    assert xirr([(t,-100),(t+365*DAY,110)])==pytest.approx(10)
    assert xirr([(t,-100),(t+365*DAY,230),(t+730*DAY,-132)]) is None


def test_today_buy_and_sell_are_not_market_gains():
    from ha_investment_history_test.historical import daily_change
    previous=ts("2026-12-08")
    now=ts("2026-12-09")
    rows=[buy("2026-12-09",10,100)]
    assert daily_change(200,100,rows,previous,now)==(0,200)
    rows=[{"type":"sell","date":"2026-12-09","quantity":5,"net_proceeds":55}]
    assert daily_change(50,100,rows,previous,now)==(5,100)
    assert daily_change(200,100,[buy("2026-12-09",10,None)],previous,now)==(None,None)

def test_xirr_over_a_century_does_not_overflow():
    t=ts("1900-01-01")
    assert xirr([(t,-100),(t+36500*DAY,200)])==pytest.approx((2**0.01-1)*100)


def test_purchase_before_epoch_has_no_arbitrary_cutoff():
    row=buy("1965-01-03",10,100)
    assert history_start([{"transactions":[row]}],"all",ts("2026-12-09"))==ts("1965-01-03")-30*DAY

def test_stock_return_before_purchase_not_in_personal_profit():
    start=ts("2024-01-01")
    row=buy("2024-02-01",10,200)
    prices=[HistoryPoint(t,10 if t<ts("2024-02-01") else 20) for t in range(start,ts("2024-03-01")+1,DAY)]
    points,gaps=reconstruct([([row],prices)],start,ts("2024-03-01"),daily=True)
    assert gaps==0
    assert points[0].value==0
    assert performance(points,[row],start,complete=True)["twr_pct"]==pytest.approx(0)
