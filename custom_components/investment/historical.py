"""Date-only portfolio reconstruction and cash-flow-aware performance.

Market observations and transaction dates are deliberately independent of HA
entry times. Daily returns assume contributions at the start and withdrawals
at the end of the day (daily time-weighted approximation).
"""
from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from math import exp, isfinite
from typing import Any

from .ledger import personal_quantity, transaction_date
from .models import HistoryPoint

DAY = 86400
DURATIONS = {"1d": DAY, "7d": 7*DAY, "1m": 31*DAY, "3m": 93*DAY,
             "1y": 366*DAY, "5y": 5*366*DAY}
BENCHMARKS = {"SPY", "VT", "QQQ", "AGG"}

def day_start(ts: int) -> int:
    return int(ts // DAY) * DAY

def effective_date(row: dict[str, Any]) -> int:
    return int(datetime.fromisoformat(transaction_date(row)).replace(tzinfo=UTC).timestamp())

def earliest_purchase(holdings: list[dict[str, Any]]) -> int | None:
    dates = [effective_date(t) for h in holdings for t in h.get("transactions", [])
             if t.get("type", "buy") == "buy" and personal_quantity(t) > 0]
    return min(dates) if dates else None

def history_start(holdings: list[dict[str, Any]], period: str, now: int) -> int:
    first = earliest_purchase(holdings)
    if period == "all":
        return (first if first is not None else day_start(now)) - 30*DAY
    if period in {"1d", "7d"}:
        return day_start(now) - (DURATIONS[period]-DAY)
    return day_start(now) - DURATIONS[period]

def observations(points: list[HistoryPoint], *, daily: bool, now: int) -> list[HistoryPoint]:
    """Use end-of-day for date-level bars, never the start of an unfinished day."""
    result = {}
    for p in sorted(points, key=lambda x: x.ts):
        if not isfinite(p.value) or p.value <= 0 or p.ts > now:
            continue
        session = getattr(p, "session_date", None)
        session_start = effective_date({"date":session}) if session else day_start(p.ts)
        ts = min(session_start + DAY - 1, now) if daily else p.ts
        result[ts] = HistoryPoint(ts, p.value)
    return list(result.values())

def reconstruct(assets: list[tuple[list[dict[str, Any]], list[HistoryPoint]]],
                start: int, now: int, *, daily: bool) -> tuple[list[HistoryPoint], int]:
    """Value all assets at common actual dates; never sum a partial portfolio.

    Last known prices can bridge weekends/holidays and weekly provider data,
    but a missing active quote or a stale quote is not a zero valuation.
    """
    timeline = set()
    for rows, points in assets:
        timeline.update(p.ts for p in points if start <= p.ts <= now)
        if daily:
            timeline.update(min(effective_date(r)+DAY-1, now) for r in rows
                            if start <= effective_date(r) <= now)
    if daily:
        # Include every calendar day; valuation on non-trading days carries
        # only an already observed price forward, never a future quote.
        timeline.update(range(day_start(start)+DAY-1, now+1, DAY))
    if assets:
        timeline.add(now)
    prepared = []
    for rows, points in assets:
        # Ledger rows are already owner quantities; raw records are passed in
        # only after the manager explicitly normalizes them.
        ordered = sorted(rows, key=lambda r: (effective_date(r), int(r.get("sort_ts") or 0), str(r.get("id") or "")))
        prepared.append((ordered, sorted(points, key=lambda p:p.ts)))
    states = [[0, 0, 0.0, None] for _ in prepared]
    result = []
    missing = 0
    for ts in sorted(timeline):
        total = 0.0
        complete = True
        for idx, (rows, points) in enumerate(prepared):
            state = states[idx]
            while state[0] < len(rows) and effective_date(rows[state[0]]) <= ts:
                row = rows[state[0]]
                state[2] += (-1 if row.get("type") == "sell" else 1)*float(row.get("quantity") or 0)
                state[0] += 1
            while state[1] < len(points) and points[state[1]].ts <= ts:
                state[3] = points[state[1]]
                state[1] += 1
            if state[2] <= 1e-12:
                continue
            last = state[3]
            if last is None or ts - last.ts > (10*DAY if daily else 4*DAY):
                complete = False
            else:
                total += state[2]*last.value
        if complete:
            result.append(HistoryPoint(ts,total))
        else:
            missing += 1
    return result, missing

def xirr(flows: list[tuple[int,float]]) -> float | None:
    """Annualized money-weighted return; ambiguous/no roots remain unknown."""
    combined = defaultdict(float)
    for ts, value in flows:
        if not isfinite(value):
            return None
        combined[day_start(ts)] += value
    items = sorted((ts,v) for ts,v in combined.items() if abs(v)>1e-10)
    if len(items)<2 or not any(v<0 for _,v in items) or not any(v>0 for _,v in items):
        return None
    years = [(ts-items[0][0])/(365*DAY) for ts,_ in items]
    # Avoid reporting huge annualized extrapolations for very short histories.
    if years[-1] < 30/365:
        return None
    def npv(x):
        # Scale the discount factors to prevent overflow for multidecade histories.
        offsets=[-x*y for y in years]
        anchor=max(offsets)
        return sum(v*exp(offset-anchor) for (_,v),offset in zip(items,offsets))
    # Scan log(1+r) to detect multiple sign-changing roots.
    grid = [-13 + i*26/260 for i in range(261)]
    roots = []
    a, fa = grid[0], npv(grid[0])
    for b in grid[1:]:
        fb = npv(b)
        if fa==0:
            roots.append(a)
        elif fa*fb < 0:
            lo,hi = a,b
            for _ in range(70):
                mid=(lo+hi)/2
                if npv(lo)*npv(mid)<=0:
                    hi=mid
                else:
                    lo=mid
            roots.append((lo+hi)/2)
        a,fa=b,fb
    if fa==0:
        roots.append(a)
    unique=[]
    for root in roots:
        if not unique or abs(root-unique[-1])>1e-6:
            unique.append(root)
    return (exp(unique[0])-1)*100 if len(unique)==1 else None

def performance(points: list[HistoryPoint], rows: list[dict[str, Any]],
                start: int, *, complete: bool) -> dict[str, Any]:
    """Daily TWR approximation and period XIRR from actual transaction cash flows."""
    empty={"twr": [], "twr_pct": None, "xirr_pct": None}
    if not points or not complete:
        return empty
    daily = {}
    for p in points:
        daily[day_start(p.ts)]=p
    ordered=sorted(daily.values(),key=lambda p:p.ts)
    flows=defaultdict(lambda:[0.0,0.0])
    for row in rows:
        day=effective_date(row)
        if day<day_start(start) or day>day_start(ordered[-1].ts):
            continue
        sell=row.get("type")=="sell"
        amount=row.get("net_proceeds" if sell else "all_in_cost")
        if amount is None or not isfinite(float(amount)):
            return empty
        flows[day][1 if sell else 0]+=max(0.0,float(amount))
    # A previous-day baseline is required for a position already held at start.
    prior=[p for p in ordered if day_start(p.ts)<day_start(start)]
    previous=prior[-1].value if prior else 0.0
    if not prior and any(effective_date(r)<day_start(start) for r in rows):
        return empty
    chain=1.0
    curve=[]
    cash=[(day_start(start),-previous)] if previous>0 else []
    active=previous>0
    for p in ordered:
        day=day_start(p.ts)
        if day<day_start(start):
            continue
        contribution,withdrawal=flows.get(day,(0,0))
        denominator=previous+contribution
        if contribution:
            cash.append((day,-contribution))
        if withdrawal:
            cash.append((day,withdrawal))
        if denominator>1e-12:
            chain*=max(0.0,(p.value+withdrawal)/denominator)
            active=True
        elif p.value+withdrawal>1e-9:
            return empty
        if active:
            curve.append({"ts":p.ts,"value":(chain-1)*100})
        previous=p.value
    if not curve:
        return empty
    cash.append((ordered[-1].ts,ordered[-1].value))
    return {"twr":curve,"twr_pct":curve[-1]["value"],"xirr_pct":xirr(cash)}

def daily_change(value: float, previous: float, rows: list[dict[str, Any]],
                 previous_ts: int, now: int) -> tuple[float | None, float | None]:
    """Flow-adjusted gain and denominator since the previous observed session.

    Date-only transactions on the previous session date belong to its closing
    valuation. Cash fees are part of the actual BUY/SELL cash flows.
    """
    inflow=outflow=0.0
    for row in rows:
        day=effective_date(row)
        if not day_start(previous_ts)<day<=day_start(now):
            continue
        sell=row.get("type")=="sell"
        amount=row.get("net_proceeds" if sell else "all_in_cost")
        if amount is None or not isfinite(float(amount)):
            return None,None
        if sell: outflow+=float(amount)
        else: inflow+=float(amount)
    return value+outflow-previous-inflow,previous+inflow

def accounting_series(points: list[HistoryPoint], rows: list[dict[str, Any]]) -> dict[str, list[dict]]:
    """Historical cost basis and P/L with unknown monetary values kept unknown."""
    events=sorted(rows,key=lambda r:(effective_date(r),int(r.get("sort_ts") or 0),str(r.get("id") or "")))
    out={"costBasis":[],"pnl":[],"unrealized":[],"realized":[]}
    cost=realized=0.0
    cost_known=realized_known=True
    i=0
    for p in points:
        while i<len(events) and effective_date(events[i])<=p.ts:
            row=events[i]
            if row.get("type")=="sell":
                alloc=row.get("allocated_cost_basis")
                gain=row.get("realized_pnl")
                if alloc is None: cost_known=False
                else: cost=max(0.0,cost-float(alloc))
                if gain is None: realized_known=False
                else: realized+=float(gain)
            else:
                amount=row.get("all_in_cost")
                if amount is None: cost_known=False
                else: cost+=float(amount)
            i+=1
        for key,val,known in (("costBasis",cost,cost_known),("realized",realized,realized_known),
                              ("unrealized",p.value-cost,cost_known),
                              ("pnl",p.value-cost+realized,cost_known and realized_known)):
            if known:
                out[key].append({"ts":p.ts,"value":val})
    return out
