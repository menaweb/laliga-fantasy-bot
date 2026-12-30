"""Pujas (nuevas, modificar, cancelar), ventas, retiradas y ofertas recibidas."""
from datetime import datetime, timedelta

from ..config import ABSOLUTE_CAP, POS_NAMES
from ..models import Action, norm_player
from ..state import parse_dt
from .squad import LINES, best_xi, can_field_without, gaps, rebuy_reason, signing_floor, surplus, weakest_in_xi, xi_set


def _market_entry(it: dict) -> dict:
    p = norm_player(it.get("playerMaster") or {})
    return {"market_id": str(it.get("id")), "player": p, "salePrice": int(it.get("salePrice") or p["marketValue"]),
            "expiration": parse_dt(it.get("expirationDate")), "discr": it.get("discr"),
            "seller": str((it.get("sellerTeam") or {}).get("id") or ""), "numberOfBids": it.get("numberOfBids")}


def bid_price(fair: int, mv: int, sale_price: int, markup: float, cfg) -> int | None:
    """Precio de puja o None si el ítem está sobreprecio."""
    cap = int(mv * min(cfg.bids.hard_cap_ratio, ABSOLUTE_CAP - 0.01))
    if sale_price > cap:
        return None
    price = max(int(fair * markup), sale_price, mv)
    return min(price, cap)


def plan_offers(snap, valuer, cfg, ledger) -> list:
    """Ofertas recibidas por mis jugadores listados: aceptar/rechazar."""
    actions = []
    squad = snap.squad()
    xi = xi_set(snap.current_xi())
    for e in squad:
        if not e["onSale"]:
            continue
        market_id = str(e["onSale"].get("id"))
        for o in snap.offers.get(e["ptid"], []) or []:
            if o.get("status") not in (None, "pending") or str(o.get("id")) in ledger.handled_offers:
                continue
            money = int(o.get("money") or 0)
            spec = ledger.is_spec(e["player"]["id"])
            fair = e["player"]["marketValue"] if spec else valuer.fair(e["player"])
            starter = e["ptid"] in xi
            ours = any(str(l.get("player_id")) == e["player"]["id"] for l in ledger.listings)
            ratio = cfg.sales.accept_offer_ratio_starter if starter else cfg.sales.accept_offer_ratio_bench
            if spec:
                ratio = float((cfg.get("spec") or {}).get("accept_ratio", ratio))
            # mismo suelo que aplica el guard a los titulares: si no llega, se rechaza en vez de insistir
            minimum = max(fair * ratio, e["player"]["marketValue"] * cfg.sales.starter_min_ratio if starter else 0)
            who = "LaLiga" if o.get("isFromMarket") else "mánager"
            if starter and not ours:
                actions.append(Action("reject_offer", e["player"]["id"], e["player"]["nickname"], 0,
                                      f"oferta {who} {money:,} por un titular que no listamos nosotros".replace(",", "."),
                                      {"league_id": snap.league_id, "market_id": market_id, "offer_id": str(o.get("id"))},
                                      market_value=e["player"]["marketValue"]))
            elif money >= minimum:
                actions.append(Action("accept_offer", e["player"]["id"], e["player"]["nickname"], 0,
                                      f"oferta {who} {money:,} >= mínimo {int(minimum):,}".replace(",", "."),
                                      {"league_id": snap.league_id, "market_id": market_id, "offer_id": str(o.get("id")), "offer_money": money},
                                      market_value=e["player"]["marketValue"]))
            else:
                actions.append(Action("reject_offer", e["player"]["id"], e["player"]["nickname"], 0,
                                      f"oferta {who} {money:,} < mínimo {int(minimum):,}".replace(",", "."),
                                      {"league_id": snap.league_id, "market_id": market_id, "offer_id": str(o.get("id"))},
                                      market_value=e["player"]["marketValue"]))
    return actions


