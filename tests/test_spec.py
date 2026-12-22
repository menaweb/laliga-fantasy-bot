from datetime import timedelta

import pytest

from fantasy.config import load_config, validate
from fantasy.executor import Executor
from fantasy.guard import Guard
from fantasy.models import Action
from fantasy.state import ValueHistory
from fantasy.strategy.market import plan_bids, plan_offers, plan_sales
from fantasy.strategy.spec import plan_spec_buys, plan_spec_exits
from fantasy.strategy.value import Valuer

TODAY = "2026-09-06"
BUDGET = 300_000_000


@pytest.fixture
def make(snap, cfg, tmp_path):
    """Valuer con histórico: {player_id: [hace 3 días, anteayer, ayer, hoy] como multiplicador del valor actual}."""
    def _make(series):
        h = ValueHistory(str(tmp_path / "h"))
        for i, day in enumerate(("2026-09-03", "2026-09-04", "2026-09-05", TODAY)):
            h.record_today({pid: {"marketValue": int(1e7 * s[i])} for pid, s in series.items()}, day)
        return Valuer(snap, h, None, cfg, TODAY)
    return _make


def _league_item(snap, position=2):
    """Convierte un ítem de LaLiga de la fixture en un jugador sano de la posición pedida."""
    it = next(i for i in snap.market if i["discr"] == "marketPlayerLeague" and int(i["playerMaster"]["positionId"]) < 5)
    it["playerMaster"].update(positionId=position, playerStatus="ok", marketValue=10_000_000)
    it["salePrice"] = 10_000_000
    return it, str(it["playerMaster"]["id"])


RISING, STALLED = [1.0, 1.05, 1.08, 1.10], [1.0, 1.10, 1.10, 1.09]
ONE_FLAT_DAY = [1.0, 1.07, 1.10, 1.10]


def test_buys_only_riser_and_never_above_5_percent(snap, cfg, ledger, now, make):
    it, pid = _league_item(snap)
    [a] = plan_spec_buys(snap, make({pid: RISING}), cfg, ledger, now, BUDGET)
    assert (a.player_id, a.amount) == (pid, 10_500_000)


def test_does_not_buy_stalled_overpriced_or_unaffordable(snap, cfg, ledger, now, make):
    it, pid = _league_item(snap)
    assert plan_spec_buys(snap, make({pid: STALLED}), cfg, ledger, now, BUDGET) == []


def test_does_not_buy_when_price_exceeds_cap_or_cash(snap, cfg, ledger, now, make):
    it, pid = _league_item(snap)
    v = make({pid: RISING})
    assert plan_spec_buys(snap, v, cfg, ledger, now, 10_499_999) == []
    it["salePrice"] = 10_600_000
    assert plan_spec_buys(snap, v, cfg, ledger, now, BUDGET) == []


def test_does_not_buy_a_player_it_could_not_resell_with_a_spare(snap, cfg, ledger, now, make):
    # un solo portero: tras revender al especulativo no quedaría suplente, así que no se compra
    it, pid = _league_item(snap, position=1)
    assert plan_spec_buys(snap, make({pid: RISING}), cfg, ledger, now, BUDGET) == []


def test_guard_enforces_markup_and_positions_regardless_of_strategy(snap, cfg, ledger, now):
    def bid(amount, kind="bid"):
        return Action(kind, "9999", "X", amount, "", {"league_id": "1", "market_id": "m", "money": amount, "spec": True}, market_value=1_000_000)
    g = Guard(cfg, snap, ledger, now)
    assert g.check(bid(1_050_000)).ok
    assert "sobreprecio" in g.check(bid(1_060_000)).rule
    assert "LaLiga" in g.check(bid(1_000_000, "offer")).rule
    ledger.spec = {str(i): {} for i in range(cfg.spec.max_positions)}
    assert "posiciones" in g.check(bid(1_000_000)).rule


def test_config_rejects_markup_above_approved(cfg):
    cfg["spec"]["max_markup"] = 1.06
    with pytest.raises(ValueError):
        validate(cfg)


class FakeClient:
    def bid(self, lid, mid, money):
        return {"id": "b1"}

    def withdraw(self, lid, mid):
        return None


