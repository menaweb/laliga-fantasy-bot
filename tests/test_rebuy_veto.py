from datetime import timedelta

import pytest

from fantasy.guard import Guard
from fantasy.models import Action
from fantasy.strategy.clauses import plan_clause_pays
from fantasy.strategy.market import plan_bids
from fantasy.strategy.value import Valuer

ME = "11824032"


def _left_my_team(snap, pid, now, days=2):
    snap.manager_id = ME
    snap.activity = [{"activityTypeId": 1, "user1Id": 999, "user2Id": int(ME), "playerMasterId": int(pid),
                      "createdAt": (now - timedelta(days=days)).isoformat()}]


@pytest.fixture
def roman(snap, valuer, cfg, ledger, now):
    """Fichaje claro de la fixture (mejora de más de 2 puntos), convertido en exjugador mío reciente."""
    snap.money = 200_000_000
    acts, _ = plan_bids(snap, valuer, cfg, ledger, now)
    a = next(x for x in acts if x.kind in ("bid", "offer") and x.params["gain"] >= 2)
    _left_my_team(snap, a.player_id, now)
    return a


def _bids_for(pid, *args):
    return [a for a in plan_bids(*args)[0] if a.player_id == pid and a.kind in ("bid", "offer")]


def test_rebuys_when_it_clearly_improves_the_team(roman, snap, valuer, cfg, ledger, now):
    [a] = _bids_for(roman.player_id, snap, valuer, cfg, ledger, now)
    assert "RECOMPRA" in a.reason and Guard(cfg, snap, ledger, now).check(a).ok


def test_does_not_rebuy_for_a_marginal_gain(roman, snap, valuer, cfg, ledger, now):
    cfg["bids"]["rebuy_min_gain"] = roman.params["gain"] + 0.1
    assert _bids_for(roman.player_id, snap, valuer, cfg, ledger, now) == []
    marginal = Action(roman.kind, roman.player_id, "X", roman.amount, "", dict(roman.params, rebuy="mejora"), market_value=roman.market_value)
    assert "recompra" in Guard(cfg, snap, ledger, now).check(marginal).rule


def test_guard_rejects_rebuy_for_speculation_or_false_emergency(roman, snap, cfg, ledger, now):
    g = Guard(cfg, snap, ledger, now)
    for extra in ({"spec": True, "rebuy": "mejora"}, {"rebuy": "emergencia"}, {"rebuy": None}):
        a = Action(roman.kind, roman.player_id, "X", roman.amount, "", dict(roman.params, **extra), market_value=roman.market_value)
        assert "recompra" in g.check(a).rule


def test_emergency_allows_rebuying_a_goalkeeper(snap, cfg, ledger, now):
    snap.money = 60_000_000
    snap.team["players"] = [it for it in snap.team["players"] if int(it["playerMaster"]["positionId"]) != 1]
    v = Valuer(snap, None, None, cfg, "2026-09-06")
    gk = next(a for a in plan_bids(snap, v, cfg, ledger, now)[0] if snap.players[a.player_id]["positionId"] == 1)
    _left_my_team(snap, gk.player_id, now)
    cfg["bids"]["rebuy_min_gain"] = 99
    [a] = _bids_for(gk.player_id, snap, v, cfg, ledger, now)
    assert a.params["rebuy"] == "emergencia" and Guard(cfg, snap, ledger, now).check(a).ok


def test_same_rule_for_clauses(snap, valuer, cfg, ledger, now):
    r = max((r for r in snap.rival_squads() if r["player"]["positionId"] < 5), key=lambda r: valuer.exp(r["player"]))
    pid = r["player"]["id"]
    for t in snap.rivals.values():          # cláusula abierta, a precio de valor y sin estar en venta
        for it in t["players"]:
            if str(it["playerMaster"]["id"]) == pid:
                it.update(buyoutClause=r["player"]["marketValue"], buyoutClauseLockedEndTime=None, playerMarket=None)
            else:
                it["buyoutClause"] = 0
    _left_my_team(snap, pid, now)
    snap.money = 10**9
    cfg["money"]["max_spend_per_run"] = 10**9
    [a] = plan_clause_pays(snap, valuer, cfg, now, 10**9)
    assert a.player_id == pid and Guard(cfg, snap, ledger, now).check(a).ok
    cfg["bids"]["rebuy_min_gain"] = 99
    assert plan_clause_pays(snap, valuer, cfg, now, 10**9) == []
    assert "recompra" in Guard(cfg, snap, ledger, now).check(a).rule
