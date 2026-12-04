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
- **Plan (what-if).** Optional planned contributions replace the pace: Roth and
  brokerage in $/month, the 401(k) as a % of each paycheck. The 401(k) plan uses
  the saved salary, single-tier employer match and IRS employee limit
  (``app_settings`` key ``projection_401k``); pay periods per year come from the
  detected paychecks unless overridden. The total at today's pace is returned
  alongside for comparison.

Plaid's investment sign convention (checked on real data): a cash ``deposit``
or a ``transfer`` in is negative, a 401(k) ``contribution`` buy is positive.
Cash ``withdrawal`` rows are ADR custody fees in practice, so they stay part
of performance rather than counting as money taken out.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from statistics import median

from .classify import WaterfallConfig, classify
from .dashboard import accounts, retirement_estimates

ROLES = ("roth", "brokerage", "retirement")
DAYS_PER_MONTH = 365.25 / 12
PACE_DAYS = 365
MAX_MONTHS = 600
SETTINGS_KEY = "projection_401k"
DEFAULT_401K = {"salary": None, "match_pct": 0.0, "match_up_to_pct": 0.0, "periods": None, "limit": 24500.0}
PERIODS = (52, 26, 24, 12)  # weekly, biweekly, semi-monthly, monthly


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


def load_401k_settings(conn: sqlite3.Connection) -> dict:
    row = conn.execute("SELECT value FROM app_settings WHERE key=?", (SETTINGS_KEY,)).fetchone()
    return {**DEFAULT_401K, **(json.loads(row[0]) if row else {})}


def validate_401k_settings(b: dict) -> dict:
    """Clean user input; raise ValueError with a readable message."""
    def num(k, lo, hi, allow_none=False):
        v = b.get(k)
        if v is None or v == "":
            if allow_none:
                return None
            raise ValueError(f"{k} is required")
        try:
            v = float(v)
        except (TypeError, ValueError):
            raise ValueError(f"{k} must be a number") from None
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be {lo:g}..{hi:g}")
        return v
    out = {"salary": num("salary", 1, 10_000_000, True), "match_pct": num("match_pct", 0, 200),
           "match_up_to_pct": num("match_up_to_pct", 0, 100), "limit": num("limit", 1000, 200_000)}
    per = num("periods", 1, 52, True)
    if per is not None and per != int(per):
        raise ValueError("periods must be a whole number")
    out["periods"] = None if per is None else int(per)
    return out


def detected_periods(paydays: list[str]) -> int | None:
    """Pay periods per year from the median gap between the last few regular paychecks."""
    ds = sorted({date.fromisoformat(d) for d in paydays})[-9:]
    if len(ds) < 3:
        return None
    gap = median((b - a).days for a, b in zip(ds, ds[1:]))
    if gap <= 0:
        return None
    guess = 365.25 / gap
    return min(PERIODS, key=lambda p: abs(p - guess))


def plan_401k(pct: float, s: dict, periods: int | None) -> dict:
    """Employee contribution at pct% of pay (capped at the IRS limit) plus single-tier match."""
    out = {"pct": pct, "periods": periods, "salary": s["salary"], "limit": s["limit"]}
    if not s["salary"] or not periods:
        return {**out, "ready": False, "monthly": None,
                "missing": "salary" if not s["salary"] else "pay periods"}
    salary = s["salary"]
    gross = salary / periods
    wanted = salary * pct / 100
    # Paycheck by paycheck: deferrals stop once the IRS limit is reached, and the per-paycheck match
    # stops with them (no true-up), so front-loading past the limit forfeits some match.
    employee = match = 0.0
    for _ in range(periods):
        d = min(gross * pct / 100, s["limit"] - employee)
        if d <= 0:
            break
        employee += d
        match += min(d, gross * s["match_up_to_pct"] / 100) * s["match_pct"] / 100
    full_match = salary * min(pct, s["match_up_to_pct"]) / 100 * s["match_pct"] / 100
    return {**out, "ready": True, "gross_per_paycheck": round(salary / periods, 2),
            "employee_per_paycheck": round(wanted / periods, 2), "match_per_paycheck": round(match / periods, 2),
            "employee_annual": round(employee, 2), "match_annual": round(match, 2),
            "capped": wanted > s["limit"] + 0.005, "limit_pct": round(s["limit"] / salary * 100, 2),
            "match_lost": round(max(full_match - match, 0.0), 2),
            "full_match_pct": s["match_up_to_pct"], "missing_match": pct < s["match_up_to_pct"],
            "monthly": round((employee + match) / 12, 2)}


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
                today: date | None = None, plan: dict | None = None) -> dict:
    """plan: optional {"roth": $/mo, "brokerage": $/mo, "retirement_pct": % of each paycheck}."""
    today = today or date.today()
    months = max(1, min(int(months), MAX_MONTHS))
    plan = {k: v for k, v in (plan or {}).items() if v is not None}
    accts = accounts(conn, cfg)
    rows = classify(conn, cfg, today=today)
    retirement_estimates(conn, accts, rows)
    settings = load_401k_settings(conn)
    detected = detected_periods([r.date for r in rows if r.cls == "paycheck" and r.date <= today.isoformat()
                                 and (not r.bonus_candidate or r.bonus_decision == "paycheck")])
    periods = settings["periods"] or detected
    k401 = plan_401k(plan["retirement_pct"], settings, periods) if "retirement_pct" in plan else None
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
        planned = (k401 or {}).get("monthly") if a["role"] == "retirement" else plan.get(a["role"])
        monthly = pace["monthly"] if planned is None else planned
        series = project(balance, annual, monthly, months)
        contributed = round(monthly * months, 2)
        out.append({"account_id": a["account_id"], "role": a["role"], "label": a["label"],
                    "institution": a["institution"], "balance": round(balance, 2), "estimated": bool(est),
                    "rate": {"annual": annual, "source": "measured" if use_measured else "assumed",
                             "measured": meas},
                    "contribution": pace, "planned": planned, "monthly": monthly,
                    "final": series[-1], "contributed": contributed,
                    "growth": round(series[-1] - balance - contributed, 2), "series": series,
                    "pace_series": project(balance, annual, pace["monthly"], months) if planned is not None else series})
    order = {r: i for i, r in enumerate(ROLES)}
    out.sort(key=lambda p: (order[p["role"]], p["label"]))
    total_series = [round(sum(p["series"][i] for p in out), 2) for i in range(months + 1)]
    bal = round(sum(p["balance"] for p in out), 2)
    contributed = round(sum(p["contributed"] for p in out), 2)
    pace_total = [round(sum(p["pace_series"][i] for p in out), 2) for i in range(months + 1)]
    for p in out:
        del p["pace_series"]
    return {"today": today.isoformat(), "months": months,
            "assumed_rate": cfg.projection_rate, "min_months": cfg.projection_min_months,
            "accounts": out, "plan_active": any(p["planned"] is not None for p in out),
            "k401": {"settings": settings, "detected_periods": detected, "plan": k401},
            "pace_total": {"final": pace_total[-1], "series": pace_total},
            "total": {"balance": bal, "final": total_series[-1], "contributed": contributed,
                      "growth": round(total_series[-1] - bal - contributed, 2), "series": total_series}}