def test_live_bid_is_tracked_and_not_cancelled_for_low_quality(snap, cfg, ledger, now, make):
    it, pid = _league_item(snap)
    it["playerMaster"].update(averagePoints=0.1, points=1, lastSeasonPoints=0)
    v = make({pid: RISING})
    snap.money = BUDGET
    acts = plan_spec_buys(snap, v, cfg, ledger, now, BUDGET)
    res = Executor(FakeClient(), Guard(cfg, snap, ledger, now), ledger, dry_run=False).run(acts)
    assert res[0].status == "OK" and ledger.is_spec(pid)
    assert not any(a.kind == "cancel_bid" for a in plan_bids(snap, v, cfg, ledger, now)[0])
    it["bid"] = {"id": "b1", "money": acts[0].amount, "status": "pending"}
    ledger.reconcile(snap)
    assert ledger.is_spec(pid)
    del it["bid"]                       # puja perdida
    ledger.reconcile(snap)
    assert not ledger.is_spec(pid)


def _own_spec(snap, ledger, now):
    """Un defensa mío comprado ayer para especular (hay 5 DEF en la fixture: se puede vender con suplente)."""
    e = next(x for x in snap.squad() if x["player"]["nickname"] == "Trent")
    pid = e["player"]["id"]
    snap.week = dict(snap.week, isLive=False)
    snap.manager_id = "11824032"
    snap.activity = [{"activityTypeId": 31, "user1Id": 11824032, "playerMasterId": int(pid), "createdAt": (now - timedelta(days=1)).isoformat()}]
    ledger.add_spec(pid, "m", 20_000_000)
    return pid


def test_sells_when_it_stops_rising_despite_hold_and_protection(snap, cfg, ledger, now, make):
    pid = _own_spec(snap, ledger, now)
    [a] = plan_spec_exits(snap, make({pid: STALLED}), cfg, ledger, now)
    assert a.kind == "sell" and Guard(cfg, snap, ledger, now).check(a).ok
    ledger.spec = {}                    # el mismo jugador como fichaje normal sigue bloqueado 14 días
    assert "días" in Guard(cfg, snap, ledger, now).check(a).rule


def test_keeps_while_rising(snap, cfg, ledger, now, make):
    pid = _own_spec(snap, ledger, now)
    assert plan_spec_exits(snap, make({pid: RISING}), cfg, ledger, now) == []


def test_one_flat_day_is_not_an_exit(snap, cfg, ledger, now, make):
    pid = _own_spec(snap, ledger, now)
    assert plan_spec_exits(snap, make({pid: ONE_FLAT_DAY}), cfg, ledger, now) == []


def test_listed_spec_is_not_withdrawn_and_takes_market_value_offer(snap, cfg, ledger, now, make):
    pid = _own_spec(snap, ledger, now)
    v = make({pid: RISING})
    it = next(x for x in snap.team["players"] if x["playerMaster"]["id"] == pid)
    it["playerMarket"] = {"id": "L1", "salePrice": 1, "expirationDate": (now + timedelta(hours=70)).isoformat()}
    ledger.add_listing("L1", pid, 1)
    assert not any(a.kind == "withdraw" and a.player_id == pid for a in plan_sales(snap, v, cfg, ledger, now))
    mv = int(it["playerMaster"]["marketValue"])
    snap.offers = {str(it["playerTeamId"]): [{"id": "o1", "money": int(mv * 0.98), "status": "pending"}]}
    assert [a.kind for a in plan_offers(snap, v, cfg, ledger) if a.player_id == pid] == ["accept_offer"]


def test_bot_withdrawal_does_not_veto_the_player(snap, cfg, ledger, now):
    pid = snap.squad()[3]["player"]["id"]
    ledger.add_listing("L9", pid, 5)
    a = Action("withdraw", pid, "X", 0, "", {"league_id": "1", "market_id": "L9"}, market_value=1)
    Executor(FakeClient(), Guard(cfg, snap, ledger, now), ledger, dry_run=False).run([a])
    ledger.reconcile(snap)
    assert not ledger.is_vetoed(pid)
