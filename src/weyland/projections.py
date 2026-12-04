"""Projections tab: where the Roth, brokerage and 401(k) end up if today's pace holds.

A toy forecast, informational only; nothing here feeds the close or waterfall.

Per account:
- **Rate.** The measured annual return over the account's balance-snapshot
  window, via Modified Dietz so money paid in doesn't count as gain. It is used
  once the window covers ``[projections] min_months``; until then the assumed
  ``[projections] rate`` is used (a 6-week window annualised is mostly noise).
- **Contributions.** Money paid in over the last 365 days (or since the
  account's first investment transaction, if newer), as a monthly pace. A
  half-synced 401(k) adds its estimated paycheck contributions. An account
  younger than a year is measured from its first inflow to its last.
- **Projection.** Monthly compounding at the annual rate, contribution added at
  each month end, starting from today's balance (the estimate for a half-synced
  401(k)).

Plaid's investment sign convention (checked on real data): a cash ``deposit``
or a ``transfer`` in is negative, a 401(k) ``contribution`` buy is positive.
Cash ``withdrawal`` rows are ADR custody fees in practice, so they stay part
of performance rather than counting as money taken out.
"""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta

from .classify import WaterfallConfig, classify
from .dashboard import accounts, retirement_estimates

ROLES = ("roth", "brokerage", "retirement")
DAYS_PER_MONTH = 365.25 / 12
PACE_DAYS = 365
MAX_MONTHS = 600


def inflows(conn: sqlite3.Connection, account_id: str) -> list[tuple[str, float]]:
    """(date, amount paid in) for each external deposit/transfer/contribution; positive = in."""
    out = []
    for d, typ, sub, amt in conn.execute(
            "SELECT date, type, subtype, amount FROM investment_transactions WHERE account_id=? AND date IS NOT NULL "
            "AND amount IS NOT NULL AND subtype IN ('deposit', 'transfer', 'contribution') ORDER BY date",
            (account_id,)):
        v = abs(amt) if sub == "contribution" else -amt
        if v:
            out.append((d, v))
    return out


def measured_return(conn: sqlite3.Connection, account_id: str, flows: list[tuple[str, float]],
                    today: date) -> dict | None:
    """Annualised Modified Dietz return over the account's snapshot window, or None."""
    snaps = conn.execute("SELECT date, current FROM balance_snapshots WHERE account_id=? AND current IS NOT NULL "
                         "AND date <= ? ORDER BY date", (account_id, today.isoformat())).fetchall()
    if len(snaps) < 2:
        return None
    (d0, v0), (d1, v1) = snaps[0], snaps[-1]
    t0, t1 = date.fromisoformat(d0), date.fromisoformat(d1)
    days = (t1 - t0).days
    if days <= 0:
        return None
    inside = [(date.fromisoformat(d), v) for d, v in flows if d0 < d <= d1]
    net = sum(v for _, v in inside)
    weighted = sum(v * (t1 - d).days / days for d, v in inside)
    base = v0 + weighted
    if base <= 0:
        return None
    period = (v1 - v0 - net) / base
    if period <= -1:
        return None
    return {"start": d0, "end": d1, "days": days, "months": round(days / DAYS_PER_MONTH, 1),
            "period_return": round(period, 6), "annual": round((1 + period) ** (365.25 / days) - 1, 6)}


def contribution_pace(flows: list[tuple[str, float]], today: date) -> dict:
    """Monthly pace of money paid in over the last year.

    An account with less than a year of inflows is measured from its first inflow
    to its last: n deposits on a schedule span n-1 intervals, so the first one
    opens the window and isn't counted. A single deposit sets no pace.
    """
    lo = (today - timedelta(days=PACE_DAYS)).isoformat()
    flows = sorted(f for f in flows if f[0] <= today.isoformat())
    recent = [(d, v) for d, v in flows if d > lo]
    if flows and flows[0][0] > lo:
        span = (date.fromisoformat(flows[-1][0]) - date.fromisoformat(flows[0][0])).days
        paid = sum(v for _, v in flows[1:])
        days = max(span, 30)
    else:
        paid = sum(v for _, v in recent)
        days = PACE_DAYS
    paid = max(paid, 0.0)
    return {"monthly": round(paid / days * DAYS_PER_MONTH, 2), "window_days": days,
            "paid_in": round(paid, 2), "count": len(recent)}


def project(balance: float, annual: float, monthly: float, months: int) -> list[float]:
    """Balance at each month end for months 0..N (month 0 = today)."""
    m = (1 + annual) ** (1 / 12) - 1
    out = [round(balance, 2)]
    b = balance
    for _ in range(months):
        b = b * (1 + m) + monthly
        out.append(round(b, 2))
    return out


def projections(conn: sqlite3.Connection, cfg: WaterfallConfig, months: int = 120,
                today: date | None = None) -> dict:
    today = today or date.today()
    months = max(1, min(int(months), MAX_MONTHS))
    accts = accounts(conn, cfg)
    retirement_estimates(conn, accts, classify(conn, cfg, today=today))
    out = []
    for a in accts:
        if a["role"] not in ROLES or a["current"] is None:
            continue
        est = a.get("estimate")
        balance = est["current"] if est else a["current"]
        flows = inflows(conn, a["account_id"])
        meas = measured_return(conn, a["account_id"], flows, today)
        use_measured = meas is not None and meas["months"] >= cfg.projection_min_months
        annual = meas["annual"] if meas is not None and use_measured else cfg.projection_rate
        est_flows = [(d, est["per_paycheck"]) for d in est["paychecks"]] if est else []
        pace = contribution_pace(flows + est_flows, today)
        series = project(balance, annual, pace["monthly"], months)
        contributed = round(pace["monthly"] * months, 2)
        out.append({"account_id": a["account_id"], "role": a["role"], "label": a["label"],
                    "institution": a["institution"], "balance": round(balance, 2), "estimated": bool(est),
                    "rate": {"annual": annual, "source": "measured" if use_measured else "assumed",
                             "measured": meas},
                    "contribution": pace, "final": series[-1], "contributed": contributed,
                    "growth": round(series[-1] - balance - contributed, 2), "series": series})
    order = {r: i for i, r in enumerate(ROLES)}
    out.sort(key=lambda p: (order[p["role"]], p["label"]))
    total_series = [round(sum(p["series"][i] for p in out), 2) for i in range(months + 1)]
    bal = round(sum(p["balance"] for p in out), 2)
    contributed = round(sum(p["contributed"] for p in out), 2)
    return {"today": today.isoformat(), "months": months,
            "assumed_rate": cfg.projection_rate, "min_months": cfg.projection_min_months,
            "accounts": out,
            "total": {"balance": bal, "final": total_series[-1], "contributed": contributed,
                      "growth": round(total_series[-1] - bal - contributed, 2), "series": total_series}}
