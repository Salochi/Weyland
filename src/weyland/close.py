"""Monthly close: income, spending and surplus per calendar month.

Figures (all positive numbers, dollars):

- ``paychecks``     regular employer deposits (bonus candidates excluded)
- ``bonus_candidates`` deposits flagged as possible bonus that the user hasn't
  decided yet (a close is blocked until he does); never part of the surplus
- ``bonus``         candidates the user confirmed as bonus; routed by the waterfall,
  never part of the surplus. A candidate he marks "paycheck" counts as one.
- ``spending``      what the user bought: purchases − unpaired refunds, excluding
  fixed costs and subscriptions. Fully refunded purchases and their refunds
  are dropped entirely (they net to 0). Card payments and internal transfers
  never count.
- ``subscriptions`` recurring services (categories in ``[spending]
  subscriptions``), net of refunds.
- ``fixed``         rent and recurring bills (``[spending] fixed``) minus
  reimbursements: the roommate's Zelle-ins repay his share of rent/utilities.
- ``outflows``      spending + subscriptions + fixed (what v1 called spending;
  closes frozen before the split are drift-checked against this).
- ``surplus``       paychecks − outflows. A health metric only: the waterfall
  works off the HYSA balance, so this is never added on top of it.
- ``interest`` and ``other_income`` (gifts, rewards payouts) are shown
  separately and stay out of the surplus.

A month can be closed once it is over plus ``close_grace_days`` (Capital One
posts late), every in-scope institution's history covers the whole month, and
nothing in it is waiting for review or for a transfer's other leg. Closing freezes the figures in ``month_closes``; recomputing later and
getting different numbers is reported as drift instead of silently changing
history.

Month-end HYSA balance: Plaid only reports the balance "now", so the balance
at the end of month M is reconstructed by replaying posted transactions
backwards from the latest reported balance:

    balance(end of M) = current + sum(amount of posted txns dated after M)

(Plaid sign: amount > 0 is money out, so adding it back undoes it.) This is
exact as long as no posted transaction is missing. Daily balance snapshots,
recorded on every sync, check it: a snapshot taken on day d must match the
reconstruction for d, d-1 or d-2 within $1, otherwise the month is flagged.
The sync may run before or after that day's postings, and banks can lag Plaid's
posting date by up to two days over a weekend (Oct 31 2026 was a Saturday).
"""

from __future__ import annotations

import json
import sqlite3
from calendar import monthrange
from datetime import date, timedelta
from itertools import combinations
from typing import Any

from .classify import WaterfallConfig, classify, resolve_roles
from .db import now_iso
from .match import needs_review
from .waterfall import recommend

FIELDS = ("paychecks", "bonus_candidates", "bonus", "spending", "subscriptions", "fixed", "outflows",
          "surplus", "interest", "other_income", "purchases", "refunds", "reimbursements")
# Closes frozen before the spending/subscriptions/fixed split stored the total as "spending".
LEGACY = {"outflows": "spending"}


class CloseError(RuntimeError):
    pass


def _month_bounds(month: str) -> tuple[date, date]:
    y, m = int(month[:4]), int(month[5:7])
    return date(y, m, 1), date(y, m, monthrange(y, m)[1])


def _prev_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y - (m == 1)}-{12 if m == 1 else m - 1:02d}"


def is_rent_window_row(r, cfg: WaterfallConfig) -> bool:
    """Rent or a roommate reimbursement: the rows the rent window moves."""
    return r.cls == "reimbursement" or (r.cls in ("spending", "refund") and r.category == "rent")


def close_month_of(r, cfg: WaterfallConfig) -> str:
    """The close month a row counts toward.

    Calendar month, except under the rent window: rent and roommate
    reimbursements dated on day 1..``rent_late_day`` belong to the month
    before (rent that went out late, Nov 2 2026). Day 25-31 is already in the
    right month. Only :func:`rows_for_month` decides whether a month uses the
    window, so months before ``rent_window_from`` keep calendar figures.
    """
    m = r.date[:7]
    if cfg.rent_window_from and int(r.date[8:10]) <= cfg.rent_late_day and is_rent_window_row(r, cfg):
        return _prev_month(m)
    return m


def rows_for_month(rows: list, cfg: WaterfallConfig, month: str) -> list:
    """Rows counted in `month`'s close.

    From ``rent_window_from`` on, rows go by :func:`close_month_of`. Earlier
    months stay on calendar dates; a late rent moved back into one of them
    (Nov 2 rent for a closed October) is counted in neither month.
    """
    if not cfg.rent_window_from or month < cfg.rent_window_from:
        return [r for r in rows if r.date[:7] == month]
    return [r for r in rows if close_month_of(r, cfg) == month]


