from datetime import date

import pytest

from weyland.classify import WaterfallConfigError, parse_config
from weyland.projections import (contribution_pace, detected_periods, inflows, measured_return, plan_401k, project,
                                  projections, validate_401k_settings)

from test_classify import _db
from test_close import seed
from test_dashboard import _invest, _k401

TODAY = date(2026, 10, 24)


def _snap(db, aid, d, v):
    db.conn.execute("INSERT OR REPLACE INTO balance_snapshots(account_id, date, current, at) VALUES (?,?,?, 'x')",
                    (aid, d, v))


def _itx(db, tid, aid, d, amt, typ, sub):
    db.conn.execute("INSERT INTO investment_transactions(investment_transaction_id, account_id, item_id, date, "
                    "amount, type, subtype) VALUES (?, ?, 'i3', ?, ?, ?, ?)", (tid, aid, d, amt, typ, sub))


def test_config_defaults_and_validation():
    c = parse_config(_minimal())
    assert c.projection_rate == 0.07 and c.projection_min_months == 6
    c = parse_config({**_minimal(), "projections": {"rate": 0.05, "min_months": 3}})
    assert c.projection_rate == 0.05 and c.projection_min_months == 3
    with pytest.raises(WaterfallConfigError, match="fraction"):
        parse_config({**_minimal(), "projections": {"rate": 7}})
    with pytest.raises(WaterfallConfigError, match="at least 1"):
        parse_config({**_minimal(), "projections": {"min_months": 0}})
    with pytest.raises(WaterfallConfigError, match="numbers"):
        parse_config({**_minimal(), "projections": {"rate": "lots"}})


def _minimal():
    from test_classify import CFG
    return dict(CFG)


def test_inflow_signs_follow_plaid(tmp_path):
    db = _db(tmp_path)
    seed(db)
    _invest(db)
    _itx(db, "d", "roth", "2026-06-12", -1000, "cash", "deposit")       # money in: negative
    _itx(db, "t", "roth", "2026-06-13", -500, "transfer", "transfer")   # money in: negative
    _itx(db, "c", "k", "2026-06-14", 150, "buy", "contribution")        # 401(k) buy: positive
    _itx(db, "w", "roth", "2026-06-15", 3, "cash", "withdrawal")        # ADR fee: performance, not a flow
    _itx(db, "v", "roth", "2026-06-16", 0, "transfer", "transfer")      # in-kind: ignored
    _itx(db, "b", "roth", "2026-06-17", 200, "buy", "buy")              # a buy is internal
    _itx(db, "o", "roth", "2026-06-18", 700, "transfer", "transfer")    # money out: positive -> negative inflow
    assert inflows(db.conn, "roth") == [("2026-06-12", 1000), ("2026-06-13", 500), ("2026-06-18", -700)]
    assert inflows(db.conn, "k") == [("2026-06-14", 150)]


def test_measured_return_strips_contributions(tmp_path):
    db = _db(tmp_path)
    seed(db)
    _invest(db)
    _snap(db, "brk", "2026-01-01", 1000)
    _snap(db, "brk", "2026-12-31", 1600)
    # a 500 deposit on day 0+1: almost all of the 600 rise is new money, not gain
    flows = [("2026-01-02", 500.0)]
    m = measured_return(db.conn, "brk", flows, date(2026, 12, 31))
    assert m["days"] == 364 and m["start"] == "2026-01-01"
    assert m["period_return"] == pytest.approx(100 / (1000 + 500 * 363 / 364), rel=1e-4)
    # no deposits: plain growth
    assert measured_return(db.conn, "brk", [], date(2026, 12, 31))["period_return"] == pytest.approx(0.6)
    # a flow outside the window doesn't count
    assert measured_return(db.conn, "brk", [("2025-06-01", 500.0)], date(2026, 12, 31))["period_return"] \
        == pytest.approx(0.6)
    # snapshots after today are ignored; one snapshot isn't a return
    assert measured_return(db.conn, "brk", [], date(2026, 6, 1)) is None


