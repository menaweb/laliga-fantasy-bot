"""Clausulazos a rivales y subida de cláusulas propias."""
from datetime import datetime, timedelta

from ..config import ABSOLUTE_CAP, POS_NAMES
from ..models import Action
from .market import _market_entry, bid_price
from .squad import best_xi, gaps, rebuy_reason, signing_floor, weakest_in_xi, xi_set

RAISE_FACTOR = 2  # pagas X y la cláusula sube 2X (app oficial)


def clause_open(locked_end, now: datetime) -> bool:
    return locked_end is None or locked_end <= now


def clause_candidates(snap, valuer, cfg, now: datetime, within_hours: float = 0) -> list:
    """[(mejora por millón, mejora, cláusula, jugador rival)] que merecen la pena, sin mirar la caja.
    within_hours incluye las cláusulas bloqueadas que se abren en ese plazo."""
    entries = [e for e in snap.squad() if e["player"]["positionId"] in (1, 2, 3, 4)]
    xi = best_xi(entries, valuer, snap.formations or ["4,4,2"]) or snap.current_xi()
    departed = snap.recent_departures(int(cfg.bids.get("rebuy_veto_days", 0) or 0), now)
    emergency_pos = set(gaps(entries, valuer, cfg))   # posiciones donde no se puede alinear a 11: se relajan calidad y mejora
    mine = {e["player"]["id"] for e in entries}
    bidding = {b["player_id"] for b in snap.my_bids().values()}
    listed = {m["player"]["id"]: m for m in map(_market_entry, snap.market)}
    cands = []
    for r in snap.rival_squads():
        p = r["player"]
        if p["positionId"] not in (1, 2, 3, 4) or valuer.availability(p) <= 0 or p["id"] in mine or p["id"] in bidding:
            continue
        cl = r["buyoutClause"]
        if not cl or cl > p["marketValue"] * min(cfg.clauses.pay_cap_ratio, ABSOLUTE_CAP):
            continue
        if not clause_open(r["lockedEnd"], now + timedelta(hours=within_hours)):
            continue
        emergency = POS_NAMES[p["positionId"]] in emergency_pos
        if r["onSale"]:
            m = listed.get(p["id"])
            asked = m["salePrice"] if m else int(r["onSale"].get("salePrice") or p["marketValue"])
            offer = bid_price(valuer.fair(p), p["marketValue"], asked, cfg.bids.markup_critical if emergency else cfg.bids.markup_default, cfg)
            if offer is not None and offer < cl:
                continue   # sale más barato ofertar en el mercado
        if valuer.exp(p) < signing_floor(cfg, POS_NAMES[p["positionId"]], emergency):
            continue
        weakest = weakest_in_xi(entries, xi, valuer, p["positionId"])
        g = valuer.exp(p) - (valuer.exp(weakest["player"]) if weakest else 0.0)
        if g < cfg.clauses.pay_min_gain_points and not emergency:
            continue
        r["rebuy"] = rebuy_reason(g, emergency, cfg) if p["id"] in departed else None
        if p["id"] in departed and not r["rebuy"]:
            continue
        cands.append((g / cl * 1e6, g, cl, r))
    return sorted(cands, key=lambda t: -t[0])


def clause_targets(snap, valuer, cfg, now: datetime, money: int) -> list:
    """Clausulazos posibles ya o en las próximas horas, en el formato `fund` de plan_sales. missing <= 0: ya cabe en caja."""
    if len(snap.squad()) >= cfg.squad.max_size:
        return []
    out = []
    for _, g, cl, r in clause_candidates(snap, valuer, cfg, now, float(cfg.sales.get("fund_lead_hours", 30))):
        out.append({"player": r["player"]["nickname"], "player_id": r["player"]["id"], "price": cl, "gain": g, "missing": cl + int(cfg.money.reserve) - money,
                    "exp": valuer.exp(r["player"])})
    return out


def plan_clause_pays(snap, valuer, cfg, now: datetime, budget: int, exclude: set = frozenset()) -> list:
    actions = []
    room = cfg.squad.max_size - len(snap.squad())
    spent, n = 0, 0
    for score, g, cl, r in clause_candidates(snap, valuer, cfg, now):
        if n >= cfg.clauses.max_pays_per_run or room - n <= 0:
            break
        if r["player"]["id"] in exclude or budget - spent - cl < cfg.money.reserve:
            continue
        p = r["player"]
        actions.append(Action("clause_pay", p["id"], p["nickname"], cl,
                              f"{'RECOMPRA · ' if r['rebuy'] else ''}clausulazo a {r['manager']} · cláusula {cl:,} = {cl / p['marketValue']:.2f}×valor · +{g:.1f} pts al once".replace(",", "."),
                              {"league_id": snap.league_id, "player_team_id": r["ptid"], "amount": cl, "rebuy": r["rebuy"], "gain": g}, market_value=p["marketValue"]))
        spent += cl
        n += 1
    return actions


def plan_clause_raises(snap, valuer, cfg, now: datetime, budget: int, skip: set = frozenset()) -> list:
    """Sube la cláusula de mis mejores jugadores cuando está barata respecto a su valor."""
    if not cfg.clauses.get("raise_enabled", True):
        return []
    actions = []
    entries = [e for e in snap.squad() if e["player"]["positionId"] in (1, 2, 3, 4)]
    top = sorted((e for e in entries if e["player"]["id"] not in skip), key=lambda e: -valuer.exp(e["player"]))[: cfg.clauses.raise_top_n]
    min_value = int(cfg.clauses.get("raise_min_value", 0) or 0)
    spent = 0
    for e in top:
        p, cl = e["player"], e["buyoutClause"]
        if not cl or not p["marketValue"] or e["isShielded"] or p["marketValue"] < min_value:
            continue
        ratio = cl / p["marketValue"]
        if ratio >= cfg.clauses.raise_when_ratio_below:
            continue
        target = int(p["marketValue"] * cfg.clauses.raise_target_ratio)
        increase = target - cl
        cost = increase // RAISE_FACTOR
        remaining = min(cfg.clauses.raise_max_spend_per_run - spent, budget - spent - cfg.money.reserve)
        if cost > remaining:
            cost = max(0, remaining)
            increase = cost * RAISE_FACTOR
        if cost < 500_000:
            continue
        actions.append(Action("clause_raise", p["id"], p["nickname"], cost,
                              f"cláusula {cl:,} = {ratio:.2f}×valor -> +{increase:,} (coste {cost:,})".replace(",", "."),
                              {"league_id": snap.league_id, "player_team_id": e["ptid"], "factor": RAISE_FACTOR, "value_to_increase": increase},
                              market_value=p["marketValue"]))
        spent += cost
    return actions
