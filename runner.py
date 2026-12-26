"""Runner: python runner.py [--no-delay] [--id N]"""
import argparse
import random
import sys
import time
from urllib.parse import urlparse

import db
from collectors import flights, products
from notify import send_notification

COLLECTORS = {"flight": flights.collect, "product": products.collect}


def _check_alert(target, result):
    tp, total = target["target_price"], result.get("total")
    if not (tp and total is not None and total <= tp):
        return
    if result.get("needs_review"):       # queda suspeita: não alerta às cegas
        print("  (alerta suprimido: leitura marcada para revisão)")
        return
    send_notification(f"🔔 {target['label']}: R$ {total:.2f} (alvo R$ {tp:.2f})")


def run_target(target) -> dict:
    """Roda um target; nunca levanta exceção."""
    fn = COLLECTORS.get(target["vertical"])
    if not fn:
        res = {"ok": False, "message": f"Vertical '{target['vertical']}' não suportada (Fase 2)"}
    else:
        try:
            res = fn(target)
        except Exception as e:
            res = {"ok": False, "message": f"Erro inesperado: {type(e).__name__}: {e}"}
    res.setdefault("status", "ok" if res["ok"] else "error")
    db.log_run(target["id"], res["status"], res.get("message", ""),
               res.get("http_code"), res.get("debug_file"), res.get("source_engine"))
    if res["ok"] and not res.get("skipped"):
        try:
            _check_alert(target, res)
        except Exception as e:
            print(f"  [notify] {e}")
    return res


def run_all(delay=True, only_id=None) -> dict:
    db.init_db()
    targets = [t for t in db.active_targets() if only_id in (None, t["id"])]
    counts = {"ok": 0, "error": 0, "blocked": 0}
    blocked_domains: set[str] = set()
    prev_requested = False
    for t in targets:
        domain = urlparse(t["url_or_query"]).netloc if t["vertical"] == "product" else None
        print(f"[{t['id']}] {t['vertical']}: {t['label']}")
        if domain in blocked_domains:
            msg = f"Pulado: {domain} já bloqueou nesta execução"
            db.log_run(t["id"], "blocked", msg)
            counts["blocked"] += 1
            print(f"  BLOQ  {msg}")
            continue
        if delay and prev_requested and t["vertical"] == "product":
            wait = random.uniform(5, 15)
            print(f"  ... aguardando {wait:.1f}s")
            time.sleep(wait)
        res = run_target(t)
        prev_requested = t["vertical"] == "product"
        counts[res["status"] if res["status"] in counts else "error"] += 1
        if res["status"] == "blocked" and domain:
            blocked_domains.add(domain)
        tag = {"ok": "OK   ", "blocked": "BLOQ ", "error": "FALHA"}.get(res["status"], "FALHA")
        extra = f" (debug: {res['debug_file']})" if res.get("debug_file") else ""
        print(f"  {tag} {res['message']}{extra}")
    print(f"\nResumo: {counts['ok']} sucesso(s), {counts['error']} falha(s), "
          f"{counts['blocked']} bloqueio(s), {len(targets)} alvo(s).")
    return counts


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-delay", action="store_true", help="sem atraso entre produtos (testes)")
    ap.add_argument("--id", type=int, help="rodar só um target")
    a = ap.parse_args()
    c = run_all(delay=not a.no_delay, only_id=a.id)
    sys.exit(1 if c["error"] or c["blocked"] else 0)
