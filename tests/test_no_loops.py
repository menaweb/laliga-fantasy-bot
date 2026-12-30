"""El motor completo contra una liga falsa: lo que no sale no se repite sin parar."""
import json
import os
from datetime import timedelta

import pytest

from fantasy import engine
from fantasy.client import ApiError
from fantasy.executor import Executor
from fantasy.guard import Guard
from fantasy.models import Action
from fantasy.state import Ledger
from fantasy.strategy.clauses import clause_candidates, plan_clause_pays
from fantasy.strategy.market import plan_bids, plan_offers
from tests.conftest import FIX, NOW


def _load(name):
    with open(os.path.join(FIX, name + ".json"), encoding="utf-8") as f:
        return json.load(f)


class FakeLeague:
    """Cliente falso con los datos de la fixture. `fail` = métodos de escritura que devuelven error."""
    request_count = 0

    def __init__(self, fail=()):
        self.fail, self.writes, self.sent = set(fail), [], []
        self.team_json, self.offers = _load("team"), {}

    def me(self): return _load("me")
    def leagues(self): return [_load("league")]
    def current_week(self): return dict(_load("week"), isLive=False)
    def calendar(self, w): return _load(f"calendar_{w}") if w in (4, 5) else []
    def team(self, lid, tid): return self.team_json if str(tid) == str(self.team_json["id"]) else {"players": []}
    def money(self, tid): return {"teamMoney": 0, "teamInvestment": 0}
    def lineup(self, tid): return _load("lineup")
    def market(self, lid): return []
    def players(self): return _load("players")
    def teams_master(self): return _load("teams_master")
    def standing(self, lid): return _load("standing")
    def activity(self, lid, i): return []
    def formations(self, o): return _load("formations_free")
    def received_offers(self, lid, ptid): return self.offers.get(str(ptid), [])

    def _write(self, name, *args):
        self.writes.append(name)
        if name in self.fail:
            raise ApiError(f"POST {name} -> HTTP 400: no se puede")
        return {}

    def __getattr__(self, name):
        if name in ("set_lineup", "accept_offer", "reject_offer", "sell", "withdraw", "bid", "offer", "pay_clause"):
            return lambda *a: self._write(name, *a)
        raise AttributeError(name)


@pytest.fixture
def league(monkeypatch, tmp_path, cfg):
    def start(fail=()):
        lg = FakeLeague(fail)
        cfg.update(dry_run=False, state_dir=str(tmp_path / "s"))
        monkeypatch.setattr(engine, "FantasyClient", lambda *a, **k: lg)
        monkeypatch.setattr(engine, "_bearer", lambda *a: "x")
        monkeypatch.setattr(engine, "fetch_probables", lambda *a: ({}, "probables: prueba"))
        monkeypatch.setattr(engine.notify, "send", lambda text: lg.sent.append(text) or True)
        lg.run = lambda hours: engine.run_once(cfg, NOW + timedelta(hours=hours))
        return lg
    return start


def test_failing_action_stops_being_sent_and_is_told_once(league):
    lg = league(fail=["set_lineup"])
    for h in range(4):
        lg.run(h * 0.5)
    assert lg.writes.count("set_lineup") == 2          # dos intentos y se deja
    assert len(lg.sent) == 1                           # un solo Telegram
    lg.run(8)
    assert lg.writes.count("set_lineup") == 3          # pasadas las horas de espera, lo vuelve a intentar


def test_same_api_error_is_told_once(league, monkeypatch):
    lg = league()
    monkeypatch.setattr(lg, "current_week", lambda: (_ for _ in ()).throw(ApiError("GET week -> HTTP 503")), raising=False)
    for h in (0, 1):
        assert lg.run(h)["errors"]
    assert len(lg.sent) == 1


def test_blocked_action_is_reported_once_across_runs(snap, cfg, ledger, now):
    e = snap.squad()[0]
    a = Action("accept_offer", e["player"]["id"], "X", 0, "", {"league_id": "1", "offer_id": "o", "offer_money": 1}, market_value=1)
    quiet = []
    for h in (0, 1, 13):
        g = Guard(cfg, snap, ledger, now + timedelta(hours=h))
        [r] = Executor(None, g, ledger, dry_run=False).run([a])
        assert r.status == "BLOCKED"
        quiet.append(r.quiet)
    assert quiet == [False, True, False]


