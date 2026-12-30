"""
Un run completo del gestor: auth -> snapshot -> valoraciones -> decisiones -> guard/executor -> log + Telegram.
Orden fijo, sin bucles, sin reintentos. Cualquier ApiError aborta el run.
"""
import os
import traceback
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import notify, vault
from .auth import AuthError, refresh_for_ci, get_bearer, _load as load_local_tokens
from .client import ApiError, FantasyClient
from .executor import Executor
from .models import Action
from .guard import Guard
from .probable import fetch_probables
from .state import DecisionLog, Ledger, Snapshot, ValueHistory, load_cache, parse_dt, save_cache, save_snapshot
from .strategy.clauses import clause_targets, plan_clause_pays, plan_clause_raises
from .strategy.lineup import plan_lineup
from .strategy.market import plan_bids, plan_offers, plan_sales
from .strategy.spec import plan_spec_buys, plan_spec_exits
from .strategy.value import Valuer


def _bearer(cfg, state_dir: str) -> str:
    """CI: refresh token cifrado en state/. Local: tokens.json (get_bearer)."""
    if os.getenv("CI") or os.getenv("STATE_KEY") and os.path.exists(os.path.join(state_dir, "auth.enc")):
        tokens = vault.load_refresh_tokens(state_dir)
        if not tokens:
            raise AuthError("state/auth.enc no existe: ejecuta `python main.py push-token` en local")
        t = refresh_for_ci(tokens)
        if t.get("refresh_token") and t["refresh_token"] != tokens[0]:
            vault.save_refresh_token(state_dir, t["refresh_token"])
        return t["bearer"]
    return get_bearer(os.getenv("LALIGA_EMAIL"), os.getenv("LALIGA_PASSWORD"))


def ran_recently(cfg, now: datetime | None = None) -> bool:
    runs = Ledger(cfg.state_dir).runs
    last = parse_dt(runs[-1]["ts"]) if runs else None
    return bool(last) and (now or datetime.now(timezone.utc)) - last < timedelta(minutes=float(cfg.run.backup_skip_minutes))


def plan_funded_sales(snap, v, cfg, ledger, now, market_goal: dict | None, money: int) -> tuple[list, dict | None]:
    """Ventas del run y el clausulazo para el que se guarda caja (o None).
    Se vende para pagar una cláusula solo si alguna venta permitida la cubre; si no, manda el fichaje del mercado."""
    for goal in clause_targets(snap, v, cfg, now, money):
        if goal["missing"] <= 0:
            return plan_sales(snap, v, cfg, ledger, now, fund=market_goal), goal
        if market_goal and market_goal["gain"] >= goal["gain"]:
            continue
        sales = plan_sales(snap, v, cfg, ledger, now, fund=goal)
        in_progress = any(l.get("fund") == goal["player"] for l in ledger.listings)
        if in_progress or any(a.kind == "sell" and a.params.get("fund") == goal["player"] for a in sales):
            return sales, goal
    return plan_sales(snap, v, cfg, ledger, now, fund=market_goal), None