def on_hold(snap, ledger, cfg, player_id: str, now: datetime) -> bool:
    """Fichado o con cláusula subida hace menos de sales.hold_days: no se vende."""
    days = int(cfg.sales.get("hold_days", 0) or 0)
    if not days:
        return False
    if str(player_id) in snap.recent_acquisitions(days, now):
        return True
    from ..state import parse_dt
    r = parse_dt((ledger.raises or {}).get(str(player_id)))
    return bool(r) and now - r < timedelta(days=days)


def protected_ids(entries: list, valuer, cfg) -> set:
    """Jugadores intocables para ventas de financiación: los mejores por puntos esperados y los más valiosos."""
    by_exp = sorted(entries, key=lambda e: -valuer.exp(e["player"]))[: int(cfg.sales.get("protect_top_n", 3))]
    by_val = sorted(entries, key=lambda e: -e["player"]["marketValue"])[: int(cfg.sales.get("protect_top_value", 2))]
    allowed = {str(i) for i in cfg.sales.get("never_protect") or []}
    return ({e["player"]["id"] for e in by_exp} | {e["player"]["id"] for e in by_val}) - allowed


def plan_sales(snap, valuer, cfg, ledger, now: datetime, fund: dict | None = None) -> list:
    """Listar sobrantes, vender para financiar un upgrade claro y retirar listados viejos sin oferta.
    fund = info['unaffordable_best'] de plan_bids: {player, price, gain, missing, exp}."""
    actions = []
    entries = [e for e in snap.squad() if e["player"]["positionId"] in (1, 2, 3, 4)]
    xi = best_xi(entries, valuer, snap.formations or ["4,4,2"]) or snap.current_xi()
    need_liquidity = int(fund["missing"]) if fund else 0
    protected = protected_ids(entries, valuer, cfg)
    # retirar: listados nuestros de jugadores protegidos (regla nueva o error) y listados caducos sin oferta útil
    for e in entries:
        if not e["onSale"]:
            continue
        mid = str(e["onSale"].get("id"))
        if e["player"]["id"] in protected and not ledger.is_spec(e["player"]["id"]) and any(str(l.get("market_id")) == mid for l in ledger.listings):
            actions.append(Action("withdraw", e["player"]["id"], e["player"]["nickname"], 0,
                                  "jugador protegido (top por puntos/valor): no se vende para financiar",
                                  {"league_id": snap.league_id, "market_id": mid}, market_value=e["player"]["marketValue"]))
            continue
        mid = str(e["onSale"].get("id"))
        ours = next((l for l in ledger.listings if str(l.get("market_id")) == mid), None)
        listed_at = parse_dt(ours.get("listed_at")) if ours and ours.get("listed_at") else None
        if not listed_at:
            exp = parse_dt(e["onSale"].get("expirationDate"))
            listed_at = (exp - timedelta(hours=cfg.sales.listing_hours)) if exp else None
        offers = snap.offers.get(e["ptid"], []) or []
        if listed_at and now - listed_at > timedelta(hours=cfg.sales.withdraw_after_hours) and not offers:
            actions.append(Action("withdraw", e["player"]["id"], e["player"]["nickname"], 0,
                                  f"listado {cfg.sales.withdraw_after_hours}h sin ofertas",
                                  {"league_id": snap.league_id, "market_id": str(e["onSale"].get("id"))},
                                  market_value=e["player"]["marketValue"]))
    # nuevos listados
    n = 0
    cands = surplus(entries, xi, valuer)
    for e in sorted(cands, key=lambda e: valuer.exp(e["player"])):
        if e["onSale"] or n >= cfg.sales.max_new_listings_per_run or ledger.is_vetoed(e["player"]["id"], now):
            continue
        if not can_field_without(entries, e["ptid"], snap.formations, spare=True):
            continue
        if on_hold(snap, ledger, cfg, e["player"]["id"], now) and valuer.availability(e["player"]) > 0:
            continue
        ev = valuer.evaluate(e["player"])
        trend = ev["trend"]
        squad_full = len(snap.squad()) >= cfg.squad.max_size
        reasons = []
        if trend is not None and trend <= cfg.sales.trend_sell_threshold:
            reasons.append(f"tend7 {trend:+.0%}")
        if squad_full:
            reasons.append("plantilla llena")
        funding = bool(ledger.listings) or any(a.params.get("fund") for a in actions)   # con una venta en marcha basta
        if 0 < need_liquidity <= e["player"]["marketValue"] and not funding:   # si no cubre lo que falta, no soluciona nada
            reasons.append("liquidez para fichar")
        if not reasons:
            continue
        price = max(int(ev["fair"] * cfg.sales.bench_list_ratio), e["player"]["marketValue"])
        actions.append(Action("sell", e["player"]["id"], e["player"]["nickname"], 0,
                              f"sobrante ({', '.join(reasons)}) · {ev['exp']:.1f} pts esp · precio {price:,}".replace(",", "."),
                              {"league_id": snap.league_id, "player_team_id": e["ptid"], "sale_price": price,
                               "fund": fund["player"] if "liquidez para fichar" in reasons else None},
                              market_value=e["player"]["marketValue"]))
        n += 1
    # venta para financiar: hay un fichaje claro que no cabe en caja -> listar al peor valor que lo financie
    if fund and need_liquidity > 0 and not any(a.kind == "sell" for a in actions) and not ledger.listings:
        target_exp = float(fund.get("exp") or 0)
        cands = []
        for e in entries:
            p = e["player"]
            if e["onSale"] or p["marketValue"] < need_liquidity or p["id"] in protected or ledger.is_vetoed(p["id"], now):
                continue
            if not can_field_without(entries, e["ptid"], snap.formations, spare=True):
                continue
            if on_hold(snap, ledger, cfg, p["id"], now):
                continue
            # ganancia NETA: lo que aporta el fichaje menos lo que baja el mejor once posible sin este jugador
            without = best_xi([x for x in entries if x["ptid"] != e["ptid"]], valuer, snap.formations or ["4,4,2"])
            loss = max(0.0, xi.get("total", 0.0) - without["total"]) if without else float("inf")
            if float(fund.get("gain") or 0) - loss < float(cfg.bids.get("fund_min_net_gain", cfg.bids.min_gain_points)):
                continue
            rest = [x for x in entries if x["ptid"] != e["ptid"]]
            cnt = {"POR": 0, "DEF": 0, "MED": 0, "DEL": 0}
            for x in rest:
                cnt[POS_NAMES[x["player"]["positionId"]]] += 1
            pos = POS_NAMES[p["positionId"]]
            if cnt[pos] < cfg.squad.min_per_pos.get(pos, 0) or len(rest) < cfg.squad.min_size:
                continue
            cands.append((valuer.exp(p) / max(p["marketValue"], 1), e))
        if cands:
            cands.sort(key=lambda t: t[0])
            e = cands[0][1]
            ev = valuer.evaluate(e["player"])
            price = max(int(ev["fair"] * cfg.sales.fund_list_ratio), e["player"]["marketValue"])
            actions.append(Action("sell", e["player"]["id"], e["player"]["nickname"], 0,
                                  f"financiar fichaje de {fund['player']} (faltan {need_liquidity:,}) · {ev['exp']:.1f} pts esp · precio {price:,}".replace(",", "."),
                                  {"league_id": snap.league_id, "player_team_id": e["ptid"], "sale_price": price, "fund": fund["player"]},
                                  market_value=e["player"]["marketValue"]))
    return actions


