"""Ejecuta acciones aprobadas por el guard: en dry-run solo registra; en vivo llama al cliente."""
from .client import ApiError
from .models import Action, Result


class Executor:
    def __init__(self, client, guard, ledger, dry_run: bool):
        self.c, self.g, self.ledger, self.dry_run = client, guard, ledger, dry_run

    def run(self, actions: list) -> list:
        results = []
        rc, now = self.g.cfg.run, self.g.now
        for a in actions:
            key = self._key(a)
            v = self.g.check(a)
            if not v.ok:
                quiet = not self.dry_run and self.ledger.already_told(f"{key}|{v.rule}", now, rc.repeat_notice_hours)
                results.append(Result(a, "BLOCKED", v.rule, quiet))
                continue
            if not self.dry_run and self.ledger.should_wait(key, now, rc.max_failures, rc.retry_after_hours):
                results.append(Result(a, "WAITING", "ha fallado varias veces", True))
                continue
            if self.dry_run:
                self.g.commit(a)
                results.append(Result(a, "DRY"))
                continue
            try:
                detail = self._do(a)
                self.g.commit(a)
                self.ledger.attempts.pop(key, None)
                results.append(Result(a, "OK", detail))
            except ApiError as e:
                self.ledger.record_failure(key, now)
                if "429" in str(e):
                    results.append(Result(a, "ERROR", "429"))
                    raise
                results.append(Result(a, "ERROR", str(e)[:160], self.ledger.already_told(f"{key}|error", now, rc.repeat_notice_hours)))
        return results

    @staticmethod
    def _key(a: Action) -> str:
        return ":".join(str(x) for x in (a.kind, a.player_id, a.params.get("offer_id") or a.params.get("market_id") or "") if x)

    def _do(self, a: Action) -> str:
        p, lid = a.params, a.params.get("league_id")
        if a.kind == "lineup":
            self.c.set_lineup(p["team_id"], p["payload"])
            return ""
        if a.kind in ("bid", "offer"):
            fn = self.c.bid if a.kind == "bid" else self.c.offer
            r = fn(lid, p["market_id"], p["money"])
            bid_id = (r or {}).get("id") if isinstance(r, dict) else None
            self.ledger.add_bid(p["market_id"], a.player_id, p["money"], bid_id, a.reason, kind=a.kind)
            if p.get("spec"):
                self.ledger.add_spec(a.player_id, p["market_id"], p["money"])
            return f"id={bid_id}"
        if a.kind == "modify_bid":
            self.c.modify_bid(lid, p["market_id"], p["bid_id"], p["money"])
            b = self.ledger.bid_for(p["market_id"])
            if b:
                b["money"] = p["money"]
            return ""
        if a.kind in ("cancel_bid", "cancel_offer"):
            fn = self.c.cancel_bid if a.kind == "cancel_bid" else self.c.cancel_offer
            fn(lid, p["market_id"], p["bid_id"])
            self.ledger.remove_bid(p["market_id"])
            self.ledger.spec.pop(str(a.player_id), None)
            return ""
        if a.kind == "sell":
            # se apunta ANTES de llamar: si la API responde y luego algo falla, el listado sigue siendo nuestro
            self.ledger.add_listing(None, a.player_id, p["sale_price"], fund=p.get("fund"))
            r = self.c.sell(lid, p["player_team_id"], p["sale_price"])
            mid = (r or {}).get("id") if isinstance(r, dict) else None
            self.ledger.listings[-1]["market_id"] = str(mid) if mid else None
            return f"market_id={mid}"
        if a.kind == "withdraw":
            self.c.withdraw(lid, p["market_id"])
            self.ledger.remove_listing(p["market_id"])   # retirada del bot: que no se confunda con una manual
            return ""
        if a.kind == "accept_offer":
            self.c.accept_offer(lid, p["market_id"], p["offer_id"], p["offer_money"])
            self.ledger.handled_offers.append(p["offer_id"])
            return ""
        if a.kind == "reject_offer":
            self.c.reject_offer(lid, p["market_id"], p["offer_id"])
            self.ledger.handled_offers.append(p["offer_id"])
            return ""
        if a.kind == "clause_pay":
            self.c.pay_clause(lid, p["player_team_id"], p["amount"])
            return ""
        if a.kind == "daily_reward":
            r = self.c.claim_daily_reward(lid, p["team_id"], p.get("body"))
            return str(r)[:80] if r else ""
        if a.kind == "clause_raise":
            self.c.raise_clause(lid, p["player_team_id"], p["factor"], p["value_to_increase"])
            from datetime import datetime, timezone
            self.ledger.raises[str(a.player_id)] = datetime.now(timezone.utc).isoformat()
            return ""
        raise ApiError(f"acción desconocida {a.kind}")