def run_once(cfg, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    tz = ZoneInfo(cfg.timezone)
    local = now.astimezone(tz)
    today = local.strftime("%Y-%m-%d")
    state_dir = cfg.state_dir
    os.makedirs(state_dir, exist_ok=True)
    ledger, log = Ledger(state_dir), DecisionLog(state_dir)
    mode = "DRY" if cfg.dry_run else "LIVE"
    run = {"mode": mode, "results": [], "notes": [], "errors": [], "started": now.isoformat()}
    broken_flag = os.path.join(state_dir, "auth_broken.flag")

    try:
        if os.path.exists(broken_flag):
            raise AuthError("auth marcada como rota: ejecuta `python main.py login` y `python main.py push-token`")
        bearer = _bearer(cfg, state_dir)
        write_ok = (not cfg.dry_run) and (not cfg.kill_switch) and bool(cfg.enabled_writes)
        c = FantasyClient(bearer, allow_writes=write_ok, max_requests=cfg.run.max_requests_per_run)

        cache = load_cache(state_dir)
        snap = Snapshot.fetch(c, cfg, cache)
        save_cache(state_dir, cache)
        save_snapshot(state_dir, snap)
        history = ValueHistory(state_dir)
        history.record_today(snap.players, today)
        ledger.reconcile(snap, veto_days=int(cfg.sales.get("manual_withdraw_veto_days", 7)), listing_hours=float(cfg.sales.listing_hours))

        next_week = snap.week_number + 1 if snap.is_live else snap.week_number
        clubs = {str(m["localId"]) for m in snap.matches(next_week)} | {str(m["visitorId"]) for m in snap.matches(next_week)}
        probable, psum = fetch_probables(snap, cfg, os.path.join(state_dir, "probable_cache.json"), clubs, now)
        run["notes"].append(psum)
        v = Valuer(snap, history, probable, cfg, today)

        actions = []
        rw = cfg.get("reward") or {}
        if rw.get("enabled") and rw.get("rewarded_ad_type") and rw.get("rewarded_ad") is not None:
            try:
                chk = c.check_daily_reward(snap.league_id, snap.team_id) or {}
                if isinstance(chk, dict) and int(chk.get("dailyRewardsRedeemed") or 0) == 0:
                    body = {"teamId": int(snap.team_id), "rewardedAdType": rw["rewarded_ad_type"], "rewardedAd": rw["rewarded_ad"]}
                    actions.append(Action("daily_reward", None, "Recompensa diaria", 0, "100.000 € sin reclamar hoy",
                                          {"league_id": snap.league_id, "team_id": snap.team_id, "body": body}))
            except ApiError as e:
                if "429" in str(e):
                    raise
                run["notes"].append(f"recompensa diaria: no se pudo comprobar ({str(e)[-60:]})")
        a, why = plan_lineup(snap, v, cfg, now)
        if a:
            actions.append(a)
        else:
            run["notes"].append(f"alineación: {why}")
        actions += plan_offers(snap, v, cfg, ledger)
        bids, info = plan_bids(snap, v, cfg, ledger, now)
        sales, clause_goal = plan_funded_sales(snap, v, cfg, ledger, now, info.get("unaffordable_best"), info["projected"])
        if clause_goal:
            bids, info = plan_bids(snap, v, cfg, ledger, now, hold=clause_goal)
        actions += bids
        planned_spend = sum(x.amount for x in bids)
        budget_left = info["projected"] - planned_spend
        actions += sales
        pays = plan_clause_pays(snap, v, cfg, now, budget_left, exclude={x.player_id for x in bids})
        actions += pays
        budget_left -= sum(x.amount for x in pays)
        actions += plan_spec_exits(snap, v, cfg, ledger, now)
        if clause_goal and not any(x.player_name == clause_goal["player"] for x in pays):
            falta = f", faltan {clause_goal['missing']:,} €" if clause_goal["missing"] > 0 else ""
            run["notes"].append(f"no especulo: guardo caja para la cláusula de {clause_goal['player']} ({clause_goal['price']:,} €{falta})".replace(",", ".").replace(". faltan", ", faltan"))
        elif info.get("gap_wait"):
            gw = info["gap_wait"]
            run["notes"].append(f"no especulo: guardo caja para {gw['player']} (faltan {gw['missing']:,} €)".replace(",", "."))
        elif not info.get("unaffordable_best"):
            spec = plan_spec_buys(snap, v, cfg, ledger, now, budget_left, exclude={x.player_id for x in bids + pays})
            actions += spec
            budget_left -= sum(x.amount for x in spec)
        if not info.get("unaffordable_best"):
            actions += plan_clause_raises(snap, v, cfg, now, budget_left, skip=set(ledger.spec))
        else:
            ub = info["unaffordable_best"]
            run["notes"].append((f"caja reservada para {ub['player']} (faltan {ub['missing']:,} €, +{ub['gain']:.1f} pts"
                                 + (f", caduca en {ub['hours_left']:.0f}h" if ub.get("hours_left") else "") + ")").replace(",", "."))
        if info.get("critical"):
            run["notes"].append(f"huecos críticos: {', '.join(info['critical'])}")

        guard = Guard(cfg, snap, ledger, now)
        ex = Executor(c, guard, ledger, dry_run=cfg.dry_run)
        run["results"] = ex.run(actions)
        # El dinero de una venta aceptada entra al instante: releer saldo/plantilla y pujar en este mismo run.
        money_moved = any(r.status == "OK" and r.action.kind in ("accept_offer", "clause_pay", "cancel_bid") for r in run["results"])
        if money_moved and not cfg.dry_run:
            m = c.money(snap.team_id)
            snap.money = int(m.get("teamMoney", 0)) if isinstance(m, dict) else int(m or 0)
            snap.investment = int(m.get("teamInvestment", 0) or 0) if isinstance(m, dict) else 0
            snap.team = c.team(snap.league_id, snap.team_id) or snap.team
            snap.market = c.market(snap.league_id) or snap.market
            ledger.reconcile(snap)
            guard.refresh(snap)
            _, clause_goal = plan_funded_sales(snap, v, cfg, ledger, now, None, snap.projected_money)
            bids2, info2 = plan_bids(snap, v, cfg, ledger, now, hold=clause_goal)
            left = info2["projected"] - sum(x.amount for x in bids2)
            if not any(r.status == "OK" and r.action.kind == "clause_pay" for r in run["results"]):
                pays2 = plan_clause_pays(snap, v, cfg, now, left, exclude={x.player_id for x in bids2})
                run["results"] += ex.run(pays2)
                left -= sum(x.amount for x in pays2)
            if bids2:
                run["notes"].append(f"replanificación con saldo actualizado ({snap.projected_money:,} €)".replace(",", "."))
                run["results"] += ex.run(bids2)
            if not info2.get("unaffordable_best") and not info2.get("gap_wait") and not clause_goal:
                run["results"] += ex.run(plan_spec_buys(snap, v, cfg, ledger, now, left, exclude={x.player_id for x in bids2}))
            info["projected"] = snap.projected_money
            if info2.get("unaffordable_best"):
                run["notes"].append(f"sigue sin caber {info2['unaffordable_best']['player']} (faltan {info2['unaffordable_best']['missing']:,} €)".replace(",", "."))
        run.update({"week": snap.week_number, "live": snap.is_live, "money": snap.money, "projected": info["projected"],
                    "position": snap.team.get("position"), "points": snap.team.get("teamPoints"), "requests": c.request_count})
        first_live = [r.action.group for r in run["results"] if r.status == "OK" and r.action.group not in ledger.live_writes_seen]
        for g in first_live:
            ledger.live_writes_seen.append(g)
            run["notes"].append(f"primera escritura LIVE del grupo '{g}'")
        ledger.runs.append({"ts": now.isoformat(), "mode": mode, "actions": len([r for r in run["results"] if r.status in ("OK", "DRY")]),
                            "spend": guard.spent, "requests": c.request_count})
    except AuthError as e:
        run["errors"].append(f"AUTH ROTA: {e}. Ejecuta en el Mac: python main.py login && python main.py push-token")
        open(broken_flag, "w").close()
        ledger.runs.append({"ts": now.isoformat(), "mode": mode, "error": f"auth: {e}"})
    except ApiError as e:
        run["errors"].append(f"API: {e}")
        ledger.runs.append({"ts": now.isoformat(), "mode": mode, "error": f"api: {e}"[:200]})
    except Exception as e:  # noqa: BLE001 - un run nunca debe morir sin log ni aviso
        run["errors"].append(f"BUG: {type(e).__name__}: {e}")
        ledger.runs.append({"ts": now.isoformat(), "mode": mode, "error": f"bug: {e}"[:200]})
        traceback.print_exc()

    # Lo que solo repite un bloqueo o error ya avisado no llena ni el log ni Telegram.
    repeated = [e for e in run["errors"] if not cfg.dry_run and ledger.already_told("run|" + e[:60], now, cfg.run.repeat_notice_hours)]
    fresh = [r for r in run["results"] if not r.quiet]
    ledger.save()
    header = f"{local.strftime('%H:%M')} {mode} J{run.get('week', '?')}"
    log.append(today, header, [r.line() for r in fresh] + run["notes"] + run["errors"])
    text = notify.format_run(run)
    idle = not fresh and len(repeated) == len(run["errors"])
    if not (idle and cfg.run.quiet_when_idle and local.hour != cfg.run.daily_summary_hour_local):
        print("telegram enviado:", notify.send(text))
    else:
        print(text)
    if run["errors"] and ledger.consecutive_failures() == 3:
        notify.send("🚨 3 runs seguidos con error. Revisa el workflow en GitHub.")
    return run