def plan_bids(snap, valuer, cfg, ledger, now: datetime, hold: dict | None = None) -> tuple[list, dict]:
    """Cancelar pujas que ya no aportan; pujar por huecos críticos y upgrades del once.
    hold = {player_id, price, gain}: clausulazo pendiente; ese dinero solo lo usa un fichaje mejor o una emergencia."""
    actions = []
    entries = [e for e in snap.squad() if e["player"]["positionId"] in (1, 2, 3, 4)]
    xi = best_xi(entries, valuer, snap.formations or ["4,4,2"]) or snap.current_xi()
    my_ids = {e["player"]["id"] for e in entries}
    market = [_market_entry(it) for it in snap.market]
    departed = snap.recent_departures(int(cfg.bids.get("rebuy_veto_days", 0) or 0), now)
    market = [m for m in market if m["seller"] != snap.team_id and m["player"]["positionId"] in (1, 2, 3, 4)]
    by_market_id = {m["market_id"]: m for m in market}

    def gain_of(p: dict) -> float:
        weakest = weakest_in_xi(entries, xi, valuer, p["positionId"])
        return valuer.exp(p) - (valuer.exp(weakest["player"]) if weakest else 0.0)

    # 1) revisar pujas activas
    for b in list(ledger.bids):
        m = by_market_id.get(str(b["market_id"]))
        if not m or ledger.is_spec(b.get("player_id")):
            continue   # las pujas de especulación las gestiona spec.py
        g = gain_of(m["player"])
        pos_b = POS_NAMES[m["player"]["positionId"]]
        floor_b = signing_floor(cfg, pos_b, pos_b in gaps(entries, valuer, cfg))
        if b.get("bid_id") and valuer.exp(m["player"]) < floor_b:
            actions.append(Action("cancel_offer" if b.get("kind") == "offer" else "cancel_bid", m["player"]["id"], m["player"]["nickname"], 0,
                                  f"no alcanza la calidad mínima ({valuer.exp(m['player']):.1f} < {floor_b} pts esp)",
                                  {"league_id": snap.league_id, "market_id": m["market_id"], "bid_id": b["bid_id"]},
                                  market_value=m["player"]["marketValue"]))
            continue
        if g < cfg.bids.cancel_if_gain_below and b.get("bid_id"):
            actions.append(Action("cancel_offer" if b.get("kind") == "offer" else "cancel_bid", m["player"]["id"], m["player"]["nickname"], 0,
                                  f"ya no aporta ({g:+.1f} pts)", {"league_id": snap.league_id, "market_id": m["market_id"], "bid_id": b["bid_id"]},
                                  market_value=m["player"]["marketValue"]))

    projected = snap.projected_money
    critical = gaps(entries, valuer, cfg, xi)
    count_gaps = gaps(entries, valuer, cfg)        # faltan cuerpos: cualquier disponible ayuda
    squad_size = len(snap.squad())
    room = cfg.squad.max_size - squad_size
    spent, n_new = 0, 0
    scored = []
    for m in market:
        p = m["player"]
        if p["id"] in my_ids or ledger.bid_for(m["market_id"]) or valuer.availability(p) <= 0:
            continue
        if m["expiration"] and m["expiration"] <= now:
            continue
        g = gain_of(p)
        pos = POS_NAMES[p["positionId"]]
        is_gap = pos in critical
        emergency = pos in count_gaps
        if g < cfg.bids.min_gain_points and not emergency:
            continue   # un hueco por titular flojo solo se cubre con alguien que mejore el once de verdad
        m["rebuy"] = rebuy_reason(g, emergency, cfg) if p["id"] in departed else None
        if p["id"] in departed and not m["rebuy"]:
            continue
        if valuer.exp(p) < signing_floor(cfg, pos, emergency):
            continue   # calidad mínima: no se ficha relleno
        markup = cfg.bids.markup_critical if emergency else cfg.bids.markup_default
        price = bid_price(valuer.fair(p), p["marketValue"], m["salePrice"], markup, cfg)
        if price is None:
            continue
        scored.append((is_gap, g / max(price, 1) * 1e6, g, price, m))
    # Orden: primero UN candidato por posición crítica (el de más mejora que quepa), luego el resto por mejora/precio.
    ordered, used = [], set()
    for pos in critical:
        best = max((t for t in scored if POS_NAMES[t[4]["player"]["positionId"]] == pos and t[3] <= projected - cfg.money.reserve),
                   key=lambda t: t[2], default=None)
        if best:
            ordered.append(best)
            used.add(best[4]["market_id"])
    quality = str(cfg.bids.get("prefer", "value")) == "quality"
    ordered += sorted((t for t in scored if t[4]["market_id"] not in used),
                      key=(lambda t: (-int(t[0]), -t[2], -t[1])) if quality else (lambda t: (-int(t[0]), -t[1])))
    for is_gap, score, g, price, m in ordered:
        if n_new >= cfg.bids.max_new_bids_per_run or len(ledger.bids) + n_new >= cfg.money.max_pending_bids:
            break
        if room - n_new <= 0:
            break
        p = m["player"]
        kept = 0
        if hold:
            if p["id"] == hold["player_id"]:
                continue   # a este se le paga la cláusula
            if g <= hold["gain"] and POS_NAMES[p["positionId"]] not in count_gaps:
                kept = hold["price"]
        if projected - spent - price - kept < cfg.money.reserve:
            continue
        kind = "offer" if m["discr"] == "marketPlayerTeam" else "bid"
        actions.append(Action(kind, p["id"], p["nickname"], price,
                              f"{'HUECO ' + POS_NAMES[p['positionId']] + ' ' if is_gap else ''}{'RECOMPRA ' if m['rebuy'] else ''}+{g:.1f} pts al once · {valuer.evaluate(p)['reason']}",
                              {"league_id": snap.league_id, "market_id": m["market_id"], "money": price, "rebuy": m["rebuy"], "gain": g},
                              market_value=p["marketValue"]))
        spent += price
        n_new += 1
    info = {"projected": projected, "critical": critical, "candidates": len(scored), "unaffordable_best": None, "gap_wait": None}
    # Refuerzo para una posición crítica que casi cabe en caja: ese dinero no se usa para especular.
    near = [(g, price, m) for is_gap, _, g, price, m in scored if is_gap and projected - spent < price <= 1.5 * (projected - spent)]
    if near:
        g, price, m = max(near, key=lambda t: t[0])
        info["gap_wait"] = {"player": m["player"]["nickname"], "price": price, "missing": price - (projected - spent)}
    # ¿Hay un upgrade claro que no cabe en caja pero que SÍ podríamos financiar vendiendo lo prescindible
    # y con tiempo para que la venta se complete? Solo entonces se reserva caja y se pide liquidez a plan_sales.
    in_xi = xi_set(xi)
    lead = timedelta(hours=float(cfg.sales.get("fund_lead_hours", 30)))
    protected = protected_ids(entries, valuer, cfg)
    bench_value = sum(e["player"]["marketValue"] for e in entries if e["ptid"] not in in_xi and e["player"]["id"] not in protected)
    for is_gap, score, g, price, m in sorted(scored, key=lambda t: -t[2]):
        missing = price - (projected - spent)
        if missing <= 0 or g < cfg.bids.min_gain_points:
            continue
        if m["expiration"] and m["expiration"] - now < lead:
            continue
        target_exp = valuer.exp(m["player"])
        weak_starters = [e["player"]["marketValue"] for e in entries
                         if e["ptid"] in in_xi and e["player"]["id"] not in protected
                         and valuer.exp(e["player"]) <= target_exp - cfg.bids.min_gain_points]
        fundable = bench_value + (max(weak_starters) if weak_starters else 0)
        if missing > fundable:
            continue
        hours = (m["expiration"] - now).total_seconds() / 3600 if m["expiration"] else None
        info["unaffordable_best"] = {"player": m["player"]["nickname"], "price": price, "gain": g, "missing": missing,
                                     "exp": target_exp, "hours_left": hours}
        break
    return actions, info
