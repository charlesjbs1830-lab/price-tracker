"""Explorador de Voos (busca ampla): origem/destino/período em texto livre -> varredura controlada.

Fluxo: resolver locais -> interpretar período (janela de venda) -> [radar em cache Travelpayouts, opcional]
-> consultas AO VIVO (fast-flights, com fallback opcional) com pausa 4-8s e circuit breaker.
O monitor (runner/flights.collect) NÃO é alterado por este módulo.
"""
import json
import random
import threading
import time
from datetime import date, datetime, timedelta

import db
import locations
import providers
from collectors import flights

MODE_CAPS = {"rapido": 25, "amplo": 60, "refino": 7}
PAUSE = (4, 8)                       # segundos entre consultas ao vivo
BREAKER = 2                          # erros seguidos que abortam o job
MAX_RADAR_CALLS = 60
sleep = time.sleep                   # substituível em testes

_run_lock = threading.Lock()
_cancel: dict[int, threading.Event] = {}


# ------------------------------------------------------------------ planejamento
def spread_order(n: int) -> list[int]:
    """Índices 0..n-1 em ordem 'espalhada' (extremos e meio primeiro) p/ cobrir o período com poucas consultas."""
    order, seen, queue = [], set(), [(0, n - 1)]
    while queue:
        lo, hi = queue.pop(0)
        if lo > hi:
            continue
        for i in ((lo, hi) if lo != hi else (lo,)):
            if i not in seen:
                seen.add(i)
                order.append(i)
        mid = (lo + hi) // 2
        if mid not in seen:
            seen.add(mid)
            order.append(mid)
        queue += [(lo + 1, mid - 1), (mid + 1, hi - 1)]
    return order + [i for i in range(n) if i not in seen]


def pick_dates(lo: date, hi: date, mode: str) -> list[date]:
    """Datas de ida em [lo, hi] (um mês já recortado pela janela de venda)."""
    days = [lo + timedelta(days=i) for i in range((hi - lo).days + 1)]
    if not days:
        return []

    def best(cands, target_day):
        if not cands:
            return None
        tw = [d for d in cands if d.weekday() in (1, 2)]            # terça/quarta
        pool = tw or [d for d in cands if d.weekday() < 5] or cands
        return min(pool, key=lambda d: abs(d.day - target_day))

    if mode == "amplo":
        first = best([d for d in days if d.day <= 12], 4) or best(days, 4)
        last = best([d for d in days if d.day >= 18], 25) or best(days, 25)
        return sorted({x for x in (first, last) if x})
    return [best(days, 12)]


def make_queries(opts: dict, mode: str, duration: int | None, trip_type: str) -> list[dict]:
    """Lista ordenada de consultas ao vivo {origin,dest,depart,return,month,cached_price?}."""
    months = opts["months"]
    pairs = [(o, d) for o in opts["origins"] for d in opts["dests"]]
    out = []
    month_order = spread_order(len(months))
    for pi, (o, d) in enumerate(pairs):
        for mi in month_order:
            m = months[mi]
            lo, hi = date.fromisoformat(m["lo"]), date.fromisoformat(m["hi"])
            for dep in pick_dates(lo, hi, mode):
                ret = (dep + timedelta(days=duration)).isoformat() if trip_type == "round-trip" else None
                out.append({"origin": o, "dest": d, "depart": dep.isoformat(), "return": ret,
                            "month": f"{m['year']}-{m['month']:02d}", "rank": (pi, month_order.index(mi))})
    out.sort(key=lambda q: q["rank"])
    return out


def create(origin_txt, dest_txt, period_txt, trip_type="round-trip", duration=None, mode="rapido",
           max_queries=None, adults=1, carry=0, checked=0, use_cache=True, today=None) -> int:
    """Valida entradas, planeja e grava o job (status queued). Levanta ValueError com mensagem amigável."""
    o, d = locations.resolve_place(origin_txt), locations.resolve_place(dest_txt)
    if o["tier1"] == d["tier1"]:
        raise ValueError("Origem e destino são iguais.")
    if mode not in ("rapido", "amplo"):
        raise ValueError("Modo deve ser 'rapido' ou 'amplo'.")
    if trip_type not in ("round-trip", "one-way"):
        raise ValueError("Tipo deve ser 'round-trip' ou 'one-way'.")
    period = locations.parse_period(period_txt, today)
    if not period["months"]:
        raise ValueError("Nenhum mês do período cai na janela de venda: " + "; ".join(period["skipped"]))
    domestic = locations.is_domestic(o, d)
    duration = int(duration) if duration else (5 if domestic else 12)
    cap = MODE_CAPS[mode]
    max_queries = min(int(max_queries), cap) if max_queries else cap
    dests = d["tier1"][:3] + (d["tier2"][:1] if mode == "amplo" else [])
    opts = {"origins": o["tier1"][:2], "dests": dests,
            "months": [{"year": m["year"], "month": m["month"], "lo": m["lo"].isoformat(), "hi": m["hi"].isoformat()}
                       for m in period["months"]],
            "adults": int(adults), "carry": int(carry), "checked": int(checked), "use_cache": bool(use_cache),
            "domestic": domestic, "origin_label": o["label"], "dest_label": d["label"]}
    queries = make_queries(opts, mode, duration, trip_type)
    note = ("Meses ignorados (fora da janela): " + "; ".join(period["skipped"])) if period["skipped"] else ""
    return db.create_job(origin_txt, dest_txt, period_txt, trip_type, duration, mode, max_queries,
                         note, min(len(queries), max_queries), opts)