def test_contribution_pace():
    today = date(2026, 10, 24)
    # a year of monthly 100s: 1200 / year
    year = [(f"{y}-{m:02d}-06", 100.0) for y, m in [(2025, 11), (2025, 12)] + [(2026, k) for k in range(1, 11)]]
    p = contribution_pace([("2024-01-01", 999.0)] + year, today)
    assert p["window_days"] == 365 and p["count"] == 12
    assert p["monthly"] == pytest.approx(1200 / 365 * 365.25 / 12, abs=0.01)
    # newer than a year: first to last deposit; the first opens the window and isn't counted
    p = contribution_pace([("2026-08-06", 100.0), ("2026-09-06", 100.0), ("2026-10-06", 100.0)], today)
    assert p["window_days"] == 61 and p["paid_in"] == 200
    assert p["monthly"] == pytest.approx(200 / 61 * 365.25 / 12, abs=0.01)
    # a short span is floored at 30 days; one deposit sets no pace; nothing paid in is 0
    assert contribution_pace([("2026-10-01", 100.0), ("2026-10-08", 100.0)], today)["window_days"] == 30
    assert contribution_pace([("2026-10-01", 500.0)], today)["monthly"] == 0
    assert contribution_pace([], today)["monthly"] == 0
    # future-dated rows are ignored
    assert contribution_pace([("2024-01-01", 999.0)] + year + [("2026-12-01", 5000.0)], today)["paid_in"] == 1200


def test_project_compounds_monthly():
    s = project(1000, 0.12, 0, 12)
    assert len(s) == 13 and s[0] == 1000 and s[-1] == pytest.approx(1120, abs=0.01)
    assert project(0, 0.0, 50, 6)[-1] == 300
    assert project(100, 0.0, 0, 3) == [100, 100, 100, 100]


def test_projections_assumed_until_enough_history(tmp_path):
    db = _db(tmp_path)
    seed(db)
    c = parse_config(_invest(db))
    _snap(db, "roth", "2026-09-01", 2500)
    _snap(db, "roth", "2026-10-20", 3000)  # ~1.6 months: too short to trust
    p = projections(db.conn, c, 12, TODAY)
    roth = next(a for a in p["accounts"] if a["role"] == "roth")
    assert roth["rate"]["source"] == "assumed" and roth["rate"]["annual"] == 0.07
    assert roth["rate"]["measured"]["months"] == pytest.approx(1.6, abs=0.1)
    assert [a["role"] for a in p["accounts"]] == ["roth", "brokerage", "retirement"]
    assert len(roth["series"]) == 13 and roth["final"] == pytest.approx(3000 * 1.07, abs=0.01)
    # with min_months lowered, the measured rate is used
    c2 = parse_config({**_invest_cfg(), "projections": {"min_months": 1}})
    roth = next(a for a in projections(db.conn, c2, 12, TODAY)["accounts"] if a["role"] == "roth")
    assert roth["rate"]["source"] == "measured" and roth["rate"]["annual"] > 0.07
    t = p["total"]
    assert t["series"][0] == t["balance"] == 3000 + 5000 + 8000
    assert t["final"] == pytest.approx(t["balance"] + t["contributed"] + t["growth"], abs=0.02)


def _invest_cfg():
    from test_dashboard import V2
    return {**V2, "accounts": {**V2["accounts"], "brokerage": "Broker:br", "roth": "Broker:ro",
                               "retirement": "Broker:k"}}


def test_projections_include_contributions(tmp_path):
    db = _db(tmp_path)
    seed(db)
    c = parse_config(_invest(db))
    _itx(db, "d0", "brk", "2025-06-01", -9999, "cash", "deposit")  # more than a year ago
    for i, m in enumerate(range(1, 11)):
        _itx(db, f"d{m}", "brk", f"2026-{m:02d}-06", -100, "cash", "deposit")
    brk = next(a for a in projections(db.conn, c, 24, TODAY)["accounts"] if a["role"] == "brokerage")
    assert brk["contribution"]["count"] == 10 and brk["contribution"]["paid_in"] == 1000
    assert brk["contributed"] == pytest.approx(brk["contribution"]["monthly"] * 24, abs=0.01)
    assert brk["final"] > 5000 * 1.07 ** 2 + 1000  # growth on contributions too


def test_projections_use_half_synced_401k_estimate(tmp_path):
    db = _db(tmp_path)
    seed(db)
    from test_close import _tx
    _tx(db, "pay3", "hysa", "2026-09-04", -2000, "ACME CORP PAYROLL", "INCOME", "INCOME_OTHER")
    c, _ = _k401(db)
    k = next(a for a in projections(db.conn, c, 12, TODAY)["accounts"] if a["role"] == "retirement")
    assert k["estimated"] and k["balance"] == 8000 + 2 * 160
    # pace: Jul 24 opens the window; Aug 7 plus the estimated Aug 21 + Sep 4 paychecks count
    assert k["contribution"]["paid_in"] == 160 + 2 * 160
    assert k["contribution"]["window_days"] == (date(2026, 9, 4) - date(2026, 7, 24)).days