def test_low_offer_for_a_falling_starter_is_rejected_not_retried(snap, cfg, ledger, now, valuer, monkeypatch):
    """Caso Canales: el valor justo (con tendencia) baja del 97% del valor de mercado que exige el guard."""
    ptid = snap.current_xi()["defender"][0]
    it = next(x for x in snap.team["players"] if str(x["playerTeamId"]) == ptid)
    mv, pid = int(it["playerMaster"]["marketValue"]), str(it["playerMaster"]["id"])
    it["playerMarket"] = {"id": "L", "salePrice": mv}
    ledger.add_listing("L", pid, mv)
    monkeypatch.setattr(valuer, "fair", lambda p: int(p["marketValue"] * 0.92))
    for share, kind in ((0.92, "reject_offer"), (0.98, "accept_offer")):
        snap.offers = {ptid: [{"id": "o", "money": int(mv * share), "status": "pending"}]}
        [a] = [x for x in plan_offers(snap, valuer, cfg, ledger) if x.player_id == pid]
        assert a.kind == kind and Guard(cfg, snap, ledger, now).check(a).ok


@pytest.fixture
def listed_rival(snap, valuer):
    """El mejor jugador rival, con cláusula abierta a precio de valor y además puesto en venta."""
    r = max((r for r in snap.rival_squads() if r["player"]["positionId"] < 5), key=lambda r: valuer.exp(r["player"]))
    mv = r["player"]["marketValue"]
    for t in snap.rivals.values():
        for it in t["players"]:
            it["buyoutClause"] = 0
            if str(it["playerMaster"]["id"]) == r["player"]["id"]:
                target = it
    snap.market = [i for i in snap.market if str(i["playerMaster"]["id"]) != r["player"]["id"]]

    def put(price):
        target.update(buyoutClause=mv, buyoutClauseLockedEndTime=None, playerMarket={"id": "M", "salePrice": price})
        return r["player"]["id"], mv
    return put


def test_pays_clause_of_listed_player_unless_market_is_cheaper(listed_rival, snap, valuer, cfg, now):
    pid, mv = listed_rival(50 * 10**8)                 # en venta a un precio absurdo (caso Copete)
    assert [r["player"]["id"] for *_, r in clause_candidates(snap, valuer, cfg, now)] == [pid]
    cfg["bids"]["markup_default"] = 1.0
    for t in snap.rivals.values():
        for it in t["players"]:
            if str(it["playerMaster"]["id"]) == pid:
                it.update(buyoutClause=int(mv * 1.2))
    listed_market = {"id": "M", "salePrice": mv}
    for t in snap.rivals.values():
        for it in t["players"]:
            if str(it["playerMaster"]["id"]) == pid:
                it["playerMarket"] = listed_market
    assert clause_candidates(snap, valuer, cfg, now) == []


def test_money_for_a_better_clause_is_not_spent_on_a_worse_signing(snap, valuer, cfg, ledger, now):
    snap.money = 60_000_000
    buys = [a for a in plan_bids(snap, valuer, cfg, ledger, now)[0] if a.kind in ("bid", "offer")]
    best = max(a.params["gain"] for a in buys)
    held = lambda gain: [a for a in plan_bids(snap, valuer, cfg, ledger, now, hold={"player_id": "x", "price": 60_000_000, "gain": gain})[0]
                         if a.kind in ("bid", "offer")]
    assert held(best + 1) == []                        # caso M. Román: el clausulazo aporta más
    assert held(best - 0.01)[0].params["gain"] == best  # un fichaje mejor sí puede usar el dinero


def test_paid_player_is_not_a_target_again(listed_rival, snap, valuer, cfg, now):
    pid, mv = listed_rival(1)
    it = next(i for t in snap.rivals.values() for i in t["players"] if str(i["playerMaster"]["id"]) == pid)
    it["playerMarket"] = None
    assert plan_clause_pays(snap, valuer, cfg, now, 10**9)
    snap.team["players"].append(it)                    # ya es mío pero la plantilla rival está en caché
    assert not any(a.player_id == pid for a in plan_clause_pays(snap, valuer, cfg, now, 10**9))


def test_backup_run_skips_when_another_just_ran(cfg, tmp_path):
    cfg["state_dir"] = str(tmp_path)
    assert not engine.ran_recently(cfg, NOW)
    led = Ledger(str(tmp_path))
    led.runs.append({"ts": NOW.isoformat()})
    led.save()
    assert engine.ran_recently(cfg, NOW + timedelta(minutes=37))
    assert not engine.ran_recently(cfg, NOW + timedelta(minutes=97))