def create_refine(result_id: int) -> int:
    """'Refinar ±3 dias': 7 datas de ida ao redor do resultado escolhido (mesma duração/tipo)."""
    with db.connect() as c:
        r = c.execute("SELECT r.*, j.options_json, j.trip_type, j.duration_days FROM explore_results r "
                      "JOIN explore_jobs j ON j.id=r.job_id WHERE r.id=?", (result_id,)).fetchone()
    if not r:
        raise ValueError("Resultado não encontrado.")
    base = date.fromisoformat(r["depart_date"])
    dur = (date.fromisoformat(r["return_date"]) - base).days if r["return_date"] else None
    lo, hi = date.today() + timedelta(days=locations.MIN_DAYS_AHEAD), date.today() + timedelta(days=locations.MAX_DAYS_AHEAD)
    queries = []
    for delta in range(-3, 4):
        dep = base + timedelta(days=delta)
        if lo <= dep <= hi:
            queries.append({"origin": r["origin_iata"], "dest": r["dest_iata"], "depart": dep.isoformat(),
                            "return": (dep + timedelta(days=dur)).isoformat() if dur else None,
                            "month": dep.strftime("%Y-%m")})
    if not queries:
        raise ValueError("Nenhuma das 7 datas cai na janela de venda.")
    base_opts = json.loads(r["options_json"] or "{}")
    opts = {"explicit": queries, "adults": base_opts.get("adults", 1), "carry": base_opts.get("carry", 0),
            "checked": base_opts.get("checked", 0), "use_cache": False}
    return db.create_job(r["origin_iata"], r["dest_iata"], f"±3 dias de {r['depart_date']}", r["trip_type"],
                         dur or 0, "refino", 7, "", len(queries), opts)


# ------------------------------------------------------------------ execução
def is_running() -> bool:
    return _run_lock.locked()


def start(job_id: int) -> bool:
    """Dispara em thread própria. False se já houver um job rodando (um por vez)."""
    if not _run_lock.acquire(blocking=False):
        return False
    _cancel[job_id] = threading.Event()
    threading.Thread(target=_run_locked, args=(job_id,), daemon=True).start()
    return True


def cancel(job_id: int) -> bool:
    ev = _cancel.get(job_id)
    if ev:
        ev.set()
        return True
    return False


def mark_interrupted_jobs() -> None:
    """Na inicialização: jobs que ficaram 'running' (servidor reiniciado) viram 'interrupted'."""
    with db.connect() as c:
        c.execute("UPDATE explore_jobs SET status='interrupted', finished_at=datetime('now','localtime') "
                  "WHERE status IN ('running','queued')")


def _run_locked(job_id):
    try:
        run_job(job_id)
    except Exception as e:  # nunca deixar o lock preso nem o job em 'running'
        db.update_job(job_id, status="error", error_summary=f"{type(e).__name__}: {e}"[:500],
                      finished_at=datetime.now().isoformat(sep=" ", timespec="seconds"))
    finally:
        _cancel.pop(job_id, None)
        _run_lock.release()


