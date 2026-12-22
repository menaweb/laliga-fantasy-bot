"""
Especulación: comprar a LaLiga jugadores que están subiendo de valor y venderlos cuando dejan de subir.
Es un bolsillo aparte del once: no exige calidad mínima ni permanencia, pero sí un sobreprecio máximo muy bajo.
Las posiciones viven en ledger.spec (player_id -> {market_id, price, at}).
"""
from datetime import datetime

from ..models import Action
from ..state import parse_dt
from .squad import can_field_without, xi_set

FIELD = (1, 2, 3, 4)


def spec_cfg(cfg) -> dict:
    return cfg.get("spec") or {}


def _changes(valuer, player_id: str, days: int):
    """(subida en `days` días, subida en el último día). None si falta histórico."""
    h = valuer.h
    if not h:
        return None, None
    return h.trend(player_id, valuer.today, days), h.trend(player_id, valuer.today, 1)


def _stalled(valuer, cfg, player_id: str):
    """¿Lleva exit_flat_days sin subir? None si no hay histórico."""
    days = int(spec_cfg(cfg).get("exit_flat_days", 2))
    change = valuer.h.trend(player_id, valuer.today, days) if valuer.h else None
    return None if change is None else change <= 0


def resellable(entries: list, player: dict, formations: list) -> bool:
    """¿Si compro a este jugador podré venderlo luego sin romper la regla del suplente?"""
    probe = {"ptid": "_spec_probe", "player": player}
    return can_field_without(entries + [probe], "_spec_probe", formations, spare=True)


def plan_spec_buys(snap, valuer, cfg, ledger, now: datetime, budget: int, exclude: set = frozenset()) -> list:
    s = spec_cfg(cfg)
    if not s.get("enabled"):
        return []
    entries = [e for e in snap.squad() if e["player"]["positionId"] in FIELD]
    mine = {e["player"]["id"] for e in entries}
    departed = snap.recent_departures(int(cfg.bids.get("rebuy_veto_days", 0) or 0), now)
    cands = []
    for it in snap.market:
        if it.get("discr") != "marketPlayerLeague":
            continue
        p = snap.norm_market_player(it)
        mid, mv = str(it.get("id")), p["marketValue"]
        if p["positionId"] not in FIELD or p["id"] in mine or p["id"] in departed or p["id"] in exclude:
            continue
        if ledger.bid_for(mid) or valuer.availability(p) <= 0 or mv < int(s.get("min_value", 0)):
            continue
        exp = parse_dt(it.get("expirationDate"))
        if exp and exp <= now:
            continue
        rise, last = _changes(valuer, p["id"], int(s.get("signal_days", 3)))
        if rise is None or last is None or rise < float(s["signal_min_rise"]) or last <= 0:
            continue
        cap = int(mv * float(s["max_markup"]))
        if int(it.get("salePrice") or mv) > cap or not resellable(entries, p, snap.formations):
            continue
        cands.append((rise, cap, mid, p))
    cands.sort(key=lambda t: -t[0])
    slots = int(s.get("max_positions", 0)) - len(ledger.spec)
    pending = int(cfg.money.max_pending_bids) - len(ledger.bids)
    room = int(cfg.squad.max_size) - len(snap.squad()) - len(ledger.bids)
    actions, spent = [], 0
    for rise, price, mid, p in cands:
        if len(actions) >= min(slots, pending, room):
            break
        if budget - spent - price < cfg.money.reserve:
            continue
        actions.append(Action("bid", p["id"], p["nickname"], price,
                              f"ESPECULACIÓN · sube {rise:.0%} en {s.get('signal_days', 3)} días",
                              {"league_id": snap.league_id, "market_id": mid, "money": price, "spec": True},
                              market_value=p["marketValue"]))
        spent += price
    return actions


def plan_spec_exits(snap, valuer, cfg, ledger, now: datetime) -> list:
    """Cancela pujas cuya subida se ha parado y pone en venta posiciones que ya no suben."""
    actions = []
    if not ledger.spec:
        return actions
    values = {}
    for it in snap.market:
        p = snap.norm_market_player(it)
        values[str(it.get("id"))] = p
    for b in ledger.bids:
        if not ledger.is_spec(b.get("player_id")) or not b.get("bid_id"):
            continue
        p = values.get(str(b["market_id"]))
        if p and _stalled(valuer, cfg, str(b["player_id"])):
            actions.append(Action("cancel_bid", p["id"], p["nickname"], 0, "ESPECULACIÓN · ha dejado de subir antes de comprarlo",
                                  {"league_id": snap.league_id, "market_id": str(b["market_id"]), "bid_id": b["bid_id"]},
                                  market_value=p["marketValue"]))
    in_xi = xi_set(snap.current_xi())
    for e in snap.squad():
        p = e["player"]
        pos = ledger.spec.get(p["id"])
        if pos is None or e["onSale"] or ledger.is_vetoed(p["id"], now):
            continue
        if snap.is_live and e["ptid"] in in_xi:
            continue    # está puntuando en la jornada en curso: se vende al terminar
        if not _stalled(valuer, cfg, p["id"]):
            continue
        paid = int(pos.get("price") or 0)
        result = f" · comprado a {paid:,}, {p['marketValue'] / paid - 1:+.0%}".replace(",", ".") if paid else ""
        actions.append(Action("sell", p["id"], p["nickname"], 0,
                              f"ESPECULACIÓN · {spec_cfg(cfg).get('exit_flat_days', 2)} días sin subir{result} · precio {p['marketValue']:,}".replace(",", "."),
                              {"league_id": snap.league_id, "player_team_id": e["ptid"], "sale_price": p["marketValue"], "spec": True},
                              market_value=p["marketValue"]))
    return actions