S401 = {"salary": 78000.0, "match_pct": 100.0, "match_up_to_pct": 6.0, "periods": None, "limit": 24500.0}


def test_plan_401k_match_and_limit():
    p = plan_401k(10, S401, 26)
    assert p["ready"] and p["gross_per_paycheck"] == 3000 and p["employee_per_paycheck"] == 300
    assert p["match_per_paycheck"] == 180 and p["employee_annual"] == 7800 and p["match_annual"] == 4680
    assert p["monthly"] == round((7800 + 4680) / 12, 2) and not p["capped"] and not p["missing_match"]
    # below the match ceiling: matched one-for-one, flagged as leaving match on the table
    p = plan_401k(4, S401, 26)
    assert p["match_annual"] == 3120 and p["missing_match"]
    # a 50% match on the first 6%
    assert plan_401k(6, {**S401, "match_pct": 50}, 26)["match_annual"] == 2340
    # past the IRS limit: deferrals stop after paycheck 21 ($1,200 x 20 + $500), and the match stops with them
    p = plan_401k(40, S401, 26)
    assert p["capped"] and p["employee_annual"] == 24500 and p["employee_per_paycheck"] == 1200
    assert p["limit_pct"] == pytest.approx(31.41, abs=0.01)
    assert p["match_annual"] == 20 * 180 + 180 and p["match_lost"] == 4680 - 3780
    # exactly at the limit isn't "capped" and loses nothing
    p = plan_401k(24500 / 78000 * 100, S401, 26)
    assert not p["capped"] and p["match_lost"] == 0
    # big salary: limit hit after 6.37 checks; the partial 7th check's deferral is still matched in full
    big = plan_401k(10, {**S401, "salary": 1_000_000.0}, 26)
    per = 1_000_000 / 26
    assert big["employee_annual"] == 24500
    assert big["match_annual"] == pytest.approx(6 * per * 0.06 + min(24500 - 6 * per * 0.10, per * 0.06), abs=0.01)
    # missing inputs say what's missing
    assert plan_401k(10, {**S401, "salary": None}, 26)["missing"] == "salary"
    assert plan_401k(10, S401, None)["missing"] == "pay periods"


def test_detected_periods():
    biweekly = [f"2026-{m:02d}-{d:02d}" for m, d in ((7, 3), (7, 17), (7, 31), (8, 14), (8, 28), (9, 11))]
    assert detected_periods(biweekly) == 26
    assert detected_periods(["2026-07-01", "2026-07-15", "2026-08-01", "2026-08-15", "2026-09-01"]) == 24
    assert detected_periods(["2026-07-01", "2026-08-01", "2026-09-01"]) == 12
    assert detected_periods(["2026-07-01", "2026-07-15"]) is None


def test_validate_401k_settings():
    ok = validate_401k_settings({"salary": "78000", "match_pct": 100, "match_up_to_pct": 6, "periods": "",
                                 "limit": 24500})
    assert ok == {**S401}
    assert validate_401k_settings({**S401, "periods": 26})["periods"] == 26
    for bad, msg in (({"salary": -5}, "salary"), ({"match_pct": "x"}, "match_pct"), ({"periods": 26.5}, "whole"),
                     ({"match_up_to_pct": 101}, "match_up_to_pct"), ({"limit": None}, "limit")):
        with pytest.raises(ValueError, match=msg):
            validate_401k_settings({**S401, **bad})


