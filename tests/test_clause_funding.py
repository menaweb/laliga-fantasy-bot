from datetime import timedelta

import pytest

from fantasy.engine import plan_funded_sales
from fantasy.guard import Guard
from fantasy.strategy.market import protected_ids

PRICE = 6_000_000


@pytest.fixture
def world(snap, valuer, cfg, ledger, now):
    """Un único clausulazo que compensa (portero rival a 6 M) y un sexto defensa que permite vender a otro con suplente."""
    for t in snap.rivals.values():
        for it in t["players"]:
            it["buyoutClause"] = 0
    target = next(it for t in snap.rivals.values() for it in t["players"] if int(it["playerMaster"]["positionId"]) == 1)
    target["playerMaster"].update(marketValue=PRICE, playerStatus="ok", averagePoints=9, points=36, lastSeasonPoints=200)
    target.update(buyoutClause=PRICE, buyoutClauseLockedEndTime=(now + timedelta(hours=10)).isoformat(), playerMarket=None)
    seller = next(it for it in snap.team["players"] if it["playerMaster"]["nickname"] == "A. Castrín")
    seller["playerMaster"].update(averagePoints=0.2, points=1, lastSeasonPoints=0)
    snap.week = dict(snap.week, isLive=False)
    snap.manager_id, snap.activity = "11824032", []
    return {"target": target, "name": target["playerMaster"]["nickname"], "seller": seller["playerMaster"]["id"]}


def test_sells_a_dispensable_player_to_pay_a_clause(world, snap, valuer, cfg, ledger, now):
    sales, goal = plan_funded_sales(snap, valuer, cfg, ledger, now, None, PRICE - 2_000_000)
    [sell] = [a for a in sales if a.kind == "sell"]
    entries = [e for e in snap.squad() if e["player"]["positionId"] < 5]
    assert goal["player"] == world["name"] == sell.params["fund"]
    assert sell.market_value >= 2_000_000 and sell.player_id not in protected_ids(entries, valuer, cfg)
    assert Guard(cfg, snap, ledger, now).check(sell).ok


def test_only_one_sale_while_funding_is_in_progress(world, snap, valuer, cfg, ledger, now):
    ledger.add_listing("L", world["seller"], 1, fund=world["name"])
    sales, goal = plan_funded_sales(snap, valuer, cfg, ledger, now, None, PRICE - 2_000_000)
    assert goal and not [a for a in sales if a.kind == "sell"]


def test_holds_cash_without_selling_when_it_already_fits(world, snap, valuer, cfg, ledger, now):
    sales, goal = plan_funded_sales(snap, valuer, cfg, ledger, now, None, PRICE)
    assert goal["player"] == world["name"] and not [a for a in sales if a.kind == "sell"]


@pytest.mark.parametrize("money,hours", [(0, 10), (PRICE - 2_000_000, 200)])
def test_ignores_clauses_it_cannot_fund_or_too_far_away(world, snap, valuer, cfg, ledger, now, money, hours):
    """Ni si ninguna venta permitida cubre lo que falta, ni si la cláusula tarda demasiado en abrirse."""
    world["target"]["buyoutClauseLockedEndTime"] = (now + timedelta(hours=hours)).isoformat()
    sales, goal = plan_funded_sales(snap, valuer, cfg, ledger, now, None, money)
    assert goal is None and not [a for a in sales if a.params.get("fund")]