BALANCE_TOLERANCE = 1.00
# A snapshot may lag the posting dates by this many days (weekend postings).
BALANCE_LAG_DAYS = 2
# Recent snapshots that vote on the replay anchor (see BalanceReplay). An anchor
# other than Plaid's current needs at least ANCHOR_QUORUM votes, so a few stale
# snapshots can't outvote it.
ANCHOR_WINDOW = 14
ANCHOR_QUORUM = 5
# A lagging snapshot may have skipped any subset of its last LAG days' postings,
# but only when there are few enough of them to try every subset.
LAG_SUBSET_MAX = 10


def _hysa_id(conn: sqlite3.Connection, cfg: WaterfallConfig) -> str | None:
    return next((a for a, r in resolve_roles(conn, cfg).items() if r == "hysa"), None)


class BalanceReplay:
    """Reconstruct an account's end-of-day balance on past dates.

    Depository accounts: balance = current + later amounts (amount > 0 left).
    Credit cards (``credit=True``): Plaid's ``current`` is the amount owed and
    a purchase (amount > 0) raised it, so owed = current − later amounts.

    Anchor: Plaid's ``current`` can include a charge whose transaction hasn't
    synced yet (seen on a card, Dec 2026). Anchoring on it would shift every past date by
    that charge and fail every snapshot. So the recent snapshots vote: the
    anchor is the one most of them agree with, provided it reaches a quorum;
    otherwise, and on ties, Plaid's ``current`` stands.
    ``reported_current`` keeps Plaid's value; ``anchor_offset`` is the gap.
    """

    def __init__(self, conn: sqlite3.Connection, account_id: str, credit: bool = False):
        self.sign = -1 if credit else 1
        row = conn.execute("SELECT current FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        self.reported_current = self.current = row[0] if row else None
        self.txns = [(r[0], r[1]) for r in conn.execute(
            "SELECT date, amount FROM transactions WHERE account_id=? AND pending=0", (account_id,))]
        self.snaps = [(r[0], r[1]) for r in conn.execute(
            "SELECT date, current FROM balance_snapshots WHERE account_id=? AND current IS NOT NULL "
            "ORDER BY date", (account_id,))]
        if self.current is not None:
            self.current = self._consensus_anchor(self.current)
        self.anchor_offset = (0.0 if self.current is None or self.reported_current is None
                              else round(self.reported_current - self.current, 2))

    def _later(self, d: str) -> float:
        return sum(a for dt, a in self.txns if dt > d)

    def _value(self, base: float, d: str) -> float:
        return round(base + self.sign * self._later(d), 2)

    def _matches(self, base: float, d: str, reported: float) -> bool:
        day = date.fromisoformat(d)
        if any(abs(self._value(base, (day - timedelta(days=k)).isoformat()) - reported) <= BALANCE_TOLERANCE
               for k in range(BALANCE_LAG_DAYS + 1)):
            return True
        # The bank applied some of the last LAG days' postings but not others
        # (Dec 1 2026: Nov 30's other postings were in, the interest wasn't yet).
        lo = (day - timedelta(days=BALANCE_LAG_DAYS)).isoformat()
        recent = [a for dt, a in self.txns if lo < dt <= d]
        if not recent or len(recent) > LAG_SUBSET_MAX:
            return False
        v = self._value(base, d)
        return any(abs(v + self.sign * sum(c) - reported) <= BALANCE_TOLERANCE
                   for n in range(1, len(recent) + 1) for c in combinations(recent, n))

    def _consensus_anchor(self, current: float) -> float:
        recent = self.snaps[-ANCHOR_WINDOW:]
        if not recent:
            return current

        def votes(base: float) -> int:
            return sum(self._matches(base, d, rep) for d, rep in recent)

        best, best_votes = current, votes(current)
        for d, rep in recent:
            day = date.fromisoformat(d)
            for k in range(BALANCE_LAG_DAYS + 1):
                # the base that makes this snapshot exact as the balance at d-k
                base = round(rep - self.sign * self._later((day - timedelta(days=k)).isoformat()), 2)
                if abs(base - best) <= BALANCE_TOLERANCE:
                    continue
                n = votes(base)
                if n >= ANCHOR_QUORUM and n > best_votes:  # strictly more: Plaid's current wins ties
                    best, best_votes = base, n
        return best

    def at(self, d: str) -> float | None:
        if self.current is None:
            return None
        return self._value(self.current, d)

    def mismatches(self, start: str, end: str) -> list[dict]:
        """Snapshots in [start, end] that don't match the reconstruction."""
        if self.current is None:
            return []
        return [{"date": d, "reported": reported, "reconstructed": self.at(d)}
                for d, reported in self.snaps
                if start <= d <= end and not self._matches(self.current, d, reported)]


def figures(rows: list) -> dict:
    """Close figures for one month's classified rows."""
    s = {k: 0.0 for k in FIELDS}
    cats: dict[str, float] = {}
    by_bucket = {"spending": 0.0, "subscriptions": 0.0, "fixed": 0.0}
    for r in rows:
        if r.cls in ("spending", "refund") and r.match_status != "refunded":
            by_bucket[r.bucket or "spending"] += r.amount
        amt = r.amount  # Plaid: > 0 = money out
        if r.cls == "paycheck":
            if not r.bonus_candidate or r.bonus_decision == "paycheck":
                s["paychecks"] += -amt
            else:
                s["bonus" if r.bonus_decision == "bonus" else "bonus_candidates"] += -amt
        elif r.cls == "interest":
            s["interest"] += -amt
        elif r.cls == "other_income":
            s["other_income"] += -amt
        elif r.cls in ("spending", "refund") and r.match_status == "refunded":
            continue  # full refund pair nets to zero
        elif r.cls == "spending":
            s["purchases"] += amt
            cats[r.category] = cats.get(r.category, 0.0) + amt
        elif r.cls == "refund":
            s["refunds"] += -amt
            cats[r.category] = cats.get(r.category, 0.0) + amt
        elif r.cls == "reimbursement":
            s["reimbursements"] += -amt
            cats["reimbursed"] = cats.get("reimbursed", 0.0) + amt
    s["spending"] = by_bucket["spending"]
    s["subscriptions"] = by_bucket["subscriptions"]
    s["fixed"] = by_bucket["fixed"] - s["reimbursements"]
    s["outflows"] = s["spending"] + s["subscriptions"] + s["fixed"]
    s["surplus"] = s["paychecks"] - s["outflows"]
    out: dict[str, Any] = {k: round(v, 2) for k, v in s.items()}
    out["categories"] = {k: round(v, 2) for k, v in sorted(cats.items(), key=lambda kv: -kv[1])}
    return out


def months(conn: sqlite3.Connection, cfg: WaterfallConfig, today: date | None = None) -> list[dict]:
    """Every month with data, newest first, with figures and close status."""
    today = today or date.today()
    rows = classify(conn, cfg, today=today)
    if not rows:
        return []
    item_of: dict[str, str] = {r[0]: r[1] for r in conn.execute("SELECT account_id, item_id FROM accounts")}
    roles = resolve_roles(conn, cfg)
    item_start: dict[str, str] = {}
    for r in rows:
        it = item_of[r.account_id]
        item_start[it] = min(item_start.get(it, r.date), r.date)
    cash_items = {item_of[a] for a, role in roles.items() if role in ("hysa", "checking", "card")}
    snaps = {r["month"]: r for r in conn.execute("SELECT * FROM month_closes")}
    hysa = _hysa_id(conn, cfg)
    replay = BalanceReplay(conn, hysa) if hysa else None
    card_names = {r[0]: f"{r[1]} {r[2]}" for r in conn.execute(
        "SELECT a.account_id, i.institution_name, COALESCE(a.mask, a.name) FROM accounts a "
        "JOIN items i USING(item_id)")}
    cards = {a: BalanceReplay(conn, a, credit=True) for a, role in roles.items() if role == "card"}

    out = []
    wait_days = max(cfg.close_grace_days, cfg.rent_late_day if cfg.rent_window_from else 0)
    for m in sorted({r.date[:7] for r in rows} | set(snaps), reverse=True):
        start, end = _month_bounds(m)
        in_m = rows_for_month(rows, cfg, m)
        fig = figures(in_m)
        # rent counted here but dated after month end: still in the month-end balance
        late_rent = [r for r in in_m if r.date > end.isoformat() and is_rent_window_row(r, cfg)]
        early = [r for r in rows if r.date[:7] == m and is_rent_window_row(r, cfg) and r not in in_m]
        rent_pending = round(sum(r.amount for r in late_rent
                                 if r.account_id == hysa and r.cls in ("spending", "refund")), 2)
        partial = sorted(it for it in cash_items if item_start.get(it, "9999") > start.isoformat())
        blockers = []
        if today <= end + timedelta(days=wait_days):
            blockers.append("month not over" if today <= end else
                            f"waiting {wait_days}-day grace for late postings")
        if partial:
            blockers.append("partial history (an institution's data starts mid-month or later)")
        n_review = sum(needs_review(r) for r in in_m)
        if n_review:
            blockers.append(f"{n_review} transaction(s) need review")
        n_wait = sum(r.match_status == "awaiting" for r in in_m)
        if n_wait:
            blockers.append(f"{n_wait} transfer(s) awaiting the other side")
        bal = None
        if replay and today > end:
            check = replay.mismatches(start.isoformat(), (end + timedelta(days=1)).isoformat())
            bal = {"date": end.isoformat(), "amount": replay.at(end.isoformat()), "mismatches": check}
            if check:
                blockers.append("HYSA balance check failed: reported balance doesn't match transactions")
        owed = None
        if today > end and cards:
            owed, bad = {}, []
            for a, rp in cards.items():
                owed[card_names.get(a, a)] = rp.at(end.isoformat()) or 0.0
                if rp.mismatches(start.isoformat(), (end + timedelta(days=1)).isoformat()):
                    bad.append(card_names.get(a, a))
            if bad:
                blockers.append("card balance check failed: " + ", ".join(sorted(bad)))
        n_undecided = sum(r.bonus_candidate and r.bonus_decision is None for r in in_m)
        if n_undecided:
            blockers.append(f"{n_undecided} possible bonus deposit(s) need a decision")
        entry = {"month": m, "figures": fig, "partial_history": bool(partial),
                 "partial_institutions": partial, "blockers": blockers,
                 "status": "closed" if m in snaps else ("closeable" if not blockers else "open"),
                 "month_end_balance": bal, "cards_owed": owed,
                 "bonus_candidates": [{"transaction_id": r.transaction_id, "date": r.date, "amount": -r.amount,
                                       "decision": r.bonus_decision} for r in in_m if r.bonus_candidate],
                 "rent_window": {"counted_late": [{"date": r.date, "cls": r.cls} for r in late_rent],
                                 # to = None: its month predates the window, so it's counted nowhere
                                 "moved_out": [{"date": r.date, "cls": r.cls,
                                                "to": (close_month_of(r, cfg)
                                                       if close_month_of(r, cfg) >= (cfg.rent_window_from or "")
                                                       else None)}
                                               for r in early]},
                 "recommendation": None}
        if cfg.start and m >= cfg.start and bal and owed is not None and m not in snaps:
            entry["recommendation"] = recommend(conn, cfg, m, bal["amount"], owed, fig["bonus"],
                                                rent_pending=rent_pending)
        if m in snaps:
            snap = snaps[m]
            frozen = json.loads(snap["figures_json"])
            entry["closed_at"] = snap["closed_at"]
            entry["frozen"] = frozen
            entry["hysa_balance"] = snap["hysa_balance"]
            entry["balance_as_of"] = snap["balance_as_of"]
            if snap["recommendation_json"]:
                entry["recommendation"] = json.loads(snap["recommendation_json"])
            legacy = "fixed" not in frozen
            entry["drift"] = {}
            for k in FIELDS:
                fk = LEGACY.get(k, k) if legacy else k
                if legacy and (k in ("spending", "subscriptions", "fixed") or fk not in frozen):
                    continue  # not comparable with a pre-split snapshot
                if abs((frozen.get(fk) or 0) - fig[k]) >= 0.005:
                    entry["drift"][k] = {"frozen": frozen.get(fk), "now": fig[k]}
            now_bal = bal["amount"] if bal else None
            if snap["hysa_balance"] is not None and now_bal is not None \
                    and abs(snap["hysa_balance"] - now_bal) >= 0.005:
                entry["drift"]["hysa_balance"] = {"frozen": snap["hysa_balance"], "now": now_bal}
        out.append(entry)
    return out


def close_month(conn: sqlite3.Connection, cfg: WaterfallConfig, month: str,
                today: date | None = None) -> dict:
    today = today or date.today()
    entry = next((e for e in months(conn, cfg, today) if e["month"] == month), None)
    if entry is None:
        raise CloseError(f"no data for {month}")
    if entry["status"] == "closed":
        raise CloseError(f"{month} is already closed (reopen it first)")
    if entry["blockers"]:
        raise CloseError(f"{month} can't be closed yet: " + "; ".join(entry["blockers"]))
    rec = entry["recommendation"]
    if rec and rec.get("error"):
        raise CloseError(f"{month} can't be closed yet: {rec['error']}")
    mb = entry["month_end_balance"] or {}
    bal, as_of = mb.get("amount"), mb.get("date")
    conn.execute("INSERT INTO month_closes(month, figures_json, hysa_balance, balance_as_of, balance_source, "
                 "recommendation_json, closed_at) VALUES (?,?,?,?,?,?,?)",
                 (month, json.dumps(entry["figures"]), bal, as_of,
                  "reconstructed" if bal is not None else None,
                  json.dumps(rec) if rec else None, now_iso()))
    conn.commit()
    return {"month": month, "hysa_balance": bal, "balance_as_of": as_of, "recommendation": rec}


def reopen_month(conn: sqlite3.Connection, month: str) -> None:
    if conn.execute("DELETE FROM month_closes WHERE month=?", (month,)).rowcount == 0:
        raise CloseError(f"{month} is not closed")
    conn.commit()