def test_projections_plan_overrides_pace(tmp_path):
    db = _db(tmp_path)
    seed(db)
    c = parse_config(_invest(db))
    for m in range(1, 11):
        _itx(db, f"d{m}", "brk", f"2026-{m:02d}-06", -100, "cash", "deposit")
    base = projections(db.conn, c, 24, TODAY)
    assert not base["plan_active"] and base["pace_total"]["series"] == base["total"]["series"]
    p = projections(db.conn, c, 24, TODAY, plan={"brokerage": 1500, "roth": None})
    brk = next(a for a in p["accounts"] if a["role"] == "brokerage")
    roth = next(a for a in p["accounts"] if a["role"] == "roth")
    assert p["plan_active"] and brk["planned"] == 1500 and brk["monthly"] == 1500 and brk["contributed"] == 36000
    assert roth["planned"] is None and roth["monthly"] == roth["contribution"]["monthly"]
    assert p["pace_total"]["final"] == base["total"]["final"] and p["total"]["final"] > base["total"]["final"]
    # the 401(k) plan needs saved settings; without them it falls back to pace and says what's missing
    p = projections(db.conn, c, 24, TODAY, plan={"retirement_pct": 10})
    k = next(a for a in p["accounts"] if a["role"] == "retirement")
    assert k["planned"] is None and p["k401"]["plan"]["missing"] == "salary"
    db.conn.execute("INSERT INTO app_settings(key, value, at) VALUES ('projection_401k', ?, 'x')",
                    ('{"salary": 78000, "match_pct": 100, "match_up_to_pct": 6, "periods": 26, "limit": 24500}',))
    p = projections(db.conn, c, 24, TODAY, plan={"retirement_pct": 10})
    k = next(a for a in p["accounts"] if a["role"] == "retirement")
    assert k["planned"] == round((7800 + 4680) / 12, 2) and p["k401"]["plan"]["periods"] == 26
    # an override beats the detected count
    db.conn.execute("UPDATE app_settings SET value=? WHERE key='projection_401k'",
                    ('{"salary": 78000, "match_pct": 100, "match_up_to_pct": 6, "periods": 24, "limit": 24500}',))
    assert projections(db.conn, c, 12, TODAY, plan={"retirement_pct": 10})["k401"]["plan"]["gross_per_paycheck"] == 3250


def test_projections_api(tmp_path):
    import httpx
    from fastapi.testclient import TestClient
    from weyland.config import Settings
    from weyland.crypto import create_key
    from weyland.plaid_client import PlaidClient
    from weyland.web import create_app

    key = tmp_path / "token.key"
    create_key(key)
    s = Settings(plaid_env="sandbox", client_id="cid", secret="s" * 30, db_path=tmp_path / "t.db",
                 key_path=key, allowed_users=frozenset({"user@example.com"}))
    db = _db(tmp_path)
    seed(db)
    cfgp = tmp_path / "waterfall.toml"
    cfgp.write_text('[accounts]\nhysa = "Bank:1111"\nchecking = "Bank:2222"\ncard = ["Bank:3333", "CU:Rewards Card"]\n'
                    'ignore = ["CU:4444"]\n[rules]\nemployer = ["^ACME CORP"]\n[roth_limits]\n2026 = 7500\n'
                    '[projections]\nrate = 0.05\n')
    c = TestClient(create_app(s, PlaidClient(s, transport=httpx.MockTransport(lambda r: httpx.Response(500))),
                              waterfall_path=cfgp))
    h = {"tailscale-user-login": "user@example.com"}
    assert c.get("/api/projections", headers={"tailscale-user-login": "x@y.z"}).status_code == 403
    p = c.get("/api/projections?months=24", headers=h).json()
    assert p["months"] == 24 and p["assumed_rate"] == 0.05 and len(p["total"]["series"]) == 25
    assert c.get("/api/projections?months=0", headers=h).status_code == 400
    assert c.get("/api/projections?months=601", headers=h).status_code == 400
    assert 'data-v="projections"' in c.get("/", headers=h).text
    # plan params (this config maps no investment accounts, so only the 401(k) math comes back)
    p = c.get("/api/projections?months=12&brokerage=2000&retirement_pct=8", headers=h).json()
    assert not p["accounts"] and p["k401"]["plan"]["missing"] == "salary"
    assert c.get("/api/projections?roth=-1", headers=h).status_code == 400
    assert c.get("/api/projections?retirement_pct=101", headers=h).status_code == 400
    # settings: same-origin header required, validated, persisted
    body = {"salary": 78000, "match_pct": 100, "match_up_to_pct": 6, "periods": None, "limit": 24500}
    assert c.post("/api/projections/settings", headers=h, json=body).status_code == 400
    hx = {**h, "x-weyland": "1"}
    assert c.post("/api/projections/settings", headers=hx, json={**body, "salary": -1}).status_code == 400
    assert c.post("/api/projections/settings", headers=hx, json=body).json()["salary"] == 78000
    p = c.get("/api/projections?months=12&retirement_pct=10", headers=h).json()
    assert p["k401"]["settings"]["match_up_to_pct"] == 6