def _radar(job, opts, queries, ev) -> list[dict]:
    """Etapa barata (Travelpayouts, CACHE, sem custo): ranqueia (par, mês) e devolve consultas ao vivo reordenadas."""
    pairs = sorted({(q["origin"], q["dest"], q["month"]) for q in queries})[:MAX_RADAR_CALLS]
    best: dict[tuple, dict] = {}
    round_trip = job["trip_type"] == "round-trip"
    for o, d, month in pairs:
        if ev.is_set():
            break
        ret_month = None
        if round_trip:
            y, m = map(int, month.split("-"))
            ret_day = date(y, m, 15) + timedelta(days=job["duration_days"] or 12)
            ret_month = ret_day.strftime("%Y-%m")
        items, err = providers.travelpayouts_prices(o, d, month, ret_month, limit=5)
        if not items:
            continue
        top = items[0]
        best[(o, d, month)] = top
        db.add_explore_result(
            job["id"], o, d, top["depart"] or None, top["return"], top["airline"], top["stops"],
            (f"{top['duration_min'] // 60}h{top['duration_min'] % 60:02d}" if top.get("duration_min") else ""),
            top["price"], "travelpayouts_cache", 1,
            {"cached": True, "note": "Preço de CACHE (observado por usuários nas últimas ~48h). Confirme ao vivo.",
             "link": top.get("link"), "month": month})
    if not best:
        return queries
    ranked = sorted(queries, key=lambda q: best.get((q["origin"], q["dest"], q["month"]), {}).get("price", 1e12))
    out = []
    for q in ranked:
        hit = best.get((q["origin"], q["dest"], q["month"]))
        if hit and hit["depart"]:
            dep = date.fromisoformat(hit["depart"])
            lo = date.today() + timedelta(days=locations.MIN_DAYS_AHEAD)
            if dep >= lo:
                q = {**q, "depart": hit["depart"],
                     "return": (dep + timedelta(days=job["duration_days"])).isoformat() if round_trip else None,
                     "from_cache": True}
        out.append(q)
    return out


def run_job(job_id: int) -> None:
    job = db.get_job(job_id)
    opts = json.loads(job["options_json"] or "{}")
    ev = _cancel.setdefault(job_id, threading.Event())
    db.update_job(job_id, status="running")
    round_trip = job["trip_type"] == "round-trip"
    if "explicit" in opts:
        queries = opts["explicit"]
    else:
        queries = make_queries(opts, job["mode"], job["duration_days"], job["trip_type"])
        if opts.get("use_cache") and providers.configured("travelpayouts"):
            queries = _radar(job, opts, queries, ev)
    queries = queries[:job["max_queries"]]

    done, consecutive, errors, status = 0, 0, [], "done"
    for i, q in enumerate(queries):
        if ev.is_set():
            status = "cancelled"
            break
        if i > 0:
            sleep(random.uniform(*PAUSE))
            if ev.is_set():
                status = "cancelled"
                break
        res = flights.live_search(q["origin"], q["dest"], q["depart"], q["return"], opts.get("adults", 1),
                                  "economy", None, opts.get("carry", 0), opts.get("checked", 0))
        done += 1
        if res["options"]:
            consecutive = 0
            opt = min(res["options"], key=lambda o: o["price"])
            alts = [o for o in sorted(res["options"], key=lambda o: o["price"]) if o is not opt][:2]
            db.add_explore_result(
                job_id, q["origin"], q["dest"], q["depart"], q["return"], ", ".join(opt["airlines"]),
                opt["stops"], opt["duration"], opt["price"], res["engine"], 0,
                {"route": opt["route"], "departure": opt["departure"], "arrival": opt["arrival"],
                 "query_url": res["query_url"], "alternatives": alts, "trip": job["trip_type"],
                 "carry_on_bags": opts.get("carry", 0), "checked_bags": opts.get("checked", 0),
                 "adults": opts.get("adults", 1), "from_cache_date": bool(q.get("from_cache"))})
        else:
            consecutive += 1
            errors.append(f"{q['origin']}-{q['dest']} {q['depart']}: " + " | ".join(res["errors"])[:200])
            if consecutive >= BREAKER:
                status = "partial_stopped"
        db.update_job(job_id, completed_queries=done,
                      error_summary="\n".join(errors[-5:])[:900] if errors else None)
        if status == "partial_stopped":
            break
    db.update_job(job_id, status=status, completed_queries=done,
                  finished_at=datetime.now().isoformat(sep=" ", timespec="seconds"),
                  error_summary="\n".join(errors[-5:])[:900] if errors else None)


# ------------------------------------------------------------------ promover para monitor
def promote_to_target(result_id: int, target_price: float | None = None) -> int:
    with db.connect() as c:
        r = c.execute("SELECT r.*, j.options_json FROM explore_results r JOIN explore_jobs j ON j.id=r.job_id "
                      "WHERE r.id=?", (result_id,)).fetchone()
    if not r:
        raise ValueError("Resultado não encontrado.")
    opts = json.loads(r["options_json"] or "{}")
    meta = {"depart": r["depart_date"], "adults": opts.get("adults", 1),
            "carry_on_bags": opts.get("carry", 0), "checked_bags": opts.get("checked", 0)}
    if r["return_date"]:
        meta["return"] = r["return_date"]
    label = f"Explorador: {r['origin_iata']}→{r['dest_iata']} {r['depart_date']}"
    return db.add_target("flight", label, f"{r['origin_iata']}-{r['dest_iata']}", meta, target_price)
